// The memory itself: one SQLite file. Facts are short, dated, attributed statements about the user (what they are, want, do,
// decided, felt), each with the user's own words as evidence. Nothing is ever overwritten: a fact that stops being true is
// superseded (with the time it stopped) and stays as history; a fact the user takes back is retracted; only `erase` removes text.

import { pinQuote } from "./pins.mjs"
import { ensurePinSync } from "./pin-sync.mjs"
import { ensureRelationSync } from "./relation-sync.mjs"
import { Database } from "bun:sqlite"
import { mkdirSync, chmodSync, existsSync, readFileSync, renameSync, writeFileSync, linkSync, unlinkSync } from "node:fs"
import path from "node:path"
import { homedir } from "node:os"
import { assertWritableInTest } from "./guard.mjs"
import { createHash, createHmac, randomBytes, randomUUID } from "node:crypto"
import { indexed, words } from "./segment.mjs"
import { RETRACTED, clauseKey, clauses, holdsValue, namesIn, quoteKey, runs, stretchPlaces, tokens, valuesOf, whole as wholeWords } from "./split.mjs"
import { GuardedDatabase } from "./removed.mjs"
import { PLACES_MAX, PLAN_CHARS, PLAN_WORK, QUOTE_CHARS, keying, filingBoundary, messageClauses, messageKey, quotedIn, spanning } from "./quote-places.mjs"
import { beginRewriting, endRewriting, rewriting } from "./rewriting.mjs"

// Word breaks for a forgotten value's CJK edges (store.valueSpans).
const WORD_BREAKS = new Intl.Segmenter("zh", { granularity: "word" })
const CJK_EDGE = /[\u3400-\u9fff\uf900-\ufaff]/
import { DATE_PRECISIONS, DEFAULT_TZ, LOCATION_TIERS, classifyLocation, normalizeTimezone, visibleAsOf, foldThreadState, compareEvents, isStale, THREAD_TRANSITIONS, THREAD_STATUSES, LIVE_THREAD_STATUSES } from "./temporal.mjs"

/** Between the exact excerpts of one message that one evidence quote holds (setEvidence): never words of a message. */
export const EXCERPTS = "\n⋯\n"

/**
 * The user's words evidence rows stand on in conversation `s`, as Core can confirm them one by one (withdrawal.screen's `from`):
 * each exact excerpt of a quote and each clause of one, with its message. Core keeps only those still said as they are where they
 * were said; what was made from them and says one of them word for word is the user's own (166a 2, 167a 2, 3).
 */
export function sourcesIn(rows, s) {
  const from = [], seen = new Set()
  for (const e of rows ?? []) {
    if (e?.session_id !== s || !Number.isInteger(e.seq) || typeof e.quote !== "string") continue
    for (const x of e.quote.split(EXCERPTS))
      for (const piece of [x, ...clauses(x).map((c) => x.slice(c.start, c.end))]) {
        const quote = piece.trim(), k = `${e.seq}\0${quote}`
        if (quote && !seen.has(k)) seen.add(k), from.push({ seq: e.seq, quote })
      }
  }
  return { from }
}

/**
 * One entry per message (the evidence table holds one): what is said in it, every clause, each an exact excerpt of the message
 * kept apart by EXCERPTS, never joined into words the user did not say (73a 2, 74a 5).
 */
function perMessage(evidence) {
  const one = new Map()
  for (const e of evidence) {
    const k = `${e.session_id} ${e.seq}`, had = one.get(k)
    if (!had) one.set(k, { ...e })
    else for (const c of clauses(String(e.quote ?? "")).map((x) => e.quote.slice(x.start, x.end))) if (!had.quote.split(EXCERPTS).some((q) => clauses(q).some((x) => clauseKey(q.slice(x.start, x.end)) === clauseKey(c)))) { had.quote = `${had.quote}${EXCERPTS}${c}`; had.whole = false }
  }
  return [...one.values()]
}

export const KINDS = ["profile", "preference", "feedback", "fact", "event", "decision", "emotion", "pattern", "habit", "plan", "relationship", "anti_pattern"]
export const SECTIONS = ["identity", "work", "communication", "preferences", "habits", "type", "emotional", "relationships", "health"]
// forgotten: the user said to forget it (the user's decision of 2026-12-01: forgetting empties the value, it never brings an
// older one back); retracted: taken back as a mistake (an explicit revert), the value before it holds again.
export const STATUSES = ["active", "candidate", "superseded", "disputed", "retracted", "forgotten", "expired"]
/** Statuses of a fact that is gone for the user: never shown, never matched, never waited on. */
export const GONE = ["retracted", "forgotten"]
/** Relations between records (cognitive Memory). */
export const RELS = ["BEFORE", "AFTER", "PART_OF", "CAUSED_BY", "RELATED_TO", "INVOLVES", "OCCURRED_AT", "USES", "PRODUCED", "VERIFIED_BY",
  "CONTRADICTS", "SUPERSEDES", "DERIVED_FROM", "DEPENDS_ON", "MENTIONS", "HAPPENED_IN", "EVIDENCED_BY",
  // UEG: between elements of files (and their artifacts). Structure read from a parser (CONTAINS, DEFINES, IMPORTS, static
  // CALLS) is a projection of the occurrences, not stored here; these are relations a person, a tool or a model asserts,
  // which go through relations.mjs's states like any other.
  "CONTAINS", "DEFINES", "IMPORTS", "CALLS", "REFERENCES", "IMPLEMENTS", "TESTS", "DOCUMENTS", "CONFIGURES", "BUILDS", "DEPLOYS",
  "EXPLAINS", "APPLIES_TO"]
export const BASES = ["verified", "user_stated", "model_guess"]
// UEG nodes: el (an element), art (an artifact), repo, tree (elements.mjs, workspace.mjs)
export const NODE = /^(?:fact|event|thread|entity|session|episode|chunk|affect|reflection|trace|checkpoint|step|replay|procedure|place|person|project|software|pin|acp|call|file|goal|el|art|repo|tree|concept):[\w.:\-\/]{1,200}$/
/** A candidate that waits to be seen again (a pattern, a type, a habit, a rule said once) becomes active when seen in this many
 *  sessions over this many days (consolidate()). Two since 2026-12-03 (three never came about: 1 of 17 patterns in two months);
 *  the days stay: two conversations of one evening are one occasion. */
export const OBSERVED_SESSIONS = 2
export const OBSERVED_DAYS = 14
/** A rule for the assistant that waits (said without a word that it lasts: "no_standing_cue") is in force once the user has
 *  said it in a second conversation on another day: their own words twice are no pattern to be watched for two weeks. */
export const STATED_DAYS = 1
/** Expired: an emotion past its days, any fact with ttl_days past them. */
export const expired = (fact, at = Date.now()) => fact.ttl_days != null && at - (fact.valid_from ?? fact.recorded_at) > fact.ttl_days * 86_400_000
/** In promoted_by: promoted by consolidate() on its sightings, not by a session's stated words. */
export const OBSERVATION = "observation"
/** Gates a candidate leaves by being seen again (consolidate()); any other gate only by the user's own words (reconcile's promote). */
export const SEEN_AGAIN = [null, "single_session", "no_standing_cue"]
export const SCHEMA = 4

const now = () => Date.now()
/** Recall decisions kept (the newest): some months of messages. */
const RECALLS_KEPT = 5000
const BUSY_MS = 5000
/** Blocks of the cold layer's full-text index (~4 KB each) up to which an erase merges it at once (store.scrub). */
const COLD_BLOCKS = 4000
/** The tables where a conversation's words stand, and the columns of theirs that are no words: any other text counts as such. */
const HOLDS_WORDS = ["facts", "evidence", "chunks", "episodes", "affect", "threads", "thread_events", "reflections", "links", "tombstones", "log", "injections", "recalls", "entities", "entity_aliases", "alias_proposals"]
const NO_WORDS = /^(?:id|.*_id|.*_key|key|status|kind|section|lang|certainty|scope|sensitivity|superseded_by|supersedes|promoted_by|replaces|gate|role|extractor|memory_type|provenance|date_precision|event_tz|location_tier|evidence_type|persist_policy|transition|actor|op|basis|directory|project)$/
/** What one piece of a merge in steps may write: some ten milliseconds. */
const MERGE_PAGES = 200
/** A Memory file up to this size is rewritten at once after an erase (about a second). */
const REWRITE_BYTES = 256 * 1024 * 1024
const id = (prefix) => `${prefix}_${now().toString(36)}${Math.random().toString(36).slice(2, 10)}`

/** The live memory's folder. Under a test run (guard.mjs) nothing may open a database in it. */
export const LIVE_DATA_DIR = path.join(homedir(), ".local/share/opencode-memory")

/**
 * `busyMs`: how long setting the file up waits for another program that is writing it (another OpenCode that writes it anew holds
 * it for as long as that takes). The wait holds the whole process, so who must not be held gives a short one and comes back when
 * this throws (server.mjs setup); afterwards writes wait as always.
 */
/** Where a quote's words (key) stand in a text as delivery finds them, each widened to its clauses (withdraw.mjs quoted). */
function quoteStretches(t, k, work = null) {
  // a message longer than a quote is placed in: not found, as delivery takes it (quotedIn; 248a 1)
  if (t.length > QUOTE_CHARS) return null
  // within a plan, its work is spent as it is done: a pass over the message, then each place its words start at, before any two of
  // them are taken for one (252a 1: repeated words in one clause were charged once); none left, not found, its message whole
  if (work && (work.left -= t.length) < 0) return null
  const out = []
  const seen = new Set()
  let times = 0
  const { key, at } = messageKey(t)
  let parts = null
  for (let i = key.indexOf(k); i >= 0; i = key.indexOf(k, i + 1)) {
    if (work && (work.left -= OCCURRENCE) < 0) return null
    const a = at[i][0], b = at[i + k.length - 1][1]
    if (!wholeWords(t, a, b)) continue // inside another word: another statement (183a 2)
    // found more often than a quote is placed at: not found, as delivery takes it (quotedIn; 246a 2, 247a 1: counted as found, before
    // widening, so one clause said a million times is not scanned through)
    if (++times > PLACES_MAX) return null
    parts ??= messageClauses(t)
    const within = spanning(parts, a, b)
    const from = Math.min(a, ...within.map((c) => c.start)), to = Math.max(b, ...within.map((c) => c.end))
    if (seen.has(`${from}:${to}`)) continue
    seen.add(`${from}:${to}`)
    out.push({ from, to })
  }
  return out
}

/** What an erase would take cannot be told now: nothing is erased, and the caller says so (196a 1). */
const unplannable = (why) => Object.assign(new Error(`what this erase would take cannot be told now (${why})`), { code: "erase_not_plannable" })

/**
 * Whether a forget's receipt has no Memory left to answer it (store.untellForgets; 264a 1, 265a 2): written by no one known, or by
 * a process that has ended (its pid gone, or used again by a process that started at another time). This process's own never are.
 */
export function ownerGone(owner) {
  if (!owner || !Number.isInteger(owner.pid)) return true
  // this process: never gone while it runs. Its Core may still record the answer of a Memory of it that has closed; what Core
  // holds retires the receipt, and what it never holds is told once this process has ended (265a 2)
  if (owner.pid === process.pid && owner.start === processStart(process.pid)) return false
  // another: the same process only if it started when the owner's did (a pid used again is another process: 265a 2)
  const start = processStart(owner.pid)
  if (start !== null) return owner.start != null && start !== owner.start
  // its start cannot be read (it has ended, or no /proc here): whether the pid is there at all
  try {
    process.kill(owner.pid, 0)
    return false
  } catch (error) {
    return error?.code === "ESRCH"
  }
}

/** When a process started (Linux /proc: its start time in clock ticks since boot), or null where that cannot be read. */
export function processStart(pid) {
  try {
    const stat = readFileSync(`/proc/${pid}/stat`, "utf8")
    const after = stat.slice(stat.lastIndexOf(")") + 2).split(" ")
    const v = Number(after[19])
    return Number.isFinite(v) ? v : null
  } catch {
    return null
  }
}

export function open(file, { busyMs = BUSY_MS, patientMs = BUSY_MS } = {}) {
  assertWritableInTest(file, "memory database")
  mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
  const fresh = !existsSync(file)
  if (!fresh) refuseDevelopmentFile(file, busyMs)
  const db = new GuardedDatabase(file, { create: true })
  try {
    const store = setUp(db, file, fresh, busyMs)
    // `patientMs`: how long a write waits from then on for another program that has the file. A program that serves requests
    // gives less than its requests may wait (server.mjs): the wait holds all of them
    store.busy = patientMs
    store.patience()
    return store
  } catch (error) {
    try {
      db.close()
    } catch {}
    throw error
  }
}

/**
 * Before a program opens the file to bring it up to date: nobody has, as far as it knows (it may have been put back from a copy).
 * At once, not when all of the opening is done: who only reads the file reads nothing from here on.
 */
/**
 * A file only a development build writes (666123e: undo records of catch-up, erased words in them; superseded the same hour, never
 * frozen, staged or installed): no release opens it. Asked before anything writes to it, so nothing of it changes (118a 1, 2;
 * 119a 5).
 */
export function refuseDevelopmentFile(file, busyMs = BUSY_MS) {
  // read only: SQLite writes nothing of the file's tables or log for it (a byte search would refuse a file whose kept words merely
  // name the table); waiting like every other open for a program that is writing it (two processes opening one file at once)
  const db = new Database(file, { readonly: true })
  let found
  try {
    db.run(`PRAGMA busy_timeout = ${busyMs}`)
    found = db.query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'catchup_undo'").get()
  } finally {
    db.close()
  }
  if (found) throw Object.assign(new Error("this Memory file was written by a development build (catchup_undo); no release opens it"), { code: "DEVELOPMENT_FILE" })
}

export function notCaughtUp(file, { busyMs = BUSY_MS } = {}) {
  assertWritableInTest(file, "memory database")
  if (!existsSync(file)) return
  refuseDevelopmentFile(file, busyMs)
  const db = new Database(file)
  try {
    db.run(`PRAGMA busy_timeout = ${busyMs}`)
    if (db.query("SELECT 1 FROM sqlite_master WHERE name = 'meta'").get()) db.run("DELETE FROM meta WHERE key = 'caught_up'")
  } finally {
    db.close()
  }
}

function setUp(db, file, fresh, busyMs) {
  if (fresh) chmodSync(file, 0o600)
  // secure_delete: what is deleted is overwritten in the file, not left in free pages for anyone to read back (Claude review
  // on #73, round 2: an erased fact's words were still in memory.db).
  db.exec(`PRAGMA busy_timeout=${busyMs}; PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON; PRAGMA secure_delete=ON;`)
  // A file only a development commit writes (666123e: undo records of catch-up, erased words in them; superseded the same hour,
  // never frozen, staged or installed): no release reads it. Opened as it is, nothing of it changed, so that whoever has one keeps
  // what it holds to be put back by that commit (117a 1, 118a 1, 2)
  if (db.query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'catchup_undo'").get())
    throw Object.assign(new Error("this Memory file was written by a development build (catchup_undo); no release opens it"), { code: "DEVELOPMENT_FILE" })
  // Publish the initial schema in one commit. Existing databases keep their
  // migration and lock boundaries, including recovery after an interrupted open.
  if (fresh) db.transaction(() => shape(db)).immediate()
  else shape(db)
  // Words that were deleted may still be in the file (Store.scrub). The file says so itself: a trigger in it notes every deletion,
  // and every change of a text, with a word of its own, in the same transaction, WHOEVER makes it: this Memory, its CLI, an older
  // Memory the user rolled back to, a tool (12-14: an erase made under the old version left no note, and the old version never
  // writes the file anew). A stop before they are cleared is made up for at the next start, and the end of one clearing is not
  // taken for that of a later deletion. An older Memory runs with the triggers as with any other: they change no table of its.
  db.run("INSERT OR IGNORE INTO meta(key, value) VALUES ('scrub_due', '0')")
  // a file this Memory meets for the first time was kept by one that left deleted words in it and did not say so: written anew once
  db.run(`INSERT OR IGNORE INTO meta(key, value) VALUES ('rewrite_due', '${fresh ? 0 : 1}')`)
  noteDeletions(db)
  const store = new Store(db, tombstoneSecret(db, file))
  store.mendSuccessions()
  store.fillGists()
  store.opaqueEntities()
  store.recoverUnusedEndpoints()
  return store
}

/**
 * The triggers that note in the file itself that words were deleted or changed (see `open`). Made once; made again when this
 * version's tables have a text column the file's triggers do not watch.
 */
export function noteDeletions(db) {
  const note = "BEGIN UPDATE meta SET value = lower(hex(randomblob(8))) WHERE key = 'scrub_due'; END"
  const have = new Map(db.query("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'due\\_%' ESCAPE '\\'").all().map((r) => [r.name, r.sql]))
  const want = []
  for (const t of HOLDS_WORDS) {
    const there = db.query(`PRAGMA main.table_info(${t})`).all(), words = there.filter((c) => /TEXT/i.test(c.type) && !NO_WORDS.test(c.name)).map((c) => c.name)
    if (!there.length) continue
    want.push([`due_${t}`, `AFTER DELETE ON ${t} ${note}`])
    if (words.length) want.push([`due_${t}_text`, `AFTER UPDATE OF ${words.join(", ")} ON ${t} WHEN ${words.map((c) => `(COALESCE(OLD.${c}, '') NOT IN ('', '[]') AND OLD.${c} IS NOT NEW.${c})`).join(" OR ")} ${note}`])
    // A row put in the place of another (INSERT OR REPLACE, UPDATE OR REPLACE) deletes that one without its DELETE trigger, unless
    // the writer's own connection asks for it (recursive_triggers; 12-14 review 20). The file notes it in two steps, because a
    // row that is merely refused (OR IGNORE) or changed in place (ON CONFLICT DO UPDATE) meets the same row and deletes nothing:
    // BEFORE the write, when a row with one of the new row's keys is there (the rowid, the primary key, every unique index),
    // which row is being written (`put_due`); AFTER it, which only comes when it was written, the note itself.
    const rowid = !/WITHOUT\s+ROWID/i.test(db.query("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?").get(t)?.sql ?? "")
    const pk = there.filter((c) => c.pk).sort((x, y) => x.pk - y.pk)
    const alias = rowid && pk.length === 1 && /^INTEGER$/i.test(pk[0].type) ? pk[0].name : null // the rowid under another name
    // each unique index as [column, collation] pairs; one over an expression cannot be asked about beforehand (`blind`)
    const indexes = db.query(`PRAGMA main.index_list(${t})`).all().filter((i) => i.unique).map((i) => db.query(`PRAGMA main.index_xinfo(${i.name})`).all().filter((c) => c.key))
    const blind = indexes.some((k) => k.some((c) => !c.name))
    // every key with its own collations: two indexes over the same columns are two keys (12-14 review 22)
    const keyed = indexes.filter((k) => k.every((c) => c.name)).map((k) => k.map((c) => ({ name: c.name, coll: c.coll && c.coll !== "BINARY" ? c.coll : null })))
    if (pk.length && !alias && !keyed.some((k) => k.every((c) => !c.coll) && k.map((c) => c.name).join() === pk.map((c) => c.name).join())) keyed.push(pk.map((c) => ({ name: c.name, coll: null })))
    const keys = keyed.map((k) => k.map((c) => c.name))
    const byKey = keyed.filter((k) => k.every((c) => c.name !== alias)).map((k) => `(${k.map((c) => `${c.name} = NEW.${c.name}${c.coll ? ` COLLATE ${c.coll}` : ""}`).join(" AND ")})`)
    if (blind) {
      // which row an insert or a change would push out cannot be told: every one of them is noted (such an index is none of
      // Memory's own; a file that has one is written anew more often, never less)
      want.push([`due_${t}_put`, `AFTER INSERT ON ${t} ${note}`])
      want.push([`due_${t}_key`, `AFTER UPDATE ON ${t} ${note}`])
      for (const name of [`due_${t}_in`, `due_${t}_moved`]) if (have.has(name)) db.run(`DROP TRIGGER ${name}`)
      continue
    }
    const cols = [...new Set(keys.flat().filter((c) => c && c !== alias))].sort()
    const row = (of) => (cols.length ? cols.map((c) => `quote(${of}.${c})`).join(" || ',' || ") : "''")
    const pending = "(SELECT value FROM meta WHERE key = 'put_due')"
    const mark = (value) => `UPDATE meta SET value = ${value} WHERE key = 'put_due'`
    const met = [...(rowid ? [`SELECT 1 FROM ${t} WHERE rowid = NEW.rowid`] : []), ...(byKey.length ? [`SELECT 1 FROM ${t} WHERE ${byKey.join(" OR ")}`] : [])]
    if (!met.length) continue
    // an insert: by its rowid when it names one (then it is the same before and after), else by its keys
    const put = rowid
      ? `CASE WHEN EXISTS (${met[0]}) THEN '${t}:r' || NEW.rowid${met[1] ? ` WHEN EXISTS (${met[1]}) THEN '${t}:k' || ${row("NEW")}` : ""} ELSE '' END`
      : `CASE WHEN EXISTS (${met[0]}) THEN '${t}:k' || ${row("NEW")} ELSE '' END`
    want.push([`due_${t}_put`, `BEFORE INSERT ON ${t} WHEN ${met.map((m) => `EXISTS (${m})`).join(" OR ")} OR ${pending} <> '' BEGIN ${mark(put)}; END`])
    want.push([`due_${t}_in`, `AFTER INSERT ON ${t} WHEN ${pending} IN (${rowid ? `'${t}:r' || NEW.rowid, ` : ""}'${t}:k' || ${row("NEW")}) BEGIN ${note.slice(6, -5)}; ${mark("''")}; END`])
    // a change of a key: the row it was, before and after
    const was = rowid ? `'${t}:u' || OLD.rowid` : `'${t}:u' || ${pk.map((c) => `quote(OLD.${c.name})`).join(" || ',' || ")}`
    const other = rowid ? "rowid <> OLD.rowid" : `NOT (${pk.map((c) => `${c.name} = OLD.${c.name}`).join(" AND ")})`
    const moved = met.map((m) => `EXISTS (${m} AND ${other})`).join(" OR ")
    want.push([`due_${t}_key`, `BEFORE UPDATE ON ${t} WHEN ${moved} OR ${pending} <> '' BEGIN ${mark(`CASE WHEN ${moved} THEN ${was} ELSE '' END`)}; END`])
    want.push([`due_${t}_moved`, `AFTER UPDATE ON ${t} WHEN ${pending} = ${was} BEGIN ${note.slice(6, -5)}; ${mark("''")}; END`])
  }
  db.run("INSERT OR IGNORE INTO meta(key, value) VALUES ('put_due', '')")
  const changed = want.filter(([name, body]) => !have.get(name)?.endsWith(body))
  if (!changed.length) return
  db.transaction(() => {
    for (const [name, body] of changed) {
      db.run(`DROP TRIGGER IF EXISTS ${name}`)
      db.run(`CREATE TRIGGER ${name} ${body}`)
    }
  })()
}

/** A store in memory, to make something again beside the real one (project.mjs). Its key is the real one's: marks are read with it. */
export function scratch(of) {
  const db = new Database(":memory:")
  shape(db)
  return new Store(db, { secret: of.secret, keyLost: of.keyLost })
}

/** The tables, as this version has them. */
// Use exactly the same column order, defaults and constraints as an upgraded
// database. Replaying dozens of ALTER TABLEs on every new file reparses the
// full schema at each step. COLUMNS is a static module constant.
function addedColumns(table) {
  return COLUMNS[table].map(([name, type]) => name + " " + type).join(", ")
}

function shape(db) {
  db.exec(`
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS facts(
      id TEXT PRIMARY KEY, kind TEXT NOT NULL, section TEXT NOT NULL, slot TEXT, text TEXT NOT NULL, lang TEXT,
      certainty TEXT NOT NULL DEFAULT 'stated', confidence REAL NOT NULL DEFAULT 0.8,
      occurred TEXT, valid_from INTEGER, valid_to INTEGER, recorded_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
      status TEXT NOT NULL DEFAULT 'active', superseded_by TEXT, condition TEXT, scope TEXT NOT NULL DEFAULT 'global',
      sensitivity TEXT NOT NULL DEFAULT 'normal', ttl_days INTEGER, entities TEXT NOT NULL DEFAULT '[]', extractor TEXT,
      confirmed INTEGER NOT NULL DEFAULT 0, recalled INTEGER NOT NULL DEFAULT 0, injected INTEGER NOT NULL DEFAULT 0, last_recalled INTEGER, ${addedColumns("facts")});
    CREATE INDEX IF NOT EXISTS facts_status ON facts(status, section);
    CREATE INDEX IF NOT EXISTS facts_slot ON facts(slot) WHERE slot IS NOT NULL;
    CREATE TABLE IF NOT EXISTS evidence(
      fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE, session_id TEXT NOT NULL, seq INTEGER, role TEXT NOT NULL DEFAULT 'user',
      quote TEXT NOT NULL, at INTEGER, verified INTEGER NOT NULL DEFAULT 1, ${addedColumns("evidence")}, PRIMARY KEY(fact_id, session_id, seq));
    CREATE INDEX IF NOT EXISTS evidence_session ON evidence(session_id);
    -- UACMC: Precision Pins over Core's transcript (pins.mjs). A pin holds an address and hashes, never the text.
    CREATE TABLE IF NOT EXISTS pins(
      id TEXT PRIMARY KEY, session_id TEXT NOT NULL, message_id TEXT NOT NULL, seq INTEGER, block TEXT NOT NULL,
      start_byte INTEGER NOT NULL, end_byte INTEGER NOT NULL, hash TEXT NOT NULL, block_hash TEXT NOT NULL,
      origin TEXT NOT NULL, created_at INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'valid', checked_at INTEGER, ${addedColumns("pins")});
    CREATE INDEX IF NOT EXISTS pins_turn ON pins(session_id, seq);
    CREATE INDEX IF NOT EXISTS pins_message ON pins(message_id);
    CREATE TABLE IF NOT EXISTS pin_refs(
      pin_id TEXT NOT NULL REFERENCES pins(id) ON DELETE CASCADE, owner TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'evidence',
      PRIMARY KEY(pin_id, owner, role));
    CREATE INDEX IF NOT EXISTS pin_refs_owner ON pin_refs(owner);
    CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(fact_id UNINDEXED, body, tokenize='unicode61 remove_diacritics 2');
    CREATE TABLE IF NOT EXISTS vectors(fact_id TEXT PRIMARY KEY REFERENCES facts(id) ON DELETE CASCADE, model TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS episodes(
      session_id TEXT PRIMARY KEY, title TEXT, directory TEXT, started_at INTEGER, ended_at INTEGER, digest TEXT, topics TEXT NOT NULL DEFAULT '[]',
      mood TEXT, messages INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL, ${addedColumns("episodes")});
    -- What took the place of a fact, where that is more than one timeline (Store.apart). next, was, seen: the fact as this version
    -- left it last, and the last line of the log then (Store.mendSuccessions).
    CREATE TABLE IF NOT EXISTS successions(fact_id TEXT PRIMARY KEY REFERENCES facts(id) ON DELETE CASCADE, lane TEXT, stood TEXT, ${addedColumns("successions")}) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS progress(session_id TEXT PRIMARY KEY, seq INTEGER NOT NULL DEFAULT -1, last_at INTEGER, extracted_at INTEGER,
      status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, error TEXT, ${addedColumns("progress")});
    CREATE TABLE IF NOT EXISTS log(n INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, actor TEXT NOT NULL, op TEXT NOT NULL,
      fact_id TEXT, detail TEXT);
    CREATE TABLE IF NOT EXISTS ledger(n INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, purpose TEXT NOT NULL, model TEXT,
      input_tokens INTEGER, output_tokens INTEGER, ms INTEGER, ok INTEGER NOT NULL, error TEXT);
    -- Things the user's facts are about (a device, a model, a project, a person), each known by several names in two languages.
    CREATE TABLE IF NOT EXISTS entities(id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT, created_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS entity_aliases(alias TEXT PRIMARY KEY, entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
      shown TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active');
    CREATE INDEX IF NOT EXISTS entity_aliases_entity ON entity_aliases(entity_id);
    CREATE TABLE IF NOT EXISTS fact_entities(fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE, entity_id TEXT NOT NULL,
      PRIMARY KEY(fact_id, entity_id));
    CREATE INDEX IF NOT EXISTS fact_entities_entity ON fact_entities(entity_id);
    -- A relation one fact states between two of them, true from valid_from until valid_until (the fact's own window).
    CREATE TABLE IF NOT EXISTS edges(src TEXT NOT NULL, rel TEXT NOT NULL, dst TEXT NOT NULL,
      fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE, valid_from INTEGER, valid_until INTEGER);
    CREATE INDEX IF NOT EXISTS edges_src ON edges(src);
    CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
    CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(session_id UNINDEXED, body, tokenize='unicode61 remove_diacritics 2');
    -- The cold layer: every turn of the user's conversations whole, cut into passages, by words and by meaning. Extraction loses
    -- detail by nature (an exact parameter, a full error); here nothing is lost.
    CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, seq INTEGER NOT NULL, part INTEGER NOT NULL,
      role TEXT NOT NULL, at INTEGER NOT NULL, text TEXT NOT NULL, ${addedColumns("chunks")}, UNIQUE(session_id, seq, part));
    -- Contentless: the passages' text is in chunks already; the index keeps only what it needs (rowid = chunks.id).
    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(body, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2');
    CREATE INDEX IF NOT EXISTS chunks_at ON chunks(at);
    CREATE TABLE IF NOT EXISTS chunk_vectors(chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE, model TEXT NOT NULL,
      scale REAL NOT NULL, vec BLOB NOT NULL);
    -- The digest of the words a passage's vector was made from (as Core handed them on then), so it is made again when what Core
    -- withholds of them changes (128a 3, 129a 3). None: made before digests were kept, from words not known.
    CREATE TABLE IF NOT EXISTS chunk_vector_shown(chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE, shown TEXT NOT NULL);
  `)
  db.query("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema', ?)").run(String(SCHEMA))
  db.exec(`CREATE TABLE IF NOT EXISTS injections(n INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, fact_id TEXT NOT NULL,
      at INTEGER NOT NULL, checked INTEGER NOT NULL DEFAULT 0, used INTEGER, contradicted INTEGER, ${addedColumns("injections")});
    CREATE INDEX IF NOT EXISTS injections_open ON injections(checked, at);
    CREATE INDEX IF NOT EXISTS injections_reader ON injections(session_id, fact_id);
    CREATE INDEX IF NOT EXISTS injections_fact ON injections(fact_id, checked);
    -- The identifiers of what the user took back and could have back (forgotten or retracted; store.identifiersOf), by token: a
    -- model's passage naming one is held back with it (namesTakenBack). Every change of such a fact, from any program or
    -- connection, marks it to be read again (dirty), and a check reads what is marked as it stands; an erased fact's go with it.
    CREATE TABLE IF NOT EXISTS taken_back_ids(token TEXT NOT NULL, fact_id TEXT NOT NULL, PRIMARY KEY(token, fact_id)) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS taken_back_ids_fact ON taken_back_ids(fact_id);
    CREATE TABLE IF NOT EXISTS taken_back_dirty(fact_id TEXT PRIMARY KEY) WITHOUT ROWID;
    CREATE TRIGGER IF NOT EXISTS taken_back_insert AFTER INSERT ON facts WHEN new.status IN ('forgotten', 'retracted') BEGIN
      INSERT OR IGNORE INTO taken_back_dirty(fact_id) VALUES (new.id); END;
    CREATE TRIGGER IF NOT EXISTS taken_back_update AFTER UPDATE OF status, text, id ON facts
      WHEN old.status IN ('forgotten', 'retracted') OR new.status IN ('forgotten', 'retracted') BEGIN
      INSERT OR IGNORE INTO taken_back_dirty(fact_id) VALUES (old.id); INSERT OR IGNORE INTO taken_back_dirty(fact_id) VALUES (new.id); END;
    CREATE TRIGGER IF NOT EXISTS taken_back_delete AFTER DELETE ON facts BEGIN
      DELETE FROM taken_back_ids WHERE fact_id = old.id; DELETE FROM taken_back_dirty WHERE fact_id = old.id; END;
    INSERT OR IGNORE INTO taken_back_dirty(fact_id) SELECT id FROM facts WHERE status IN ('forgotten', 'retracted')
      AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'taken_back_ids');
    INSERT OR IGNORE INTO meta(key, value) VALUES ('taken_back_ids', '1');
    CREATE TRIGGER IF NOT EXISTS vectors_rev_insert AFTER INSERT ON vectors BEGIN
      INSERT INTO meta(key, value) VALUES ('vectors_rev', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
    CREATE TRIGGER IF NOT EXISTS vectors_rev_update AFTER UPDATE ON vectors BEGIN
      INSERT INTO meta(key, value) VALUES ('vectors_rev', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
    CREATE TRIGGER IF NOT EXISTS vectors_rev_delete AFTER DELETE ON vectors BEGIN
      INSERT INTO meta(key, value) VALUES ('vectors_rev', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
    -- The passage vectors' revision, moved by every insert, update and delete (a cascade from an erased turn too): the dense
    -- cache keyed on count and largest id missed one vector gone and another in (Claude review on #73, round 3).
    CREATE TRIGGER IF NOT EXISTS chunk_vectors_rev_insert AFTER INSERT ON chunk_vectors BEGIN
      INSERT INTO meta(key, value) VALUES ('chunk_vectors_rev', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
    CREATE TRIGGER IF NOT EXISTS chunk_vectors_rev_update AFTER UPDATE ON chunk_vectors BEGIN
      INSERT INTO meta(key, value) VALUES ('chunk_vectors_rev', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
    CREATE TRIGGER IF NOT EXISTS chunk_vectors_rev_delete AFTER DELETE ON chunk_vectors BEGIN
      INSERT INTO meta(key, value) VALUES ('chunk_vectors_rev', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
    CREATE TABLE IF NOT EXISTS erased_turns(session_id TEXT NOT NULL, seq INTEGER NOT NULL, ${addedColumns("erased_turns")}, PRIMARY KEY(session_id, seq));
    -- Under which of Core's withdrawals a conversation's passages were last made whole (a digest of the withdrawals Core applies to
    -- it: its own and its fork ancestors'), "?" when a write may have gone in under others: made again when it is not Core's now.
    CREATE TABLE IF NOT EXISTS withheld(session_id TEXT PRIMARY KEY, stamp TEXT NOT NULL, ${addedColumns("withheld")});
    CREATE TABLE IF NOT EXISTS core_holds(n INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, fact_id TEXT NOT NULL, session_id TEXT NOT NULL,
      kind TEXT NOT NULL, evidence TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS core_status(fact_id TEXT PRIMARY KEY, status TEXT NOT NULL, valid_to INTEGER);
    CREATE TABLE IF NOT EXISTS forgotten(session_id TEXT NOT NULL, seq INTEGER, slot TEXT, shingles TEXT NOT NULL, at INTEGER NOT NULL, ${addedColumns("forgotten")});
    CREATE INDEX IF NOT EXISTS forgotten_turn ON forgotten(session_id, seq);
    CREATE TABLE IF NOT EXISTS alias_proposals(n INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, keep TEXT NOT NULL,
      merge TEXT NOT NULL, names TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'proposed', decided_at INTEGER, ${addedColumns("alias_proposals")});
    -- Turns a retracted fact came from: kept, but not returned by conversation search (Claude review on #73, round 2).
    -- What the user forgot, by value: the hash of its words (never the words), where it was (slot, or section), and when. A
    -- later read of an older conversation does not bring it back; an older other value of an emptied slot read late ends
    -- there (the user's decision of 2026-12-01). empties: the value was in force, so the slot was left empty.
    -- every place each actor added to a reading, written whether or not an evidence row was new there (204a 1: an extraction
    -- sighting where the user's row already stood left no mark of the extraction), kept while the reading is
    CREATE TABLE IF NOT EXISTS contributions(fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE, session_id TEXT NOT NULL, seq INTEGER NOT NULL,
      by TEXT NOT NULL, PRIMARY KEY(fact_id, session_id, seq, by));
    CREATE INDEX IF NOT EXISTS contributions_place ON contributions(session_id, seq);
    CREATE TABLE IF NOT EXISTS withdrawal_claims(line TEXT PRIMARY KEY, n INTEGER NOT NULL, session_id TEXT NOT NULL, message_id TEXT NOT NULL, at INTEGER NOT NULL, ${addedColumns("withdrawal_claims")});
    CREATE INDEX IF NOT EXISTS withdrawal_claims_n ON withdrawal_claims(n);
    CREATE TABLE IF NOT EXISTS tombstones(n INTEGER PRIMARY KEY AUTOINCREMENT, slot TEXT, section TEXT, scope TEXT NOT NULL,
      condition TEXT, key TEXT NOT NULL, at INTEGER NOT NULL, fact_id TEXT, empties INTEGER NOT NULL DEFAULT 0, ${addedColumns("tombstones")});
    CREATE INDEX IF NOT EXISTS tombstones_key ON tombstones(key);
    -- L3 Stage A: what a forget, erase or revert withdrew from the conversation, for Core (an outbox written in the same
    -- transaction, sent by the server through the plugin withdrawal API, retried until Core takes it). scope: 'turn' (the whole
    -- message at seq) or 'passage' (passages(assistantText) index part and a keyed digest of its words: no words are kept).
    CREATE TABLE IF NOT EXISTS core_withdrawals(n INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, seq INTEGER NOT NULL,
      scope TEXT NOT NULL, kind TEXT NOT NULL, part INTEGER, digest TEXT, at INTEGER NOT NULL, sent_at INTEGER, outcome TEXT, ${addedColumns("core_withdrawals")});
    CREATE TABLE IF NOT EXISTS retracted_turns(session_id TEXT NOT NULL, seq INTEGER NOT NULL, fact_id TEXT NOT NULL, ${addedColumns("retracted_turns")},
      PRIMARY KEY(session_id, seq, fact_id));
    -- What was queued for Core of a fact at one place, whole (every passage of it, in the transaction that queued them): a place
    -- noted here is told; one an older Memory left without it is reconciled (withdraw.mjs owedEarlier; 137a 1). No words.
    CREATE TABLE IF NOT EXISTS told_places(fact_id TEXT NOT NULL, session_id TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL,
      PRIMARY KEY(fact_id, session_id, seq, kind));
    -- The conversations that may hold the words of a held erase (an older Memory's, with no place: withdraw.mjs heldHolders):
    -- only ever added to; one deleted is marked gone (for good: a conversation deleted is not there again) and is still looked
    -- from, so what reached the rest through it is found (142a 1, 143a 1). No words.
    CREATE TABLE IF NOT EXISTS held_holders(n INTEGER NOT NULL, session_id TEXT NOT NULL, ${addedColumns("held_holders")}, PRIMARY KEY(n, session_id));
    -- The assistant's passages that said a taken-back fact again: hidden (retracted) or gone and not written back (erased), the
    -- rest of the reply kept (Claude review on #73, round 4: a whole reply went for sharing three character pairs with the fact).
    CREATE TABLE IF NOT EXISTS retracted_chunks(chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE, fact_id TEXT NOT NULL,
      PRIMARY KEY(chunk_id, fact_id));
    CREATE TABLE IF NOT EXISTS erased_passages(session_id TEXT NOT NULL, seq INTEGER NOT NULL, part INTEGER NOT NULL,
      PRIMARY KEY(session_id, seq, part));
    -- What became of each recall for a message of the user's (2026-12-03: facts.injected was 0 everywhere and nothing said why):
    -- why nothing or what was chosen, how many candidates with which scores, how long it took, and whether and at which step of
    -- the turn the request carried it. No words of the user's: the message is named by its id.
    CREATE TABLE IF NOT EXISTS recalls(n INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, session_id TEXT, message_id TEXT,
      project TEXT, reason TEXT, shortlist INTEGER NOT NULL DEFAULT 0, candidates TEXT, picked TEXT, retrieval_ms INTEGER,
      judge_ms INTEGER, settled_ms INTEGER, delivered INTEGER NOT NULL DEFAULT 0, step INTEGER, delivered_ms INTEGER);
    CREATE INDEX IF NOT EXISTS recalls_at ON recalls(at);
    -- M1 Affect: explicit vs observed emotional states with source evidence, retraction, and policy gating.
    CREATE TABLE IF NOT EXISTS affect(
      id TEXT PRIMARY KEY,
      session_id TEXT NOT NULL,
      source_message_id TEXT,
      seq INTEGER,
      emotion TEXT NOT NULL,
      valence TEXT NOT NULL,
      intensity REAL NOT NULL,
      cause TEXT,
      context TEXT,
      evidence_quote TEXT NOT NULL,
      occurred_at INTEGER NOT NULL,
      occurred TEXT,
      date_precision TEXT NOT NULL DEFAULT 'day',
      event_tz TEXT,
      recorded_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL,
      evidence_type TEXT NOT NULL,
      confidence REAL NOT NULL DEFAULT 0.7,
      persist_policy TEXT NOT NULL DEFAULT 'fact_candidate',
      status TEXT NOT NULL DEFAULT 'candidate',
      retracted_at INTEGER,
      retraction_reason TEXT,
      sensitivity TEXT NOT NULL DEFAULT 'normal',
      fact_id TEXT,
      dedup_key TEXT NOT NULL, ${addedColumns("affect")}
    );
    CREATE INDEX IF NOT EXISTS affect_session_seq ON affect(session_id, seq);
    CREATE INDEX IF NOT EXISTS affect_status_occurred ON affect(status, occurred_at DESC);
    CREATE UNIQUE INDEX IF NOT EXISTS affect_dedup_active ON affect(dedup_key) WHERE status NOT IN ('retracted', 'forgotten');
    -- M1 Threads: evolving life-event timelines instead of contradictory standalone facts.
    CREATE TABLE IF NOT EXISTS threads(
      thread_id TEXT PRIMARY KEY,
      topic TEXT NOT NULL,
      topic_key TEXT NOT NULL,
      category TEXT NOT NULL DEFAULT 'life_event',
      scope TEXT NOT NULL DEFAULT 'global',
      status TEXT NOT NULL DEFAULT 'open',
      current_summary TEXT NOT NULL,
      current_state TEXT,
      first_seen_at INTEGER NOT NULL,
      last_updated_at INTEGER NOT NULL,
      last_event_at INTEGER NOT NULL,
      followup_eligible INTEGER NOT NULL DEFAULT 1,
      expires_at INTEGER,
      last_followed_up_at INTEGER,
      followup_count INTEGER NOT NULL DEFAULT 0,
      superseded_by TEXT,
      closed_reason TEXT,
      recorded_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL, ${addedColumns("threads")}
    );
    CREATE INDEX IF NOT EXISTS threads_status_updated ON threads(status, last_event_at DESC);
    CREATE INDEX IF NOT EXISTS threads_topic_key ON threads(topic_key, scope);
    CREATE TABLE IF NOT EXISTS thread_events(
      id TEXT PRIMARY KEY,
      thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
      session_id TEXT NOT NULL,
      source_message_id TEXT,
      seq INTEGER,
      summary TEXT NOT NULL,
      state TEXT,
      transition TEXT NOT NULL DEFAULT 'progress',
      evidence_quote TEXT NOT NULL,
      occurred_at INTEGER NOT NULL,
      occurred TEXT,
      date_precision TEXT NOT NULL DEFAULT 'day',
      event_start_at INTEGER,
      event_end_at INTEGER,
      event_tz TEXT,
      recorded_at INTEGER NOT NULL,
      confidence REAL NOT NULL DEFAULT 0.8,
      evidence_type TEXT NOT NULL DEFAULT 'explicit',
      status TEXT NOT NULL DEFAULT 'active',
      fact_id TEXT,
      dedup_key TEXT NOT NULL, ${addedColumns("thread_events")}
    );
    CREATE INDEX IF NOT EXISTS thread_events_thread_time ON thread_events(thread_id, occurred_at ASC, recorded_at ASC);
    CREATE UNIQUE INDEX IF NOT EXISTS thread_events_dedup_active ON thread_events(dedup_key) WHERE status NOT IN ('retracted', 'forgotten');
    -- M3 Level 3 Reflections & Derived Patterns (never promoted to stated facts without user confirmation; auto-invalidated on source changes).
    CREATE TABLE IF NOT EXISTS reflections(
      id TEXT PRIMARY KEY,
      reflection_type TEXT NOT NULL,
      week_key TEXT,
      title TEXT NOT NULL,
      summary TEXT NOT NULL,
      derived_from TEXT NOT NULL,
      source_sessions TEXT NOT NULL,
      scope TEXT NOT NULL DEFAULT 'global',
      sensitivity TEXT NOT NULL DEFAULT 'normal',
      certainty TEXT NOT NULL DEFAULT 'derived',
      confidence REAL NOT NULL DEFAULT 0.65,
      status TEXT NOT NULL DEFAULT 'active',
      valid_from INTEGER NOT NULL,
      valid_until INTEGER,
      generated_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL,
      supersedes_id TEXT,
      retraction_reason TEXT,
      dedup_key TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS reflections_type_week ON reflections(reflection_type, week_key, status);
    CREATE INDEX IF NOT EXISTS reflections_status_gen ON reflections(status, generated_at DESC);
    CREATE UNIQUE INDEX IF NOT EXISTS reflections_dedup_active ON reflections(dedup_key) WHERE status IN ('active', 'stale');
    CREATE TABLE IF NOT EXISTS reflection_sources(
      reflection_id TEXT NOT NULL REFERENCES reflections(id) ON DELETE CASCADE,
      source_kind TEXT NOT NULL,
      source_id TEXT NOT NULL,
      PRIMARY KEY(reflection_id, source_kind, source_id)
    );
    CREATE INDEX IF NOT EXISTS reflection_sources_lookup ON reflection_sources(source_id);
    -- M3-D Follow-up impression & anti-spam cooldown ledger
    CREATE TABLE IF NOT EXISTS followup_log(
      n INTEGER PRIMARY KEY AUTOINCREMENT,
      thread_id TEXT NOT NULL,
      session_id TEXT NOT NULL,
      policy TEXT NOT NULL,
      score REAL NOT NULL,
      trigger_reason TEXT,
      status TEXT NOT NULL DEFAULT 'shown',
      at INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS followup_log_thread ON followup_log(thread_id, at DESC);
    CREATE INDEX IF NOT EXISTS followup_log_session ON followup_log(session_id, at DESC);
    -- Cognitive Memory (2026-12-10): typed relations between any two records, each saying what it rests on. A node is
    -- "<kind>:<id>" (fact, event, thread, entity, session, episode, chunk, affect, reflection, trace, checkpoint, step,
    -- replay). basis: verified (a check confirmed it), user_stated (the user said it), model_guess (inferred; never
    -- shown as fact). DERIVED_FROM / DEPENDS_ON carry corrections: what rests on a fact that is corrected or taken back is
    -- re-verified or withdrawn with it (store.invalidateDependents). Written by store.relate().
    CREATE TABLE IF NOT EXISTS links(
      n INTEGER PRIMARY KEY AUTOINCREMENT,
      src TEXT NOT NULL, rel TEXT NOT NULL, dst TEXT NOT NULL,
      basis TEXT NOT NULL CHECK (basis IN ('verified', 'user_stated', 'model_guess')),
      evidence TEXT NOT NULL DEFAULT '[]',
      valid_from INTEGER, valid_until INTEGER,
      recorded_at INTEGER NOT NULL,
      status TEXT NOT NULL DEFAULT 'active',
      actor TEXT, ${addedColumns("links")},
      UNIQUE(src, rel, dst)
    );
    CREATE INDEX IF NOT EXISTS links_src ON links(src, rel);
    CREATE INDEX IF NOT EXISTS links_dst ON links(dst, rel);`)
  migrate(db)
  validFromSaid(db)
  ensurePinSync(db)
  ensureRelationSync(db)
  // The full-text indexes delete a row's words from the index itself, not only mark them deleted (FTS5 'secure-delete'): an
  // erased fact's words are not left in an index segment until the next merge (Claude review on #73, round 2).
  for (const table of ["facts_fts", "episodes_fts", "chunks_fts"])
    if (Number(db.query(`SELECT v FROM ${table}_config WHERE k = 'secure-delete'`).get()?.v) !== 1)
      db.query(`INSERT INTO ${table}(${table}, rank) VALUES ('secure-delete', 1)`).run()
}

const KEY_PROBE = "opencode.memory.tombstone-key/v1"
const fingerprint = (key) => createHmac("sha256", key).update(KEY_PROBE).digest("hex")

/**
 * The key a tombstone's hash is made with: a secret of this install, in a file of its own beside the database (0600), made
 * once (Claude review on #73, round 27: a bare hash of a short sentence could be guessed back). Its fingerprint is kept in the
 * database. A key that is missing, unreadable or not the one the tombstones were made with is never replaced while the
 * database says one was made (round 28: a database restored without its key minted a new one, and erased values came back
 * from older conversations): the store says `keyLost`, the engine reads no conversation until the key is back, and it is
 * logged. A new key is written whole to a temporary file and linked into place, so a second first opening reads the
 * winner's key, never a half-written one.
 */
/**
 * The key's state, read without writing (the read-only MCP server asks too): {keyFile, key, keyLost, why}. Held to only once
 * a tombstone was keyed with it (its fingerprint in meta, written with the first: Claude review on #73, round 29); before that
 * a missing key is simply made again.
 */
export function tombstoneKeyState(db, file) {
  const keyFile = path.join(path.dirname(file), `${path.basename(file)}.tombstone-key`)
  const known = db.query("SELECT value FROM meta WHERE key = 'tombstone_key'").get()?.value ?? null
  let key = null
  try {
    key = readFileSync(keyFile)
  } catch (error) {
    if (error?.code !== "ENOENT") return { keyFile, key: null, keyLost: true, why: `unreadable (${error?.code ?? error})` }
  }
  if (!key) return { keyFile, key: null, keyLost: !!known, why: known ? "missing" : null }
  if (known && known !== fingerprint(key)) return { keyFile, key, keyLost: true, why: "not the one its tombstones were made with" }
  return { keyFile, key, keyLost: false, why: null }
}

function tombstoneSecret(db, file) {
  if (!file || file === ":memory:") return { secret: randomBytes(32), keyLost: false }
  const state = tombstoneKeyState(db, file)
  const keyFile = state.keyFile
  if (state.keyLost) {
    console.error(`opencode-memory: the tombstone key ${keyFile} is ${state.why}; no conversation is read until it is back`)
    return { secret: randomBytes(32), keyLost: true, keyFile, keyWhy: state.why }
  }
  let key = state.key
  if (!key) {
    const temp = `${keyFile}.${process.pid}.${randomBytes(4).toString("hex")}.tmp`
    try {
      writeFileSync(temp, randomBytes(32), { mode: 0o600, flag: "wx" })
      try {
        linkSync(temp, keyFile)
      } catch (error) {
        if (error?.code !== "EEXIST") throw error
      }
    } finally {
      try {
        unlinkSync(temp)
      } catch {}
    }
    key = readFileSync(keyFile)
  }
  return { secret: key, keyLost: false, keyFile }
}

/** Columns added after the first release, added in place to a file that lacks them. */
// An old binary can append replies after a rollback. Its implicit zero must remain
// distinguishable from current writes, even in an already rederived session.
export const REPLY_PROJECTION = 4
const COLUMNS = {
  chunks: [["reply_projection", "INTEGER NOT NULL DEFAULT 0"]],
  facts: [
    // Cognitive Memory: why a fact waits to be verified again before it is given as current (JSON {reason, source, at}),
    // set when something it rests on was corrected or taken back.
    ["revalidate", "TEXT"],
    ["memory_type", "TEXT NOT NULL DEFAULT 'semantic'"], // procedural | semantic | episodic
    ["provenance", "TEXT NOT NULL DEFAULT 'user_asserted'"], // user_asserted | user_ratified
    ["used", "INTEGER NOT NULL DEFAULT 0"], // the reply after an injection followed it
    ["contradicted", "INTEGER NOT NULL DEFAULT 0"], // the user's next words said it was wrong or old
    // An anti-pattern's parts, JSON {tried, condition, effect, instead}: what was tried, when, what went wrong, what to do instead.
    ["detail", "TEXT"],
    // The sessions whose stated words promoted a candidate (JSON list): deleting the last of them takes the promotion back.
    ["promoted_by", "TEXT"],
    // The established fact a candidate would replace: it stays in force until the candidate is promoted (Codex on #73: the
    // model's supersede retired it at once for a candidate nobody is shown).
    ["replaces", "TEXT"],
    // Why a candidate waits, when a gate of extraction or of the maintenance pass put it there: "unbacked" (no words of the
    // user's carry it), "not_ratified", "one_time", "no_standing_cue", "single_session", "volatile". Null: an observed pattern.
    ["gate", "TEXT"],
    // From when its sightings count (ms): set when a candidate no words of the user's carried is first said by them. What was
    // read before that is kept as evidence but establishes nothing (Codex on #75: one unsupported reading plus one statement
    // made a lasting rule).
    ["counted_from", "INTEGER"],
    // M1 temporal anchoring and location tier/consent metadata.
    ["occurred_at", "INTEGER"],
    ["date_precision", "TEXT NOT NULL DEFAULT 'unknown'"],
    ["event_start_at", "INTEGER"],
    ["event_end_at", "INTEGER"],
    ["event_tz", "TEXT"],
    ["location_tier", "TEXT"],
    ["location_consent", "INTEGER NOT NULL DEFAULT 0"],
    ["inject_default", "INTEGER NOT NULL DEFAULT 1"],
    ["source_message_id", "TEXT"],
  ],
  // UEG: a pin's kind (transcript: a block of a Core message; element: an element of a file, session_id = artifact,
  // message_id = revision, block = element) and where it was taken (JSON, for an element: tree, file, element path).
  pins: [["kind", "TEXT NOT NULL DEFAULT 'transcript'"], ["locator", "TEXT"]],
  // UACMC: the pin a quote was bound to in Core's transcript, or why it could not be (pin-registry.mjs).
  // `by`: who added this evidence to the reading (extract, user, …): what the extraction read from an erase request is told apart
  // from what the user had kept, whoever made the reading first (203a 2). Null on rows from before.
  // whole: 1 where the quote was stored uncut (extract.mjs cutQuote): only such a quote is told apart from another (221a 1)
  evidence: [["source_message_id", "TEXT"], ["pin_id", "TEXT"], ["pin_state", "TEXT"], ["by", "TEXT"], ["whole", "INTEGER"]],
  // UACMC (relations.mjs): a relation's lifecycle state, channel, who proposed it, the claim it makes, who verified it and
  // the conversations its pins stand in (a reader who may see none of them does not see it).
  links: [["state", "TEXT"], ["channel", "TEXT"], ["origin", "TEXT"], ["claim", "TEXT"], ["verifier", "TEXT"], ["checked_at", "INTEGER"], ["sessions", "TEXT"]],
  episodes: [["chain", "TEXT"]], // how it went: tried A → hit B → did C
  // The user's next words strongly contradicted the injected fact (feedback.mjs, Claude review on #73, round 8).
  // The user message that answered the turn: one judgement per fact per reply (Codex on #73).
  injections: [["strong", "INTEGER"], ["answer", "TEXT"]],
  // The last turn a failed read had seen: newer words of the user's read the session again (Claude review on #73, round 8).
  progress: [["failed_seq", "INTEGER"], ["timeouts", "INTEGER NOT NULL DEFAULT 0"],
    // When it failed (a session failed by timeouts gets one more try a day later: Claude review on #73, round 9), and the user
    // turn that broke the reader and how often in a row (skipped after maxAttempts, round 9).
    ["failed_at", "INTEGER"], ["poison_seq", "INTEGER"], ["poison_count", "INTEGER NOT NULL DEFAULT 0"],
    // When the last timeout came: a timeout on one user turn counts against it only once the model has read something else in
    // time since (Claude review on #73, round 10).
    ["timeout_at", "INTEGER"],
    // When the assistant's words up to the cursor were last put into the cold layer: a row Core changed since is read again.
    ["indexed_at", "INTEGER"],
    // P0 extraction recovery: bounded exponential backoff timestamp, deferral reason, failure kind, and retry counter.
    ["next_try_at", "INTEGER"], ["defer_reason", "TEXT"], ["failure_kind", "TEXT"], ["backoff_count", "INTEGER NOT NULL DEFAULT 0"],
    // The rules this conversation's passages were made by (project.mjs PASSAGES).
    ["passages", "INTEGER NOT NULL DEFAULT 0"],
    // Moved back by a re-read (applyRereads): a writer that read the cursor before writes nothing over it (76a 4, 5).
    ["gen", "INTEGER NOT NULL DEFAULT 0"]],
  // Why a proposal was closed without a merge (its entity gone, the two already one).
  alias_proposals: [["reason", "TEXT"]],
  // The forgotten fact's own words as hashed pairs (without the user's quote): what an assistant passage is compared with.
  // Which fact a withdrawal is of: what an older Memory forgot during a rollback has none and is queued later (withdraw.mjs).
  // When the user was told a message went whole because it had changed before it was handed on (withdraw.mjs accounted).
  // heard: "role at" of the message when it was queued (heardOf): its copies in forks are found by it once it is gone (80a 1)
  // recovered: queued by the recovery of what an older Memory did not tell (withdraw.mjs queueEarlier): reconciled with Core's
  // message when it is delivered (what Core already carried out is not taken again; an erase is found again in each message)
  // resolved: the user's decision on a recovered erase that has no exact place (memory_forget held, cli.mjs held): 'keep'
  // planned: a reviewed erase's quote as the review placed it (a clause of its message; the fork copies it took whole): delivery
  // never takes more without the user's decision (206a 2)
  core_withdrawals: [["fact_id", "TEXT"], ["told_at", "INTEGER"], ["heard", "TEXT"], ["recovered", "INTEGER"], ["resolved", "TEXT"], ["planned", "TEXT"], ["op", "TEXT"], ["claimed", "INTEGER"], ["receipt", "TEXT"], ["staged", "TEXT"]],
  // open: whether its withdrawal is still unsent (triggers below): admission reads only those (270a 2)
  held_holders: [["gone", "INTEGER NOT NULL DEFAULT 0"], ["open", "INTEGER NOT NULL DEFAULT 1"]],
  // seq: the message's place, kept so its fork copies are found in the receipt after the message itself is gone (214a 2)
  withdrawal_claims: [["seq", "INTEGER"]],
  // How many writes a conversation's passages have had: a writer that read another count before its screen marks them "?" (85a 1).
  withheld: [["gen", "INTEGER NOT NULL DEFAULT 0"]],
  // A turn of which only some words were withdrawn (a part, a quote): its passages are kept out until Core holds those
  // withdrawals (the queued rows from_n..until_n all sent), then made again from what Core keeps of it (83a 3). Null: for good.
  erased_turns: [["from_n", "INTEGER"], ["until_n", "INTEGER"]],
  retracted_turns: [["from_n", "INTEGER"], ["until_n", "INTEGER"]],
  // A part taken back from a message (a partial forget by a Memory before 2026-12-16): the keys of its clauses there. What else is read from that message stands on
  // other clauses and is not that part, however alike its words (79a 3: "My partner likes cats" beside "I like cats").
  forgotten: [["fact_shingles", "TEXT"], ["fact_id", "TEXT"], ["erased", "INTEGER NOT NULL DEFAULT 0"], ["places", "TEXT"], ["clauses", "TEXT"]],
  // The keyed hash of the forgotten value's gist (its words without the way of liking): a reworded copy read later is matched
  // on it, with no words kept and no need of the fact's row, which an erase or a deleted conversation takes away (Claude
  // review on #73, round 31).
  tombstones: [["gist", "TEXT"],
    // The user turn the forget answered (session, seq): a value said in that very turn is its replacement, not a value read late
    // into the emptied slot (round 10, 2026-12-11: the agent forgot mm:ss.s answering 「改成整秒 mm:ss…作废」, and the new value
    // read from those words was written as already ended).
    ["session_id", "TEXT"], ["seq", "INTEGER"]],
  // M3-F Emotion-Thread linkage & M3-C Thread tracking extensions
  affect: [["thread_id", "TEXT"], ["quote_whole", "INTEGER"]],
  threads: [
    ["entity_name", "TEXT"],
    ["unresolved_questions", "TEXT NOT NULL DEFAULT '[]'"],
    ["followup_cooldown_until", "INTEGER"],
    ["followup_preference", "TEXT NOT NULL DEFAULT 'default'"],
    ["stale_at", "INTEGER"],
    // M4 Temporal State Engine: a contradiction pending confirmation (JSON), from foldThreadState.
    ["conflict", "TEXT"],
  ],
  // How this version left a fact that something took the place of (mendSuccessions).
  successions: [["next", "TEXT"], ["was", "TEXT"], ["seen", "INTEGER"]],
  // M4: the event a user correction takes back (its id), see foldThreadState.
  thread_events: [["supersedes", "TEXT"]],
}
/**
 * The user's words take something back or replace it (review of 75e468e, D1/D2: a remark the model linked "supersede" voided a
 * standing rule though the user corrected nothing, and a real correction linked "duplicate" was folded into the rule it voided).
 */
export const CORRECTING = new RegExp(
  "改成|改为|改用|改到|改回|换成|换为|换用|换回|调整为|调整成|调成|调到|提到|提高到|降到|降低到|更正|纠正|订正|作废|废弃|废除|不再|不用再|" +
    "取消|撤销|撤回|为准|应该是|其实是|而是|搞错|弄错|说错|记错|错了|不对|重新定|另定|改一下|变更为|变成" +
    String.raw`|\binstead\b|\bchange[sd]?\b[^.!?\n]{0,30}\bto\b|\bswitch(?:ed|ing)? to\b|\bno longer\b|\bcorrection\b|\bactually\b|` +
    String.raw`\breplace[sd]?\b[^.!?\n]{0,30}\bwith\b|\bscratch that\b|\bscrap\b|\bupdate[sd]?\b[^.!?\n]{0,30}\bto\b|\bmake it\b|\bwrong\b`,
  "i",
)

function migrate(db) {
  for (const [table, columns] of Object.entries(COLUMNS)) {
    const have = new Set(db.query(`PRAGMA table_info(${table})`).all().map((c) => c.name))
    for (const [name, type] of columns) if (!have.has(name)) db.exec(`ALTER TABLE ${table} ADD COLUMN ${name} ${type}`)
  }
  try {
    db.exec("CREATE INDEX IF NOT EXISTS affect_thread ON affect(thread_id);")
  } catch {}
  // the holders a 141a candidate kept in meta (held-holders:N): noted (143a 2)
  try {
    for (const r of db.query("SELECT key, value FROM meta WHERE key LIKE 'held-holders:%'").all()) {
      const n = Number(r.key.slice("held-holders:".length))
      let ids = []
      try { ids = JSON.parse(r.value) } catch {}
      if (Number.isInteger(n)) for (const s of Array.isArray(ids) ? ids : []) if (typeof s === "string") db.query("INSERT OR IGNORE INTO held_holders(n, session_id) VALUES (?, ?)").run(n, s)
    }
  } catch {}
  // a held erase a candidate before 141a decided whole and did not deliver: held again, for keep or deletion (142a 2)
  try {
    db.exec("UPDATE core_withdrawals SET resolved = NULL WHERE resolved = 'whole' AND sent_at IS NULL AND planned IS NULL")
  } catch {}
  // the staged withdrawals of an erase worked out away from the request thread, published as Core records one (publishStaged)
  try {
    db.exec("CREATE INDEX IF NOT EXISTS core_withdrawals_staged ON core_withdrawals(staged) WHERE staged IS NOT NULL;")
    // staged rows by their order: a publication step reads only staged rows, never the history before them (274a 1); one
    // operation's are in order in the one above (its key, then n)
    db.exec("CREATE INDEX IF NOT EXISTS core_withdrawals_staged_n ON core_withdrawals(n) WHERE staged IS NOT NULL;")
  } catch {}
  // what the request thread asks of the outbox is found by index, never by a scan of its history (268a 1): what is not sent yet, a
  // message's place, and the whole-message notices not told yet
  try {
    db.exec("CREATE INDEX IF NOT EXISTS core_withdrawals_unsent ON core_withdrawals(n) WHERE sent_at IS NULL;")
    db.exec("CREATE INDEX IF NOT EXISTS core_withdrawals_unsent_session ON core_withdrawals(session_id, n) WHERE sent_at IS NULL;")
    // partial, of the notices still to tell only (untold or held): told ones, however many at a place, are never read (269a 2); and a
    // full one on the place would be chosen over the unsent ones and read a conversation's whole history
    db.exec("DROP INDEX IF EXISTS core_withdrawals_place;")
    db.exec("CREATE INDEX IF NOT EXISTS core_withdrawals_open_place ON core_withdrawals(session_id, seq) WHERE (told_at IS NULL OR told_at = -1) AND outcome LIKE 'message: it had changed%';")
    // held erases (an older Memory's, rare) and who holds their words: asked per conversation at admission (269a 3)
    db.exec("CREATE INDEX IF NOT EXISTS core_withdrawals_held ON core_withdrawals(session_id, n) WHERE sent_at IS NULL AND COALESCE(recovered, 0) = 1 AND scope = 'turn' AND kind = 'erase' AND resolved IS NULL;")
    // a holder of a withdrawal sent, or no more, is closed by its withdrawal's own change: admission never reads that history (270a 2)
    db.exec("DROP INDEX IF EXISTS held_holders_session;")
    db.exec("CREATE INDEX IF NOT EXISTS held_holders_open ON held_holders(session_id) WHERE gone = 0 AND open = 1;")
    // a turn's open range (releaseTurns), and a place's rows by its message (the start's recovery: withdraw.mjs owedReader) (271a 2, 3)
    db.exec("CREATE INDEX IF NOT EXISTS erased_turns_open ON erased_turns(until_n) WHERE until_n IS NOT NULL AND until_n >= 0;")
    db.exec("CREATE INDEX IF NOT EXISTS retracted_turns_open ON retracted_turns(until_n) WHERE until_n IS NOT NULL AND until_n >= 0;")
    db.exec("CREATE INDEX IF NOT EXISTS core_withdrawals_at_place ON core_withdrawals(seq, session_id);")
    db.exec(`CREATE TRIGGER IF NOT EXISTS held_holders_opened AFTER INSERT ON held_holders BEGIN
      UPDATE held_holders SET open = COALESCE((SELECT sent_at IS NULL FROM core_withdrawals WHERE n = NEW.n), 0) WHERE n = NEW.n AND session_id = NEW.session_id; END;`)
    // A withdrawal sent or deleted: its holders are closed a few at a time with what watches it (store.advanceWatches; 274a 2), never
    // all in the statement that sends it. Meanwhile one still open holds nothing: admission asks only for holders of rows not sent
    // (waitingFor, heldFor join sent_at IS NULL). Made unsent again (no writer does): every holder opened at once, the safe side.
    db.exec("DROP TRIGGER IF EXISTS core_withdrawals_holders_gone;")
    if (db.query("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'core_withdrawals_holders_sent'").get()?.sql?.includes("<>")) db.exec("DROP TRIGGER core_withdrawals_holders_sent;")
    db.exec(`CREATE TRIGGER IF NOT EXISTS core_withdrawals_holders_sent AFTER UPDATE OF sent_at ON core_withdrawals WHEN OLD.sent_at IS NOT NULL AND NEW.sent_at IS NULL BEGIN
      UPDATE held_holders SET open = 1 WHERE n = NEW.n; END;`)
    db.exec("CREATE INDEX IF NOT EXISTS held_holders_open_n ON held_holders(n) WHERE open = 1;")
    // an erase's holders still there, in order: a page of them, or whether any is left, never through those noted gone (275a 1)
    db.exec("CREATE INDEX IF NOT EXISTS held_holders_live ON held_holders(n, session_id) WHERE gone = 0;")
    // once, for a file of before: every holder of a withdrawal no longer unsent closed
    if (db.query("SELECT value FROM meta WHERE key = 'held_holders_open'").get()?.value !== "1")
      db.transaction(() => {
        db.exec("UPDATE held_holders SET open = 0 WHERE open = 1 AND n NOT IN (SELECT n FROM core_withdrawals WHERE sent_at IS NULL)")
        db.query("INSERT OR REPLACE INTO meta(key, value) VALUES ('held_holders_open', '1')").run()
      })()
    db.exec("CREATE INDEX IF NOT EXISTS core_withdrawals_whole ON core_withdrawals(n) WHERE sent_at IS NOT NULL AND told_at IS NULL AND outcome LIKE 'message: it had changed%';")
  } catch {}
  // Bounded by key, never by a backlog (272a): a turn range waits on one withdrawal of its own, the first not sent (turn_watch); the
  // re-reads waiting are rows (rereads), taken a few at a time by id; and the start's recovery, worked out in the worker, is left in
  // staged withdrawals the worker queues, published a few at a time (withdraw.mjs findEarlier, publishPaged)
  {
    db.exec(`CREATE TABLE IF NOT EXISTS turn_watch(tbl TEXT NOT NULL, rid INTEGER NOT NULL, n INTEGER NOT NULL, PRIMARY KEY(tbl, rid));
      CREATE INDEX IF NOT EXISTS turn_watch_n ON turn_watch(n);
      CREATE TABLE IF NOT EXISTS rereads(id INTEGER PRIMARY KEY, session TEXT NOT NULL, seq INTEGER NOT NULL, after INTEGER, upto INTEGER, waits_on INTEGER, UNIQUE(session, seq, after, upto));
      CREATE INDEX IF NOT EXISTS rereads_session ON rereads(session);
      CREATE TABLE IF NOT EXISTS watch_due(n INTEGER PRIMARY KEY);
      CREATE INDEX IF NOT EXISTS forgotten_erased ON forgotten(session_id) WHERE erased = 1 AND seq IS NOT NULL AND shingles <> '[]';`)
    if (!db.query("SELECT 1 FROM pragma_table_info('rereads') WHERE name = 'waits_on'").get()) db.exec("ALTER TABLE rereads ADD COLUMN waits_on INTEGER")
    // a re-read waits on one withdrawal of its own, the first not sent (as a turn range: turn_watch); its conversation waits while any
    // of its re-reads does: one probe (273a 2)
    db.exec(`CREATE INDEX IF NOT EXISTS rereads_waiting ON rereads(session) WHERE waits_on IS NOT NULL;
      CREATE INDEX IF NOT EXISTS rereads_waits_on ON rereads(waits_on) WHERE waits_on IS NOT NULL;`)
    // the recovery rows of a candidate before (d559b1e): the recovery is staged withdrawals now (273a 4)
    db.exec("DROP TABLE IF EXISTS recovery_owed; DROP TABLE IF EXISTS recovery_hold; DROP TABLE IF EXISTS recovery_views;")
    // a withdrawal sent or deleted: what watches it is looked at again, a few at a time (store.advanceWatches; 273a 3)
    db.exec(`CREATE TRIGGER IF NOT EXISTS core_withdrawals_due_gone AFTER DELETE ON core_withdrawals BEGIN
      INSERT OR IGNORE INTO watch_due(n) VALUES (OLD.n); END;`)
    // whoever marks it sent: kept by the file itself
    db.exec(`CREATE TRIGGER IF NOT EXISTS core_withdrawals_due_sent AFTER UPDATE OF sent_at ON core_withdrawals WHEN OLD.sent_at IS NULL AND NEW.sent_at IS NOT NULL BEGIN
      INSERT OR IGNORE INTO watch_due(n) VALUES (NEW.n); END;`)
    // Required before anything is served (273a 1): a failure here fails the open, never leaves a receipt or a re-read where the code
    // after it does not look
    db.transaction(() => {
      // once, for a file of before: the re-reads list moved into rows, in its order
      const first = (after, upto) => (after == null && upto == null ? null : db.query("SELECT n FROM core_withdrawals WHERE n > ? AND n <= ? AND sent_at IS NULL ORDER BY n LIMIT 1").get(after ?? 0, upto ?? Number.MAX_SAFE_INTEGER)?.n ?? null)
      const was = db.query("SELECT value FROM meta WHERE key = 'reread:pending'").get()?.value
      if (was != null) {
        let list = []
        try { list = JSON.parse(was) } catch {}
        const add = db.query("INSERT OR IGNORE INTO rereads(session, seq, after, upto, waits_on) VALUES (?, ?, ?, ?, ?)")
        for (const r of Array.isArray(list) ? list : []) if (typeof r?.session === "string" && Number.isInteger(r?.seq)) add.run(r.session, r.seq, r.after ?? null, r.upto ?? null, first(r.after ?? null, r.upto ?? null))
        db.query("DELETE FROM meta WHERE key = 'reread:pending'").run()
      }
      // rows of before their watch: given one, once
      if (db.query("SELECT value FROM meta WHERE key = 'rereads_watch'").get()?.value !== "1") {
        for (const r of db.query("SELECT id, after, upto FROM rereads").all()) db.query("UPDATE rereads SET waits_on = ? WHERE id = ?").run(first(r.after, r.upto), r.id)
        db.query("INSERT OR REPLACE INTO meta(key, value) VALUES ('rereads_watch', '1')").run()
      }
      // a prompt's receipt of before (prompt_for:<op>, no conversation in its key): keyed by its conversation, so that conversation's
      // next request settles it before anything else (272a 1)
      for (const r of db.query("SELECT key, value FROM meta WHERE key >= 'prompt_for:' AND key < 'prompt_for;'").all()) {
        const op = r.key.slice("prompt_for:".length)
        if (op.includes(" ")) continue
        let was = null
        try { was = JSON.parse(r.value) } catch {}
        if (typeof was?.session !== "string") continue
        db.query("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)").run(`prompt_for:${was.session} ${op}`, r.value)
        db.query("DELETE FROM meta WHERE key = ?").run(r.key)
      }
    })()
  }
  // A fact in force with a waiting replacement (review of 75e468e, D3): looked up on every recall.
  try {
    db.exec("CREATE INDEX IF NOT EXISTS facts_pending_replaces ON facts(replaces) WHERE replaces IS NOT NULL AND status = 'candidate';")
  } catch {}
  const cur = Number(db.query("SELECT value FROM meta WHERE key = 'schema'").get()?.value ?? 1)
  if (cur < SCHEMA) {
    db.query("INSERT INTO meta(key, value) VALUES ('schema', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value").run(String(SCHEMA))
  }
}

/**
 * Once per file: facts written before reconcile dated them by when the user said them (commit 2872936) hold from their
 * earliest evidence, not from when they were written down; what such a fact superseded, closed when it was written, now
 * closes where it begins (Claude review on #73, round 14: a November statement made a September fact history ending at the
 * build).
 * Only facts with no stated date whose start is exactly their writing time and whose evidence is older are moved.
 */
function validFromSaid(db) {
  if (db.query("SELECT 1 FROM meta WHERE key = 'valid_from_said'").get()) return
  db.transaction(() => {
    const moved = db
      .query(
        `SELECT f.id, f.valid_from AS was, e.first FROM facts f
           JOIN (SELECT fact_id, MIN(at) AS first FROM evidence WHERE at IS NOT NULL GROUP BY fact_id) e ON e.fact_id = f.id
         WHERE f.occurred IS NULL AND f.valid_from = f.recorded_at AND e.first < f.valid_from`,
      )
      .all()
    for (const m of moved) {
      db.query("UPDATE facts SET valid_from = ? WHERE id = ?").run(m.first, m.id)
      db.query("UPDATE edges SET valid_from = ? WHERE fact_id = ? AND valid_from = ?").run(m.first, m.id, m.was)
    }
    // A superseded fact ends where what replaced it begins: the old reader closed it when it wrote the replacement (the build's
    // time, a few ms after the replacement's wrong start, so never equal to it), which now runs past the replacement's start.
    // Any such overlap is closed at that start, never before the fact's own.
    for (const p of db
      .query(
        `SELECT o.id, o.valid_to AS was, MAX(COALESCE(o.valid_from, o.recorded_at), COALESCE(n.valid_from, n.recorded_at)) AS end
           FROM facts o JOIN facts n ON n.id = o.superseded_by
         WHERE o.status = 'superseded' AND o.valid_to > COALESCE(n.valid_from, n.recorded_at)`,
      )
      .all()) {
      db.query("UPDATE facts SET valid_to = ? WHERE id = ?").run(p.end, p.id)
      db.query("UPDATE edges SET valid_until = ? WHERE fact_id = ? AND valid_until = ?").run(p.end, p.id, p.was)
    }
    db.query("INSERT INTO meta(key, value) VALUES ('valid_from_said', ?)").run(JSON.stringify({ at: Date.now(), moved: moved.length }))
  })()
}

/** Words compared as the same value: NFKC, lower case, without spaces and quotation marks (extract.mjs's `same`). */
const textKey = (t) => String(t ?? "").normalize("NFKC").toLowerCase().replace(/[\s　]+/g, "").replace(/[“”"'‘’`「」『』]/g, "")
/**
 * What a preference says once the way of saying it is set aside: its words without the verbs and fillers of liking and habit
 * ("喜欢喝美式咖啡" and "偏好美式咖啡" are both 美式 咖啡). A negation, a name, a number or a version stays, so "用工具1" and
 * "用工具5", "vim" and "neovim", "喜欢" and "不喜欢" stay apart.
 */
// One rule, pinned by one table in codex-73.test.mjs (Claude review on #73, round 29, after it moved in rounds 27 and 28): the
// way of saying it goes — liking, preferring, habit, using, drinking (喜欢 偏好 习惯 用 使用 喝, like prefer use drink …) —
// and what is said stays, in its order, which carries the direction (猫而不是狗, tabs over spaces, Python 多于 Go). Eating
// stays a word of what is liked (吃苹果 is not 用苹果); 爱吃 is 吃. A negation, a name, a number or a version stays.
const SAME_AS = new Map([["爱吃", "吃"], ["喜欢吃", "吃"]])
// Past is not present: "used to", 以前, 曾经 stay (Claude review on #73, round 30: "User used to drink coffee" was "User drinks
// coffee"); "to" goes only as the mark of liking to do something ("likes to use vim").
const MANNER = new Set([
  "喜欢", "偏好", "爱", "喜爱", "钟爱", "爱好", "习惯", "常", "经常", "通常", "一般", "总是", "比较", "更", "最", "倾向", "用", "使用", "采用", "喝", "爱喝",
  "like", "likes", "liked", "liking", "prefer", "prefers", "preferred", "love", "loves", "usually", "often", "always", "use", "uses", "using",
  "drink", "drinks", "a", "an", "the", "user",
])
const LIKING = new Set(["like", "likes", "liked", "prefer", "prefers", "preferred", "love", "loves"])
/**
 * The identifiers a text names, exactly as written (no case or width folding: SERVER42 and server42 may be two): each whole
 * run of Latin letters and digits, joined inside by . _ - : / only between two of them (so "server42." ends a sentence, while
 * server42.prod, server42:admin and team/server42 are other identifiers), that has letters and digits both and 4 characters or
 * more (plenvar-33907, v2.10.0-rc1), or is a number of 5 digits or more (48731; CJK around it is no part of it). A date, a short
 * number or a plain word is none. One reading for what is kept and what is checked (277a 3).
 */
const ID_RUN = /[\p{Script=Latin}0-9]+(?:[._\-:/][\p{Script=Latin}0-9]+)*/gu
export function identifiersOf(text) {
  const out = new Set()
  for (const [t] of String(text ?? "").matchAll(ID_RUN))
    if ((t.length >= 4 && /\p{Script=Latin}/u.test(t) && /[0-9]/.test(t)) || /^[0-9]{5,}$/.test(t)) out.add(t)
  return out
}
const gist = (text) => {
  const all = words(echoText(text)).map((w) => SAME_AS.get(w) ?? w)
  const out = []
  for (let i = 0; i < all.length; i++) {
    const w = all[i]
    if (w === "used" && all[i + 1] === "to") {
      out.push("used_to")
      i++
      continue
    }
    if (w === "to" && LIKING.has(all[i - 1])) continue
    if (!MANNER.has(w)) out.push(w)
  }
  return out.join(" ")
}
/** A value as a tombstone kept it before round 27: the bare hash of its words (still read). */
const bareKey = (t) => createHash("sha256").update(textKey(t)).digest("hex")

/** A name as it is looked up: NFKC, lower case, without spaces and punctuation ("Galaxy Watch 8" = "galaxywatch8"). */
export const aliasKey = (name) =>
  String(name ?? "")
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[\s\u3000_\-·.,，。:：;；'"“”‘’()（）\[\]【】/\\]+/g, "")
/**
 * Whether a text names a project (a scope's short name, "repo:<name>"): as a whole word or path segment, or several in a row
 * ("opencode-watch" for opencodewatch), never as part of another word (Claude review on #73, round 2: project "api" matched
 * "--rapid-start" and "更 rapid 一点"). A name in Chinese has no word breaks to go by: it is looked for as it is.
 */
export function namesProject(text, name) {
  const t = String(text ?? "").normalize("NFKC").toLowerCase()
  if (!name) return false
  if (/[\u3400-\u9fff]/.test(name)) return t.replace(/[^a-z0-9\u3400-\u9fff]+/g, "").includes(name)
  const tokens = t.split(/[^a-z0-9]+/).filter(Boolean)
  for (let i = 0; i < tokens.length; i++) {
    let joined = ""
    for (let j = i; j < tokens.length && joined.length < name.length; j++) if ((joined += tokens[j]) === name) return true
  }
  return false
}
/** The word an entity is indexed under, the same for every one of its names. */
export const entityToken = (id) => `ent${String(id).replace(/[^a-z0-9]/gi, "")}`
const slug = (name) => aliasKey(name).replace(/[^a-z0-9\u3400-\u9fff]/g, "").slice(0, 40) || "x"

/** Parts of one word: no space, and not a script that is written without spaces. One longer than this is cut all the same. */
const LETTER = /[^\s\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}\p{Script=Thai}。！？；，、：「」『』（）《》“”]/u
const WORD = 200
/** The nearest place at or before i that is in no word. */
function between(t, i) {
  let at = i
  while (at > 0 && at < t.length && i - at < WORD && LETTER.test(t[at - 1]) && LETTER.test(t[at])) at--
  return i - at < WORD ? at : i
}

/**
 * A turn cut into passages of some 700 characters that overlap by 120, at paragraph or sentence ends where it can, and never in
 * a word: half of an erased name is not found by the whole one (2026-12-13: "el-48731" stood in a passage of its own).
 */
export function passages(text, size = 700, overlap = 120) {
  const t = String(text ?? "").trim()
  if (t.length <= size) return t ? [t] : []
  const out = []
  let start = 0
  while (start < t.length) {
    let end = Math.min(t.length, start + size)
    if (end < t.length) {
      const window = t.slice(start + size / 2, end)
      const cut = Math.max(window.lastIndexOf("\n"), window.lastIndexOf("。"), window.lastIndexOf(". "))
      if (cut > 0) end = start + size / 2 + cut + 1
      else end = between(t, end)
    }
    out.push(t.slice(start, end).trim())
    if (end >= t.length) break
    start = between(t, end - overlap)
  }
  return out.filter(Boolean)
}

/** Hashed character pairs of a text in order (FNV-1a, 32 bits): enough to tell the same words again, not to read them back. */
function pairs(text) {
  const t = [...String(text ?? "").normalize("NFKC").toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, "")]
  const out = []
  for (let i = 0; i + 1 < t.length; i++) {
    let h = 0x811c9dc5
    for (const c of t[i] + t[i + 1]) h = Math.imul(h ^ c.codePointAt(0), 0x01000193) >>> 0
    out.push(h)
  }
  return out
}
const shingles = (text) => [...new Set(pairs(text))].sort((a, b) => a - b)
/** A fact as the assistant says it again: without the "用户" / "the user" it is written with (the reply says "你" / "you"). */
const echoText = (text) => String(text ?? "").replace(/^\s*(?:用户|the user|user)\s*/i, "")
/**
 * Whether a passage says a fact again: some stretch of it about the fact's length holds at least 0.6 of the fact's pairs (Claude
 * review on #73, round 4: three pairs anywhere in a reply — "th", "he", "in" — took an unrelated code answer with an erase).
 * The stretch, not the whole passage: 700 characters of English hold most common pairs. A fact of fewer than three pairs is
 * too short to tell by and takes nothing.
 */
export function restates(passage, fact) {
  const want = new Set(fact)
  if (want.size < 3) return false
  const seq = pairs(passage)
  const width = Math.ceil(want.size * 1.5) + 2
  for (let i = 0; i === 0 || i + width <= seq.length; i++) {
    const hit = new Set()
    for (let j = i; j < Math.min(seq.length, i + width); j++) if (want.has(seq[j])) hit.add(seq[j])
    if (hit.size >= 0.6 * want.size) return true
  }
  return false
}
/** Whether a quote carries its fact: every exact value of it (a token with a digit), or, for a fact with none, its words. */
// the one classification of exact values (split.mjs units: a token with a digit of any script; 149a 3)
const valuesIn = (text) => valuesOf(text)
// A background extractor can include an instruction about how to file the
// statement in its first quote. That instruction may have its own independent
// preference. Narrow only an unambiguous directive followed by a self-contained
// value. Keep the original evidence and the conservative review for every other case.
function statementQuote(fact, evidence, quote) {
  if (fact.kind !== "fact" || !fact.extractor || evidence.by !== "extract" || fact.condition) return quote
  const start = filingBoundary(quote)
  if (start < 0) return quote
  const body = quote.slice(start).trim()
  if (!body || !valuesIn(fact.text).size || !carries(body, fact.text)) return quote
  return body
}

function carries(quote, text, elsewhere = new Set()) {
  const values = [...valuesIn(text)]
  const held = valuesIn(quote)
  if (!values.length) return restates(String(quote ?? ""), shingles(echoText(text)))
  // its share of the fact: every value it lacks said in another of the fact's quotes ("I live in London" with "since 2020" said
  // elsewhere: 184a 2), and something of the fact itself, a value or words the fact says again ("记住这个" says none of it)
  const share = values.some((v) => held.has(v)) || restates(echoText(text), shingles(String(quote ?? "")))
  return share && values.every((v) => held.has(v) || elsewhere.has(v))
}
/** Whether two quotes of one message overlap: a clause of one is in a clause of the other ("remember A" / "A. B"). */
const overlapping = (a, b) => {
  const of = (t) => clauses(String(t ?? "")).map((c) => textKey(t.slice(c.start, c.end))).filter((k) => k.length > 3), mine = of(a)
  return of(b).some((x) => mine.some((y) => x.includes(y) || y.includes(x)))
}
/** The longest message whose passages Core can be told of (withdraw.mjs). */
export const LONGEST = 200_000
/** Every text and number in a stored detail, however deep, its names included. */
const strings = (v) => (v && typeof v === "object" ? Object.entries(v).flatMap(([k, x]) => [...(Array.isArray(v) ? [] : [k]), ...strings(x)]) : v === null || v === undefined || typeof v === "boolean" ? [] : [v])
/** How much of `a` is in `b`: a candidate that is mostly what was forgotten, never one that merely holds as many common letter pairs
 * as a short forgotten fact has (240a 4: "I bought a red car" erased hid "I bake sourdough bread every Saturday" of the same message). */
const shareIn = (a, b) => {
  if (!a.length || !b.length) return 0
  const set = new Set(b)
  return a.filter((x) => set.has(x)).length / a.length
}
const overlap = (a, b) => {
  if (!a.length || !b.length) return 0
  const set = new Set(b)
  return a.filter((x) => set.has(x)).length / Math.min(a.length, b.length)
}

/** Health, beliefs, politics, orientation, origin, record, immigration: kept and shown only where the user opened the section. */
// By meaning, not by a character or a stem (Claude review on #73, round 6: "TypeScript diagnostics", "Diagnose the flaky test",
// 这个构建的老毛病, 病毒库 counted as health, so facts were dropped, memory_remember refused and passages hidden). Chinese takes
// whole terms (毛病, 病毒, 语病, 通病 and a game's 药水/药丸 are none); English takes words with their context.
const SPECIAL_ZH = [
  "生病", "疾病", "病情", "病史", "病人", "病假", "看病", "患有", "患了", "得了\\S{0,4}(?:症|癌)", "确诊", "诊断为", "诊断出", "被诊断", "住院", "出院",
  "(?:去|在|住进|跑)医院", "看医生", "心理医生", "心理咨询", "精神科", "精神病", "抑郁", "焦虑症", "焦虑障碍", "强迫症", "双相情感", "自闭症", "多动症", "癌症",
  "糖尿病", "高血压", "怀孕", "孕期", "流产",
  // Any illness named "…病" (心脏病, 胃病, 皮肤病 …) or "病了", but not 毛病/病毒/语病/通病/弊病 (round 7: 我有心脏病 went by).
  "(?<![毛语通弊])病(?![毒])(?=$|[^\\p{Script=Han}]|了|情|史|人|假|历|房|号|床|因|变|灶|症)", "(?:心脏|胃|肝|肺|肾|皮肤|精神|传染|慢性|职业|心血管|眼|牙)病", "病了", "生了病",
  "(?:吃|服|用|开)\\S{0,3}药", "(?:进|从|去|在|住|到)\\S{0,2}医院", "诊断(?:是|结果|报告|书)", "的诊断", "政治上", "\\S{1,3}党(?:员|支持者|的支持者)",
  "服药", "吃药", "用药", "停药", "开药", "药物", "处方", "(?:降压|抗抑郁|抗焦虑|止痛|安眠|消炎|感冒|退烧|中)药",
  "宗教", "信仰", "信教", "基督徒", "穆斯林", "佛教徒", "政治立场", "政治观点", "政治倾向", "政见", "党员", "入党", "(?:共产|民主|共和|国民)党",
  "性取向", "同性恋", "双性恋", "跨性别", "出柜", "种族", "少数民族", "民族身份", "犯罪", "前科", "坐牢", "坐过牢", "被捕", "判刑", "移民身份", "签证状态",
]
const SPECIAL_EN = [
  "diagnosed with", "(?:was|were|been|got|get|am|is|are|being) diagnosed", "(?:my|his|her|their) diagnosis", "medications?", "medicated", "prescri(?:bed|ption)s?", "antidepressants?",
  "therapy", "(?:my|his|her|their|our) politics", "politically (?:conservative|liberal|progressive|left|right|active|engaged|moderate)", "diagnosis", "therapists?", "psychiatr\\w*", "depress(?:ed|ion)", "anxiety disorder", "bipolar", "adhd", "autism", "autistic",
  "chemo(?:therapy)?", "cancer", "diabetes", "pregnan(?:t|cy)", "miscarriage", "hospitali[sz]ed", "in (?:the )?hospital",
  "religio(?:n|us|ns)", "my faith", "political (?:views?|party|affiliation|leanings?|beliefs?)", "sexual orientation", "(?:i am|i'm) (?:gay|lesbian|bisexual|transgender|trans)",
  "transgender", "immigration status", "visa status", "criminal (?:record|conviction|charges?)", "convicted", "felony",
]
export const SPECIAL = new RegExp(`(?:${SPECIAL_ZH.join("|")})|\\b(?:${SPECIAL_EN.join("|")})\\b`,"iu")
/**
 * Whether a text of no section (a conversation's digest, its topics, mood, chain) may be kept and shown: not when it touches
 * a special category the user has not opened (Codex on #73: a digest carried a diagnosis the facts had refused). Such a text
 * has no section of its own, so it takes the strictest: health must be open.
 */
export const specialAllowed = (text, allowSpecial = []) => !SPECIAL.test(String(text ?? "")) || allowSpecial.includes("health")

/**
 * Whether a fact may be shown now, by every reader: its section open if it is special, and nothing it carries (text, condition,
 * detail, the user's quotes) of a category not open now. Left out whole, never shown in part (Codex on #73: a communication fact
 * kept while health was open, "被诊断为抑郁症时", stayed in the profile and search after health was closed). `quotes`
 * defaults to the fact's evidence when it carries it.
 */
export const summaryAllowed = (text, allow) => classifyLocation(text).tier !== "exact_address" && specialAllowed(text, allow)

export function factShown(fact, allowSpecial = [], quotes = (fact?.evidence ?? []).map((e) => e.quote)) {
  if (!fact || fact.scope?.startsWith("gui:") || (fact.sensitivity === "special" && !allowSpecial.includes(fact.section))) return false
  const detail = fact.detail && typeof fact.detail === "object" ? Object.values(fact.detail).filter((v) => typeof v === "string") : []
  const source = [fact.text, fact.condition ?? "", ...detail, ...quotes].join(" ")
  if ((fact.location_tier === "exact_address" || classifyLocation(source).tier === "exact_address") &&
      !(fact.location_tier === "exact_address" && fact.location_consent === 1 && fact.inject_default === 0)) return false
  return specialAllowed(source, allowSpecial)
}

const parse = (row) =>
  row && {
    ...row,
    detail: row.detail ? JSON.parse(row.detail) : null,
    entities: JSON.parse(row.entities || "[]"),
    extractor: row.extractor ? JSON.parse(row.extractor) : null,
    confirmed: !!row.confirmed,
  }

/** A reader's claim on a session lapses when it is not renewed for this long; the reader renews it every LEASE_RENEW_MS. */
export const LEASE_MS = 2 * 60_000
export const LEASE_RENEW_MS = 30_000


/** The origin Core knows Memory by (the plugin's id): Core's id of a relation Memory has beside another's is made with it. */
export const CORE_ORIGIN = "opencode.memory"
/** Core's id of a relation (core session/relation.ts relationID): of its ends and kind, and of its origin where Core adds it. */
export const coreRelationID = (src, kind, dst, origin) => "rel_" + createHash("sha256").update([src, kind, dst, ...(origin === undefined ? [] : [origin])].join("\u0000")).digest("hex").slice(0, 32)

/** The version of the marks a forgotten row keeps (forgotten.clauses), its first entry: another is read as the whole turn (246a 1). */
const MARKS = "marks:3"
/** The most of Core's messages read to tell whether a conversation can be read before its model is asked (coreReadable). */
const PROBES = 64
/** What one place a quote's words start at costs a plan, in characters passed over (quoteStretches; 252a 1). */
const OCCURRENCE = 1024
/** What keying a character costs a plan, in characters passed over (pieceKey; 253a 1: keying is ~100x a pass). */
const KEYING = 128
/** What one item a plan looks at costs it, in characters passed over (step; 254a 1). */
const STEP = 4096
/** The most excerpts of one quote weighed one by one, and the longest memory text so weighed (withdrawalsOf; 256a 1): beyond them
 * the message goes whole, as reviewed. Far above what a memory is read from (a few excerpts, a sentence or two). */
const EXCERPTS_MAX = 64
const FACT_CHARS = 8192

export class Store {
  constructor(db, { secret = randomBytes(32), keyLost = false, keyFile = null, keyWhy = null } = {}) {
    this.db = db
    /** The holder token of each claim this reader holds (claim / renewClaim / unclaim). */
    this.claims = new Map()
    this.coldBlocks = COLD_BLOCKS
    this.rewriteBytes = REWRITE_BYTES
    /** Rewrites of this store whose end could not be said in the file yet. */
    this.unended = new Set()
    /** Called when an erase left an index to be merged in steps (engine.mjs). */
    this.later = null
    this.secret = secret
    this.keyLost = keyLost
    this.keyFile = keyFile
    this.keyWhy = keyWhy
    this.q = {
      fact: db.query("SELECT * FROM facts WHERE id = ?"),
      evidenceOf: db.query("SELECT fact_id, session_id, seq, source_message_id, role, quote, at, verified, by, whole FROM evidence WHERE fact_id = ? ORDER BY at"),
      // Re-read the registry at admission, even for a fact cached before a pin check.
      backing: db.query(`SELECT e.session_id, e.seq, e.quote, e.pin_state,
        (e.pin_state = 'pinned' AND p.state IN ('valid','moved') AND p.session_id = e.session_id
          AND p.seq IS e.seq AND r.pin_id IS NOT NULL) AS backed
        FROM evidence e LEFT JOIN pins p ON p.id = e.pin_id
        LEFT JOIN pin_refs r ON r.pin_id = p.id AND r.owner = 'fact:' || e.fact_id AND r.role = 'evidence'
        WHERE e.fact_id = ?`),
      ftsDelete: db.query("DELETE FROM facts_fts WHERE fact_id = ?"),
      ftsInsert: db.query("INSERT INTO facts_fts(fact_id, body) VALUES (?, ?)"),
      log: db.query("INSERT INTO log(at, actor, op, fact_id, detail) VALUES (?, ?, ?, ?, ?)"),
    }
    // what was taken back before this program kept identifiers, or by another program since: kept as it stands (namesTakenBack
    // reads it as it stands meanwhile)
    try { while (this.flushTakenBack(500) === 500); } catch { /* a reader that cannot write reads it as it stands */ }
  }

  /**
   * `fn`, with the ids of the facts that were there before it and that it changed in any way, whoever in here wrote: the fact's row,
   * or what it rests on. The database says it, so that no way to change one is left out.
   */
  changing(fn) {
    const on = [["facts", "UPDATE", "OLD.id"], ["facts", "DELETE", "OLD.id"], ["evidence", "INSERT", "NEW.fact_id"], ["evidence", "UPDATE", "OLD.fact_id"], ["evidence", "DELETE", "OLD.fact_id"]]
    this.db.run("CREATE TEMP TABLE changing(id TEXT PRIMARY KEY, made INTEGER NOT NULL) WITHOUT ROWID")
    this.db.run("CREATE TEMP TRIGGER changing_made AFTER INSERT ON main.facts BEGIN INSERT OR REPLACE INTO changing VALUES (NEW.id, 1); END")
    for (const [table, verb, of] of on) this.db.run(`CREATE TEMP TRIGGER changing_${table}_${verb} AFTER ${verb} ON main.${table} BEGIN INSERT INTO changing SELECT ${of}, 0 WHERE NOT EXISTS (SELECT 1 FROM changing WHERE id = ${of}); END`)
    try {
      const value = fn()
      return { value, changed: this.db.query("SELECT id FROM changing WHERE made = 0 ORDER BY id").all().map((r) => r.id) }
    } finally {
      for (const name of ["changing_made", ...on.map(([table, verb]) => `changing_${table}_${verb}`)]) this.db.run(`DROP TRIGGER IF EXISTS temp.${name}`)
      this.db.run("DROP TABLE IF EXISTS temp.changing")
    }
  }

  /** Run `fn` inside a write transaction (BEGIN IMMEDIATE at top level, SAVEPOINT if nested). */
  immediateTx(fn) {
    if (this.db.inTransaction) {
      const sp = `sp_${now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`
      this.db.exec(`SAVEPOINT ${sp}`)
      try {
        const res = fn()
        this.db.exec(`RELEASE SAVEPOINT ${sp}`)
        return res
      } catch (err) {
        try { this.db.exec(`ROLLBACK TO SAVEPOINT ${sp}`) } catch {}
        try { this.db.exec(`RELEASE SAVEPOINT ${sp}`) } catch {}
        this.aliasCache = null // of names that were not kept
        throw err
      }
    }
    try {
      return this.db.transaction(fn).immediate()
    } catch (err) {
      this.aliasCache = null
      throw err
    }
  }

  close() {
    for (const word of this.unended)
      try {
        endRewriting(this.db, word)
      } catch {}
    this.db.close()
  }

  get(key) {
    return this.db.query("SELECT value FROM meta WHERE key = ?").get(key)?.value ?? null
  }

  /** A monotonic journal cursor for local changes, plus SQLite's generation for other writer connections. */
  revision() {
    const row = this.db.query("SELECT (SELECT COALESCE(MAX(n), 0) FROM log) AS journal, data_version FROM pragma_data_version").get()
    return `${row.journal}:${row.data_version}`
  }

  /**
   * Another word with everything taken out: a memory taken back or erased, a conversation's summary cleared, for good or to be
   * written anew without what was taken back. Of an erase and of a summary only the log tells: the row is gone, and a summary
   * written anew looks as if nothing had happened.
   */
  takenOut() {
    return Object.values(
      this.db
        .query(
          `SELECT COUNT(*), MAX(updated_at), (SELECT MAX(n) FROM log WHERE op IN ('erase', 'episode_again', 'forget_episode'))
           FROM facts WHERE status IN (${GONE.map((status) => `'${status}'`)})`,
        )
        .get(),
    ).join(":")
  }
  set(key, value) {
    this.db.query("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value").run(key, String(value))
  }
  unset(key) {
    this.db.query("DELETE FROM meta WHERE key = ?").run(key)
  }

  log(actor, op, factID, detail) {
    this.q.log.run(now(), actor, op, factID ?? null, detail === undefined ? null : JSON.stringify(detail))
  }

  // ---------------------------------------------------------------- facts

  fact(factID) {
    const row = parse(this.q.fact.get(factID))
    return row ? { ...row, evidence: this.q.evidenceOf.all(factID) } : null
  }

  /**
   * The candidate waiting to replace this fact, if any: {id, text, gate}. The user asked for a change that is not in force yet,
   * so the fact is not served as current unasked (review of 75e468e, D3: the old rule was injected alone).
   */
  pendingFor(factID) {
    // Only a change the user asked for in words (a correction): a pattern seen once that would replace it, or the model's guess,
    // leaves it in force and served (Codex on #73, round 24).
    for (const row of this.db.query("SELECT id, text, gate FROM facts WHERE replaces = ? AND status = 'candidate' ORDER BY recorded_at DESC").all(factID)) {
      const said = this.db.query("SELECT quote FROM evidence WHERE fact_id = ? AND COALESCE(role, 'user') != 'assistant'").all(row.id)
      if (said.some((e) => CORRECTING.test(String(e.quote ?? "")))) return row
    }
    return null
  }

  /**
   * The pending correction of a fact as a reader may be shown it: only when `seen(candidate)` admits the correction itself
   * (project, privacy, open sections), else none. Every output that names a change pending goes through this (Codex round
   * 16 on #101, P1: a visible preference carried a hidden diagnosis as its pending correction).
   */
  pendingShown(factID, seen) {
    const row = this.pendingFor(factID)
    if (!row) return null
    const candidate = this.fact(row.id)
    return candidate && seen(candidate) ? row : null
  }

  /** factShown() for a row that may not carry its evidence: the quotes are read here. */
  shown(fact, allowSpecial = [], { inventory = false } = {}) {
    if (!fact) return false
    const rows = fact.id ? this.q.backing.all(fact.id) : []
    // New turns can still be awaiting their first binding. Once checked, a missing,
    // ambiguous or invalid source never establishes a fact. Keep raw rows for erase.
    if (!inventory && rows.some((e) => e.pin_state != null) && !rows.some((e) => e.backed)) return false
    const quotes = rows.length ? rows.map((e) => e.quote) : (fact.evidence ?? []).map((e) => e.quote)
    return factShown(fact, allowSpecial, quotes)
  }

  backedQuote(e) {
    const rows = this.q.backing.all(e.fact_id)
    const checked = rows.some((r) => r.pin_state != null)
    return rows.some((r) => r.session_id === e.session_id && r.seq === e.seq && r.quote === e.quote && (!checked || r.backed))
  }

  /**
   * A duplicate's names and relations joined to the fact kept (Codex on #73: "Galaxy Watch 8" with its new alias "SM-L320"
   * kept only the evidence, so the alias found nothing): its entities linked (new aliases recorded), the fact's entity list
   * extended, its relations added as edges, and the fact indexed again under every name.
   */
  gather(factID, { entities = [], relations = [] } = {}) {
    const fact = this.fact(factID)
    if (!fact || (!entities?.length && !relations?.length)) return
    this.db.transaction(() => {
      const list = (fact.entities ?? []).map((e) => (typeof e === "string" ? { name: e } : { ...e }))
      for (const item of entities ?? []) {
        const e = typeof item === "string" ? { name: item } : item
        if (!e?.name) continue
        const same = list.find((x) => aliasKey(x.name) === aliasKey(e.name))
        if (same) same.aliases = [...new Set([...(same.aliases ?? []), ...(e.aliases ?? [])])].slice(0, 8)
        else list.push(e)
      }
      this.link(factID, entities ?? [])
      this.db.query("UPDATE facts SET entities = ? WHERE id = ?").run(JSON.stringify(list), factID)
      for (const edge of relations ?? []) {
        const src = this.resolveEntity(edge.src)
        const dst = this.resolveEntity(edge.dst)
        const rel = String(edge.rel).slice(0, 40)
        if (src && dst && src !== dst && !this.db.query("SELECT 1 FROM edges WHERE src = ? AND rel = ? AND dst = ? AND fact_id = ?").get(src, rel, dst, factID))
          this.db.query("INSERT INTO edges(src, rel, dst, fact_id, valid_from, valid_until) VALUES (?, ?, ?, ?, ?, ?)").run(src, rel, dst, factID, fact.valid_from, fact.valid_to)
      }
      this.reindex({ ...fact, entities: list })
    })()
  }

  /** What is indexed for a fact: its text, slot words and entities, so that a query by any of them finds it. */
  reindex(fact, linked) {
    this.q.ftsDelete.run(fact.id)
    if (GONE.includes(fact.status)) return
    const slot = fact.slot ? fact.slot.replace(/[._]/g, " ") : ""
    // Every name of every entity the fact is about, and the entity's own word: a query by any one name finds it.
    const ids = linked ?? this.db.query("SELECT entity_id FROM fact_entities WHERE fact_id = ?").all(fact.id).map((r) => r.entity_id)
    const names = ids.flatMap((id) => this.db.query("SELECT shown FROM entity_aliases WHERE entity_id = ? AND status = 'active'").all(id).map((r) => r.shown))
    const detail = fact.detail && typeof fact.detail === "object" ? Object.values(fact.detail).filter((v) => typeof v === "string") : []
    const words = indexed([fact.text, slot, ...names, fact.condition ?? "", ...detail].join(" "))
    this.q.ftsInsert.run(fact.id, [words, ...ids.map(entityToken)].join(" "))
  }

  /** A new fact with its evidence. Returns its id. */
  add(fact, actor = "extract") {
    const factID = fact.id ?? id("f")
    const t = now()
    const row = {
      id: factID,
      kind: fact.kind,
      section: fact.section,
      slot: fact.slot ?? null,
      text: fact.text,
      lang: fact.lang ?? null,
      certainty: fact.certainty ?? "stated",
      confidence: fact.confidence ?? 0.8,
      occurred: fact.occurred ?? null,
      valid_from: fact.valid_from ?? fact.recorded_at ?? t,
      valid_to: fact.valid_to ?? null,
      recorded_at: fact.recorded_at ?? t,
      updated_at: t,
      status: fact.status ?? "active",
      superseded_by: null,
      condition: fact.condition ?? null,
      scope: fact.scope ?? "global",
      sensitivity: fact.sensitivity ?? "normal",
      ttl_days: fact.ttl_days ?? null,
      entities: JSON.stringify(fact.entities ?? []),
      extractor: fact.extractor ? JSON.stringify(fact.extractor) : null,
      confirmed: fact.confirmed ? 1 : 0,
      memory_type: fact.memory_type ?? "semantic",
      provenance: fact.provenance ?? "user_asserted",
      detail: fact.detail ? JSON.stringify(fact.detail) : null,
      replaces: fact.replaces ?? null,
      gate: fact.gate ?? null,
      occurred_at: fact.occurred_at ?? null,
      date_precision: DATE_PRECISIONS.has(fact.date_precision) ? fact.date_precision : fact.occurred && /^\d{4}-\d{2}-\d{2}$/.test(fact.occurred) ? "day" : fact.occurred && /^\d{4}-\d{2}$/.test(fact.occurred) ? "month" : "unknown",
      event_start_at: fact.event_start_at ?? null,
      event_end_at: fact.event_end_at ?? null,
      event_tz: fact.event_tz ? normalizeTimezone(fact.event_tz) : null,
      location_tier: LOCATION_TIERS.has(fact.location_tier) ? fact.location_tier : null,
      location_consent: fact.location_consent ? 1 : 0,
      inject_default: fact.inject_default === false || fact.inject_default === 0 ? 0 : 1,
      source_message_id: fact.source_message_id ?? fact.evidence?.[0]?.source_message_id ?? null,
    }
    this.db.transaction(() => {
      this.db
        .query(
          `INSERT INTO facts(id, kind, section, slot, text, lang, certainty, confidence, occurred, valid_from, valid_to, recorded_at, updated_at,
             status, superseded_by, condition, scope, sensitivity, ttl_days, entities, extractor, confirmed, memory_type, provenance, detail, replaces, gate,
             occurred_at, date_precision, event_start_at, event_end_at, event_tz, location_tier, location_consent, inject_default, source_message_id)
           VALUES ($id, $kind, $section, $slot, $text, $lang, $certainty, $confidence, $occurred, $valid_from, $valid_to, $recorded_at, $updated_at,
             $status, $superseded_by, $condition, $scope, $sensitivity, $ttl_days, $entities, $extractor, $confirmed, $memory_type, $provenance, $detail, $replaces, $gate,
             $occurred_at, $date_precision, $event_start_at, $event_end_at, $event_tz, $location_tier, $location_consent, $inject_default, $source_message_id)`,
        )
        .run(Object.fromEntries(Object.entries(row).map(([k, v]) => [`$${k}`, v])))
      for (const item of fact.evidence ?? []) this.addEvidence(factID, { ...item, by: item.by ?? actor })
      const linked = this.link(factID, fact.entities ?? [])
      for (const edge of fact.relations ?? []) {
        const src = this.resolveEntity(edge.src)
        const dst = this.resolveEntity(edge.dst)
        if (src && dst && src !== dst)
          this.db.query("INSERT INTO edges(src, rel, dst, fact_id, valid_from, valid_until) VALUES (?, ?, ?, ?, ?, ?)").run(src, String(edge.rel).slice(0, 40), dst, factID, row.valid_from, row.valid_to)
      }
      this.reindex({ ...row, detail: fact.detail ?? null, entities: fact.entities ?? [] }, linked)
      this.q.log.run(t, actor, "add", factID, JSON.stringify({ kind: row.kind, section: row.section, slot: row.slot, status: row.status }))
    })()
    return factID
  }

  // ---------------------------------------------------------------- UACMC pins (pins.mjs)
  /** Whether a turn may be pinned: never one the user erased, whole or as a passage. */
  pinnable(sessionID, seq) {
    if (seq === null || seq === undefined) return true
    if (this.db.query("SELECT 1 FROM erased_turns WHERE session_id = ? AND seq = ?").get(sessionID, seq)) return false
    if (this.db.query("SELECT 1 FROM erased_passages WHERE session_id = ? AND seq = ?").get(sessionID, seq)) return false
    // A turn the user took a fact back from, or a reply that said such a fact again, is hidden from conversation search; a pin
    // on it is no evidence either (Codex on #101: a forgotten fact came back through a relation's pin on the Fast Path).
    if (this.turnHidden(sessionID, seq)) return false
    try {
      return !this.db.query("SELECT 1 FROM retracted_chunks r JOIN chunks c ON c.id = r.chunk_id WHERE c.session_id = ? AND c.seq = ? LIMIT 1").get(sessionID, seq)
    } catch {
      return true // the read-only MCP server on a file opened before this table came
    }
  }
  /** Whether the user said something naming `name` after `since` (ms): what the active relations of a node may not know yet. */
  mentionedSince(name, since) {
    const n = String(name ?? "").trim().toLowerCase()
    if (n.length < 2) return false
    return !!this.db.query("SELECT 1 FROM chunks WHERE at > ? AND role = 'user' AND instr(lower(text), ?) > 0 LIMIT 1").get(Number(since) || 0, n)
  }
  /** Keep a pin (made and checked by pins.mjs against Core) and who it backs. Refused for an erased turn: false. */
  addPin(pin, owner, role = "evidence") {
    if (!this.pinnable(pin.session_id, pin.seq)) return false
    this.db
      .query(
        `INSERT OR IGNORE INTO pins(id, session_id, message_id, seq, block, start_byte, end_byte, hash, block_hash, origin, created_at, state, checked_at, kind, locator)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'valid', ?, ?, ?)`,
      )
      .run(pin.id, pin.session_id, pin.message_id, pin.seq ?? null, pin.block, pin.start, pin.end, pin.hash, pin.block_hash, pin.origin, pin.created_at, now(),
        pin.kind ?? "transcript", pin.locator ? JSON.stringify(pin.locator) : null)
    if (owner) this.db.query("INSERT OR IGNORE INTO pin_refs(pin_id, owner, role) VALUES (?, ?, ?)").run(pin.id, owner, role)
    return true
  }
  // Restrict repair work to a confirmed partial withdrawal. The view
  // reconciliation still has to judge the quote and commit under Core's stamp.
  unboundSiblings(rows) {
    const missing = this.db.query(`SELECT 1 FROM evidence e WHERE e.session_id=? AND e.seq=? AND e.role='user'
      AND e.pin_state='pinned' AND e.pin_id IS NOT NULL AND NOT EXISTS
      (SELECT 1 FROM pin_refs WHERE pin_id=e.pin_id AND owner='fact:'||e.fact_id AND role='evidence') LIMIT 1`)
    const repair = new Set()
    for (const r of rows) {
      if (r.kind !== "erase" || !r.span || repair.has(r.session)) continue
      if (missing.get(r.session, r.seq) && this.pinnable(r.session, r.seq)) repair.add(r.session)
    }
    return repair
  }

  // Called only inside the stable withdrawal view that screened these very quotes.
  // A partial erase takes every old pin off the message. A different fact in it
  // can survive, with a non-null pin_state but no reference. Never make it pending
  // (NULL would let an unchecked fact through). Locate it afresh in the same
  // message, without restoring any other owner, relation or reference.
  rebindKept(core, factID, approved) {
    if (!approved.length) return 0
    const rows = this.db.query(`SELECT e.rowid AS r, e.session_id, e.seq, e.source_message_id, e.quote, e.pin_id
      FROM evidence e LEFT JOIN pins p ON p.id=e.pin_id
      WHERE e.fact_id=? AND e.role='user' AND e.pin_state='pinned' AND e.pin_id IS NOT NULL
        AND (p.id IS NULL OR p.state IN ('valid','moved'))
        AND NOT EXISTS (SELECT 1 FROM pin_refs WHERE pin_id=e.pin_id AND owner='fact:'||e.fact_id AND role='evidence')`).all(factID)
    let count = 0
    for (const row of rows) {
      if (!Number.isInteger(row.seq) || !approved.some(e => e.session_id === row.session_id && e.seq === row.seq &&
        e.source_message_id === row.source_message_id && e.quote === row.quote)) continue
      if (!this.pinnable(row.session_id, row.seq)) continue
      const result = pinQuote(core, { session_id: row.session_id, message_id: row.source_message_id, seq: row.seq, quote: row.quote, origin: "memory" })
      if (result.error || result.row.type !== "user" || result.row.seq !== row.seq) continue
      const pin = result.pins[0]
      if ((!row.source_message_id && pin.id !== row.pin_id) || pin.block !== "text") continue
      const prior = this.pin(pin.id)
      if (prior && (!["valid","moved"].includes(prior.state) || prior.block_hash !== pin.block_hash || prior.seq !== row.seq)) continue
      if (!this.addPin(pin, `fact:${factID}`, "evidence")) continue
      this.db.query("UPDATE evidence SET pin_id=? WHERE rowid=?").run(pin.id, row.r)
      count++
    }
    if (count) this.log("memory", "evidence_rebound", null)
    return count
  }

  /** A stored pin in pins.mjs's shape, or null. */
  pin(id) {
    const r = this.db.query("SELECT * FROM pins WHERE id = ?").get(id)
    if (!r) return null
    const p = { id: r.id, session_id: r.session_id, message_id: r.message_id, seq: r.seq, block: r.block, start: r.start_byte, end: r.end_byte, hash: r.hash, block_hash: r.block_hash, origin: r.origin, created_at: r.created_at, state: r.state }
    if (r.kind && r.kind !== "transcript") Object.assign(p, { kind: r.kind, locator: r.locator ? JSON.parse(r.locator) : null })
    return p
  }
  /** The pins backing an owner ("fact:<id>", "acp:<block>", "trace:<receipt>", "edge:<id>"…), valid ones only unless `all`. */
  pinsOf(owner, { role, all = false } = {}) {
    return this.db
      .query(`SELECT pin_id, role FROM pin_refs JOIN pins ON pins.id = pin_id WHERE owner = ?${role ? " AND role = ?" : ""}${all ? "" : " AND pins.state IN ('valid', 'moved')"}`)
      .all(...(role ? [owner, role] : [owner]))
      .map((r) => ({ ...this.pin(r.pin_id), role: r.role }))
  }
  /** Record what a check against Core found (pins.mjs verify): valid/moved keep the pin usable; stale/gone do not; an element
   * pin whose source cannot be read now (unavailable) or is behind a sync (outdated) waits for the next check. */
  markPin(id, state, moved) {
    return this.immediateTx(() => {
      const before = this.db.query("SELECT state FROM pins WHERE id = ?").get(id)
      if (before && before.state !== state) this.log("memory", "pin_state", null)
      if (state === "moved" && moved) {
        this.db.query("UPDATE pins SET start_byte = ?, end_byte = ?, block_hash = ?, state = 'moved', checked_at = ? WHERE id = ?").run(moved.start, moved.end, moved.block_hash, now(), id)
        if (moved.message_id) this.db.query("UPDATE pins SET message_id = ? WHERE id = ?").run(moved.message_id, id)
        return
      }
      this.db.query("UPDATE pins SET state = ?, checked_at = ? WHERE id = ?").run(state, now(), id)
    })
  }
  /** An erased turn takes every pin on it with it, whoever made the pin (Memory, ACP, Trace): the delete cascades to its refs. */
  dropPins(sessionID, seq) {
    return this.immediateTx(() => {
      const n = this.db.query("SELECT COUNT(*) AS n FROM pins WHERE session_id = ? AND seq = ?").get(sessionID, seq).n
      const claims = this.claimsOn(sessionID, seq)
      this.db.query("DELETE FROM pins WHERE session_id = ? AND seq = ?").run(sessionID, seq)
      if (n) this.log("memory", "pins_removed", null)
      this.dropUnbacked(claims)
      return n
    })
  }
  /** The relations with a claim that rest on a turn (or anywhere in a conversation). */
  claimsOn(sessionID, seq = null) {
    if (!this.has("links")) return []
    return this.db
      .query(`SELECT DISTINCT l.n FROM links l JOIN pin_refs r ON r.owner = 'link:' || l.n JOIN pins p ON p.id = r.pin_id WHERE l.claim IS NOT NULL AND p.session_id = ?1 AND (?2 IS NULL OR p.seq = ?2)`)
      .all(sessionID, seq)
      .map((r) => r.n)
  }
  /** A claim is words of the turns it rests on: with the last of them gone (erased, or their conversation deleted) it goes too.
   *  Kept, it said again what had been taken out, and was proposed to Core again with those words (found 2026-12-13). */
  dropUnbacked(claims) {
    for (const n of claims) {
      if (this.db.query("SELECT 1 FROM pin_refs WHERE owner = ?").get(`link:${n}`)) continue
      const l = this.db.query("SELECT src, state FROM links WHERE n = ?").get(n)
      this.dropRelation(n)
      // what depended on it is looked at again, as for every way out of the network (relations.mjs leave)
      if (l && ["SUPPORTED", "VERIFIED", "ACTIVE"].includes(l.state)) this.invalidateDependents(l.src, "relation_stale")
    }
  }
  /** Pins left on erased turns: an older Memory (a rollback) erases the turn and knows nothing of pins or claims. */
  settleErasedPins() {
    const left = this.db.query("SELECT DISTINCT p.session_id AS s, p.seq FROM pins p JOIN erased_turns e ON e.session_id = p.session_id AND e.seq = p.seq").all()
    for (const { s, seq } of left) this.dropPins(s, seq)
    return left.length
  }
  /** A relation and everything that repeats its claim (the journal's detail), gone. */
  dropRelation(n) {
    // all of it or none (119a 2)
    this.immediateTx(() => {
      // what Core was told of it leaves its network too (relation-sync.mjs): it has no other way to know
      // by Core's own ids for it (the one Core gave, and the ones Core makes of its ends: an answer never recorded is covered too),
      // never by the words of its ends (96a 1, 97a 1, 4)
      if (this.has("core_relation_revoke") && this.db.query("SELECT 1 FROM core_relations WHERE n = ?").get(n)) this.revokeInCore(n)
      this.db.query("DELETE FROM pin_refs WHERE owner = ?").run(`link:${n}`)
      this.db.query("UPDATE log SET detail = NULL WHERE fact_id = ?").run(`link:${n}`)
      this.db.query("DELETE FROM links WHERE n = ?").run(n)
      // a later relation may get this number: it is not the one Core was told of
      if (this.has("core_relations")) for (const t of ["core_relations", "core_relation_dirty"]) this.db.query(`DELETE FROM ${t} WHERE n = ?`).run(n)
    })
  }
  /** What was asked about the project's code in a conversation, and what was found for it (find.mjs), goes with its words. */
  dropConcepts(sessionID) {
    if (!this.db.query("SELECT 1 FROM sqlite_master WHERE name = 'ueg_concepts'").get()) return 0
    const ids = this.db.query("SELECT id FROM ueg_concepts WHERE session_id = ?").all(sessionID).map((r) => r.id)
    this.db.transaction(() => {
      for (const id of ids) {
        for (const { n } of this.db.query("SELECT n FROM links WHERE dst = ?").all(`concept:${id}`)) this.dropRelation(n)
        this.db.query("DELETE FROM ueg_concepts WHERE id = ?").run(id)
      }
    })()
    return ids.length
  }
  /** A deleted Core session: every pin into it is gone. */
  dropSessionPins(sessionID) {
    const n = this.db.query("SELECT COUNT(*) AS n FROM pins WHERE session_id = ?").get(sessionID).n
    const claims = this.claimsOn(sessionID)
    this.db.query("DELETE FROM pins WHERE session_id = ?").run(sessionID)
    this.dropUnbacked(claims)
    return n
  }

  addEvidence(factID, item) {
    this.db
      .query("INSERT OR IGNORE INTO evidence(fact_id, session_id, seq, source_message_id, role, quote, at, verified, by, whole) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
      .run(factID, item.session_id, item.seq ?? null, item.source_message_id ?? null, item.role ?? "user", String(item.quote).slice(0, 400), item.at ?? null, item.verified === false ? 0 : 1, item.by ?? null, item.whole === true && String(item.quote).length <= 400 ? 1 : null)
    if (item.by && item.session_id && Number.isInteger(item.seq))
      this.db.query("INSERT OR IGNORE INTO contributions(fact_id, session_id, seq, by) VALUES (?, ?, ?, ?)").run(factID, item.session_id, item.seq, item.by)
  }

  /** Changes fields of a fact (status, valid_to, condition, text …), logged with what they were. */
  update(factID, patch, actor, op = "update") {
    const before = this.fact(factID)
    if (!before) return false
    const allowed = [
      "status", "valid_from", "valid_to", "superseded_by", "condition", "text", "confidence", "certainty", "section", "slot",
      "confirmed", "ttl_days", "sensitivity", "kind", "memory_type", "scope", "replaces", "gate", "provenance", "counted_from",
      "occurred", "occurred_at", "date_precision", "event_start_at", "event_end_at", "event_tz",
      "location_tier", "location_consent", "inject_default", "source_message_id",
    ]
    const keys = Object.keys(patch).filter((k) => allowed.includes(k))
    if (!keys.length) return false
    const values = keys.map((k) => (k === "confirmed" || k === "location_consent" || k === "inject_default" ? (patch[k] ? 1 : 0) : patch[k]))
    this.db.transaction(() => {
      this.db.query(`UPDATE facts SET ${keys.map((k) => `${k} = ?`).join(", ")}, updated_at = ? WHERE id = ?`).run(...values, now(), factID)
      // No longer in force: what waits on it waits on what it waited on if it never held (a candidate), else on nothing
      // (Claude review on #73, round 15: candidates kept waiting on an expired or taken-back fact).
      // A forgotten one that was in force keeps them: it still ends its chain (placeOn), at the forget; a forgotten candidate
      // never held, and passes them on like an expired one.
      const passes = ["expired", "retracted"].includes(patch.status) || (patch.status === "forgotten" && before.status === "candidate")
      if (passes && !["expired", ...GONE].includes(before.status))
        this.db.query("UPDATE facts SET replaces = ? WHERE replaces = ? AND id != ?").run(before.status === "candidate" ? (before.replaces ?? null) : null, factID, factID)
      this.reindex({ ...before, ...patch })
      this.q.log.run(now(), actor, op, factID, JSON.stringify({ before: Object.fromEntries(keys.map((k) => [k, before[k]])), after: patch }))
    })()
    if (patch.status && ["superseded", "retracted", "forgotten", "disputed", "expired"].includes(patch.status)) {
      this.invalidateReflectionsForSource(factID, `fact_${patch.status}`, actor)
      if (patch.status !== before.status) this.invalidateDependents(`fact:${factID}`, `fact_${patch.status}`, actor)
    } else if (patch.text && patch.text !== before.text) {
      this.invalidateReflectionsForSource(factID, "fact_corrected", actor)
      this.invalidateDependents(`fact:${factID}`, "fact_corrected", actor)
    }
    return true
  }

  // ------------------------------------------------------------ links (cognitive Memory)

  /** Adds a typed relation, or makes an existing one active again with the newer basis and evidence. Returns its row. */
  relate(src, rel, dst, { basis, evidence = [], valid_from = null, valid_until = null, actor = "store" } = {}) {
    if (!RELS.includes(rel)) throw Object.assign(new Error(`unknown relation ${rel}`), { code: "BAD_RELATION" })
    if (!BASES.includes(basis)) throw Object.assign(new Error(`a relation needs its basis: ${BASES.join(", ")}`), { code: "BAD_BASIS" })
    for (const node of [src, dst]) if (!NODE.test(node)) throw Object.assign(new Error(`bad node ${node}`), { code: "BAD_NODE" })
    this.db
      .query(`INSERT INTO links(src, rel, dst, basis, evidence, valid_from, valid_until, recorded_at, status, actor)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
        ON CONFLICT(src, rel, dst) DO UPDATE SET basis = excluded.basis, evidence = excluded.evidence, valid_from = excluded.valid_from,
          valid_until = excluded.valid_until, status = 'active', actor = excluded.actor`)
      .run(src, rel, dst, basis, JSON.stringify(evidence), valid_from, valid_until, now(), actor)
    return this.db.query("SELECT * FROM links WHERE src = ? AND rel = ? AND dst = ?").get(src, rel, dst)
  }

  /**
   * Whether Core has the last word on this relation as it stands here: one that went through the lifecycle is served as active
   * only once Core took it as that (relation-sync.mjs). Without a Core that holds the network (meta core_network, set by the
   * plugin) Memory's own check is the word.
   */
  adjudicated(l) {
    if (!l?.claim || (l.state ?? null) !== "ACTIVE" || this.get("core_network") !== "1") return true
    return !!this.db.query("SELECT 1 FROM core_relations WHERE n = ? AND state = 'ACTIVE' AND NOT EXISTS (SELECT 1 FROM core_relation_dirty d WHERE d.n = core_relations.n)").get(l.n)
  }

  /**
   * The active relations touching a node: `dir` "out" (node is src), "in" (node is dst) or "both"; `rels` and `basis` to
   * narrow. Besides the written ones, the relations the store already holds are read as they are (`derived: true`, no
   * copy): a fact MENTIONS its entities, entities are RELATED_TO as a fact states, a fact is EVIDENCED_BY the conversations
   * it was said in, a newer version SUPERSEDES the older, a thread's events are PART_OF it and HAPPENED_IN a conversation.
   */
  linksOf(node, { dir = "both", rels = null, basis = null, derived = true } = {}) {
    const where = [dir === "out" ? "src = ?" : dir === "in" ? "dst = ?" : "(src = ? OR dst = ?)", "status = 'active'"]
    const args = dir === "both" ? [node, node] : [node]
    if (rels?.length) where.push(`rel IN (${rels.map(() => "?").join(",")})`), args.push(...rels)
    if (basis?.length) where.push(`basis IN (${basis.map(() => "?").join(",")})`), args.push(...basis)
    const written = this.has("links")
      ? this.db.query(`SELECT * FROM links WHERE ${where.join(" AND ")} ORDER BY n`).all(...args).filter((l) => this.adjudicated(l)).map((l) => ({ ...l, evidence: JSON.parse(l.evidence) }))
      : []
    if (!derived) return written
    const keep = (l) => (dir === "out" ? l.src === node : dir === "in" ? l.dst === node : true) && (!rels?.length || rels.includes(l.rel)) && (!basis?.length || basis.includes(l.basis))
    const seen = new Set(written.map((l) => `${l.src}|${l.rel}|${l.dst}`))
    return [...written, ...this.derivedLinks(node).filter((l) => keep(l) && !seen.has(`${l.src}|${l.rel}|${l.dst}`))]
  }

  /** The relations of a node that the store's own tables hold (see linksOf). */
  derivedLinks(node) {
    const at = node.indexOf(":")
    const kind = node.slice(0, at)
    const id = node.slice(at + 1)
    const out = []
    const d = (src, rel, dst, basis, extra = {}) => out.push({ src, rel, dst, basis, derived: true, evidence: [], ...extra })
    const factBasis = (f) => (f?.certainty === "inferred" ? "model_guess" : "user_stated")
    const q = (sql, ...a) => this.db.query(sql).all(...a)
    if (kind === "fact") {
      const f = this.db.query("SELECT id, certainty, superseded_by FROM facts WHERE id = ?").get(id)
      if (!f) return out
      for (const r of q("SELECT entity_id FROM fact_entities WHERE fact_id = ?", id)) d(node, "MENTIONS", `entity:${r.entity_id}`, factBasis(f))
      for (const r of q("SELECT DISTINCT session_id FROM evidence WHERE fact_id = ?", id)) d(node, "EVIDENCED_BY", `session:${r.session_id}`, "user_stated")
      if (f.superseded_by) d(`fact:${f.superseded_by}`, "SUPERSEDES", node, "user_stated")
      for (const r of q("SELECT id FROM facts WHERE superseded_by = ?", id)) d(node, "SUPERSEDES", `fact:${r.id}`, "user_stated")
      for (const r of q("SELECT id, thread_id FROM thread_events WHERE fact_id = ?", id)) d(`event:${r.id}`, "RELATED_TO", node, "user_stated")
      for (const r of q("SELECT src, rel, dst FROM edges WHERE fact_id = ?", id)) d(`entity:${r.src}`, "RELATED_TO", `entity:${r.dst}`, factBasis(f), { label: r.rel, via: node })
    } else if (kind === "entity") {
      for (const r of q("SELECT f.id, f.certainty FROM fact_entities fe JOIN facts f ON f.id = fe.fact_id WHERE fe.entity_id = ? AND f.status NOT IN ('retracted', 'forgotten') LIMIT 100", id))
        d(`fact:${r.id}`, "MENTIONS", node, factBasis(r))
      for (const r of q("SELECT e.src, e.rel, e.dst, e.fact_id, f.certainty FROM edges e JOIN facts f ON f.id = e.fact_id WHERE (e.src = ? OR e.dst = ?) AND f.status NOT IN ('retracted', 'forgotten')", id, id))
        d(`entity:${r.src}`, "RELATED_TO", `entity:${r.dst}`, factBasis(r), { label: r.rel, via: `fact:${r.fact_id}` })
    } else if (kind === "event") {
      const e = this.db.query("SELECT id, thread_id, session_id, fact_id, supersedes FROM thread_events WHERE id = ?").get(id)
      if (!e) return out
      d(node, "PART_OF", `thread:${e.thread_id}`, "user_stated")
      d(node, "HAPPENED_IN", `session:${e.session_id}`, "user_stated")
      if (e.fact_id) d(node, "RELATED_TO", `fact:${e.fact_id}`, "user_stated")
      if (e.supersedes) d(node, "SUPERSEDES", `event:${e.supersedes}`, "user_stated")
    } else if (kind === "thread") {
      for (const r of q("SELECT id FROM thread_events WHERE thread_id = ? AND status NOT IN ('retracted', 'forgotten') ORDER BY occurred_at", id)) d(`event:${r.id}`, "PART_OF", node, "user_stated")
      if (this.has("affect")) for (const r of q("SELECT id FROM affect WHERE thread_id = ?", id)) d(`affect:${r.id}`, "PART_OF", node, "user_stated")
    } else if (kind === "session") {
      for (const r of q("SELECT id FROM thread_events WHERE session_id = ? AND status NOT IN ('retracted', 'forgotten')", id)) d(`event:${r.id}`, "HAPPENED_IN", node, "user_stated")
      for (const r of q("SELECT DISTINCT e.fact_id FROM evidence e JOIN facts f ON f.id = e.fact_id WHERE e.session_id = ? AND f.status NOT IN ('retracted', 'forgotten') LIMIT 100", id))
        d(`fact:${r.fact_id}`, "EVIDENCED_BY", node, "user_stated")
    }
    return out
  }

  /** Every node reachable from `start` over the given relations (both directions unless `dir`), up to `depth` hops: [{node, depth, via}]. */
  walk(start, { rels = null, dir = "both", depth = 3, limit = 200, pass = null } = {}) {
    const seen = new Map([[start, { node: start, depth: 0, via: null }]])
    let frontier = [start]
    for (let d = 1; d <= depth && frontier.length && seen.size < limit; d++) {
      const next = []
      for (const node of frontier)
        for (const l of this.linksOf(node, { dir, rels })) {
          const other = l.src === node ? l.dst : l.src
          if (seen.has(other)) continue
          // `pass(l, other)`: whether this reader may take this edge to that node. Decided here, not after the walk: a node
          // first reached through a hidden fact is still reached by another, visible route (Codex round 12 on #101).
          if (pass && !pass(l, other)) continue
          // The fact an edge rests on travels with it (review G2): a reader that may not see that fact may not walk the edge.
          seen.set(other, { node: other, depth: d, via: { rel: l.rel, from: node, basis: l.basis, n: l.n, ...(l.via ? { through: l.via } : {}) } })
          next.push(other)
          if (seen.size >= limit) break
        }
      frontier = next
    }
    return [...seen.values()]
  }

  /**
   * What rests on a node that was corrected or taken back (DEPENDS_ON / DERIVED_FROM links into it), followed down the chain:
   * a fact that rests on a withdrawn one (retracted, forgotten) and was only inferred from it is withdrawn too; everything
   * else waits to be verified again (revalidate), out of what is injected and shown as current until a check says it holds.
   * Nothing waits for a TTL. Returns the ids touched.
   */
  invalidateDependents(node, reason, actor = "store", seen = new Set()) {
    if (!this.has("links") || seen.has(node)) return []
    seen.add(node)
    const touched = []
    const withdrawn = /retracted|forgotten|invalid/.test(reason)
    for (const l of this.linksOf(node, { dir: "in", rels: ["DEPENDS_ON", "DERIVED_FROM"] })) {
      const [kind, id] = [l.src.slice(0, l.src.indexOf(":")), l.src.slice(l.src.indexOf(":") + 1)]
      if (kind !== "fact") {
        this.invalidateReflectionsForSource(id, `depends_${reason}`, actor)
        touched.push(l.src)
        continue
      }
      const f = this.fact(id)
      if (!f || [...GONE, "superseded", "expired"].includes(f.status)) continue
      if (withdrawn && l.basis === "model_guess") {
        this.update(id, { status: "retracted" }, actor, "retract_dependent")
      } else {
        this.db.query("UPDATE facts SET revalidate = ?, updated_at = ? WHERE id = ?").run(JSON.stringify({ reason, source: node, at: now() }), now(), id)
        this.q.log.run(now(), actor, "revalidate", id, JSON.stringify({ reason, source: node }))
        this.invalidateDependents(l.src, `depends_${reason}`, actor, seen)
      }
      touched.push(l.src)
    }
    return touched
  }

  /** The projects that have settings of their own in a shared folder: the part after "@" of value.<key>@<project> slots. */
  valueSlotProjects() {
    return this.db.query("SELECT DISTINCT substr(slot, instr(slot, '@') + 1) AS p FROM facts WHERE slot LIKE 'value.%@%'").all().map((r) => r.p)
  }

  /**
   * Exact values (slot value.*) are what other facts of the same scope state in passing ("…验收线是 OCR 至少 15/16…"). Each
   * active fact that contains a value word for word DEPENDS_ON that value's fact; one that contains a replaced value and not
   * the one now in force waits to be verified again (invalidateDependents), so it is no longer given as current. Plain
   * containment of the user's own value, no similarity: short or bare numbers ("16") anchor nothing. Returns how many facts
   * were found out of date.
   */
  linkValueMentions(scope, actor = "store") {
    if (!this.has("links")) return 0
    const rows = this.db.query("SELECT id, slot, status, text, superseded_by, valid_to, valid_from, recorded_at FROM facts WHERE scope = ? AND slot LIKE 'value.%' AND status IN ('active', 'superseded')").all(scope)
    if (!rows.length) return 0
    const valueOf = (t) => {
      const at = Math.max(t.lastIndexOf("："), t.lastIndexOf(": "))
      return at < 0 ? null : t.slice(at + (t[at] === "：" ? 1 : 2)).trim()
    }
    const anchors = (v) => v && v.replace(/\s+/g, "").length >= 4 && !/^\d+$/.test(v.replace(/\s+/g, ""))
    const contains = (text, v) => {
      const i = text.indexOf(v)
      if (i < 0) return false
      // Not part of a longer number or word ("115/16", "15/160").
      return !/[A-Za-z0-9]/.test(text[i - 1] ?? " ") && !/[A-Za-z0-9]/.test(text[i + v.length] ?? " ")
    }
    const bySlot = new Map()
    for (const r of rows) (bySlot.get(r.slot) ?? bySlot.set(r.slot, []).get(r.slot)).push({ ...r, value: valueOf(r.text) })
    const others = this.db.query("SELECT id, text, revalidate FROM facts WHERE scope = ? AND status = 'active' AND (slot IS NULL OR slot NOT LIKE 'value.%')").all(scope)
    // Whose a setting is: a named project's (value.<key>@<project>) is about that project only. A fact that names other
    // projects of this folder and not this one states their value, though it is word for word the same (Codex round 32 on
    // #101: Canary-K's correction marked Heron-J's procedure out of date). One that names none is the folder's.
    const norm = (t) => String(t ?? "").normalize("NFKC").toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "")
    const projects = [...new Set(rows.map((r) => (r.slot.includes("@") ? r.slot.slice(r.slot.indexOf("@") + 1) : null)).filter(Boolean))]
    const named = new Map(others.map((f) => [f.id, projects.filter((p) => norm(f.text).includes(p))]))
    const about = (f, project) => {
      const n = named.get(f.id) ?? []
      return project ? n.includes(project) || !n.length : !n.length
    }
    let stale = 0
    for (const [slot, versions] of bySlot) {
      const project = slot.includes("@") ? slot.slice(slot.indexOf("@") + 1) : null
      // The value in force is the slot's latest version; the chain may end in a fact of the model's own wording that took
      // it over (superseded_by), which is the one in force and never out of date with it.
      // The latest is the version no other version of the slot replaced it with… i.e. that replaced none after it: the one
      // whose replacement (if any) is outside the slot; by time only among several such.
      const ids = new Set(versions.map((v) => v.id))
      const heads = versions.filter((v) => !v.superseded_by || !ids.has(v.superseded_by))
      heads.sort((a, b) => (a.valid_from ?? a.recorded_at ?? 0) - (b.valid_from ?? b.recorded_at ?? 0))
      const current = heads.at(-1)
      let end = current
      for (let hop = 0; end?.superseded_by && hop < 20; hop++) end = this.db.query("SELECT id, status, superseded_by FROM facts WHERE id = ?").get(end.superseded_by)
      if (!end || end.status !== "active") continue
      const old = versions.filter((v) => v !== current && anchors(v.value) && v.value !== current.value)
      for (const f of others) {
        if (f.id === end.id || !about(f, project)) continue
        const holds = current && anchors(current.value) && contains(f.text, current.value)
        if (holds) this.relate(`fact:${f.id}`, "DEPENDS_ON", `fact:${current.id}`, { basis: "user_stated", actor })
        const was = old.find((v) => contains(f.text, v.value))
        if (!was || holds) continue
        this.relate(`fact:${f.id}`, "DEPENDS_ON", `fact:${was.id}`, { basis: "user_stated", actor })
        if (f.revalidate) continue
        this.db.query("UPDATE facts SET revalidate = ?, updated_at = ? WHERE id = ?").run(JSON.stringify({ reason: "value_replaced", source: `fact:${was.id}`, at: now() }), now(), f.id)
        this.q.log.run(now(), actor, "revalidate", f.id, JSON.stringify({ reason: "value_replaced", source: was.id }))
        this.invalidateDependents(`fact:${f.id}`, "depends_value_replaced", actor)
        stale++
      }
    }
    return stale
  }

  /** A check confirmed a fact that waited to be verified again: current again. */
  revalidated(factID, actor = "store", evidence = []) {
    this.db.query("UPDATE facts SET revalidate = NULL, updated_at = ? WHERE id = ?").run(now(), factID)
    this.q.log.run(now(), actor, "revalidated", factID, JSON.stringify({ evidence }))
  }

  /** How a fact has been seen: sessions, first and last sighting, and whether that is enough to promote an observation. */
  sightings(factID, fact = null) {
    const from = fact?.counted_from ?? null
    const seen = this.db.query("SELECT COUNT(DISTINCT session_id) AS sessions, MIN(at) AS first, MAX(at) AS last FROM evidence WHERE fact_id = ? AND (? IS NULL OR at >= ?)").get(factID, from, from)
    // By what the fact is, not by the gate it waits behind: the gate is gone once it is promoted, and a session deleted later is
    // counted against the same days.
    const rule = fact && fact.kind !== "anti_pattern" && (fact.kind === "feedback" || fact.memory_type === "procedural")
    const days = rule ? STATED_DAYS : OBSERVED_DAYS
    return { ...seen, enough: seen.sessions >= OBSERVED_SESSIONS && seen.last - seen.first >= days * 86_400_000 }
  }

  /**
   * A slot value cut at `at` by a value read late keeps its sightings after `at` as a value of its own, from the first of them
   * (Codex on #73: Paris of January and March merged into one fact, then Berlin of February read late, closed both Paris
   * sightings at February and Berlin held for ever). The earlier part ends where the later part begins, superseded by it, so the
   * placing that follows puts the late value between them; no evidence is lost. Returns the later part's id, or null.
   */
  splitAt(factID, at, actor) {
    const fact = this.fact(factID)
    if (!fact) return null
    // Only sightings inside its own interval: one after it ended would give the part an end before its start (Claude review on
    // #73, round 15: a history fact split into a part running from day 171 back to day 70).
    const later = fact.evidence.filter((e) => typeof e.at === "number" && e.at > at && (fact.valid_to == null || e.at < fact.valid_to))
    if (!later.length || later.length === fact.evidence.length || (fact.valid_from ?? fact.recorded_at) > at) return null
    const from = Math.min(...later.map((e) => e.at))
    let added = null
    this.db.transaction(() => {
      const { id: _, evidence: __, occurred: ___, superseded_by, promoted_by, ...rest } = fact
      added = this.add({ ...rest, valid_from: from, recorded_at: undefined, evidence: later }, actor)
      for (const e of later) this.db.query("DELETE FROM evidence WHERE fact_id = ? AND session_id = ? AND seq IS ?").run(factID, e.session_id, e.seq)
      this.db.query("UPDATE facts SET superseded_by = ?, promoted_by = ? WHERE id = ?").run(superseded_by ?? null, promoted_by ?? null, added)
      this.db.query("UPDATE successions SET fact_id = ? WHERE fact_id = ?").run(added, factID) // it is the one that stands before what follows
      this.update(factID, { status: "superseded", valid_to: from, superseded_by: added }, actor, "split")
    })()
    return added
  }

  /**
   * A candidate just made active (promoted by observation, confirmed by the user's words, any path) takes the place of the
   * fact it was waiting to replace (`replaces`), on the timeline as a slot value is placed: that fact begun after it, it is that
   * fact's history, unless it was seen again after that fact began (then it holds from its latest sighting); otherwise that fact
   * ends where this one begins. One helper for every path (Codex on #73: confirmed by the user, both stayed active).
   */
  applyReplacement(factID, actor, at = Date.now()) {
    const fact = this.fact(factID)
    // A fact past its days replaces nothing (Codex on #73: it superseded the value in force and expired the next night). Past
    // them at the caller's time: consolidate's, not the clock's (round 16: a run for a given day judged by today).
    if (!fact?.replaces || fact.slot || fact.status !== "active" || expired(fact, at)) return
    const fromOf = (f) => f.valid_from ?? f.recorded_at
    const begun = fromOf(fact)
    // Waiting on one no longer in force (expired, taken back): on what that one waited on (Claude review on #73, round 15).
    const waits = this.waitsOn(fact.replaces, factID)
    if (!waits) return
    // Split first, so the fact in force is known: the one it would replace may have been said again after it began.
    this.splitChainAt(waits, begun, actor, factID)
    // From the fact it was waiting to replace to the one in force now: another replacement may have come first (Codex on #73:
    // two candidates waiting on one fact, the second promoted found it superseded, replaced nothing, and both were active).
    const chain = this.chainFrom(waits, factID)
    const head = chain.at(-1)
    // A value that ended with nothing after it (what replaced it was erased) is on the timeline too: it ends where this one
    // begins (Claude review on #73, round 16: the promoted candidate ran beside it).
    if (!head || !["active", "candidate", "disputed", "superseded", "forgotten"].includes(head.status)) return
    let start = begun
    const last = this.sightings(factID).last
    if (fromOf(head) > start && typeof last === "number" && last > fromOf(head)) start = last
    if (start !== begun) this.update(factID, { valid_from: start }, actor, "promote")
    this.placeOn(factID, chain, start, actor)
  }

  /**
   * What a fact waiting on `factID` really waits on: through facts no longer in force that never took their place (an expired
   * or taken-back candidate) to what they waited on, or null (Claude review on #73, round 15: helix waited on an expired
   * neovim, replaced nothing, and vim stayed in force beside it).
   */
  waitsOn(factID, exclude = null) {
    const seen = new Set()
    let at = factID ? this.fact(factID) : null
    while (at && (["expired", "retracted"].includes(at.status) || (at.status === "forgotten" && at.valid_to == null)) && !seen.has(at.id)) {
      seen.add(at.id)
      at = at.replaces && at.replaces !== exclude ? this.fact(at.replaces) : null
    }
    return at && at.id !== exclude ? at.id : null
  }

  /**
   * The replacement chain a fact is on, oldest first: back through what it replaced (the latest begun at each step), then
   * forward through what replaced it to the one in force (stopping at `exclude` or a loop). A fact placed before the one it
   * replaces goes between that one and its predecessor (Claude review on #73, round 14: only the chain forward was seen, the
   * predecessor was not cut, and the two overlapped).
   */
  chainFrom(factID, exclude = null) {
    let root = this.fact(factID)
    const back = new Set(root ? [root.id] : [])
    for (let prev; root; root = prev) {
      prev = parse(
        this.db
          // A value forgotten as history is still a step of the timeline (never shown, never reopened: 2026-12-01).
          .query("SELECT * FROM facts WHERE superseded_by = ? AND (status = 'superseded' OR (status = 'forgotten' AND valid_to IS NOT NULL)) AND id IS NOT ? ORDER BY COALESCE(valid_from, recorded_at) DESC, id DESC LIMIT 1")
          .get(root.id, exclude),
      )
      if (!prev || back.has(prev.id)) break
      back.add(prev.id)
    }
    const chain = []
    for (let at = root ? this.fact(root.id) : null; at && at.id !== exclude && !chain.some((f) => f.id === at.id); at = at.superseded_by ? this.fact(at.superseded_by) : null) {
      chain.push(at)
      if (at.status !== "superseded" && !(at.status === "forgotten" && at.superseded_by)) break
    }
    return chain
  }

  /**
   * The fact of a chain that holds at `at` keeps its sightings after `at` as a fact of its own (splitAt), so a value said at
   * `at` and read late goes between them rather than closing both (Codex on #73: morning work said in January and March, evening
   * work of February read late, ended March's sighting in February). Every replacement of a fact goes through here.
   */
  splitChainAt(factID, at, actor, exclude = null) {
    const chain = this.chainFrom(factID, exclude)
    // The one holding at `at`: begun by then and not ended (round 15: an older history fact was picked); never a forgotten one.
    const holding = chain.findLast((f) => (f.valid_from ?? f.recorded_at) <= at && (f.valid_to == null || f.valid_to > at))
    if (holding && holding.status !== "candidate" && !GONE.includes(holding.status)) this.splitAt(holding.id, at, actor)
  }

  /**
   * An active fact placed on a replacement chain by when it holds (`start`): after the one in force, it replaces it; before,
   * it is history between the one that began at or before it and the next.
   */
  placeOn(factID, chain, start, actor, seen = new Set()) {
    const fromOf = (f) => f.valid_from ?? f.recorded_at
    const head = chain.at(-1)
    if (!head) return
    // A candidate is never on the timeline: the fact it waits to replace is. The new fact takes that replacement over and the
    // candidate keeps waiting (Claude review on #73, round 14: zed replaced the candidate neovim and vim stayed active).
    // So is one no longer in force that never was (an expired or taken-back candidate, waiting on something). A candidate
    // waiting on nothing waits on the new fact from now on, so what replaces it later is placed on its chain.
    // A forgotten value ends its chain at the forget (the user's decision of 2026-12-01): what was said before then goes into
    // the chain as history, ending there at the latest; what is said after holds, and nothing on the chain is reopened.
    // Pieces already placed inside its interval (history up to the forget) are kept in order around the new one.
    if (head.status === "forgotten" && head.valid_to != null) {
      const end = head.valid_to
      if (start >= end) return
      if (fromOf(head) <= start) {
        const pieces = this.db
          .query("SELECT id, valid_to, COALESCE(valid_from, recorded_at) AS start FROM facts WHERE superseded_by = ? AND status = 'superseded' AND id != ? AND COALESCE(valid_from, recorded_at) >= ? ORDER BY start, id")
          .all(head.id, factID, fromOf(head))
        const next = pieces.find((p) => p.start > start)
        const prev = pieces.filter((p) => p.start <= start).at(-1)
        this.update(factID, { status: "superseded", superseded_by: next?.id ?? head.id, valid_to: next?.start ?? end }, actor, "supersede")
        if (prev && (prev.valid_to == null || prev.valid_to > start)) this.update(prev.id, { valid_to: start, superseded_by: factID }, actor, "supersede")
        return
      }
    }
    if (!["active", "disputed", "superseded"].includes(head.status) && !(head.status === "forgotten" && head.valid_to != null)) {
      const waits = head.replaces && this.db.query("SELECT 1 FROM facts WHERE id = ?").get(head.replaces)
      if (!waits) {
        if (head.status === "candidate") this.db.query("UPDATE facts SET replaces = ? WHERE id = ?").run(factID, head.id)
        return
      }
      if (seen.has(head.id)) return
      seen.add(head.id)
      this.db.query("UPDATE facts SET replaces = ? WHERE id = ?").run(head.replaces, factID)
      this.splitChainAt(head.replaces, start, actor, factID)
      return this.placeOn(factID, this.chainFrom(head.replaces, factID), start, actor, seen)
    }
    if (fromOf(head) > start) {
      const i = chain.findLastIndex((f) => fromOf(f) <= start)
      const next = chain[i + 1]
      this.update(factID, { status: "superseded", superseded_by: next.id, valid_to: fromOf(next) }, actor, "supersede")
      if (i >= 0) this.update(chain[i].id, { valid_to: start, superseded_by: factID }, actor, "supersede")
      return
    }
    this.supersede(head.id, factID, actor)
  }

  /** A fact (written active, holding from `start`) replaces `oldID` on its timeline: split, then placed (Codex on #73). */
  replace(oldID, factID, actor, start = null) {
    const fact = this.fact(factID)
    if (!fact) return
    const at = start ?? fact.valid_from ?? fact.recorded_at
    const had = new Set(this.before(factID).map((f) => f.id))
    this.splitChainAt(oldID, at, actor, factID)
    this.placeOn(factID, this.chainFrom(oldID, factID), at, actor)
    this.apart(factID, oldID, had)
  }

  /**
   * `oldID` does not hold any more by what `factID` says, whatever else that replaces: in force, it is replaced on its timeline;
   * waiting or in doubt, it ends there, and is what it was if `factID` goes.
   */
  correct(oldID, factID, actor) {
    const old = oldID === factID ? null : this.fact(oldID)
    if (old?.status === "active") return this.replace(oldID, factID, actor)
    if (!["candidate", "disputed"].includes(old?.status)) return
    const had = new Set(this.before(factID).map((f) => f.id))
    this.supersede(oldID, factID, actor)
    this.apart(factID, oldID, had)
    this.db.query("INSERT INTO successions(fact_id, stood) VALUES (?1, ?2) ON CONFLICT(fact_id) DO UPDATE SET stood = ?2").run(oldID, old.status)
  }

  /** The facts that one took the place of, the latest begun first, each with the lane it is in. */
  before(factID) {
    return this.db
      .query(`SELECT f.id, f.valid_to, f.text, f.slot, f.scope, f.condition, COALESCE(f.valid_from, f.recorded_at) AS start, s.lane, s.stood
        FROM facts f LEFT JOIN successions s ON s.fact_id = f.id WHERE f.superseded_by = ? AND f.status = 'superseded' ORDER BY start DESC, f.id DESC`)
      .all(factID)
      .map((f) => ({ ...f, lane: f.slot ? JSON.stringify([f.slot, f.scope, f.condition]) : f.lane }))
  }

  /**
   * One fact may take the place of several that say different things (a correction of two memories). They are no one timeline:
   * when it goes, each of them holds again on its own, not the latest begun with the others as its history (12-14 review 24). So
   * what comes before `factID` by way of `oldID` is put in a lane of its own; a copy of one that is there is in that one's. A slot
   * is a lane by itself.
   */
  apart(factID, oldID, had) {
    const rows = this.before(factID)
    for (const row of rows) {
      if (row.slot || had.has(row.id)) continue
      const copy = rows.find((f) => had.has(f.id) && !f.slot && f.lane && f.scope === row.scope && f.condition === row.condition && textKey(f.text) === textKey(row.text))
      this.lane(row.id, copy?.lane ?? oldID)
    }
    // with more than one timeline each of them is written down: an older Memory knows of one only
    if (new Set(this.before(factID).map((f) => f.lane)).size > 1) for (const row of rows) this.db.query("INSERT OR IGNORE INTO successions(fact_id) VALUES (?)").run(row.id)
  }

  /**
   * An older Memory (a rollback) knows nothing of lanes nor of what a fact was before it was corrected: when what had replaced
   * several goes under it, the latest begun is put in force, also one that had only been waiting, with the others as its history.
   * This connection keeps in `successions` how it leaves each such fact (triggers of its own, not the file's); one that is
   * otherwise when the file is opened was changed by another version, and where it left them as it does in that case, they are put
   * where each belongs. Whatever else was changed there is taken as it is (12-14 review 25).
   */
  mendSuccessions() {
    const known = "(next, was, seen) = (SELECT superseded_by, status, (SELECT MAX(n) FROM log) FROM facts WHERE id = fact_id)"
    this.immediateTx(() => {
      const changed = this.db.query("SELECT DISTINCT s.next FROM successions s JOIN facts f ON f.id = s.fact_id WHERE s.next IS NOT NULL AND (f.status IS NOT s.was OR f.superseded_by IS NOT s.next)").all().map((r) => r.next)
      for (const next of changed) {
        const after = this.fact(next)
        if (after && (["active", "superseded"].includes(after.status) || (after.status === "forgotten" && after.valid_to != null))) continue // that one still holds its place
        const rows = this.db
          .query(`SELECT f.id, f.status, f.superseded_by, f.valid_to, f.text, f.slot, f.scope, f.condition, COALESCE(f.valid_from, f.recorded_at) AS start, s.lane, s.stood, s.seen
            FROM successions s JOIN facts f ON f.id = s.fact_id WHERE s.next = ? ORDER BY start DESC, f.id DESC`)
          .all(next)
          .map((f) => ({ ...f, lane: f.slot ? JSON.stringify([f.slot, f.scope, f.condition]) : f.lane }))
        const ids = new Set(rows.map((f) => f.id)), first = rows[0]
        const reopened = !!this.db.query("SELECT 1 FROM log WHERE fact_id = ? AND op = 'reopen' AND n > ?").get(first.id, first.seen ?? 0)
        const moved = !reopened && first.status === "superseded" && first.superseded_by && !ids.has(first.superseded_by) ? this.fact(first.superseded_by) : null
        if (!reopened && !moved) continue // nothing was put in force there: the user had taken it all back
        const untouched = moved || (first.status === "active" && !first.superseded_by)
        // those it put behind the first though they are no history of it, and the first itself as long as it is where it was put
        const own = (f) => f === first || (f.lane === first.lane && !untouched)
        this.placeLanes(rows.filter((f) => (f === first ? untouched : !own(f) && f.status === "superseded" && ids.has(f.superseded_by))), { next: moved, until: first.valid_to, reopen: true, emptied: (f) => this.emptiedSince(f) }, "mend")
      }
      this.db.query("DELETE FROM successions WHERE fact_id IN (SELECT id FROM facts WHERE status != 'superseded')").run()
      this.db.query(`UPDATE successions SET ${known}`).run()
    })
    this.db.run(`CREATE TEMP TRIGGER IF NOT EXISTS succession_left AFTER UPDATE OF superseded_by, status ON main.facts BEGIN UPDATE successions SET ${known} WHERE fact_id = NEW.id; END`)
    this.db.run(`CREATE TEMP TRIGGER IF NOT EXISTS succession_made AFTER INSERT ON main.successions BEGIN UPDATE successions SET ${known} WHERE fact_id = NEW.fact_id; END`)
  }

  lane(factID, lane) {
    this.db.query("INSERT INTO successions(fact_id, lane) VALUES (?1, ?2) ON CONFLICT(fact_id) DO UPDATE SET lane = ?2").run(factID, lane)
  }

  /** The new fact takes the old one's place from now on; the old one is history. */
  /** The new fact takes the old one's place from when it holds (its valid_from), not from when it was written down. */
  supersede(oldID, newID, actor) {
    const replacing = this.db.query("SELECT valid_from FROM facts WHERE id = ?").get(newID)
    const old = this.db.query("SELECT valid_from FROM facts WHERE id = ?").get(oldID)
    const t = Math.max(replacing?.valid_from ?? now(), old?.valid_from ?? 0)
    return this.update(oldID, { status: "superseded", superseded_by: newID, valid_to: t }, actor, "supersede")
  }

  /**
   * The user took a fact back (retracted, or erased with its text). The turns it came from are marked, as hashed character
   * pairs of the words only (an erased fact's text is not kept here either), so that reading those turns again (a session not
   * yet extracted, a backfill) cannot bring it back; only new words of the user can (Codex on #73).
   */
  /**
   * The user's "忘掉 / 别记 / forget" (their decision of 2026-12-01): the value ends now and is forgotten (or erased, its words
   * gone), with its copies; nothing it had replaced comes back, the slot stays empty until the user says a new value, and a
   * tombstone keeps a later read of an older conversation from bringing it back. `revert` is the other thing, asked for in so
   * many words ("刚才记错了，改回之前的", "undo that change"): the value was a mistake, it is taken back and the one before it
   * holds again.
   */
  /**
   * The evidence of a fact, anew. Its pins go, but with `changed` (the messages words were taken out of, "session seq") only those
   * on such a message, or on one it no longer stands on: a pin on what the user said elsewhere, untouched, holds still.
   */
  setEvidence(factID, evidence, changed = null) {
    const stays = new Set(evidence.map((e) => `${e.session_id} ${e.seq}`))
    for (const r of this.db.query("SELECT r.pin_id, p.session_id, p.seq FROM pin_refs r JOIN pins p ON p.id = r.pin_id WHERE r.owner = ?").all(`fact:${factID}`))
      if (!changed || changed.has(`${r.session_id} ${r.seq}`) || !stays.has(`${r.session_id} ${r.seq}`)) this.db.query("DELETE FROM pin_refs WHERE owner = ? AND pin_id = ?").run(`fact:${factID}`, r.pin_id)
    this.db.query("DELETE FROM evidence WHERE fact_id = ?").run(factID)
    for (const e of perMessage(evidence)) this.addEvidence(factID, e)
  }

  /** A fact becomes what of it stays: its text and evidence, without the names and details of what goes. */
  reshape(of, { text, evidence }, tell, actor, { erase = false, changed = null } = {}) {
    const beside = [text, ...evidence.map((e) => e.quote)].join("\n"), goes = (value) => tell.bare(value, beside)
    if (erase) this.eraseProjections(of.id, actor)
    this.setEvidence(of.id, evidence, changed)
    const pruned = (v) => (Array.isArray(v) ? v.filter((x) => !goes(x)).map(pruned) : v && typeof v === "object" ? Object.fromEntries(Object.entries(v).filter(([k, x]) => !goes(x) && !goes(k)).map(([k, x]) => [k, pruned(x)])) : v)
    const detail = of.detail && typeof of.detail === "object" ? pruned(of.detail) : null
    // a name that goes goes from every entity the fact is filed under first, a kept one or one this fact lets go (94a 2): an entity
    // another fact keeps takes a name it keeps, under an id made from that
    if (erase) this.eraseNames(of.id, goes, null, { erasedAt: changed })
    const named = this.db.query("SELECT DISTINCT e.id, e.name FROM entities e JOIN fact_entities f ON f.entity_id = e.id WHERE f.fact_id = ?").all(of.id)
    const lost = named.filter((e) => goes(e.name)).map((e) => e.id)
    const ends = lost.length ? this.edgeEnds(of.id) : []
    for (const id of lost) {
      this.db.query("DELETE FROM fact_entities WHERE fact_id = ? AND entity_id = ?").run(of.id, id)
      this.db.query("DELETE FROM edges WHERE fact_id = ?1 AND (src = ?2 OR dst = ?2)").run(of.id, id)
    }
    this.db.query("UPDATE facts SET entities = ?, detail = ? WHERE id = ?").run(JSON.stringify((of.entities ?? []).filter((e) => !goes(String(e?.name ?? e))).map(pruned)), detail && Object.keys(detail).length ? JSON.stringify(detail) : null, of.id)
    this.update(of.id, { text, ...(tell.slotValue(of.slot) ? { slot: null } : {}), ...(of.condition && tell(of.condition).gone.length ? { condition: null } : {}) }, actor, "part")
    if (text === of.text) this.invalidateReflectionsForSource(of.id, "source_updated", actor)
    if (erase) this.db.query("UPDATE log SET detail = NULL WHERE fact_id = ?").run(of.id)
    this.dropUnused([...lost, ...ends])
  }

  /**
   * Names that go off the entities a fact is filed under (`ids`; by default all of them), each as the facts filed under it stand:
   * the one decision for every way a name is erased (forget with keep, Core catch-up, whole or partial; 95a 2, 96a 3). A name goes
   * from another fact only if none of that fact's own evidence, standing or held back by Core, at a message other than those the
   * erase changed (`erasedAt`, "session seq", fork copies included) holds all its words (96a 4); from an entity (alias or its own
   * name) only if no fact filed under it keeps it. Where it goes: aliases, the entity's name (it takes one it keeps; with none, it
   * goes from every fact filed under it), proposals, each fact's serialized entities, the index, and queued removals of relations
   * that name it by their ends (91a 1, 92a 1, 93a 2, 94a 2-4, 96a 1).
   */
  eraseNames(factID, goes, ids = null, { erasedAt = null } = {}) {
    const of = ids ?? this.db.query("SELECT DISTINCT entity_id FROM fact_entities WHERE fact_id = ?").all(factID).map((r) => r.entity_id)
    const away = erasedAt ? new Set(erasedAt) : null
    const said = new Map()
    /** Whether fact f's own evidence, standing or held, says `name` (all its words), outside the messages the erase changed. */
    const says = (f, name) => {
      if (f === factID) return false
      if (!said.has(f)) {
        const rows = [...(this.fact(f)?.evidence ?? []), ...this.heldOf(f)]
        said.set(f, rows.filter((e) => !away || !away.has(`${e.session_id} ${e.seq}`)).map((e) => ({ quote: String(e.quote ?? ""), has: tokens(e.quote ?? "") })))
      }
      // the name itself, every part of it, named in the quote (namesIn): "Project X" is no support for "Project Q", though both
      // give the token "project" (107a 1)
      // as put: "turkey" another conversation says is no support for the "Turkey" that goes (164a 2)
      return said.get(f).some((q) => namesIn(q.quote, name, { exact: true }))
    }
    const goesFor = (f) => (name) => goes(name) && !says(f, name)
    // An edge can be a fact's only reference to a name. Check its own
    // evidence too before removing the name from a different fact.
    const factsOf = (id) => this.db.query(`SELECT fact_id FROM fact_entities WHERE entity_id = ?1
      UNION SELECT fact_id FROM edges WHERE src = ?1 OR dst = ?1`).all(id).map((r) => r.fact_id)
    const goesOff = (id) => (name) => goes(name) && !factsOf(id).some((f) => says(f, name))
    const reindex = new Set()
    for (const id of of) {
      const off = goesOff(id)
      for (const { alias, shown } of this.db.query("SELECT alias, shown FROM entity_aliases WHERE entity_id = ?").all(id))
        if (off(shown)) this.db.query("DELETE FROM entity_aliases WHERE alias = ?").run(alias), reindex.add(id)
      const row = this.db.query("SELECT name FROM entities WHERE id = ?").get(id)
      if (!row || !off(row.name)) continue
      // a name it keeps: an alias, or the name a fact filed under it gives it and itself says as put ("turkey" when "Turkey"
      // goes: the same entity by its folded name, 164a 2)
      const given = factsOf(id).filter((f) => f !== factID).flatMap((f) => {
        try {
          const list = JSON.parse(this.db.query("SELECT entities FROM facts WHERE id = ?").get(f)?.entities ?? "[]")
          return Array.isArray(list) ? list.map((e) => String(e?.name ?? e)).filter((n) => n && says(f, n)) : []
        } catch {
          return []
        }
      })
      const kept = [...this.db.query("SELECT shown FROM entity_aliases WHERE entity_id = ?").all(id).map((r) => r.shown), ...given].find((n) => !off(n))
      if (!kept) {
        for (const f of factsOf(id)) if (f !== factID) reindex.add(`fact:${f}`)
        this.dropEntity(id)
        continue
      }
      // its id is opaque (opaqueEntities): a new name, the same entity, its relations as they were
      this.db.query("UPDATE entities SET name = ? WHERE id = ?").run(kept, id)
      reindex.add(id)
    }
    // what each fact filed under them keeps of those names in its own entities field, as that fact stands (94a 3, 95a 2)
    const touched = new Set(factID ? [factID] : [])
    for (const id of of) for (const f of factsOf(id)) touched.add(f)
    for (const id of reindex) if (id.startsWith("fact:")) touched.add(id.slice(5))
    for (const f of touched) {
      const row = this.db.query("SELECT entities FROM facts WHERE id = ?").get(f)
      if (!row?.entities) continue
      let list
      try {
        list = JSON.parse(row.entities)
      } catch {
        continue
      }
      if (!Array.isArray(list)) continue
      const off = goesFor(f)
      const kept = list
        .map((e) => (e && typeof e === "object" ? { ...e, ...(Array.isArray(e.aliases) ? { aliases: e.aliases.filter((a) => !off(String(a))) } : {}) } : e))
        .filter((e) => !off(String(e?.name ?? e)))
      const out = JSON.stringify(kept)
      if (out !== row.entities) {
        this.db.query("UPDATE facts SET entities = ? WHERE id = ?").run(out, f)
        if (f !== factID) this.db.query("UPDATE log SET detail = NULL WHERE fact_id = ? AND instr(COALESCE(detail, ''), 'entities') > 0").run(f)
        reindex.add(`fact:${f}`)
      }
    }
    // a removal waiting to be sent that names it by its ends (one of an older Memory): Core takes out a relation whose end says
    // erased words itself (core Relation.strip), so nothing of it is kept here (96a 1)
    if (this.has("core_relation_gone"))
      for (const r of this.db.query("SELECT src, rel, dst FROM core_relation_gone").all()) if (goes(r.src) || goes(r.dst) || [r.src, r.dst].some((x) => [...tokens(x)].some((t) => goes(t)))) this.db.query("DELETE FROM core_relation_gone WHERE src = ? AND rel = ? AND dst = ?").run(r.src, r.rel, r.dst)
    // every proposal, as the facts filed under its own entities stand: it keeps a name one of them still says itself
    for (const row of this.db.query("SELECT n, keep, merge, names FROM alias_proposals").all()) {
      const was = JSON.parse(row.names || "[]")
      const kept = was.filter((name) => !(goes(name) && ![row.keep, row.merge].some((id) => factsOf(id).some((f) => says(f, name)))))
      if (kept.length === was.length) continue
      if (kept.length < 2) this.db.query("DELETE FROM alias_proposals WHERE n = ?").run(row.n)
      else this.db.query("UPDATE alias_proposals SET names = ? WHERE n = ?").run(JSON.stringify(kept), row.n)
    }
    if (!reindex.size) return (this.aliasCache = null), undefined
    const facts = new Set()
    for (const id of reindex)
      if (id.startsWith("fact:")) facts.add(id.slice(5))
      else for (const f of factsOf(id)) if (f !== factID) facts.add(f)
    for (const f of facts) {
      const other = this.fact(f)
      if (other) this.reindex(other)
    }
    this.aliasCache = null
  }

  /**
   * Entities an older Memory filed under an id made of their name (e_<name>): each moved under an opaque id once, at open, so no
   * name goes to Core inside an id (95a 1). Their relations move with them (96a 5): Core's copy under the old id is revoked by
   * Core's own id and the relation is proposed again under the new one, on the same evidence, through its lifecycle.
   */
  opaqueEntities() {
    // written only when there is something to do: a file opened by two processes at once is not written by both (no lock taken)
    const legacy = this.has("core_relation_gone") && !!this.db.query("SELECT 1 FROM core_relation_gone LIMIT 1").get()
    if (!legacy && this.get("entities:opaque")) return
    this.db.transaction(() => {
      // removals an older Memory queued by the words of their ends (one run since, too): queued by Core's ids of those ends, the
      // words dropped, at every open (97a 1)
      if (this.has("core_relation_gone") && this.has("core_relation_revoke")) {
        for (const r of this.db.query("SELECT src, rel, dst FROM core_relation_gone").all()) this.revokeInCore(null, r)
        this.db.query("DELETE FROM core_relation_gone").run()
      }
      if (this.get("entities:opaque")) return
      for (const { id, name } of this.db.query("SELECT id, name FROM entities").all()) if (!/^e_[0-9a-f]{16}$/.test(id)) this.moveEntity(id, name)
      this.set("entities:opaque", "1")
    })()
    this.aliasCache = null
  }

  /** A new entity id: opaque, never made of a name (95a 1: an id made of a name said it in Core's relations, past an erase). */
  entityID() {
    for (;;) {
      const id = `e_${randomBytes(8).toString("hex")}`
      if (!this.db.query("SELECT 1 FROM entities WHERE id = ?").get(id)) return id
    }
  }

  /** An entity under a new opaque id: every reference moved, its relations too (proposed again in Core under the new id). */
  moveEntity(id, name) {
    const fresh = this.entityID()
    this.db.query("INSERT INTO entities(id, name, kind, created_at) SELECT ?, ?, kind, created_at FROM entities WHERE id = ?").run(fresh, name, id)
    this.db.query("UPDATE entity_aliases SET entity_id = ? WHERE entity_id = ?").run(fresh, id)
    this.db.query("UPDATE OR IGNORE fact_entities SET entity_id = ? WHERE entity_id = ?").run(fresh, id)
    this.db.query("DELETE FROM fact_entities WHERE entity_id = ?").run(id)
    this.db.query("UPDATE edges SET src = ? WHERE src = ?").run(fresh, id)
    this.db.query("UPDATE edges SET dst = ? WHERE dst = ?").run(fresh, id)
    this.db.query("UPDATE alias_proposals SET keep = ? WHERE keep = ?").run(fresh, id)
    this.db.query("UPDATE alias_proposals SET merge = ? WHERE merge = ?").run(fresh, id)
    for (const l of this.db.query("SELECT n, src, rel, dst FROM links WHERE src = ?1 OR dst = ?1").all(`entity:${id}`)) {
      const src = l.src === `entity:${id}` ? `entity:${fresh}` : l.src, dst = l.dst === `entity:${id}` ? `entity:${fresh}` : l.dst
      // Core's copy under the old ends, recorded or not (a send whose answer was never written: 97a 4), revoked by its ids
      if (this.has("core_relation_revoke") && this.db.query("SELECT 1 FROM links WHERE n = ? AND claim IS NOT NULL").get(l.n)) {
        this.revokeInCore(l.n, { src: l.src, rel: l.rel, dst: l.dst })
        this.db.query("DELETE FROM core_relations WHERE n = ?").run(l.n)
      }
      this.db.query("UPDATE OR IGNORE links SET src = ?, dst = ? WHERE n = ?").run(src, dst, l.n)
      if (this.db.query("SELECT 1 FROM links WHERE n = ? AND src = ? AND dst = ?").get(l.n, src, dst)) {
        // proposed again in Core under its new ends (relation-sync replays a dirty relation it has no Core id for)
        if (this.has("core_relation_dirty") && this.db.query("SELECT 1 FROM links WHERE n = ? AND claim IS NOT NULL AND state IS NOT NULL").get(l.n))
          this.db.query("INSERT INTO core_relation_dirty(n, at, v) VALUES (?, ?, 1) ON CONFLICT(n) DO UPDATE SET at = excluded.at, v = core_relation_dirty.v + 1").run(l.n, Date.now())
      } else this.dropRelation(l.n) // the same relation under the new ends is there already
    }
    this.db.query("DELETE FROM entities WHERE id = ?").run(id)
    this.db.query("UPDATE log SET detail = NULL WHERE instr(COALESCE(detail, ''), ?) > 0").run(id)
    return fresh
  }

  /** An entity gone from every fact filed under it, with its names, proposals and relations (Core told). */
  dropEntity(id) {
    // Capture both directions before deleting the edge. Its other end may never
    // have been listed in fact_entities and the later fact erase cannot see it.
    const peers = this.db.query("SELECT dst AS id FROM edges WHERE src = ? UNION SELECT src FROM edges WHERE dst = ?").all(id, id)
    this.db.query("DELETE FROM alias_proposals WHERE keep = ? OR merge = ?").run(id, id)
    this.db.query("DELETE FROM fact_entities WHERE entity_id = ?").run(id)
    this.db.query("DELETE FROM edges WHERE src = ? OR dst = ?").run(id, id)
    this.db.query("DELETE FROM entity_aliases WHERE entity_id = ?").run(id)
    this.dropEntityRelations(id)
    this.db.query("DELETE FROM entities WHERE id = ?").run(id)
    this.db.query("UPDATE log SET detail = NULL WHERE instr(COALESCE(detail, ''), ?) > 0").run(id)
    this.dropUnused(peers.map((row) => row.id))
  }

  /** Core's ids of a relation of Memory's (core session/relation.ts relationID: of its ends, alone and with Memory as origin). */
  coreRelationIDs(src, rel, dst) {
    return [coreRelationID(src, rel, dst), coreRelationID(src, rel, dst, CORE_ORIGIN)]
  }
  /** Core's ids of the relations Memory keeps now (any not yet left): a revoke of one of them is not sent (97a 3). */
  keptRelationIDs() {
    // only an id Core gave back for a relation kept now, sent on its own pins: one merely of the same ends is no adoption (98a 3)
    return new Set(
      this.db
        .query("SELECT c.core_id FROM core_relations c JOIN links l ON l.n = c.n WHERE c.core_id IS NOT NULL AND l.claim IS NOT NULL AND l.state IN ('SUPPORTED', 'VERIFIED', 'ACTIVE') AND NOT EXISTS (SELECT 1 FROM core_relation_dirty d WHERE d.n = c.n)")
        .all()
        .map((r) => r.core_id),
    )
  }
  /** Queue the revoke in Core of relation n, as it was sent: by the id Core gave and the ids Core makes of its ends. */
  revokeInCore(n, ends = null) {
    const l = ends ?? this.db.query("SELECT src, rel, dst FROM links WHERE n = ?").get(n)
    const ids = new Set([...(l ? this.coreRelationIDs(l.src, l.rel, l.dst) : [])])
    const given = this.db.query("SELECT core_id FROM core_relations WHERE n = ? AND core_id IS NOT NULL").get(n)?.core_id
    if (given) ids.add(given)
    for (const id of ids) this.db.query("INSERT OR IGNORE INTO core_relation_revoke(core_id) VALUES (?)").run(id)
  }

  /** Relations with an entity at one end, gone (dropRelation: Core is told of what it was told). */
  dropEntityRelations(id) {
    for (const { n } of this.db.query("SELECT n FROM links WHERE src = ?1 OR dst = ?1").all(`entity:${id}`)) this.dropRelation(n)
  }

  forget(factID, { erase = false, revert = false, actor = "user", copies = true, allowedCopies = null, during = null, recompute = false, within = null } = {}) {
    // A tombstone made without the key would not match once the key is back (Claude review on #73, round 29): none is made.
    if (this.keyLost) throw Object.assign(new Error(this.pausedReason()), { code: "TOMBSTONE_KEY_MISSING" })
    const fact = this.fact(factID)
    if (!fact) return false
    if (revert) erase = false
    // Every source it stands on: its evidence, and what Core's withdrawals hold back of it now (core_holds). A hold put back later
    // would bring back words this forget or erase did not take (176a 4); each place once.
    const sources = [...new Map([...fact.evidence, ...this.heldOf(factID)].map((e) => [`${e.session_id} ${e.seq} ${e.quote ?? ""}`, e])).values()]
    // the withdrawals this forget queues come after this one: a summary read again waits on them (120a 2)
    const queuedFrom = this.db.query("SELECT COALESCE(MAX(n), 0) AS n FROM core_withdrawals").get().n
    const firstIn = (s) => Math.min(...sources.filter((e) => e.session_id === s && e.seq !== null && e.seq !== undefined).map((e) => e.seq))
    // The marks an erased fact leaves are matched by its slot and condition, in plain words: one that holds its value is left out.
    // Erased: the slot and condition are kept as keyed hashes (mark), never in plain words, whatever they name (76a 2: an erased
    // "preference.cats" stayed in tombstones and forgotten); matched the same way (tombstoned, emptiedAfter, wasForgotten).
    const held = erase ? [...valuesIn(fact.text)] : [], plain = (t) => (!t ? (t ?? null) : erase ? this.mark(t) : held.some((v) => holdsValue(t, v)) ? null : t)
    // The value goes with its copies: the same words kept as history of the same slot or replacement chain (a value said
    // earlier but read later, a split, a lapsed one), erased or taken back with it (Claude review on #73, round 15: an erased
    // city stayed as "~~用户住在柏林~~" on the card; round 16: taken back, its February copy became the current value).
    // one plan for what goes and how far each goes in Core (goesWithAll): a reading that goes along takes nothing wider than it
    const plan = copies ? this.goesWithAll([fact]) : { goes: [], places: [], within: new Map() }
    // A reading that goes along (`within`: not asked for, found standing on what the asked memories take) has, where it is covered,
    // nothing of its own to do: what covers the place withdraws it, marks it and clears it. Each effect below that a source has
    // (a withdrawal, a forgotten mark, echoes, the turn's mark, concepts, names) is for its own places only (238a-240a: each one
    // done for a covered place took or hid more than the review showed: a clause, an echo, a reply indexed later, a name, a fork's
    // concepts, a fact read again from a kept clause).
    const covered = (e) => this.coveredWithin(within, e, fact)
    const own = sources.filter((e) => !covered(e))
    const twins = plan.goes.filter((f) => (!allowedCopies || allowedCopies.has(f.id)) && (!this.endedByUser(f) || erase))
    // Every fact it took, the one asked for first: said back to the user (round 30).
    const taken = [{ id: factID, text: fact.text }, ...twins.map((t) => ({ id: t.id, text: t.text }))]
    this.db.transaction(() => {
      for (const twin of twins) this.forget(twin.id, { erase, revert, actor, copies: false, during, within: plan.within?.get(twin.id) ?? null })
      // The tombstone: by the hash of its words, so an erase keeps none of them. The first one keyed holds the key to this
      // database from now on (its fingerprint: tombstoneKeyState).
      if (!this.db.query("SELECT 1 FROM meta WHERE key = 'tombstone_key'").get())
        this.db.query("INSERT INTO meta(key, value) VALUES ('tombstone_key', ?)").run(fingerprint(this.secret))
      if (!recompute) this.db
        .query("INSERT INTO tombstones(slot, section, scope, condition, key, at, fact_id, empties, gist, session_id, seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
        .run(plain(fact.slot), fact.section, erase ? this.mark(fact.scope ?? "global") : (fact.scope ?? "global"), plain(fact.condition), this.valueKey(fact.text), now(), erase ? null : factID, !revert && ["active", "disputed"].includes(fact.status) ? 1 : 0, revert ? null : this.gistKey(fact.text), during?.session ?? null, during?.seq ?? null)
      if (fact.promoted_by) this.db.query("UPDATE facts SET promoted_by = NULL WHERE id = ?").run(factID)
      const echo = JSON.stringify(shingles(echoText(fact.text)))
      // a reading taken back to be read again (recompute) leaves no mark of its own on the turns: the words that stay there must
      // be read back (77a 3); what the user took back is marked by its own fact
      if (!recompute)
      for (const e of own)
        // Each mark knows its fact and whether it was erased: two facts of one turn are told apart (Claude review, round 5).
        // And the clauses that went (`clauses`): what is read again from that message is forgotten by the clauses it quotes, never
        // by how alike its words are (241a 1: "I bought a red car" erased hid "I bought a red cat" said beside it)
        this.db
          .query("INSERT INTO forgotten(session_id, seq, slot, shingles, at, fact_shingles, fact_id, erased, places, clauses) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
          .run(e.session_id, e.seq ?? null, plain(fact.slot), JSON.stringify(shingles(`${e.quote} ${fact.text}`)), Math.min(now(), this.askedAt ?? Infinity), echo, factID, erase ? 1 : 0, null, this.clausesGone(fact, e))
      // The turn that asked for the forget: the assistant's replies after it confirm the forget by naming what went ("Done —
      // Wren-V15's output folder (meadow3-out) is forgotten"), and conversation search served that back as what is remembered
      // (F-1 soak, 2026-12-11). They are hidden (or erased) as the source turn's echoes are. A value fact is matched by its
      // exact value only, as a whole token (keyed hashes, no words kept: valueMark), never by similarity or the slot's words:
      // "forget X, it is Y now" is common, and the reply right after names Y (review of 06b3599: meadow4-out, 0.68 and "off"
      // were hidden for meadow3-out, 0.681 and "on"). The mark has no slot and no words of the user's, so the new value said
      // in that turn is still read (wasForgotten matches neither).
      // A reading taken back to be read again (recompute) is no fact the user named: it marks no request turn and takes no
      // assistant passage with it, which could say only what stays (78a 3, 5); the fact the user took back does both.
      // a reading that goes along was not asked for in that turn: it marks none (240a 1)
      const asked = !recompute && !within && during?.session && during.seq !== null && during.seq !== undefined ? during : null
      const mark = this.valueMark(fact) ?? shingles(echoText(fact.text))
      if (asked)
        this.db
          .query("INSERT INTO forgotten(session_id, seq, slot, shingles, at, fact_shingles, fact_id, erased) VALUES (?, ?, NULL, '[]', ?, ?, ?, ?)")
          .run(asked.session, asked.seq, Math.min(now(), this.askedAt ?? Infinity), JSON.stringify(mark), factID, erase ? 1 : 0)
      // The assistant's passages right after a turn it came from that repeat the fact ("好的，记住了：你住在 …") go or are hidden
      // with that turn (Claude review on #73, round 3), those passages only (round 4: the whole reply went, and was marked
      // erased for good, for sharing three character pairs with the user's message).
      // A reading that goes along (`within`) was not asked for: no assistant passage goes for it where it is covered, nor in the
      // turn that asked (239a 1: "You painted the red car green" went with a reading that stood on "red car" only)
      const echoes = recompute ? [] : [
        ...own.filter((e) => e.seq !== null && e.seq !== undefined).flatMap((e) => this.echoes(e.session_id, e.seq, fact.text)),
        ...(asked ? this.echoes(asked.session, asked.seq, null, { says: (text) => this.markSays(text, mark) }) : []),
      ]
      if (erase) {
        // The user's words it came from go from the cold layer too: an erased fact must not come back as a passage.
        for (const e of sources)
          if (e.seq !== null && e.seq !== undefined) {
            // queued first: it keeps when and as whom the message was said (heardOf, from the passages about to go), by which its
            // copies in forks are found once Core no longer holds it (81a 2)
            const sent = this.queued(() => this.withdrawEvidence(fact, e, "erase", within))
            this.db.query("DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE session_id = ? AND seq = ?)").run(e.session_id, e.seq)
            this.db.query("DELETE FROM chunks WHERE session_id = ? AND seq = ?").run(e.session_id, e.seq)
            // a reading that goes along, covered there: the turn is marked by what covers it (its own withdrawal), never for good here
            if (!covered(e)) this.markTurn("erased_turns", e.session_id, e.seq, sent)
            // a conversation's concepts go for a place of its own, never for one what covers it clears (240a 3)
            if (!covered(e)) this.dropConcepts(e.session_id)
            this.dropPins(e.session_id, e.seq)
          }
        for (const c of echoes) {
          this.queueWithdrawal(c.session_id, c.seq, "passage", "erase", c.part, this.db.query("SELECT text FROM chunks WHERE id = ?").get(c.id)?.text)
          this.db.query("DELETE FROM chunks_fts WHERE rowid = ?").run(c.id)
          this.db.query("DELETE FROM chunks WHERE id = ?").run(c.id)
          this.db.query("INSERT OR IGNORE INTO erased_passages(session_id, seq, part) VALUES (?, ?, ?)").run(c.session_id, c.seq, c.part)
          this.dropPins(c.session_id, c.seq)
        }
        // The summaries of the conversations it came from may say it too: they go, and are not written back (Codex on #73).
        for (const sessionID of new Set(sources.map((e) => e.session_id))) this.summaryGoes(sessionID, actor, recompute, { seq: firstIn(sessionID), after: queuedFrom })
        // The names it says go off the entities it is filed under, as every erase of names does (eraseNames: one decision): an alias
        // another memory's own words elsewhere still say stays; one only these words said goes, from aliases, proposals, the
        // other facts' entities and the index (177a 1: "Atlas is also called kestrel-48731" erased, the alias stayed).
        if (!recompute) {
          // the messages it changes are its own places: a covered one is changed by what covers it, which judges its names there;
          // what other memories quote of it beside the covered words still holds a name (240a 2)
          const said = [fact.text, ...sources.map((e) => String(e.quote ?? ""))]
          this.eraseNames(factID, (name) => said.some((t) => namesIn(t, String(name), { exact: true })), null, { erasedAt: new Set(own.map((e) => `${e.session_id} ${e.seq}`)) })
        }
        // An erase the user asked for takes the value away; it does not bring back the one it had replaced (Claude review on
        // #73, round 6: erasing "Munich" made the old address "Berlin" current again). A deleted session still reopens it.
        this.erase(factID, actor, { reopen: actor !== "user", sameText: false })
      } else {
        if (revert) {
          // A mistake undone: the value before it holds again (what release does for a deleted session).
          this.release(factID, actor, { sameText: false })
          this.update(factID, { status: "retracted" }, actor, "retract")
        } else {
          // Forgotten: ended now, in force or not, and nothing before it reopened.
          const held = ["active", "disputed", "candidate"].includes(fact.status)
          this.update(factID, { status: "forgotten", ...(held && fact.status !== "candidate" ? { valid_to: now() } : {}) }, actor, "forget")
        }
        // "Forget" hides where it came from too (Claude review on #73, round 2: the turn kept answering conversation search and
        // the summary still said it). Taken back, not erased: the turns stay, marked, and the summary goes as forgetEpisode does.
        for (const e of sources)
          if (e.seq !== null && e.seq !== undefined) {
            const sent = this.queued(() => this.withdrawEvidence(fact, e, revert ? "retract" : "forget", within))
            if (!recompute && !covered(e)) this.markTurn("retracted_turns", e.session_id, e.seq, sent, factID)
          }
        for (const c of echoes) {
          this.db.query("INSERT OR IGNORE INTO retracted_chunks(chunk_id, fact_id) VALUES (?, ?)").run(c.id, factID)
          this.queueWithdrawal(c.session_id, c.seq, "passage", revert ? "retract" : "forget", c.part, this.db.query("SELECT text FROM chunks WHERE id = ?").get(c.id)?.text)
        }
        // Its pins stop backing it; the pins themselves stay valid addresses of what Core still holds.
        this.db.query("DELETE FROM pin_refs WHERE owner = ?").run(`fact:${factID}`)
        for (const sessionID of new Set(sources.map((e) => e.session_id))) this.summaryGoes(sessionID, actor, recompute, { seq: firstIn(sessionID), after: queuedFrom })
      }
      if (this.has("affect")) {
        this.db
          .query("UPDATE affect SET status = ?, retracted_at = ?, retraction_reason = ?, updated_at = ? WHERE fact_id = ? AND status NOT IN ('retracted', 'forgotten')")
          .run(revert ? "retracted" : "forgotten", now(), revert ? "fact_reverted" : "fact_forgotten", now(), factID)
      }
      this.invalidateReflectionsForSource(factID, revert ? "fact_reverted" : "fact_forgotten", actor)
      if (this.has("thread_events")) {
        const tids = this.db.query("SELECT DISTINCT thread_id FROM thread_events WHERE fact_id = ?").all(factID).map((r) => r.thread_id)
        if (tids.length) {
          this.db
            .query("UPDATE thread_events SET status = ? WHERE fact_id = ?")
            .run(revert ? "retracted" : "forgotten", factID)
          for (const tid of tids) this.recomputeThread(tid, actor)
        }
      }
    })()
    if (erase && copies) this.scrub()
    try { this.flushTakenBack() } catch { /* read as it stands until a later writer keeps it (namesTakenBack) */ }
    return taken
  }

  /**
   * The user forgot these words here after `at` (a tombstone): what an older conversation read late says with them is not
   * written again. Matched by slot (or, with none, section), scope, condition and the words' hash.
   */
  /** A value as a tombstone keeps it: a keyed hash of its words (this install's secret), never the words. */
  valueKey(text) {
    return createHmac("sha256", this.secret).update(textKey(text)).digest("hex")
  }

  /**
   * What a forget-request mark matches a value fact by: keyed hashes (this install's secret; an erase keeps no words) of the
   * value as written and of its number or ID token ("325 秒" → also "325", for a reply in the other language), each with its
   * length. null for a fact that is not a value.
   */
  valueMark(fact) {
    const value = fact.slot?.startsWith("value.") && fact.text.includes("：") ? fact.text.slice(fact.text.indexOf("：") + 1).trim() : ""
    if (!value) return null
    // With its length and whether each edge is CJK (e: 1 start, 2 end), so only windows that could be it are hashed.
    const key = (f, unit = null) => ({ h: createHmac("sha256", this.secret).update(`forgot:${f}`).digest("hex"), n: f.length,
      e: (CJK_EDGE.test(f[0]) ? 1 : 0) | (CJK_EDGE.test(f[f.length - 1]) ? 2 : 0), ...(unit ? { unit } : {}) })
    const whole = value.toLowerCase()
    const keys = [key(whole)]
    if (/\s/.test(whole)) keys.push(key(whole.replace(/\s+/g, "")))
    // The number or ID token, for a reply in the other language ("325 seconds" for 325 秒). The script of the unit word after it
    // is kept (not the word): the same unit would have matched the whole value, so a token followed by another unit of that
    // script is another value (re-review G2: 325 毫秒 after 325 秒, 48 kbps after 48 kHz).
    const parts = whole.split(/\s+/)
    const at = parts.map((w, i) => [w, i]).filter(([w]) => /\d/.test(w)).sort((a, b) => b[0].length - a[0].length)[0]
    if (at && at[0].length >= 2 && at[0] !== whole) {
      const next = parts[at[1] + 1] ?? ""
      keys.push(key(at[0], CJK_EDGE.test(next[0] ?? "") ? "cjk" : /^[a-z]/.test(next) ? "latin" : null))
    }
    return { keys }
  }

  /**
   * Where a value mark's value stands in a text as a whole token: [start, end] spans. An ASCII letter or digit at the value's
   * edge needs no letter, digit, "_" or "-" beside it, and no ".5"/",5" after it (0.68 is not in 0.681, 8080 not in 18080, v2
   * not in v2.1); a CJK edge has no word boundary to check.
   */
  valueSpans(text, mark) {
    const raw = String(text ?? "")
    // One text's window hashes, per length, are made once and shared by every mark asked about it (re-review G3: twenty
    // marks of one forget on a 32 KB reply hashed it twenty times inside addTurn's transaction).
    if (this.spanCache?.text !== raw) {
      const low = raw.toLowerCase().length === raw.length ? raw.toLowerCase() : raw
      // A CJK edge has no spaces to tell words by: it must fall on a word break (ICU), or 宋体 is found in 仿宋体 and 蓝 in 深蓝
      // (re-review G1).
      this.spanCache = { text: raw, low, breaks: null, byLength: new Map() }
    }
    const cache = this.spanCache
    const { low, byLength } = cache
    const isBreak = (i) => {
      if (!cache.breaks) {
        cache.breaks = new Set([0, low.length])
        for (const part of WORD_BREAKS.segment(low)) cache.breaks.add(part.index).add(part.index + part.segment.length)
      }
      return cache.breaks.has(i)
    }
    const windows = (n, e) => {
      const id = `${n}:${e}`
      if (byLength.has(id)) return byLength.get(id)
      const out = new Map()
      for (let i = 0; i + n <= low.length; i++) {
        // (A key written before e was kept, by 9fc2b78, has none: every window is tried.)
        if (e !== undefined && (CJK_EDGE.test(low[i]) !== !!(e & 1) || CJK_EDGE.test(low[i + n - 1]) !== !!(e & 2))) continue
        const f = low.slice(i, i + n)
        if (/^[a-z0-9]/.test(f) && /[a-z0-9_-]/.test(low[i - 1] ?? "")) continue
        if (/[a-z0-9]$/.test(f) && (/[a-z0-9_-]/.test(low[i + n] ?? "") || /^[.,]\d/.test(low.slice(i + n, i + n + 2)))) continue
        if (CJK_EDGE.test(f[0]) && !isBreak(i)) continue
        if (CJK_EDGE.test(f[n - 1]) && !isBreak(i + n)) continue
        const h = createHmac("sha256", this.secret).update(`forgot:${f}`).digest("hex")
        if (out.has(h)) out.get(h).push(i)
        else out.set(h, [i])
      }
      byLength.set(id, out)
      return out
    }
    const spans = []
    for (const { h, n, e, unit } of mark?.keys ?? [])
      for (const i of windows(n, e).get(h) ?? []) {
        const after = low.slice(i + n).replace(/^\s+/, "")[0] ?? ""
        if (unit === "cjk" && CJK_EDGE.test(after)) continue
        if (unit === "latin" && /[a-z]/.test(after)) continue
        spans.push([i, i + n])
      }
    return spans.sort((a, b) => a[0] - b[0]).filter((sp, k, all) => !all.some((o, j) => j !== k && o[0] <= sp[0] && o[1] >= sp[1] && (o[1] - o[0]) > (sp[1] - sp[0])))
  }

  /** Whether a text says what a forgotten-mark holds: a value mark by its exact value, older marks (pairs) by similarity. */
  markSays(text, mark) {
    return Array.isArray(mark) ? restates(text, mark) : this.valueSpans(text, mark).length > 0
  }

  /** The keyed hash of a value's gist, or null when it has none. */
  gistKey(text) {
    const g = gist(text)
    return g ? createHmac("sha256", this.secret).update(`gist:${g}`).digest("hex") : null
  }

  /** Tombstones made before round 31 get their gist from the forgotten fact, while its row is still there. */
  fillGists() {
    if (this.keyLost || this.db.query("PRAGMA query_only").get()?.query_only) return
    for (const row of this.db.query("SELECT t.n, f.text FROM tombstones t JOIN facts f ON f.id = t.fact_id WHERE t.gist IS NULL AND f.status = 'forgotten'").all())
      this.db.query("UPDATE tombstones SET gist = ? WHERE n = ?").run(this.gistKey(row.text), row.n)
  }

  /** A slot or condition as an erase keeps it: a keyed hash, so the words are not kept and the same words still match. */
  mark(text) {
    return text ? `k:${createHmac("sha256", this.secret).update(`mark:${text}`).digest("hex").slice(0, 32)}` : null
  }

  tombstoned(fact, at) {
    const scope = fact.scope ?? "global"
    const where = "scope IN (?, ?) AND (condition IS ? OR condition IS ?) AND (slot IN (?, ?) OR (slot IS NULL AND ? IS NULL AND section = ?)) AND at > ?"
    const args = [scope, this.keyLost ? null : this.mark(scope), fact.condition ?? null, this.keyLost ? null : this.mark(fact.condition), fact.slot ?? null, this.keyLost ? null : this.mark(fact.slot), fact.slot ?? null, fact.section, at]
    if (this.db.query(`SELECT 1 FROM tombstones WHERE key IN (?, ?) AND ${where} LIMIT 1`).get(this.valueKey(fact.text), bareKey(fact.text), ...args)) return true
    // Without the key a keyed tombstone cannot be told: anything of its slot or section said before it is taken as forgotten
    // (the engine reads nothing meanwhile: round 28; this is for any other caller).
    if (this.keyLost && this.db.query(`SELECT 1 FROM tombstones WHERE ${where} LIMIT 1`).get(...args)) return true
    // Reworded: a forgotten fact (not erased: its words are still here to compare with) said in other words by a conversation
    // from before the forget: the same gist (the same words but for the way of liking), never across slots, sections,
    // projects or conditions (Claude review on #73, round 27: "用户偏好美式咖啡" brought back a forgotten "用户喜欢喝美式咖啡").
    // Pairs of characters were too loose: "用工具1写代码" and "用工具5写代码" share most of theirs.
    // Matched on the gist's keyed hash kept in the tombstone (round 31), not the fact's row, which may be gone.
    const mine = this.gistKey(fact.text)
    if (!mine) return false
    return !!this.db.query(`SELECT 1 FROM tombstones WHERE gist = ? AND ${where} LIMIT 1`).get(mine, ...args)
  }

  /** The first time after `at` the user emptied a slot by forgetting its value: {at, fact_id} or null. */
  emptiedAfter(slot, scope, condition, at, { session = null, seqs = [] } = {}) {
    // A forget that answered the very turn a value was said in (`session`, one of `seqs`) did not empty the slot for it.
    return this.db
      .query(`SELECT at, fact_id FROM tombstones WHERE slot IN (?, ?) AND scope IN (?, ?) AND (condition IS ? OR condition IS ?) AND empties = 1 AND at > ?
        AND NOT (session_id IS ? AND session_id IS NOT NULL AND seq IN (${seqs.map(() => "?").join(",") || "-1"})) ORDER BY at LIMIT 1`)
      .get(slot, this.keyLost ? null : this.mark(slot), scope ?? "global", this.keyLost ? null : this.mark(scope ?? "global"), condition ?? null, this.keyLost ? null : this.mark(condition), at, session, ...seqs) ?? null
  }

  /** The same words as a fact, kept as other facts of its slot or its replacement chain (same scope and condition). */
  copiesOf(fact) {
    const near = fact.slot
      ? this.db.query("SELECT * FROM facts WHERE slot = ? AND scope = ? AND condition IS ? AND id != ?").all(fact.slot, fact.scope ?? "global", fact.condition ?? null, fact.id).map(parse)
      : [
          ...this.chainFrom(fact.id),
          ...this.db.query("SELECT * FROM facts WHERE slot IS NULL AND section = ? AND scope = ? AND condition IS ? AND id != ?").all(fact.section, fact.scope ?? "global", fact.condition ?? null, fact.id).map(parse),
        ]
    // Without a slot, the same thing in other words is a copy too when it is history (superseded, expired), by the rule a later
    // read is held to (gist: round 29). One still in force goes only in the very same words: liking and using are told apart
    // by no rule of words, and the user may still hold it (Claude review on #73, round 30: forgetting "User likes Java" took
    // "User uses Java" without a word).
    const mine = fact.slot ? null : gist(fact.text)
    // the very same words: case, words and their spacing as written (a run of spaces one, a last stop aside); "redwine" is not
    // "red wine", nor "turkey" "Turkey" (183a 3). History keeps its own rule: superseded or expired, the same gist
    const words = (t) => quoteKey(t).key.replace(/[\s.。!！?？;；,，]+$/u, "")
    const same = (f) => words(f.text) === words(fact.text) || (!!mine && ["superseded", "expired"].includes(f.status) && gist(f.text) === mine)
    const seen = new Set()
    // each candidate looked at is the plan's work (255a 1)
    return [...near.filter((f) => (this.step(String(f.text ?? "").length), same(f))), ...this.alike(fact)].filter((f) => f.id !== fact.id && !seen.has(f.id) && seen.add(f.id))
  }

  /**
   * Facts kept from the very words this one stands on, saying the same exact value (a host, a port, a version): one sentence
   * of the user's read more than once (kept at their word, read again by the extraction, and again in a fork), under another
   * slot or wording. Once the words are taken back none of them stands (2026-12-13: a forgotten host stayed in the profile
   * every request carries, from the second reading). Without an exact value nothing here tells two facts of one sentence apart.
   */
  alike(fact) {
    const values = valuesIn(fact.text)
    let places = null
    return this.sameWords(fact).filter((f) => {
      const held = [...valuesIn(f.text)]
      if (!(held.length > 0 && held.every((v) => values.has(v)))) return false
      // a reading of the value that stands on words of its own as well (another message, another clause) is not a copy (181a 2)
      places ??= this.withdrawnBy(fact)
      const all = [...(f.evidence ?? []), ...this.heldOf(f.id)]
      return all.length > 0 && all.every((e) => this.coveredBy(places, e, f))
    })
  }

  /**
   * What taking back this fact's words takes, place by place: { session, seq, heard, whole, pieces }, where `pieces` are the keys
   * (quoteKey) of the stretches withdrawn there, each quote widened to the clauses it lies in, as delivery widens it (withdraw.mjs
   * quoted), found in the message as Core holds it (`this.coreSaid`, given by the host that has Core's file; else the turn as Memory
   * holds it). `whole`: the message goes: a quote not found there is not placed by delivery either, which takes the whole message
   * (194a 2: the review said the quote's clause alone went, and listed as kept a reading the whole message took).
   */
  withdrawnBy(fact, within = null) {
    const out = []
    for (const e of [...(fact.evidence ?? []), ...this.heldOf(fact.id)]) {
      this.step()
      if (e.seq === null || e.seq === undefined) continue
      const heard = this.heardOf(e.session_id, e.seq)
      const ways = this.withdrawalsOf(fact, e, within)
      if (e.quote && !ways.length) continue // covered by what goes already (238a 1): no place of its own
      if (!e.quote || ways.some((w) => w.scope === "turn")) { out.push(...this.planWhole(e.session_id, e.seq, heard)); continue }
      out.push(...this.planQuote(e.session_id, e.seq, heard, ways.map((w) => this.keyIn(w.text).key).filter(Boolean)))
    }
    return out
  }

  /**
   * Where a quote's words go, target by target, as delivery takes them (withdraw.mjs deliver; 197a 1): one planner for every erase
   * reviewed, a memory's or a recent statement's. The message as Core holds it decides; Memory's own reading of it is only for a
   * host without Core's file. Core holding the message: the quote's clauses in it (whole where it is not found there), and each
   * fork copy that no longer holds them whole. Core not holding it: each copy it still holds, the quote found in it by its own
   * words, or the copy whole; with no copy, the quote's clauses are what is known. What cannot be read refuses a review (planStrict).
   */
  planQuote(session, seq, heard, keys) {
    this.readersReady()
    let said = null
    if (this.coreSaid) {
      try { said = this.coreSaid(session, seq) ?? null } catch (error) {
        if (this.planStrict) throw unplannable(error?.message ?? String(error))
        said = undefined
      }
    }
    if (said === null) {
      const own = this.copiesOwn(session, seq, keys)
      return own.length ? own : [{ session, seq, heard, whole: false, pieces: keys }]
    }
    const texts = typeof said === "string" ? [said] : this.db.query("SELECT text FROM chunks WHERE session_id = ? AND seq = ? ORDER BY part").all(session, seq).map((r) => r.text)
    if (!texts.length) return [{ session, seq, heard, whole: false, pieces: keys }]
    const pieces = []
    const stretches = [] // each stretch as delivery sends it: its words and where in the message
    let unplaced = false
    for (const k of keys) {
      let hit = false
      for (const t of texts)
        for (const st of this.stretchesIn(t, k) ?? []) {
          const piece = this.pieceKey(t, st.from, st.to)
          // no work left to key it: the quote is not placed, the message whole (253a 1)
          if (piece === null) continue
          hit = true
          pieces.push(piece)
          stretches.push({ text: t, ...st })
        }
      if (!hit) unplaced = true
    }
    // a quote not found in the message Core holds: the message goes whole, planned as every whole message is, its copies with it (200a 1)
    if (unplaced) return this.planWhole(session, seq, heard)
    return [{ session, seq, heard, whole: false, pieces }, ...this.copiesWhole(session, seq, stretches)]
  }

  /**
   * What a review binds of a message going whole: what Core holds of it now, and of each copy Core takes whole with it (200a 1).
   * Changed or added before the confirmation, the plan is another one and is reviewed again. Null for a place that is not whole.
   */
  wholeState(p) {
    if (!p.whole) return null
    const digest = (t) => (typeof t === "string" ? this.textSha(t) : "-")
    return [digest(this.copyText(p.session, p.seq)), ...(p.copyState ?? [])]
  }

  /**
   * What erasing a recent statement (not yet a memory) takes, as forgetWorking queues it: the statement as one quote of its message,
   * planned target by target (planQuote), and the readings that stand on nothing else (standsOn). 197a 2.
   */
  workingPlan(row) {
    const key = this.keyIn(String(row.text ?? "")).key
    const heard = this.heardOf(row.session, row.seq)
    const places = key ? this.planQuote(row.session, row.seq, heard, [key]) : [{ session: row.session, seq: row.seq, heard, whole: true, pieces: [] }]
    const as = { id: String(row.id ?? `working:${row.session}:${row.seq}`), text: String(row.text ?? ""), evidence: [{ session_id: row.session, seq: row.seq, quote: row.text, at: row.at }] }
    return { places, standing: this.standsOn(as, places) }
  }

  /**
   * The turn in which the user asked Memory to erase something: an instruction to Memory, never read for memories from the first
   * review on (permittedTurns), confirmed or not. Before this it was marked only once the erase was confirmed, and a reading the
   * extraction wrote meanwhile from the request named what was being erased (the 5.198 run: "do not mention the user's minivan").
   */
  markRequestTurn(turn, review = null) {
    if (!turn?.session || !Number.isInteger(turn.seq)) return
    this.db.transaction(() => {
      this.set(`request_turn:${turn.session} ${turn.seq}`, "1")
      // a review's mark: kept with it until Core holds the review's answer; that answer lost, the user is told the turn is set apart
      // (untellForgets; 266a 2)
      if (review?.op) this.set(`review_op:${review.op}`, JSON.stringify({ owner: review.owner ?? null, session: review.session ?? null, turn }))
      // a reader of the conversation that admitted the turn before it was marked writes neither its results nor its cursor
      // (setProgress gen, as a re-read fences one: 199a 2)
      // with no cursor yet too: a summary rebuild reads generation 0 from no row (200a 3), as applyRereads makes one
      if (!this.progress(turn.session)) this.setProgress(turn.session, {})
      this.db.query("UPDATE progress SET gen = gen + 1 WHERE session_id = ?").run(turn.session)
    })()
  }
  isRequestTurn(session, seq) {
    return this.get(`request_turn:${session} ${seq}`) === "1"
  }
  /**
   * What goes with these memories, to a fixed point (198a 1): their copies and history (copiesOf), the `seed` readings, and every
   * reading whose evidence all lies in what is taken back, counting the withdrawals of each reading that goes in turn (a copy of
   * the memory in another conversation takes words of its own there: what stands on those goes too). `places`: withdrawals besides
   * the memories' own (a recent statement's). `request`: readings read from the request itself (readingsFromRequest): they go from
   * Memory alone, nothing of the user's taken back for them (`dropped`). Returns { goes, places, dropped }.
   */
  goesWithAll(facts, { places: extra = [], request = [], checkCount } = {}) {
    const chosen = new Set(facts.map((f) => f.id))
    const out = new Map()
    const places = [...extra]
    // what each reading that goes along was found covered by: the places that stood before any of its own were added (237a 1: a
    // copy's own whole-message plan made its quote "covered", and it was queued as the quote). Only for a reading that stands on
    // what goes; a copy, and a memory chosen, go by their own quotes.
    const within = new Map()
    let next = []
    const add = (c, by = null) => {
      if (!c || chosen.has(c.id) || out.has(c.id)) return
      checkCount?.(out.size + 1)
      out.set(c.id, c)
      if (by) within.set(c.id, by)
      next.push(c)
    }
    const dropped = new Set()
    for (const c of request) {
      if (chosen.has(c.id) || out.has(c.id)) continue
      checkCount?.(out.size + 1)
      out.set(c.id, c)
      dropped.add(c.id)
    }
    // at least once: a recent statement's withdrawals (`extra`) take what stands on them with no memory chosen (197a 2)
    let frontier = [...facts]
    do {
      for (const row of frontier) {
        this.step()
        // the whole memory, its evidence with it (copiesOf gives bare rows: with no evidence, nothing of a copy was planned)
        const f = row.evidence ? row : (this.fact(row.id) ?? row)
        // a reading that goes along, its words where what goes already takes them, takes nothing wider there (withdrawalsOf `within`)
        places.push(...this.withdrawnBy(f, within.get(f.id) ?? null))
        for (const c of this.copiesOf(f)) {
          // A twin may already be covered by this very body. Do not
          // independently dispatch its wider, instruction-bearing quote.
          const twin = c.evidence ? c : this.fact(c.id)
          const anchored = twin?.extractor && [...(twin.evidence ?? []), ...this.heldOf(c.id)]
            .some((e) => this.withdrawalQuote(twin, e, { coverage: true }) !== String(e.quote ?? ""))
          add(c, anchored && this.coveredAll(places, twin) ? [...places] : null)
        }
      }
      const before = [...places]
      for (const c of this.standsOn({ id: "" }, places)) add(c, before)
      frontier = next
      next = []
    } while (frontier.length)
    return { goes: [...out.values()], places, dropped, within }
  }

  /**
   * The readings the extraction wrote from the message that asks for an erase (its source_message_id), before that turn was marked:
   * an instruction to Memory read as a memory (the 5.198 run: "do not keep or mention the user's minivan"). By where they were read
   * from, never by their words (199a 3). What the user had Memory keep there themselves (memory_remember) is not among them.
   * `only`: those that stand on the request alone. `mixed`: those the user said elsewhere too (evidence, or evidence Core holds
   * back, in another message). Both go whole: what a reading says cannot be told from which of its sources says which part (201a 1:
   * "do not mention the vehicle; the user keeps bees", with "I keep bees" said elsewhere). A mixed one's other sources are read
   * again (rereadMixed), and what the user said there is read anew from their words (200a 2).
   */
  readingsFromRequest(messageID, turn) {
    if (!messageID) return { only: [], mixed: [] }
    const here = (e) => turn && e.session_id === turn.session && e.seq === turn.seq
    const only = [], mixed = []
    // by every place it stands on, by what the extraction added there: the message a reading was first read from, any evidence
    // row the extraction added at the request, and any such evidence Core holds back (202a 1); whoever made the reading first
    // (203a 2: a reading the user had kept, the request absorbed into it by the extraction), and whatever it stands as now, held
    // back whole by Core included (203a 1: forgotten until a withdrawal is restored, then back with the request's words)
    // what the extraction added there, by its own record (contributions, 204a 1); a row from before that record whose adder is
    // not known (by null) is taken as the extraction's, whoever made the reading (204a 1: an upgraded file)
    const made = this.db.query("SELECT actor FROM log WHERE fact_id = ? AND op = 'add' ORDER BY n LIMIT 1")
    const ids = new Set(this.db.query("SELECT id FROM facts WHERE source_message_id = ?").all(messageID).map((r) => r.id).filter((id) => made.get(id)?.actor === "extract"))
    if (turn?.session && Number.isInteger(turn.seq)) {
      for (const r of this.db.query("SELECT DISTINCT fact_id FROM contributions WHERE session_id = ? AND seq = ? AND by = 'extract'").all(turn.session, turn.seq)) ids.add(r.fact_id)
      for (const r of this.db.query("SELECT fact_id FROM evidence WHERE session_id = ? AND seq = ? AND (by IS NULL OR by = 'extract')").all(turn.session, turn.seq)) ids.add(r.fact_id)
      for (const r of this.db.query("SELECT fact_id, evidence FROM core_holds WHERE session_id = ?").all(turn.session))
        if (JSON.parse(r.evidence).some((e) => e.seq === turn.seq && (!e.by || e.by === "extract"))) ids.add(r.fact_id)
    }
    for (const id of ids) {
      const f = this.fact(id)
      if (!f || f.status === "erased") continue
      const elsewhere = [...(f.evidence ?? []), ...this.heldOf(f.id)].some((e) => e.seq !== null && e.seq !== undefined && !here(e))
      ;(elsewhere ? mixed : only).push(f)
    }
    return { only, mixed }
  }

  /**
   * A reading read from an erase request goes, from Memory alone, as one decision (204a 2): a mixed one's other sources are read
   * again (rereadMixed); the names only its own words gave go off the entities it shares (eraseNames: one kept where another
   * reading's own evidence away from the request says it); then the reading, its holds, pins and contributions.
   */
  eraseFromRequest(factID, turn, { mixed = false, words = "" } = {}) {
    const fact = this.fact(factID)
    if (!fact) return false
    this.db.transaction(() => {
      if (mixed) this.rereadMixed(fact, turn)
      // and the request's own words (`words`): a name the extraction took from there goes, whichever quote was kept (205a 3)
      const said = [fact.text, String(words ?? ""), ...[...(fact.evidence ?? []), ...this.heldOf(factID)].map((e) => String(e.quote ?? ""))]
      this.eraseNames(factID, (name) => said.some((t) => namesIn(t, String(name), { exact: true })), null, { erasedAt: new Set([`${turn?.session} ${turn?.seq}`]) })
      this.erase(factID, "user", { reopen: false, sameText: false })
    })()
    return true
  }

  /**
   * Before a mixed reading (readingsFromRequest) is erased: its sources outside the request are read again, the standing ones now,
   * the ones Core holds back once it gives them back, with no tombstone, so what the user said there comes back from their words.
   */
  rereadMixed(fact, turn) {
    const here = (e) => turn && e.session_id === turn.session && e.seq === turn.seq
    const standing = (fact.evidence ?? []).filter((e) => e.seq !== null && e.seq !== undefined && !here(e))
    const held = this.heldOf(fact.id).filter((e) => e.seq !== null && e.seq !== undefined && !here(e))
    this.rereadAt(standing.map((e) => ({ session: e.session_id, seq: e.seq })))
    if (held.length) this.rereadOnRestore(held.map((e) => ({ session_id: e.session_id, seq: e.seq })))
  }

  /**
   * Assistant messages an erased memory was handed to the model in (its id in a tool's result, or a recall: `places`): what the
   * model said there may say it in other words. Memory no longer reads them (permittedTurns): out of the cold index, and the
   * conversation's summary written anew without them (199a 3, the 5.198 run: a summary said "the assistant answered minivan").
   */
  markServed(places) {
    const top = this.db.query("SELECT COALESCE(MAX(n), 0) AS n FROM core_withdrawals").get().n
    for (const session of new Set(places.map((p) => p.session))) {
      for (const p of places.filter((x) => x.session === session)) {
        this.set(`served_erased:${p.session} ${p.seq}`, "1")
        // a reply is indexed as one turn under one of its messages: every message of it is served (server.mjs servedIn)
        const ids = this.db.query("SELECT id FROM chunks WHERE session_id = ? AND seq = ? AND role = 'assistant'").all(p.session, p.seq).map((r) => r.id)
        for (const id of ids) {
          this.db.query("DELETE FROM chunks_fts WHERE rowid = ?").run(id)
          this.db.query("DELETE FROM chunks WHERE id = ?").run(id)
        }
      }
      this.summaryGoes(session, "user", false, { after: top })
    }
  }
  isServedErased(session, seq) {
    return this.get(`served_erased:${session} ${seq}`) === "1"
  }
  /** Whether a message of a reply read as one turn (sessions.turns: after `from`, through `through`) was served one. */
  servedWithin(session, from, through) {
    const key = `served_erased:${session} `
    return this.db.query("SELECT key FROM meta WHERE key >= ? AND key < ?").all(key, `${key}\uffff`).some((r) => { const q = Number(r.key.slice(key.length)); return q > from && q <= through })
  }


  /** Under a review, Core's readers must be there when the host has Core's file: none is not "no message" nor "no fork" (198a 2). */
  readersReady() {
    if (this.planStrict && this.coreExpected && (!this.coreSaid || !this.forkCopies)) throw unplannable(this.coreReadersError ?? "Core's conversations could not be opened")
  }

  /**
   * A whole message taken back, target by target as delivery takes it (198a 3): Core holding it, that message, its fork copies with
   * it (Core carries a withdrawal of the whole message to them; samePlace follows them, here read as a review reads them); Core not
   * holding it, each copy it still holds, whole; with none, the message as Memory knows it.
   */
  planWhole(session, seq, heard) {
    this.readersReady()
    let said = null
    if (this.coreSaid) {
      try { said = this.coreSaid(session, seq) ?? null } catch (error) {
        if (this.planStrict) throw unplannable(error?.message ?? String(error))
        said = undefined
      }
    }
    if (said === null) {
      const copies = this.copiesKnown(session, seq).filter((c) => typeof this.copyText(c.session, c.seq) === "string")
      if (copies.length) return copies.map((c) => ({ session: c.session, seq: c.seq, heard: this.heardOf(c.session, c.seq), whole: true, pieces: [], copies: [] }))
    }
    const place = { session, seq, heard, whole: true, pieces: [] }
    // each copy Core takes whole with it, by which it is and what it says now: a copy added or changed is reviewed again (199a 4)
    if (this.planStrict && this.forkCopies) {
      const copies = this.copiesKnown(session, seq)
      place.copies = copies.map((c) => `${c.session} ${c.seq}`)
      place.copyState = copies.map((c) => { this.step(); const t = this.copyText(c.session, c.seq); return `${c.session} ${c.seq} ${typeof t === "string" ? this.textSha(t) : "-"}` }).sort()
    }
    return [place]
  }

  /** A copy's text as Core holds it; null when it holds none. Unreadable: refused in a review, none otherwise (197a 1). */
  copyText(session, seq) {
    try { return this.coreSaid?.(session, seq) ?? null } catch (error) {
      if (this.planStrict) throw unplannable(error?.message ?? String(error))
      return null
    }
  }

  /** Fork copies of a message as delivery reads them: [] where none is known. Where it cannot be told, an erase's review
   *  (planStrict) is refused, never told that no copy goes (196a 1); anything else reads none, as before. */
  copiesKnown(session, seq) {
    if (!this.forkCopies) return []
    let copies
    try { copies = this.forkCopies(session, seq) } catch (error) { if (this.planStrict) throw unplannable(error?.message ?? String(error)); return [] }
    if (copies?.unresolved) { if (this.planStrict) throw unplannable("which forks hold a copy of the message cannot be told"); return [] }
    return (copies ?? []).filter((c) => !(c.session === session && c.seq === seq))
  }

  /** Each fork copy of a message that is gone, with the quote placed in it as delivery does: by its own words, or whole (196a 1). */
  copiesOwn(session, seq, keys) {
    const out = []
    for (const c of this.copiesKnown(session, seq)) {
      this.step()
      const t = this.copyText(c.session, c.seq)
      if (typeof t !== "string") continue
      const found = keys.map((k) => this.stretchesIn(t, k) ?? [])
      // each place's key made once per plan (pieceKey; 253a 1); none left to make it, the copy whole
      const pieces = found.some((f) => !f.length) ? null : found.flat().map((st) => this.pieceKey(t, st.from, st.to))
      const whole = !pieces || pieces.includes(null)
      out.push({ session: c.session, seq: c.seq, heard: this.heardOf(c.session, c.seq), whole, pieces: whole ? [] : pieces, copies: [] })
    }
    return out
  }

  /**
   * The fork copies of a message that delivery's span will not find in them, each a place that goes whole (195a 2): Core places a
   * span in a copy by the very words at the same occurrence (core session/withdrawal.ts moved), and a copy that was changed so that
   * they are not there any more is withdrawn whole. Such a place is that copy alone (`copies: []`), never the message it copies.
   */
  copiesWhole(session, seq, stretches) {
    if (!stretches.length) return []
    const out = []
    for (const c of this.copiesKnown(session, seq)) {
      this.step()
      const said = this.copyText(c.session, c.seq)
      if (typeof said !== "string") continue
      const found = stretches.every(({ text, from, to }) => {
        this.step(to - from)
        if (said === text) return true
        const words = text.slice(from, to)
        let nth = 0
        // each pass over a message is the plan's work (252a 1): none left, the copy is taken as not holding them, and goes whole
        // a pass over each, found or not, and each place it stops at
        if (!this.spend(from + said.length)) return false
        for (let i = text.indexOf(words); i >= 0 && i < from; i = text.indexOf(words, i + 1)) if (!this.spend(words.length + OCCURRENCE)) return false; else nth++
        for (let i = said.indexOf(words); i >= 0; i = said.indexOf(words, i + 1), nth--) {
          if (!this.spend(words.length + OCCURRENCE)) return false
          if (nth === 0) return true
        }
        return false
      })
      if (!found) out.push({ session: c.session, seq: c.seq, heard: this.heardOf(c.session, c.seq), whole: true, pieces: [], copies: [] })
    }
    return out
  }

  /**
   * Whether (session, seq), said as `heard` ({type, at}, or null), is place `p` (withdrawnBy) or a fork's copy of it. Copies are
   * Core's to tell (`this.forkCopies(session, seq)`: withdraw.mjs copiesIn, given by the host that has Core's file); where it is
   * not given or cannot tell, a copy is a message of another conversation at the same seq, said as the same kind at the same
   * moment, as forks copy them (182a 5: two messages merely said at the same moment were taken for one).
   */
  samePlace(p, session, seq, heard) {
    if (p.session === session && p.seq === seq) return true
    if (p.session === session || p.seq !== seq) return false
    if (p.copies === undefined) {
      let c = null
      try { c = this.forkCopies?.(p.session, p.seq) ?? null } catch { c = null }
      p.copies = c && !c.unresolved ? c.map((x) => `${x.session} ${x.seq}`) : null
    }
    if (p.copies) return p.copies.includes(`${session} ${seq}`)
    return !!heard && !!p.heard && p.heard.at === heard.at && (p.heard.type ?? null) === (heard.type ?? null)
  }

  /** Whether a piece of evidence says nothing that is left once `places` (withdrawnBy) are taken: at one of them (or a fork's copy
   *  of it: samePlace), and the message goes, or every clause of its quote lies in what goes. */
  // Use one source-bound excerpt when placing, comparing and delivering a
  // withdrawal. Losing an anchor must never introduce another match, even
  // on a fork. If the proof is unavailable keep the entire original quote.
  withdrawalQuote(fact, e, { coverage = false } = {}) {
    const raw = String(e.quote ?? "")
    if (!fact || raw.includes(EXCERPTS)) return raw
    const body = statementQuote(fact, e, raw)
    if (body === raw || !e.session_id || e.seq == null) return raw
    const source = this.copyText(e.session_id, e.seq)
    if (typeof source !== "string" || !this.placeable(source)) return raw
    this.step(source.length)
    const trimmed = source.trimStart()
    const origin = source.length - trimmed.length
    if (!trimmed.startsWith(raw) || filingBoundary(source) !== origin + filingBoundary(raw)) return raw
    const key = this.keyIn(body).key
    if (!key) return raw
    const spans = this.stretchesIn(source, key)
    if (spans?.length !== 1 || spans[0].from !== origin + raw.indexOf(body, filingBoundary(raw)) || spans[0].to > origin + raw.trimEnd().length) return raw
    // An existing withdrawal has already been placed. To check whether it
    // covers this reading, compare only uniquely anchored fact-bearing words.
    // A new delivery additionally needs a unique match across all copies.
    if (coverage) return body
    for (const copy of this.copiesKnown(e.session_id, e.seq)) {
      this.step(source.length)
      if (this.copyText(copy.session, copy.seq) !== source) return raw
    }
    return body
  }

  coveredBy(places, e, fact) {
    this.step(places.length * 64)
    if (e.seq === null || e.seq === undefined) return false
    const heard = this.heardOf(e.session_id, e.seq) ?? (e.at !== undefined && e.at !== null ? { type: e.role ?? "user", at: e.at } : null)
    const here = places.filter((p) => this.samePlace(p, e.session_id, e.seq, heard))
    if (!here.length) return false
    if (here.some((p) => p.whole)) return true
    const q = this.withdrawalQuote(fact, e, { coverage: true })
    if (!this.keyIn(q).key) return false // the whole message: more than goes
    const pieces = here.flatMap((p) => p.pieces)
    this.step(q.length + pieces.length * 64)
    const mine = clauses(q).map((c) => this.keyIn(q.slice(c.start, c.end)).key).filter(Boolean)
    // in what goes as whole words, as delivery finds it ("I own a red car" is not in "I own a red carpet": 186a 2)
    // within a plan each comparison is made once and spent from its work (253a 1); none left, what goes with this erase cannot be
    // told: nothing is erased, and the person is asked to erase fewer memories at a time (never a reading taken as covered or not
    // by a guess)
    const inWhole = (p, k) => {
      const plan = this.plan
      let memo = null
      if (plan) {
        plan.covers ??= new Map()
        memo = plan.covers.get(p)
        if (!memo) plan.covers.set(p, (memo = new Map()))
      }
      if (memo?.has(k)) return memo.get(k)
      if (!this.spend(p.length)) throw unplannable("there is too much to compare at once; erase fewer memories in one request")
      let hit = false
      for (let i = p.indexOf(k); i >= 0; i = p.indexOf(k, i + 1)) {
        if (!this.spend(OCCURRENCE)) throw unplannable("there is too much to compare at once; erase fewer memories in one request")
        if (wholeWords(p, i, i + k.length)) { hit = true; break }
      }
      memo?.set(k, hit)
      return hit
    }
    return (mine.length ? mine : [this.keyIn(q).key]).every((k) => pieces.some((p) => inWhole(p, k)))
  }

  /** Whether a reading that goes along has this piece of evidence in what the places it was found covered by take (goesWithAll). */
  coveredWithin(within, e, fact) {
    return !!within && !!this.keyIn(String(e.quote ?? "")).key && this.coveredBy(within, e, fact)
  }

  /** Whether every piece of a reading's evidence, standing or held by Core, lies in what `places` take (one rule for every reading
   *  that would go with another: its copies, its history, what stands on the same words; 182a 3). */
  coveredAll(places, f) {
    const all = [...(f.evidence ?? []), ...this.heldOf(f.id)]
    return all.length > 0 && all.every((e) => this.coveredBy(places, e, f))
  }

  /**
   * Readings that stand on nothing once this one's words are taken back: every piece of their evidence, standing or held by Core,
   * lies in what is withdrawn (withdrawnBy, coveredBy). A reading that also says another clause, or stands on another message,
   * stays (181a 2). One Core holds back (forgotten there) is one too: its words go for good (181a 3), at a fork's copy as well
   * (182a 5). They go with it, told as going.
   */
  standsOn(fact, places = this.withdrawnBy(fact)) {
    if (!places.length) return []
    const standing = this.db.query("SELECT DISTINCT fact_id, session_id, seq, role, at FROM evidence WHERE seq = ? AND fact_id != ?")
    const holds = this.db.query("SELECT fact_id, session_id, evidence FROM core_holds WHERE fact_id != ?").all(fact.id)
    const ids = new Set()
    for (const p of places) {
      this.step()
      for (const r of standing.all(p.seq, fact.id)) if ((this.step(), this.samePlace(p, r.session_id, r.seq, { type: r.role, at: r.at }))) ids.add(r.fact_id)
      for (const h of holds)
        if ((this.step(h.evidence.length), JSON.parse(h.evidence)).some((x) => this.samePlace(p, x.session_id ?? h.session_id, x.seq, x.at !== undefined && x.at !== null ? { type: x.role ?? "user", at: x.at } : this.heardOf(x.session_id ?? h.session_id, x.seq))))
          ids.add(h.fact_id)
    }
    const out = []
    for (const id of ids) {
      this.step()
      const f = this.fact(id)
      if (!f) continue
      if (GONE.includes(f.status) && !this.heldOf(f.id).length) continue // ended by the user, not held: nothing of it is served
      if (this.coveredAll(places, f)) out.push(f)
    }
    return out
  }

  /**
   * What goes with this one. The memory itself, as its cards show it: its copies in the very same words and its history (copiesOf,
   * wherever each was said: the user asked for it, and one left behind says what they erased; reviewed before anything goes). Of
   * the readings that only share its value (alike) or its words (standsOn), each that stands on nothing else (coveredAll, 182a 3).
   */
  // Followed to a fixed point, as an erase's review is (goesWithAll): what goes with what goes with it goes too, since its words are
  // taken back with it. A forget, its permission check and what it tells all read this one plan (222a 1: forgetting A took its copy
  // B, whose quote widened to a clause that held C's words; C was neither checked, told nor forgotten).
  goesWith(fact) {
    return this.goesWithAll([fact]).goes
  }

  /** What else is still kept from the same words when this one is taken back: the user may have meant it too. Every reading of
   *  a message it stands on (its evidence or held evidence there, any quote: 176a 6, a stamps clause beside the bike's), or on a
   *  fork's copy of it (177a 4), and the same words said elsewhere. The caller shows only what its reader may see. */
  besides(fact) {
    const taken = new Set(this.goesWith(fact).map((f) => f.id))
    // a copy with words of its own elsewhere stays, and is named as kept (182a 3)
    const out = new Map([...this.sameWords(fact), ...this.copiesOf(fact)].map((f) => [f.id, f]))
    const standing = this.db.query("SELECT DISTINCT fact_id FROM evidence WHERE session_id = ? AND seq = ? AND fact_id != ?")
    const held = this.db.query("SELECT fact_id, session_id, evidence FROM core_holds WHERE fact_id != ?")
    // a fork's copy of the message is the same message said: as whom and when (heardOf, 80a 1), in whichever conversation (177a 4)
    const copies = this.db.query("SELECT DISTINCT fact_id FROM evidence WHERE role = ? AND at = ? AND fact_id != ?")
    for (const e of [...(fact.evidence ?? []), ...this.heldOf(fact.id)]) {
      this.step()
      if (e.seq === null || e.seq === undefined) continue
      const heard = this.heardOf(e.session_id, e.seq)
      const same = (h, session) => ((h.session_id ?? session) === e.session_id && h.seq === e.seq) || (!!heard && h.at === heard.at && (h.role ?? null) === (heard.type ?? null))
      const ids = [
        ...standing.all(e.session_id, e.seq, fact.id).map((r) => r.fact_id),
        ...(heard ? copies.all(heard.type, heard.at, fact.id).map((r) => r.fact_id) : []),
        ...held.all(fact.id).filter((r) => (this.step(r.evidence.length), JSON.parse(r.evidence).some((h) => same(h, r.session_id)))).map((r) => r.fact_id),
      ]
      for (const id of ids) if (!out.has(id)) { this.step(); const f = this.fact(id); if (f) out.set(id, f) }
    }
    return [...out.values()].filter((f) => !taken.has(f.id) && !GONE.includes(f.status))
  }

  sameWords(fact) {
    const rows = this.db.query("SELECT DISTINCT fact_id, quote FROM evidence WHERE fact_id != ?1 AND ((session_id = ?2 AND seq = ?3) OR at = ?4)")
    const out = new Map()
    for (const e of fact.evidence ?? []) {
      this.step(String(e.quote ?? "").length)
      const mine = textKey(e.quote)
      if (!mine) continue
      for (const r of rows.all(fact.id, e.session_id, e.seq ?? null, e.at ?? null)) {
        this.step(String(r.quote ?? "").length + String(e.quote ?? "").length)
        const theirs = textKey(r.quote)
        if (!theirs || !(mine.includes(theirs) || theirs.includes(mine) || overlapping(e.quote, r.quote))) continue
        const other = out.has(r.fact_id) ? null : this.fact(r.fact_id)
        if (other) out.set(other.id, other)
      }
    }
    return [...out.values()]
  }

  /**
   * The turns of a session after `seq` (and before `before`), as far as they are known: in the cold layer, or erased (an erased
   * turn counts as the user's, an erased passage as the assistant's). [{seq, role}] in order.
   */
  turnsAfter(sessionID, seq, before = Number.MAX_SAFE_INTEGER, limit = 3) {
    return this.db
      .query(
        `SELECT seq, MAX(role) AS role FROM (
           SELECT seq, role FROM chunks WHERE session_id = ?1 AND seq > ?2 AND seq < ?3
           UNION ALL SELECT seq, 'user' FROM erased_turns WHERE session_id = ?1 AND seq > ?2 AND seq < ?3
           UNION ALL SELECT seq, 'assistant' FROM erased_passages WHERE session_id = ?1 AND seq > ?2 AND seq < ?3)
         GROUP BY seq ORDER BY seq LIMIT ?4`,
      )
      .all(sessionID, seq, before, limit)
  }

  /**
   * The assistant's passages that say a fact again, in the replies right after a turn it came from: until the next user turn,
   * at most two replies (Claude review on #73, round 4: with no user turn between, eight replies were searched). Compared with
   * the fact's own words only, never the user's whole message. [{id, session_id, seq, part}]
   */
  /**
   * Queue a withdrawal for Core (see core_withdrawals). A passage is kept as its index and a keyed digest of its words; one
   * without them is sent as its whole turn.
   */
  /**
   * Passages once made from words screened for every withdrawal hold the notice of a forget or a retract in place of words that
   * can be restored: their conversations are marked to be made again (project.mjs rederiveOld), once (80a 4).
   */
  /**
   * Every write of passages goes through here (82a 4): `pre` is the digest of the withdrawals Core applies to the conversation
   * (withheldOf, given by the engine) taken before the words were screened. In the same transaction as the write it is taken
   * again: when it moved, or the passages were not already made under it, the conversation is marked to be made again ("?").
   * `full`: the write made all of its passages anew. A withdrawal committed by another process after this looked is caught by the
   * next pass, which finds the digest changed; one committed before it is caught here. Nothing waits in between.
   */
  coldWrite(sessionID, pre, fn, { full = false } = {}) {
    return this.db
      .transaction(() => {
        // withdrawals moved since the words were screened (Core's, or a forget here): nothing is written, in the same transaction
        // as the write (88a 5: a writer that stopped after its last check and went on after a pass had looked)
        if (pre && typeof pre === "object" && pre.at !== undefined && this.withdrawalsNow && this.withdrawalsNow() !== pre.at)
          throw Object.assign(new Error(`withdrawals moved while ${sessionID} was screened`), { code: "WITHDRAWN" })
        // as it stood before this write (a write made inside it, as toKeep's of a reply that went on, is part of this one)
        const row = this.db.query("SELECT stamp, gen FROM withheld WHERE session_id = ?").get(sessionID)
        const out = fn()
        if (pre !== undefined) {
          // `full(out)`: whether the write made all of them anew, told by what it did (a reply it held back is not: 83a 4)
          const whole = typeof full === "function" ? full(out) : full
          const { stamp, gen } = pre && typeof pre === "object" ? pre : { stamp: pre, gen: null }
          // another write went in since this one looked (85a 1: a late writer under an older stamp): which is newer cannot be told
          const raced = gen !== null && gen !== (row?.gen ?? 0)
          const next = !raced && typeof stamp === "string" && stamp !== "?" && (whole || (row?.stamp ?? "") === stamp) ? stamp : "?"
          this.db.query("INSERT INTO withheld(session_id, stamp, gen) VALUES (?, ?, 1) ON CONFLICT(session_id) DO UPDATE SET stamp = excluded.stamp, gen = gen + 1").run(sessionID, next)
        }
        return out
      })
      .immediate()
  }

  /** The stamp a conversation's passages stand under ("" for none of Core's withdrawals, the start for every conversation). */
  /** How many writes of passages there were, all conversations together. */
  withheldWrites() {
    const r = this.db.query("SELECT COUNT(*) AS n, COALESCE(SUM(gen), 0) AS g FROM withheld").get()
    return `${r.n}:${r.g}`
  }

  /** How many writes a conversation's passages have had (read before a screen, checked at the write: coldWrite). */
  withheldGen(sessionID) {
    return this.db.query("SELECT gen FROM withheld WHERE session_id = ?").get(sessionID)?.gen ?? 0
  }

  withheldStamp(sessionID) {
    return this.db.query("SELECT stamp FROM withheld WHERE session_id = ?").get(sessionID)?.stamp ?? ""
  }

  /**
   * Every conversation with passages or a stamp, {id, stamp}: those marked "?" first, then those after `after`, then the rest
   * (one with no passages left is asked too: a part erased from its last one, 84a 4).
   */
  stamped(after = "") {
    const rows = this.db
      .query("SELECT s.id, COALESCE(w.stamp, '') AS stamp FROM (SELECT session_id AS id FROM chunks UNION SELECT session_id FROM withheld) s LEFT JOIN withheld w ON w.session_id = s.id ORDER BY s.id")
      .all()
    const rank = (r) => (r.stamp === "?" ? 0 : r.id > after ? 1 : 2)
    return rows.sort((a, b) => rank(a) - rank(b))
  }

  /** Conversations with passages whose stamp is not `stampOf(id)` (sync): to be made again. */
  unwithheld(stampOf) {
    return this.stamped().filter((r) => r.stamp !== stampOf(r.id)).map((r) => r.id)
  }

  /** A conversation's passages, their ids and words (to be checked against Core's screen before they are made again). */
  passageTexts(sessionID) {
    return this.db.query("SELECT id, seq, role, text FROM chunks WHERE session_id = ?").all(sessionID)
  }

  /** Whether this file's turn marks say until when they hold (a file an older Memory left, read by the read-only server: not yet). */
  untilKnown() {
    return !!this.db.query("SELECT 1 FROM pragma_table_info('retracted_turns') WHERE name = 'until_n'").get()
  }

  /** The withdrawals `fn` queues: {from, to, part} (part: none of them is a whole message), or null for none. */
  queued(fn) {
    const top = () => this.db.query("SELECT COALESCE(MAX(n), 0) AS n FROM core_withdrawals").get().n
    const before = top()
    fn()
    const after = top()
    if (after === before) return null
    const whole = this.db.query("SELECT 1 FROM core_withdrawals WHERE n > ? AND n <= ? AND scope = 'turn' LIMIT 1").get(before, after)
    return { from: before + 1, to: after, part: !whole }
  }

  /**
   * A turn's passages kept out (erased_turns, or retracted_turns of a fact): for good where its whole message goes; where only
   * some of its words do (`sent.part`), until Core holds those withdrawals, then made again (83a 3).
   */
  markTurn(table, sessionID, seq, sent, factID = null) {
    const [from, until] = sent?.part ? [sent.from, sent.to] : [null, null]
    if (table === "erased_turns") {
      // one kept out for good stays so
      const had = this.db.query("SELECT until_n FROM erased_turns WHERE session_id = ? AND seq = ?").get(sessionID, seq)
      if (had && had.until_n === null) return
      this.db.query("INSERT INTO erased_turns(session_id, seq, from_n, until_n) VALUES (?, ?, ?, ?) ON CONFLICT(session_id, seq) DO UPDATE SET from_n = MIN(COALESCE(from_n, excluded.from_n), COALESCE(excluded.from_n, from_n)), until_n = CASE WHEN excluded.until_n IS NULL THEN NULL ELSE MAX(until_n, excluded.until_n) END").run(sessionID, seq, from, until)
    } else this.db.query("INSERT OR IGNORE INTO retracted_turns(session_id, seq, fact_id, from_n, until_n) VALUES (?, ?, ?, ?, ?)").run(sessionID, seq, factID, from, until)
    // a range: it waits on the first of its withdrawals not sent yet, and is looked at again only when that one is (272a 3)
    if (until !== null) {
      const rid = table === "erased_turns"
        ? this.db.query("SELECT rowid AS r FROM erased_turns WHERE session_id = ? AND seq = ?").get(sessionID, seq)?.r
        : this.db.query("SELECT rowid AS r FROM retracted_turns WHERE session_id = ? AND seq = ? AND fact_id IS ?").get(sessionID, seq, factID)?.r
      if (rid != null) this.watchTurn(table, rid)
    }
  }

  /**
   * One turn range looked at (tbl: erased_turns or retracted_turns; rid its row): waiting on the first of its withdrawals not sent
   * (one indexed probe), or, none left, let back in. Its conversation marked to be made again (`sessions`, or at once).
   */
  watchTurn(tbl, rid, sessions = null) {
    const row = tbl === "erased_turns"
      ? this.db.query("SELECT session_id, from_n, until_n FROM erased_turns WHERE rowid = ?").get(rid)
      : this.db.query("SELECT session_id, from_n, until_n FROM retracted_turns WHERE rowid = ?").get(rid)
    if (!row || row.until_n === null || row.until_n < 0 || row.from_n === null) return void this.db.query("DELETE FROM turn_watch WHERE tbl = ? AND rid = ?").run(tbl, rid)
    const next = this.db.query("SELECT n FROM core_withdrawals WHERE n >= ? AND n <= ? AND sent_at IS NULL ORDER BY n LIMIT 1").get(row.from_n, row.until_n)
    if (next) return void this.db.query("INSERT INTO turn_watch(tbl, rid, n) VALUES (?, ?, ?) ON CONFLICT(tbl, rid) DO UPDATE SET n = excluded.n").run(tbl, rid, next.n)
    this.db.query("DELETE FROM turn_watch WHERE tbl = ? AND rid = ?").run(tbl, rid)
    if (tbl === "erased_turns") this.db.query("DELETE FROM erased_turns WHERE rowid = ?").run(rid)
    else this.db.query("UPDATE retracted_turns SET from_n = NULL, until_n = -1 WHERE rowid = ?").run(rid)
    if (sessions) sessions.add(row.session_id)
    else this.db.query("INSERT INTO withheld(session_id, stamp, gen) VALUES (?, '?', 1) ON CONFLICT(session_id) DO UPDATE SET stamp = '?', gen = gen + 1").run(row.session_id)
  }

  /**
   * What watches a withdrawal sent or deleted (watch_due), looked at again: at most `limit` of the turn ranges and re-reads watching
   * the first one due (each moves on to its next withdrawal not sent, or is let go); that one stays due while any watch it. One step,
   * bounded whatever watches it (273a 3); { more }. The rest stay waiting, as they did, until a later step.
   */
  advanceWatches(limit = 64) {
    return this.db.transaction(() => {
      const due = this.db.query("SELECT n FROM watch_due ORDER BY n LIMIT 1").get()
      if (!due) return { more: false }
      // the holders of a held erase sent or gone, closed (274a 2)
      const closed = this.db.query("UPDATE held_holders SET open = 0 WHERE rowid IN (SELECT rowid FROM held_holders WHERE n = ? AND open = 1 LIMIT ?)").run(due.n, limit).changes
      const turns = closed < limit ? this.db.query("SELECT tbl, rid FROM turn_watch WHERE n = ? LIMIT ?").all(due.n, limit - closed) : []
      for (const w of turns) this.watchTurn(w.tbl, w.rid)
      const left = limit - closed - turns.length
      const reads = left > 0 ? this.db.query("SELECT id, after, upto FROM rereads WHERE waits_on = ? LIMIT ?").all(due.n, left) : []
      for (const r of reads) this.db.query("UPDATE rereads SET waits_on = ? WHERE id = ?").run(this.firstUnsent(r.after, r.upto), r.id)
      if (closed + turns.length + reads.length < limit) this.db.query("DELETE FROM watch_due WHERE n = ?").run(due.n)
      return { more: true }
    })()
  }
  /** The first withdrawal not sent in (after, upto]: one probe of the unsent index; null, none (or no range). */
  firstUnsent(after, upto) {
    if (after == null && upto == null) return null
    return this.db.query("SELECT n FROM core_withdrawals WHERE n > ? AND n <= ? AND sent_at IS NULL ORDER BY n LIMIT 1").get(after ?? 0, upto ?? Number.MAX_SAFE_INTEGER)?.n ?? null
  }

  /**
   * Every open range, in the worker (inventoryReceipts): released where nothing it waits on is unsent (one whose withdrawal was
   * deleted rather than sent, too), and one with no watch (written before) given one. Never on the request thread.
   */
  sweepTurns() {
    return this.db.transaction(() => {
      const released = this.releaseTurns()
      for (const r of this.db.query("SELECT 'erased_turns' AS tbl, rowid AS rid FROM erased_turns WHERE until_n IS NOT NULL AND until_n >= 0 AND rowid NOT IN (SELECT rid FROM turn_watch WHERE tbl = 'erased_turns')").all()) this.watchTurn(r.tbl, r.rid)
      for (const r of this.db.query("SELECT 'retracted_turns' AS tbl, rowid AS rid FROM retracted_turns WHERE until_n IS NOT NULL AND until_n >= 0 AND rowid NOT IN (SELECT rid FROM turn_watch WHERE tbl = 'retracted_turns')").all()) this.watchTurn(r.tbl, r.rid)
      this.db.query("DELETE FROM turn_watch WHERE (tbl = 'erased_turns' AND rid NOT IN (SELECT rowid FROM erased_turns WHERE until_n >= 0)) OR (tbl = 'retracted_turns' AND rid NOT IN (SELECT rowid FROM retracted_turns WHERE until_n >= 0))").run()
      return released
    })()
  }

  /**
   * Turns kept out until Core held some withdrawals that it holds now: let back in (their passages made again from what Core
   * keeps: the conversation is marked for it). Called whenever a withdrawal is noted as sent.
   */
  releaseTurns() {
    // open ranges only (an index of them): one released (a retracted turn's until_n = -1) is never released again, nor read (271a 3)
    const done = "until_n IS NOT NULL AND until_n >= 0 AND NOT EXISTS (SELECT 1 FROM core_withdrawals w WHERE w.n BETWEEN from_n AND until_n AND w.sent_at IS NULL)"
    const sessions = new Set()
    for (const table of ["erased_turns", "retracted_turns"]) {
      for (const r of this.db.query(`SELECT DISTINCT session_id FROM ${table} WHERE ${done}`).all()) sessions.add(r.session_id)
      if (table === "erased_turns") this.db.query(`DELETE FROM erased_turns WHERE ${done}`).run()
      else this.db.query(`UPDATE retracted_turns SET from_n = NULL, until_n = -1 WHERE ${done}`).run()
    }
    for (const s of sessions) this.db.query("INSERT INTO withheld(session_id, stamp, gen) VALUES (?, '?', 1) ON CONFLICT(session_id) DO UPDATE SET stamp = '?', gen = gen + 1").run(s)
    return sessions.size
  }

  /** The evidence of a reading that Core's withdrawals hold back now (`core_holds.key`: each withdrawal holding it, by its kind). */
  heldOf(factID) {
    return this.db.query("SELECT evidence FROM core_holds WHERE fact_id = ?").all(factID).flatMap((r) => JSON.parse(r.evidence))
  }

  /**
   * Whether a reading stands, from what it stands on now (85a 3): none of its evidence left and some held back by Core: it is
   * ended as a forget (or, all held for retracts, a retract) would end it, its standing before kept (`core_status`); evidence
   * again: it stands as it stood (not if the user changed it since); nothing left and nothing held (its other conversations were
   * deleted meanwhile): it goes, as a deleted conversation's reading does.
   */
  /** Whether a reading's state is Core's hold's alone: ended by Core's withdrawals (its standing before kept), not since by anyone. */
  heldByCore(factID) {
    return !!this.db.query("SELECT 1 FROM core_status WHERE fact_id = ?").get(factID) && this.lastWithheld(factID)
  }

  /** Whether the last change to a reading was Core's hold ending it (no one changed it since). */
  lastWithheld(factID) {
    const last = this.db.query("SELECT actor, op FROM log WHERE fact_id = ? ORDER BY n DESC LIMIT 1").get(factID)
    return last?.actor === "core" && last.op === "withheld"
  }

  /**
   * Whether a reading was ended by the user (forgotten or taken back), not only set aside while Core holds its words: one Core holds
   * comes back when they are restored, so a forget that takes it does take it, and tells it (224a 2).
   */
  endedByUser(fact) {
    return !!fact && GONE.includes(fact.status) && !this.heldByCore(fact.id)
  }

  settleHeld(factID, actor = "deletion") {
    const fact = this.fact(factID)
    if (!fact) return
    const held = this.db.query("SELECT kind FROM core_holds WHERE fact_id = ?").all(factID)
    const was = this.db.query("SELECT status, valid_to FROM core_status WHERE fact_id = ?").get(factID)
    const ours = () => this.lastWithheld(factID)
    if (!fact.evidence.length && held.length) {
      // all held for retracts: taken back; any forget among them: forgotten (87a 4: a forget after a retract is in force)
      const status = held.every((h) => h.kind === "retract") ? "retracted" : "forgotten"
      if (was) {
        if (fact.status !== status && ours()) this.update(factID, { status }, "core", "withheld")
        return
      }
      if (["forgotten", "retracted"].includes(fact.status)) return
      this.db.query("INSERT INTO core_status(fact_id, status, valid_to) VALUES (?, ?, ?)").run(factID, fact.status, fact.valid_to ?? null)
      this.update(factID, { status }, "core", "withheld")
      return
    }
    if (!was) return
    this.db.query("DELETE FROM core_status WHERE fact_id = ?").run(factID)
    if (fact.evidence.length) {
      if (ours()) this.update(factID, { status: was.status, valid_to: was.valid_to }, "core", "restored")
    } else if (ours()) this.erase(factID, actor)
  }

  /**
   * A reading made again from what Core holds now (catch-up, 88a 2-4, 7): `decisions`, for each of its evidence rows in the
   * conversations `turns`
   * (held back or not; "session seq quote"), what Core's screen in that row's conversation makes of it: null (it stands: put back
   * if held), "forget"/"retract" (held back, kept here to be put back), "erase" (out for good). Rows elsewhere stay as they are.
   * Its evidence, what is held back of it and its standing (settleHeld; with nothing left or held it goes, with no tombstone) are
   * written in one transaction, refused (WITHDRAWN) when withdrawals moved since `at`. Messages it newly stops standing on are read
   * again from what Core keeps of them. {changed, restored}
   */
  reconcileHeld(factID, turns, decisions, at, text = null, gone = new Set(), changedAt = new Set(), seen = null, survivors = new Map()) {
    const tag = (e) => `${e.session_id} ${e.seq} ${e.quote ?? ""}`, place = (e) => `${e.session_id} ${e.seq}`
    return this.db
      .transaction(() => {
        if (at !== undefined && this.withdrawalsNow && this.withdrawalsNow() !== at)
          throw Object.assign(new Error("withdrawals moved while readings were judged"), { code: "WITHDRAWN" })
        // the reading changed since it was judged (another writer): judged again, never written over from the older one (108a 2)
        if (seen !== null && this.readingStamp(factID) !== seen)
          throw Object.assign(new Error("the reading changed while it was judged"), { code: "WITHDRAWN" })
        const fact = this.fact(factID)
        if (!fact) return { changed: false, restored: false }
        const holds = this.db.query("SELECT n, kind, evidence FROM core_holds WHERE fact_id = ?").all(factID)
        const heldRows = holds.flatMap((h) => JSON.parse(h.evidence).map((e) => ({ ...e, kind: h.kind })))
        const here = (e) => turns.has(e.session_id)
        const kindOf = (e) => (decisions.has(tag(e)) ? decisions.get(tag(e)) : undefined)
        // a quote judged erased that keeps clauses Core still has as they were said stands on those (167a 3): the user's words
        // beside what they erased are theirs, each an exact excerpt of its message
        // standing or held before, each goes where Core's full view puts it now: standing, or held by a forget or retract (168a 1)
        const rest = (e) => (here(e) && kindOf(e) === "erase" ? survivors.get(tag(e)) : undefined)
        const survived = [...fact.evidence, ...heldRows].filter((e) => rest(e)).map((e) => {
          const { kind: _, ...row } = e
          return { ...row, quote: rest(e).quote, ...(rest(e).kind ? { kind: rest(e).kind } : {}) }
        })
        const stand = [...fact.evidence.filter((e) => !here(e) || !kindOf(e)), ...survived.filter((e) => !e.kind), ...heldRows.filter((e) => here(e) && kindOf(e) === null)]
        const keep = heldRows.filter((e) => !here(e) || kindOf(e) === undefined)
        const hold = [...[...fact.evidence, ...heldRows].filter((e) => here(e) && (kindOf(e) === "forget" || kindOf(e) === "retract")).map((e) => ({ ...e, kind: kindOf(e) })), ...survived.filter((e) => e.kind)]
        const strip = ({ kind, ...e }) => e
        const was = new Set(fact.evidence.map(tag)), now = new Set(stand.map(tag))
        const heldNow = (list) => list.map((e) => `${tag(e)} ${e.kind}`).sort().join("\n")
        const changed = was.size !== now.size || [...was].some((t) => !now.has(t)) || heldNow(heldRows) !== heldNow([...keep, ...hold])
        // Memory's pins on a message Core changed come off, the reading changed or not (91a 3; limit 21)
        for (const r of this.db.query("SELECT r.pin_id, p.session_id, p.seq FROM pin_refs r JOIN pins p ON p.id = r.pin_id WHERE r.owner = ?").all(`fact:${factID}`))
          if (changedAt.has(`${r.session_id} ${r.seq}`)) this.db.query("DELETE FROM pin_refs WHERE owner = ? AND pin_id = ?").run(`fact:${factID}`, r.pin_id)
        if (!changed && text === null && !gone.size) return { changed: false, restored: false }
        this.db.query("DELETE FROM core_holds WHERE fact_id = ?").run(factID)
        for (const e of [...keep, ...hold])
          this.db.query("INSERT INTO core_holds(key, fact_id, session_id, kind, evidence) VALUES ('{}', ?, ?, ?, ?)").run(factID, e.session_id, e.kind, JSON.stringify([strip(e)]))
        // the messages whose rows changed here, not every one of the conversation: a row that stays as it was keeps its pins (90a 3)
        const before = new Map([...fact.evidence.map((e) => [tag(e), "stands"]), ...heldRows.map((e) => [tag(e), e.kind])])
        const after = new Map([...stand.map((e) => [tag(e), "stands"]), ...[...keep, ...hold].map((e) => [tag(e), e.kind])])
        const moved = new Set([...fact.evidence, ...heldRows].filter((e) => here(e) && before.get(tag(e)) !== after.get(tag(e))).map(place))
        const restored = stand.some((e) => !was.has(tag(e)))
        // what it stood on, or was held back on, that goes now: read again from what Core keeps of it (91a 2: a held row erased)
        const left = [...fact.evidence.filter((e) => here(e) && kindOf(e)), ...heldRows.filter((e) => here(e) && kindOf(e) === "erase")]
        // its words said only what was erased: it goes; else what stays of them is its text (89a 2)
        if ((!stand.length && !keep.length && !hold.length) || text === "") {
          // the names it took off a kept entity go everywhere, as in reshape (92a 1)
          if (gone.size) this.eraseNames(factID, (v) => gone.has(String(v)), null, { erasedAt: new Set([...changedAt, ...[...fact.evidence, ...heldRows].filter((e) => here(e) && kindOf(e) === "erase").map(place)]) })
          this.erase(factID, "core", { reopen: false, sameText: false })
        }
        else if ((text !== null && text !== fact.text) || gone.size) {
          // made what of it stays, as an erase of part of it is (reshape: names and details of what goes off, no trace in the log)
          const tell = Object.assign((v) => ({ gone: gone.has(String(v)) ? [String(v)] : [] }), { bare: (v) => gone.has(String(v)), value: (v) => v != null && gone.has(String(v)), slotValue: (v) => v != null && gone.has(String(v)), keyValue: (v) => v != null && gone.has(String(v)) })
          this.reshape(fact, { text: text ?? fact.text, evidence: stand.map(strip) }, tell, "core", { erase: true, changed: moved })
          this.settleHeld(factID, "core")
        } else {
          this.setEvidence(factID, stand.map(strip), moved)
          this.settleHeld(factID, "core")
        }
        // what the user kept of the messages it stood on is read again (Core holds the withdrawal already); taken back whole, so are
        // the messages it still stood on (101a 4)
        if ((!stand.length && !keep.length && !hold.length) || text === "") {
          left.push(...stand)
          // what Core holds back of what it stood on is read again once Core gives it back (102a 2): kept to be asked for then
          this.rereadOnRestore([...keep, ...hold].filter((e) => !here(e) || kindOf(e) !== "erase"))
        }
        const again = [...new Map(left.filter((e) => e.seq !== null && e.seq !== undefined).map((e) => [place(e), { session: e.session_id, seq: e.seq }])).values()]
        if (again.length) {
          const top = this.db.query("SELECT COALESCE(MAX(n), 0) AS n FROM core_withdrawals").get().n
          const add = this.db.query("INSERT OR IGNORE INTO rereads(session, seq, after, upto, waits_on) VALUES (?, ?, ?, ?, NULL)")
          for (const t of again) add.run(t.session, t.seq, top, top)
        }
        return { changed: true, restored }
      })
      .immediate()
  }

  /** Messages to read again once Core no longer holds back anything of them (catch-up hands them on: rereadsRestored). */
  rereadOnRestore(rows) {
    const add = rows.filter((e) => e.seq !== null && e.seq !== undefined).map((e) => `${e.session_id} ${e.seq}`)
    if (!add.length) return
    const was = new Set(JSON.parse(this.get("reread:onrestore") ?? "[]"))
    this.set("reread:onrestore", JSON.stringify([...new Set([...was, ...add])]))
    // not screened yet: the next catch-up runs for them, whatever the withdrawals (106a 3)
    const fresh = new Set(JSON.parse(this.get("reread:unscreened") ?? "[]"))
    this.set("reread:unscreened", JSON.stringify([...new Set([...fresh, ...add])]))
  }
  /** Messages put on the restore list that no catch-up has screened yet. */
  rereadsUnscreened() {
    return JSON.parse(this.get("reread:unscreened") ?? "[]")
  }
  /** The messages waiting for Core to give them back. */
  rereadsWaiting() {
    return JSON.parse(this.get("reread:onrestore") ?? "[]")
  }
  /**
   * Conversations whose summary is to be written anew from all of them (summaryGoes), each once Core holds the withdrawals
   * (after, upto] it waits on: kept in the file until the summary is written (episodeRebuilt), so a stop loses none (121a 3).
   */
  rebuildEpisode(sessionID, { after = null, upto = null } = {}) {
    const top = this.db.query("SELECT COALESCE(MAX(n), 0) AS n FROM core_withdrawals").get().n
    const list = JSON.parse(this.get("episode:rebuild") ?? "[]")
    list.push({ session: sessionID, after: after ?? top, upto: upto ?? top })
    this.set("episode:rebuild", JSON.stringify(list))
  }
  /**
   * Whether a withdrawal that bears on this conversation's words has not reached Core yet: of any of its messages (a read takes
   * the assistant's words before its cursor along; 123a 2), or of a conversation whose words it may hold (lineageOf: withdraw.mjs
   * reaches, the reach a request of it is held by: forks, subagents, recalled conversations, plugin sources; 123a 1, 124a 1). Then nothing of it is read, summarized or read again, whatever
   * queued it and whatever waits on what (122a 1, 2). Every read of a conversation asks it here, where it is admitted (engine
   * readSession, rebuildEpisodes; applyRereads), after taking where withdrawals stand, and holds that standing to its end (123a 3).
   */
  waitsIn(sessionID) {
    // a taking back of a forget hides nothing: it does not hold a read (as undelivered, withdraw.mjs); a held erase holds every
    // conversation found to hold its words, as long as it is there (142a 1)
    // each conversation of its reach asked by index: never a walk of what waits elsewhere (269a 3)
    if (!this.anyWaiting()) return false
    if (this.waitingFor(sessionID)) return true
    const reach = new Set(this.lineageOf?.(sessionID) ?? [sessionID])
    for (const id of reach) if (this.waitingFor(id)) return true
    // a held erase: also a reach to a conversation there no more (withdraw.mjs heldBlocks; 145a 2)
    return !!this.there && !!this.anyHeld() && [...reach].some((id) => !this.there(id))
  }
  /** The entities a fact is linked to, by id (what a reviewed erase is bound to: server memory_forget). */
  linkedEntities(factID) {
    return this.db.query("SELECT entity_id FROM fact_entities WHERE fact_id = ? ORDER BY entity_id").all(factID).map((r) => r.entity_id)
  }
  /** Of those, the conversations whose every obligation waits on nothing now and is due, with the obligations. */
  episodesToRebuild() {
    const waits = (r) => this.db.query("SELECT 1 FROM core_withdrawals WHERE n > ? AND n <= ? AND sent_at IS NULL LIMIT 1").get(r.after, r.upto)
    const by = new Map()
    for (const r of JSON.parse(this.get("episode:rebuild") ?? "[]")) by.set(r.session, [...(by.get(r.session) ?? []), r])
    return [...by].filter(([session, rs]) => !rs.some(waits) && !this.waitsIn(session) && !rs.some((r) => (r.next_at ?? 0) > now())).map(([session, entries]) => ({ session, entries }))
  }
  /** No summary came of a rebuild: its obligations stay, tried again later and later (at most a day apart; 122a 4). */
  episodeRebuildLater(sessionID, entries) {
    const mine = new Set(entries.map((r) => JSON.stringify(r)))
    const list = JSON.parse(this.get("episode:rebuild") ?? "[]").map((r) => {
      if (r.session !== sessionID || !mine.has(JSON.stringify(r))) return r
      const tries = (r.tries ?? 0) + 1
      return { ...r, tries, next_at: now() + Math.min(86_400_000, 300_000 * 2 ** (tries - 1)) }
    })
    this.set("episode:rebuild", JSON.stringify(list))
  }
  /** The obligations a summary written anew settles (one added meanwhile stays). */
  episodeRebuilt(sessionID, entries) {
    const done = new Set(entries.map((r) => JSON.stringify(r)))
    const list = JSON.parse(this.get("episode:rebuild") ?? "[]")
    const left = list.filter((r) => r.session !== sessionID || !done.has(JSON.stringify(r)))
    if (left.length !== list.length) this.set("episode:rebuild", JSON.stringify(left))
  }
  /** Messages ({session, seq}) to be read again as Core holds them now, waiting on no withdrawal: applyRereads. */
  rereadAt(places, { after = null, upto = null } = {}) {
    if (!places.length) return 0
    const top = this.db.query("SELECT COALESCE(MAX(n), 0) AS n FROM core_withdrawals").get().n
    // the same place asked again keeps both: each waits on its own withdrawals (121a 1: one with none released the other's)
    const add = this.db.query("INSERT OR IGNORE INTO rereads(session, seq, after, upto, waits_on) VALUES (?, ?, ?, ?, ?)")
    const waits = this.firstUnsent(after ?? top, upto ?? top)
    let more = 0
    for (const p of places) more += add.run(p.session, p.seq, after ?? top, upto ?? top, waits).changes
    return more
  }
  /** Of those, the ones at places Core withholds nothing of now (`held(place)` false): queued for re-reading, taken off the list. */
  rereadsRestored(held, screened = null) {
    const was = JSON.parse(this.get("reread:onrestore") ?? "[]")
    // only those Core's screen was asked of: one added meanwhile waits for the next pass (105a 3)
    const now = was.filter((p) => (!screened || screened.has(p)) && !held(p))
    if (screened) this.set("reread:unscreened", JSON.stringify(this.rereadsUnscreened().filter((p) => !screened.has(p))))
    if (!now.length) return 0
    const top = this.db.query("SELECT COALESCE(MAX(n), 0) AS n FROM core_withdrawals").get().n
    const add = this.db.query("INSERT OR IGNORE INTO rereads(session, seq, after, upto, waits_on) VALUES (?, ?, ?, ?, NULL)")
    for (const p of now) add.run(p.slice(0, p.lastIndexOf(" ")), Number(p.slice(p.lastIndexOf(" ") + 1)), top, top)
    this.set("reread:onrestore", JSON.stringify(was.filter((p) => !now.includes(p))))
    return now.length
  }

  /** What a reading is now, its evidence and what Core holds back of it included: equal stamps, the same reading. */
  readingStamp(factID) {
    const f = this.fact(factID)
    if (!f) return "gone"
    const holds = this.db.query("SELECT kind, evidence FROM core_holds WHERE fact_id = ? ORDER BY n").all(factID)
    return JSON.stringify([f.text, f.slot, f.condition, f.detail, f.status, f.entities, f.evidence, holds])
  }

  /** Readings with evidence, held back or not, in these conversations. */
  readingsAt(sessions) {
    const ids = new Set()
    for (const session of sessions) {
      for (const r of this.db.query("SELECT DISTINCT fact_id FROM evidence WHERE session_id = ?").all(session)) ids.add(r.fact_id)
      for (const r of this.db.query("SELECT DISTINCT fact_id FROM core_holds WHERE session_id = ?").all(session)) ids.add(r.fact_id)
    }
    return [...ids]
  }

  /**
   * The words a conversation that goes said, out of each reading that stands on another conversation too (standing or held): a
   * clause of its text or an item it is filed under (wordsOf) goes where a word of it was in this conversation's quotes and no
   * other conversation's quote says every such word; this conversation's evidence, standing or held, is erased with it.
   */
  dropWordsOf(sessionID) {
    const tag = (e) => `${e.session_id} ${e.seq} ${e.quote ?? ""}`
    for (const id of this.readingsAt([sessionID])) {
      const fact = this.fact(id)
      if (!fact) continue
      const rows = [...fact.evidence, ...this.heldOf(id)]
      const mine = rows.filter((e) => e.session_id === sessionID), others = rows.filter((e) => e.session_id !== sessionID)
      if (!mine.length || !others.length) continue
      // Which of its words another conversation supports in other words cannot be told from words (101a 3, 4): it stays as it is
      // only where every word of it the deleted conversation's quotes had is in what the others quote too; else it is taken back
      // whole and what the others say read again (reconcileHeld re-reads the evidence left standing)
      const from = new Set(mine.flatMap((e) => [...tokens(e.quote ?? "")]))
      // a reading of one statement that another conversation was read as saying stands on that one (its own words, as before:
      // a promotion it stated is taken back, 73 round 4), unless it holds a value only this conversation had; one of several
      // statements, or filed under names and details, is told by every word
      const value = (t) => /\d|[\p{L}\p{N}][._-][\p{L}\p{N}]/u.test(t)
      const one = clauses(fact.text).length <= 1
      // by one surviving source by itself, never words gathered from several (102a 1: "I like dogs" assembled from a partner's)
      const need = [...tokens(fact.text)].filter((t) => (!one || value(t)) && from.has(t))
      // each name or detail the deleted conversation gave it (named in its quotes, or sharing a word with them) must be named
      // whole, every part of it, by the same surviving source (106a 2, 107a 1: "Project X" is no "Project Q")
      const items = this.wordsOf(id).filter((w) => mine.some((e) => namesIn(e.quote ?? "", w)) || [...tokens(w)].some((t) => from.has(t)))
      if (others.some((e) => ((has) => need.every((t) => has.has(t)))(tokens(e.quote ?? "")) && items.every((w) => namesIn(e.quote ?? "", w, { exact: true })))) continue
      const text = "", gone = new Set(this.wordsOf(id))
      this.reconcileHeld(id, new Set([sessionID]), new Map(mine.map((e) => [tag(e), "erase"])), undefined, text, gone, new Set())
    }
  }

  /** Every conversation something is held back of. */
  /** Every conversation a reading has evidence in, standing or held back. */
  readingSessions() {
    return new Set([...this.db.query("SELECT DISTINCT session_id FROM evidence").all().map((r) => r.session_id), ...this.heldSessions()])
  }
  /** The messages (seq) of one conversation a reading has evidence in, standing or held back. */
  seqsIn(sessionID) {
    const held = this.db.query("SELECT evidence FROM core_holds WHERE session_id = ?").all(sessionID).flatMap((h) => JSON.parse(h.evidence))
    return [...new Set([...this.db.query("SELECT seq FROM evidence WHERE session_id = ?").all(sessionID), ...held.filter((e) => e.session_id === sessionID)].map((e) => e.seq).filter((q) => q !== null && q !== undefined))]
  }

  /** Core's stamp of a conversation's view its readings were last judged under; with `value`, notes it. */
  viewStamp(sessionID, value) {
    if (value === undefined) return this.get(`catchup:view:${sessionID}`) ?? ""
    if (value) this.set(`catchup:view:${sessionID}`, value)
    else this.db.query("DELETE FROM meta WHERE key = ?").run(`catchup:view:${sessionID}`)
  }

  heldSessions() {
    return new Set(this.db.query("SELECT DISTINCT session_id FROM core_holds").all().map((r) => r.session_id))
  }

  /** Every word of a reading besides its text and quotes: slot, condition, detail keys and values, the names it is filed under. */
  wordsOf(factID) {
    const fact = this.fact(factID)
    if (!fact) return []
    const out = new Set([fact.slot, fact.condition].filter((v) => typeof v === "string" && v))
    const walk = (v) => (Array.isArray(v) ? v.forEach(walk) : v && typeof v === "object" ? Object.entries(v).forEach(([k, x]) => (out.add(k), walk(x))) : typeof v === "string" && v && out.add(v))
    walk(fact.detail)
    // every name it is filed under as stored with it, aliases too, installed in the shared table or not (95a 3)
    for (const e of fact.entities ?? []) {
      out.add(String(e?.name ?? e))
      if (Array.isArray(e?.aliases)) for (const a of e.aliases) out.add(String(a))
    }
    for (const r of this.db.query("SELECT DISTINCT e.name FROM entities e JOIN fact_entities f ON f.entity_id = e.id WHERE f.fact_id = ?").all(factID)) out.add(r.name)
    for (const r of this.db.query("SELECT DISTINCT a.shown FROM entity_aliases a JOIN fact_entities f ON f.entity_id = a.entity_id WHERE f.fact_id = ?").all(factID)) if (r.shown) out.add(r.shown)
    return [...out]
  }

  /** The conversations a catch-up began on and has not finished (`set`: noted; null: done). */
  catchUpPending(set, at = []) {
    if (set === undefined) return JSON.parse(this.get("catchup:pending") ?? "[]")
    if (set === null) this.db.query("DELETE FROM meta WHERE key IN ('catchup:pending', 'catchup:at')").run()
    else
      this.db.transaction(() => {
        this.set("catchup:pending", JSON.stringify([...new Set([...this.catchUpPending(), ...set])]))
        this.set("catchup:at", JSON.stringify([...new Set([...this.catchUpChanged(), ...at])]))
      })()
  }
  /** The messages ("session seq") Core changed in a catch-up not finished. */
  catchUpChanged() {
    return JSON.parse(this.get("catchup:at") ?? "[]")
  }

  /** Core's withdrawals this file took in last: keyed hash → "session seq" of its message ("1" when noted by an older Memory). */
  seenWithdrawals() {
    return new Map(this.db.query("SELECT key, value FROM meta WHERE key LIKE 'core-seen:%'").all().map((r) => [r.key, r.value]))
  }
  noteWithdrawals(now) {
    this.db.transaction(() => {
      this.db.query("DELETE FROM meta WHERE key LIKE 'core-seen:%'").run()
      for (const [k, v] of now) this.set(k, v)
    })()
  }

  /** What is held back of a conversation's messages: {n, fact_id, evidence} (its words, to be screened when Core erases some). */
  heldIn(sessionID) {
    return this.db.query("SELECT n, fact_id, evidence FROM core_holds WHERE session_id = ?").all(sessionID)
  }
  dropHold(n) {
    const h = this.db.query("SELECT fact_id FROM core_holds WHERE n = ?").get(n)
    this.db.query("DELETE FROM core_holds WHERE n = ?").run(n)
    if (h) this.settleHeld(h.fact_id)
  }

  /** Whether a withdrawal of this conversation is still to be handed to Core (then Core's screen does not know it yet). */
  waitingIn(sessionID) {
    return !!this.db.query("SELECT 1 FROM core_withdrawals WHERE session_id = ? AND sent_at IS NULL LIMIT 1").get(sessionID)
  }

  rebuildRestorableNotices() {
    if (this.get("passages:restorable")) return
    this.db
      .query("UPDATE progress SET passages = 0 WHERE session_id IN (SELECT DISTINCT session_id FROM chunks WHERE instr(text, ?) > 0 OR instr(text, ?) > 0)")
      .run("[withdrawn: the user asked not to recall this]", RETRACTED)
    this.set("passages:restorable", "1")
  }

  /**
   * When and as whom a message was said, as Core gave it ({type, at}), from what Memory keeps of it: its passages, the evidence
   * read from it, or a withdrawal queued for it. A fork's copy keeps both (withdraw.mjs copiesIn): that is how the copies are
   * found once the message itself is gone (80a 1). Null: nothing is kept.
   */
  heardOf(sessionID, seq) {
    const row =
      this.db.query("SELECT role, at FROM chunks WHERE session_id = ? AND seq = ? LIMIT 1").get(sessionID, seq) ??
      this.db.query("SELECT role, at FROM evidence WHERE session_id = ? AND seq = ? AND at IS NOT NULL LIMIT 1").get(sessionID, seq)
    if (row) return { type: row.role, at: row.at }
    const kept = this.db.query("SELECT heard FROM core_withdrawals WHERE session_id = ? AND seq = ? AND heard IS NOT NULL LIMIT 1").get(sessionID, seq)?.heard
    if (!kept) return null
    const cut = kept.indexOf(" ")
    return { type: kept.slice(0, cut), at: Number(kept.slice(cut + 1)) }
  }

  /**
   * `fn` (synchronous) as the one place a withdrawal Memory queues for Core is written: inside Core's withdrawal.withdrawing (after
   * every request under way has been handed off, none admitted meanwhile; engine.mjs ordered), or, for what only notes withdrawals
   * Core has already recorded under it, inside Core's own stable commit (purge.mjs). A store told so (`requireOrdered`, set when
   * Core offers withdrawing) refuses a queued withdrawal anywhere else (133a 2).
   */
  ordering(fn) {
    this.orderedDepth = (this.orderedDepth ?? 0) + 1
    try {
      return fn()
    } finally {
      this.orderedDepth--
    }
  }
  // `asked`: when the user asked for it, where it is queued later than that (a copy read after, a row recovered): Core takes the
  // user's message before that time for the request, never what they said since (5.194 run: the reply copying an erased message was
  // read after the user said again what was to stay, and that was taken for the request)
  queueWithdrawal(sessionID, seq, scope, kind, part = null, text = null, factID = null, message = null, { recovered = false, asked = null } = {}) {
    if (!sessionID || seq === null || seq === undefined) return
    // or staged (`staging`: an erase worked out away from the request thread, erase-apart.mjs): written with its transaction, held
    // back from Core until it is published as Core records a withdrawal (publishStaged; 257a 1)
    if (this.requireOrdered && !this.orderedDepth && !this.staging)
      throw Object.assign(new Error("a withdrawal for Core is queued only as Core records one (store.ordering)"), { code: "UNORDERED" })
    const heard = this.heardOf(sessionID, seq)
    const passage = scope !== "turn" && Number.isInteger(part) && typeof text === "string" && text
    // A stretch keeps each place it has in its message (keyed digests of the clauses it is widened to, as Core is sent them): on
    // delivery each is found whole, or carried out by Core, or the message changed under it and goes whole (withdraw.mjs).
    const places = scope === "stretch" && passage && typeof message === "string" ? stretchPlaces(message, text).map((w) => this.withdrawalDigest(createHash("sha256").update(w).digest("hex")).slice(0, 16)) : null
    // a reviewed erase's quote (queued as it is confirmed: askedAt), in the same transaction as the check that the plan is still
    // the one reviewed: for each target delivery takes (its message; with Core holding it no more, each fork copy), the very
    // clauses delivery would send there, by the one rule (quotedIn), or "whole" where it is not found; and the copies the review
    // took whole (207a 1: a clause grown since, "I like cats at my farm", is more than was reviewed)
    // Each target also keeps the digest of its text as reviewed: a message that goes whole is checked against it, by Core too
    // (expect), where it is recorded (208a 3); a whole message is planned as a quote is. A reviewed erase whose plan cannot be
    // taken is not confirmed (208a 3: a plan lost to a failed read let delivery go wider than reviewed).
    const planned = (() => {
      if (kind !== "erase" || this.askedAt == null || !this.coreSaid || !(scope === "turn" || !passage || (passage && scope === "quote"))) return null
      // within a plan each text is hashed once and spent (254a 1)
      const sha = (t) => this.textSha(t)
      this.step()
      try {
        const quote = passage && scope === "quote"
        const digest = quote ? this.quoteDigest(text) : null
        const spans = (t) => {
          if (!quote) return "whole"
          // within a plan, as its review placed it (the same places, met again at no cost: 251a 1); otherwise as delivery finds it
          const s = this.plan
            ? (this.stretchesIn(t, this.keyIn(text).key) ?? []).map((st) => this.pieceSha(t, st.from, st.to))
            : quotedIn(t, text.length, digest, (x) => this.withdrawalDigest(x), "quote", text).map((p) => p.sha256)
          return s.length ? [...new Set(s)].sort() : "whole"
        }
        const said = this.coreSaid(sessionID, seq)
        const targets = {}
        if (typeof said === "string") targets[`${sessionID} ${seq}`] = { spans: spans(said), text: sha(said) }
        else
          for (const c of this.copiesKnown(sessionID, seq)) {
            const t = this.copyText(c.session, c.seq)
            if (typeof t === "string") targets[`${c.session} ${c.seq}`] = { spans: spans(t), text: sha(t) }
          }
        if (!Object.keys(targets).length) return null
        const key = quote ? quoteKey(text).key : null
        const whole = typeof said === "string" && key ? this.planQuote(sessionID, seq, heard, [key]).slice(1).filter((p) => p.whole).map((p) => `${p.session} ${p.seq}`).sort() : []
        // every copy the withdrawal reaches, as reviewed: Core takes a copy that no longer holds the words whole, so each is held to
        // its text where Core records it (family), and one changed since waits for the user (209a 1)
        const copies = {}
        for (const c of this.copiesKnown(sessionID, seq)) {
          const t = this.copyText(c.session, c.seq)
          if (typeof t === "string") copies[c.session] = sha(t)
        }
        if (typeof said === "string") copies[sessionID] = sha(said)
        return JSON.stringify({ targets, whole, copies, clauses: 2 })
      } catch (error) {
        throw unplannable(`what the erase takes could not be planned where it is confirmed (${error?.message ?? error})`)
      }
    })()
    this.db
      .query("INSERT INTO core_withdrawals(session_id, seq, scope, kind, part, digest, at, fact_id, heard, recovered, planned, op, staged) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
      .run(sessionID, seq, passage ? scope : "turn", kind, passage ? part : null, passage ? (scope === "quote" ? this.quoteDigest(text) : scope === "stretch" ? [this.withdrawalDigest(text), this.withdrawalDigest(createHash("sha256").update(text).digest("hex")), [...tokens(text)].map((w) => this.withdrawalDigest(w).slice(0, 16)).join(","), ...(places?.length ? [places.join(",")] : [])].join(".") : this.withdrawalDigest(text)) : null, Math.min(now(), this.askedAt ?? Infinity, asked ?? Infinity), factID, heard ? `${heard.type} ${heard.at}` : null, recovered ? 1 : 0, planned, this.eraseOp ?? null, this.staging ?? null)
  }

  /**
   * The user's words a fact came from, withdrawn in Core: the quoted passage where it carries the fact, so what else they said
   * in that message stays (2026-12-13, G-DEL: three hosts told in one message, one erased, and the two others went with it);
   * the whole message where it may not ("记住这个" after the sentence that says it).
   */
  withdrawEvidence(fact, e, kind, within = null) {
    // every excerpt of one place in one transaction: queued all, or none (a stop between two leaves no half; 135a 3)
    this.db.transaction(() => {
      for (const w of this.withdrawalsOf(fact, e, within)) this.queueWithdrawal(e.session_id, e.seq, w.scope, kind, w.text?.length ?? null, w.text, fact.id)
      this.toldPlace(fact.id, e.session_id, e.seq, kind)
    })()
  }

  /** The place of a fact noted as told whole (told_places), in the transaction that queued it. */
  toldPlace(factID, sessionID, seq, kind) {
    if (!factID || !sessionID || seq === null || seq === undefined) return
    this.db.query("INSERT OR IGNORE INTO told_places(fact_id, session_id, seq, kind) VALUES (?, ?, ?, ?)").run(factID, sessionID, seq, kind)
  }

  /**
   * What withdrawEvidence queues for one place of a fact's evidence: [{scope: "quote", text} …] or [{scope: "turn"}]. `within`: the
   * places an erase the user asked for takes (goesWithAll), for a reading that goes along with it, not asked for itself: where every
   * clause of its quote lies in what those take (coveredBy), its quote goes as it is, nothing wider, whether or not it carries all the
   * reading says. The whole message is for a memory the user asked to erase whose quote does not hold it ("never less than asked");
   * a reading that only stands on the erased words was not asked for, and taking the rest of the message for it took what the user
   * said beside them (the 5.220 G-DEL run: "the user wants the host names quoted back", read from the clause that named the staging
   * host, took the whole message, the backup and metrics hosts with it, and the review asked the user to erase all of it).
   */
  withdrawalsOf(fact, e, within = null) {
    const all = [...(fact.evidence ?? []), ...(fact.id ? this.heldOf(fact.id) : [])]
    // each other piece of evidence read for its values, each excerpt against the others: spent (254a 1)
    this.step(all.reduce((n, o) => n + String(o.quote ?? "").length, 0) + String(e.quote ?? "").length * 4)
    const parts = String(e.quote ?? "").split(EXCERPTS)
    // nothing of its own: what covers it is withdrawn already, and its quote, sent by its words, would be found at every place those
    // words are said, clauses beside the covered one too (238a 1: "the red car" took "I painted the red car green" as well)
    if (this.coveredWithin(within, e, fact)) return []
    // a quote of more excerpts than a memory is read from, or a memory longer than any statement, is not weighed excerpt by excerpt:
    // its message goes whole, as reviewed (256a 1: 5000 excerpts of a 48 000-character fact weighed for 9 s)
    if (parts.length > EXCERPTS_MAX || String(fact.text ?? "").length > FACT_CHARS) return [{ scope: "turn", text: null }]
    // each excerpt of the quote is a passage of its own (EXCERPTS); one that does not carry the fact takes the whole message
    // the values the fact's other quotes say: each quote need carry only its share (184a 2)
    // Only a missing exact value needs the other sources. Keep the full budget charge above
    // even when no value is missing, and never share a result across evidence or plans.
    let elsewhere
    const elsewhereHas = (value) => {
      if (!elsewhere) {
        elsewhere = new Set()
        for (const o of all) {
          if (o === e || !o.quote || (o.session_id === e.session_id && o.seq === e.seq && o.quote === e.quote)) continue
          for (const v of valuesIn(o.quote)) elsewhere.add(v)
        }
      }
      return elsewhere.has(value)
    }
    // and the other excerpts of this very quote: each says its part (185a 4). Each excerpt's values read once, and what the others
    // say counted, not gathered again for each excerpt (255a 1: thousands of excerpts, each reading all the others)
    const said = parts.map((q) => (this.step(q.length), valuesIn(q)))
    const times = new Map()
    for (const vs of said) for (const v of vs) times.set(v, (times.get(v) ?? 0) + 1)
    const others = (i) => ({ has: (v) => elsewhereHas(v) || (times.get(v) ?? 0) - (said[i].has(v) ? 1 : 0) > 0 })
    if (!parts.every((q, i) => (this.step(q.length + String(fact.text ?? "").length), carries(q, fact.text, others(i))))) return [{ scope: "turn", text: null }]
    return parts.map((q) => ({ scope: "quote", text: parts.length === 1 ? this.withdrawalQuote(fact, e) : q }))
  }

  /** The keyed digest a queued passage is matched by (not a plain hash: erased words must not be guessable from it). */
  withdrawalDigest(text) {
    return createHmac("sha256", this.secret).update(`withdraw:${text}`).digest("hex")
  }

  /** A quote's digest, and the length and digest of its key (quoteKey), by which it is found where only spacing, width or
   *  quotation marks differ (181a 1). The first part alone is the exact quote's. */
  quoteDigest(text) {
    const { key } = this.keyIn(text)
    // `k2`: the key as it is now, characters kept (190a 1); a row without it was keyed width-folded and is found by its exact words
    return key ? `${this.withdrawalDigest(text)}.${key.length}.${this.withdrawalDigest(`key2:${key}`)}.k2` : this.withdrawalDigest(text)
  }

  /**
   * The withdrawals Core has not taken yet, oldest first: those published (a staged one is not sent before it is). `staged`: staged
   * ones too, for whatever holds a request back (withdraw.mjs undelivered; 259a 1): one staged holds it back as one published does.
   */
  pendingWithdrawals(limit = 200, after = 0, { staged = false } = {}) {
    return this.db.query(`SELECT n, session_id, seq, scope, kind, part, digest, outcome, fact_id, recovered, resolved, at, planned, op FROM core_withdrawals WHERE sent_at IS NULL${staged ? "" : " AND staged IS NULL"} AND n > ? ORDER BY n LIMIT ?`).all(after, limit)
  }

  /**
   * The withdrawals an erase worked out away from the request thread queued (erase-apart.mjs; 257a 1), published: from now on they
   * are Core's to take. Called as Core records a withdrawal (store.ordering: after every request under way has gone, none admitted
   * until it returns), so that each is recorded either before a request's check or after that request has gone (132a 2, 133a 2).
   * Until then each counts as waiting for whatever Memory holds back (a conversation it does not read, a turn it keeps out, a
   * summary it does not write: they read every row not sent) and is never sent to Core. `op`: one erase's; none, every one left
   * (one whose publishing was cut short: published at the next start or sending). How many were published.
   */
  publishStaged(op = null, limit = -1) {
    if (this.requireOrdered && !this.orderedDepth)
      throw Object.assign(new Error("a staged withdrawal is published only as Core records one (store.ordering)"), { code: "UNORDERED" })
    // `limit` of them, oldest first (the server publishes a few per ordered step: 273a 5); the rest stay staged, waiting, never sent
    return op == null
      ? this.db.query("UPDATE core_withdrawals SET staged = NULL WHERE n IN (SELECT n FROM core_withdrawals WHERE staged IS NOT NULL ORDER BY n LIMIT ?)").run(limit).changes
      : this.db.query("UPDATE core_withdrawals SET staged = NULL WHERE n IN (SELECT n FROM core_withdrawals WHERE staged = ? ORDER BY n LIMIT ?)").run(String(op), limit).changes
  }

  /** A fact's words only, nothing else of it read (its evidence is not loaded); null when there is none (server.mjs memory_forget). */
  factText(id) {
    const t = this.db.query("SELECT text FROM facts WHERE id = ?").get(String(id))?.text
    return typeof t === "string" ? t : null
  }

  /** Whether a fact of this id is in the file, whatever its state: its row only, nothing of it read (server.mjs memory_forget). */
  factThere(id) {
    return !!this.db.query("SELECT 1 FROM facts WHERE id = ?").get(String(id))
  }

  /**
   * A forget's receipt (forget-plan.mjs): what it did, by id only, written in its own transaction under the caller's name for it. A
   * caller whose worker ended before it answered reads it: written, the forget was done, and is published and told as done;
   * missing, nothing was (258a 1). Taken away once told; those left by a process that ended, at the next start.
   */
  forgetReceipt(op, receipt) {
    this.set(`forget_op:${op}`, JSON.stringify(receipt))
  }
  /**
   * At a start: every forget's receipt left by a process that ended is a forget whose answer never came; kept as one to tell the user
   * (forgetsUntold), its count only (263a 3).
   */
  /**
   * Every forget's receipt, taken stock of (forget-plan.mjs inventoryReceipts, in a worker; 265a): its answer in the conversation
   * (`delivered(op, session)`: Core holds it) retires it; one whose Memory is gone and whose answer is not there becomes a forget to
   * tell the user; one whose Memory can still answer stays, and is taken stock of again later. { retired, untold, waiting }.
   */
  untellForgets(delivered = null) {
    const out = { retired: 0, untold: 0, waiting: 0 }
    // Core not readable: whether an answer is there is not known; nothing is decided (266a 3)
    if (typeof delivered !== "function") return { ...out, unknown: true }
    // a forget's receipt, a review's mark, and the whole-message notices a forget's answer carried: kept until Core holds that answer,
    // or its Memory has gone without it (266a 1, 2). One operation's entries settled together, in one transaction: never one of them
    // told and another left (267a 1)
    const ops = new Map()
    for (const { key, value } of this.db.query("SELECT key, value FROM meta WHERE key LIKE 'forget\\_op:%' ESCAPE '\\' OR key LIKE 'review\\_op:%' ESCAPE '\\' OR key LIKE 'whole\\_for:%' ESCAPE '\\' OR key LIKE 'prompt\\_for:%' ESCAPE '\\'").all()) {
      const op = key.slice(key.indexOf(":") + 1)
      let was = null
      try { was = JSON.parse(value) } catch {}
      if (!ops.has(op)) ops.set(op, [])
      ops.get(op).push({ key, kind: key.slice(0, key.indexOf(":")), value, was })
    }
    for (const [op, entries] of ops) {
      // A damaged outcome is not proof of a no-op. Preserve all of this operation's evidence.
      if (entries.some((e) => e.kind === "forget_op" && !isForgetReceipt(e.was))) {
        out.waiting++
        out.unknown = true
        continue
      }
      // the owner first, then Core: an owner gone records nothing more, so what Core holds then is final (an answer recorded while
      // its owner was still there is found now or the next time)
      const gone = entries.every((e) => ownerGone(e.was?.owner))
      const first = entries.find((e) => e.was?.session)?.was ?? entries[0].was
      // Core's answer: true (held), false (the request carrying it ended without one: 270a 1), or not yet
      const answer = delivered(op, first?.session ?? null, first)
      const there = answer === true
      // false is a failed answer only for a request's prompt; for a forget's or a review's it is "not there yet"
      const lost = (first?.prompt === true && answer === false) || (!there && gone)
      this.db.transaction(() => {
        if (!there && !lost) return void out.waiting++
        if (entries.some((e) => this.get(e.key) !== e.value)) return void out.waiting++
        // Inventory may retire the worker receipt before the mixed-operation coordinator restarts.
        // Transfer its proof in this same transaction. A hold still requires a separate decision.
        const receipt = entries.find((e) => e.kind === "forget_op")
        if (receipt && !this.reconcileMixedReceipt(op, receipt.was)) {
          out.unknown = true
          return void out.waiting++
        }
        for (const { key, kind, was } of entries) {
          if (this.get(key) == null) continue
          if (kind === "whole_for") {
            // told with the answer that carried them, or (that answer lost) told again in a later request (limit 22)
            const ns = Array.isArray(was?.ns) ? was.ns.filter(Number.isInteger) : []
            for (const n of ns) this.db.query("UPDATE core_withdrawals SET told_at = ? WHERE n = ? AND told_at = -1").run(there ? now() : null, n)
          } else if (kind === "prompt_for") {
            // notices a request's prompt carried: told once Core holds its answer; that request lost, to tell again (270a 1)
            const ns = Array.isArray(was?.ns) ? was.ns.filter(Number.isInteger) : []
            for (const n of ns) this.db.query("UPDATE core_withdrawals SET told_at = ? WHERE n = ? AND told_at = -1").run(there ? now() : null, n)
            if (!there) for (const u of Array.isArray(was?.untold) ? was.untold : []) if (typeof u?.key === "string" && this.get(u.key) == null) this.set(u.key, u.value)
          } else if (!there) {
            if (kind === "forget_op") {
              const done = was?.done?.length ?? 0
              if (done) this.set(`forget_untold:${op}`, JSON.stringify({ done }))
            } else this.set(`forget_untold:${op}`, JSON.stringify({ review: true }))
          }
          this.db.query("DELETE FROM meta WHERE key = ?").run(key)
        }
        if (there) out.retired++
        else out.untold++
      })()
    }
    return out
  }
  /** Whether any receipt waits to be taken stock of (a range on the key: nothing else read). */
  receiptsWaiting() {
    return !!this.db.query("SELECT 1 FROM meta WHERE (key >= 'forget_op:' AND key < 'forget_op;') OR (key >= 'review_op:' AND key < 'review_op;') OR (key >= 'whole_for:' AND key < 'whole_for;') OR (key >= 'prompt_for:' AND key < 'prompt_for;') LIMIT 1").get()
  }
  /**
   * The whole-message notices a forget's answer carries: held (told_at -1) until Core holds that answer, then told; its answer lost,
   * untold again, for a later request (untellForgets; 266a 1).
   */
  claimWhole(op, owner, session, limit = 50) {
    // only what this operation itself took from untold is its own: another process that took a row first keeps it (268a 2)
    return this.db.transaction(() => {
      const claim = this.db.query("UPDATE core_withdrawals SET told_at = -1 WHERE n = ? AND told_at IS NULL")
      const rows = this.wholeUntold(limit).filter((r) => claim.run(r.n).changes === 1)
      if (rows.length) this.set(`whole_for:${op}`, JSON.stringify({ owner, session, ns: rows.map((r) => r.n) }))
      return rows
    })()
  }
  /** At most `limit` of them: { key, done, review }. */
  forgetsUntold(limit = 20) {
    return this.db.query("SELECT key, value FROM meta WHERE key LIKE 'forget\\_untold:%' ESCAPE '\\' ORDER BY key LIMIT ?").all(limit).map((r) => {
      let v = null
      try { v = JSON.parse(r.value) } catch {}
      return { key: r.key, done: Number(v?.done ?? 0) || 0, review: v?.review === true }
    })
  }
  toldForgets(rows) {
    for (const { key } of rows) this.db.query("DELETE FROM meta WHERE key = ?").run(key)
  }
  /**
   * The notices a request's system prompt carried, taken with that request (`op`): whole-message notices claimed (only those still
   * untold), untold forgets moved into the receipt. Settled by the request's answer in Core (`mark`: where it is to be found;
   * forget-plan.mjs answerOf): told when it is there, told again when the request ended without one, or its process has gone (270a 1).
   */
  claimForPrompt(op, { whole = [], untold = [] }, { owner, session, mark }) {
    return this.db.transaction(() => {
      const claim = this.db.query("UPDATE core_withdrawals SET told_at = -1 WHERE n = ? AND told_at IS NULL")
      const ns = whole.filter((r) => claim.run(r.n).changes === 1).map((r) => r.n)
      const moved = []
      for (const { key } of untold) {
        const value = this.get(key)
        if (value == null) continue
        moved.push({ key, value })
        this.db.query("DELETE FROM meta WHERE key = ?").run(key)
      }
      // keyed by its conversation: the next request of it settles it (promptsOf, settlePrompt; 271a 1)
      if (ns.length || moved.length) this.set(`prompt_for:${session} ${op}`, JSON.stringify({ owner, session, mark: mark ?? null, prompt: true, ns, untold: moved }))
      return { ns, untold: moved.length }
    })()
  }
  /** A conversation's notices taken with an earlier request of it, not settled yet: [{ key, was }] (by key: nothing else read). */
  promptsOf(session) {
    return this.db.query("SELECT key, value FROM meta WHERE key >= ? AND key < ?").all(`prompt_for:${session} `, `prompt_for:${session}!`).map((r) => {
      let was = null
      try { was = JSON.parse(r.value) } catch {}
      return { key: r.key, was }
    })
  }
  /** Settled: told (its request's answer is in Core), or given back to be told again. */
  settlePrompt(key, told) {
    this.db.transaction(() => {
      const value = this.get(key)
      if (value == null) return
      let was = null
      try { was = JSON.parse(value) } catch {}
      for (const n of Array.isArray(was?.ns) ? was.ns.filter(Number.isInteger) : []) this.db.query("UPDATE core_withdrawals SET told_at = ? WHERE n = ? AND told_at = -1").run(told ? now() : null, n)
      if (!told) for (const u of Array.isArray(was?.untold) ? was.untold : []) if (typeof u?.key === "string" && this.get(u.key) == null) this.set(u.key, u.value)
      this.db.query("DELETE FROM meta WHERE key = ?").run(key)
    })()
  }

  /** A text's fingerprint for a receipt: its bytes and a hash, never its words (260a 3). */
  textMark(text) {
    if (typeof text !== "string") return null
    return { b: Buffer.byteLength(text), h: createHash("sha256").update(text).digest("hex") }
  }
  /** A fact's words, only when they are still what `mark` fingerprinted: else null (changed, or gone). Reads no more than it says. */
  textIfSame(id, mark) {
    if (!mark) return null
    const t = this.db.query("SELECT text FROM facts WHERE id = ? AND length(CAST(text AS BLOB)) = ?").get(String(id), mark.b)?.text
    return typeof t === "string" && createHash("sha256").update(t).digest("hex") === mark.h ? t : null
  }
  forgetReceiptOf(op) {
    const v = this.get(`forget_op:${op}`)
    if (v == null) return null
    let receipt
    try { receipt = JSON.parse(v) } catch {}
    if (!isForgetReceipt(receipt))
      throw Object.assign(new Error("Unreadable forget receipt"), { code: "erase_outcome_unknown" })
    return receipt
  }
  // Called under the inventory transaction. No schema installation and no deletion on a read path.
  reconcileMixedReceipt(op, receipt) {
    if (!this.db.query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'erase_mixed_ops'").get()) return true
    const row = this.db.query("SELECT session_id, fallback_ids FROM erase_mixed_ops WHERE op_id = ? AND state IN ('in_flight', 'fallback_failed_recovery_needed')").get(op)
    if (!row) return true
    const ids = JSON.parse(row.fallback_ids)
    if (!mixedProof(receipt, ids, row.session_id)) return false
    this.db.query("UPDATE erase_mixed_ops SET state = 'fallback_committed_atom_held', error = NULL, updated_at = ? WHERE op_id = ? AND state IN ('in_flight', 'fallback_failed_recovery_needed')").run(Date.now(), op)
    return true
  }
  mixedForgetProof({ operationId, ids, sessionId }) {
    const receipt = this.forgetReceiptOf(operationId)
    if (!mixedProof(receipt, ids, sessionId)) return null
    return { operationId, status: "committed", done: receipt.done.map(([id]) => id) }
  }
  dropForgetReceipt(op = null) {
    if (op == null) this.db.query("DELETE FROM meta WHERE key LIKE 'forget\\_op:%' ESCAPE '\\'").run()
    else this.db.query("DELETE FROM meta WHERE key = ?").run(`forget_op:${op}`)
  }

  /** Whether any staged withdrawal waits to be published (publishStaged). */
  stagedLeft() {
    return !!this.db.query("SELECT 1 FROM core_withdrawals WHERE staged IS NOT NULL LIMIT 1").get()
  }

  /** The held erases that wait for the user or for their conversations to go: [{n, session_id, outcome}]. */
  heldWaiting() {
    return this.db.query("SELECT n, session_id, outcome FROM core_withdrawals WHERE sent_at IS NULL AND COALESCE(recovered, 0) = 1 AND scope = 'turn' AND kind = 'erase' AND resolved IS NULL ORDER BY n").all()
  }
  /** Whether any held erase waits (an index of them only). */
  anyHeld() {
    return this.db.query("SELECT n, session_id, outcome FROM core_withdrawals WHERE sent_at IS NULL AND COALESCE(recovered, 0) = 1 AND scope = 'turn' AND kind = 'erase' AND resolved IS NULL ORDER BY n LIMIT 1").get() ?? null
  }
  /** A held erase that holds back this conversation: said in it, or noted as held by it. By index, of this conversation only. */
  heldFor(sessionID) {
    return this.db.query("SELECT n, session_id, outcome FROM core_withdrawals WHERE session_id = ? AND sent_at IS NULL AND COALESCE(recovered, 0) = 1 AND scope = 'turn' AND kind = 'erase' AND resolved IS NULL LIMIT 1").get(sessionID)
      ?? this.db.query("SELECT w.n, w.session_id, w.outcome FROM held_holders h JOIN core_withdrawals w ON w.n = h.n WHERE h.session_id = ? AND h.gone = 0 AND h.open = 1 AND w.sent_at IS NULL AND COALESCE(w.recovered, 0) = 1 AND w.scope = 'turn' AND w.kind = 'erase' AND w.resolved IS NULL LIMIT 1").get(sessionID)
      ?? null
  }

  /** The conversations noted as holding a held erase's words, not gone; with `all`, the gone ones too. */
  /** Its holders still noted there, past `after`, at most `limit` (by its key: a page of them; 274a 2). */
  heldHoldersPage(n, after = "", limit = 200) {
    return this.db.query("SELECT session_id AS s FROM held_holders WHERE n = ? AND gone = 0 AND session_id > ? ORDER BY session_id LIMIT ?").all(n, after, limit).map((r) => r.s)
  }
  /** Whether any holder of it is still noted there (one probe). */
  anyHolderThere(n) {
    return !!this.db.query("SELECT 1 FROM held_holders WHERE n = ? AND gone = 0 LIMIT 1").get(n)
  }
  heldHoldersOf(n, { all = false } = {}) {
    return this.db.query(`SELECT session_id AS s FROM held_holders WHERE n = ? ${all ? "" : "AND gone = 0"} ORDER BY session_id`).all(n).map((r) => r.s)
  }

  /** Notes what was found: `there` added, `gone` added or marked gone. Only ever adds: a writer with an older view removes
   * nothing another noted, and gone is for good (143a 1). */
  noteHeldHolders(n, there, gone) {
    this.db.transaction(() => {
      for (const s of there) this.db.query("INSERT OR IGNORE INTO held_holders(n, session_id) VALUES (?, ?)").run(n, s)
      for (const s of gone) this.db.query("INSERT INTO held_holders(n, session_id, gone) VALUES (?, ?, 1) ON CONFLICT(n, session_id) DO UPDATE SET gone = 1").run(n, s)
    })()
  }

  /** Where a queued withdrawal stands: {session_id, held (an erase that waits for the user's decision), resolved, sent, outcome}, or null. */
  /**
   * What Core holds of the erase row n belongs to, row n's own included (212a 1): every claim of every row of its operation (of
   * the row alone without one) that Core holds (`holds(line)`: its row, or its pending note, which Core completes at its next
   * start; one admitted that Core never recorded is not, 211a 2). {messages: [{session_id, message_id}] (each message once),
   * withdrawals: how many Core records, rows: [n]}. `holds` throws where Core cannot be read: then nothing is said (212a 2).
   */
  //
  // `copies(session, message)`: where Core's view carries the same withdrawal too, its fork copies ([{session_id, message_id}],
  // `unresolved` where a fork's copy cannot be told): they are taken back as well, and named (213a 2). Unresolved, the receipt says
  // so (`unresolved`) rather than count less as all.
  takenIn(n, holds, copies = () => []) {
    const op = this.db.query("SELECT op FROM core_withdrawals WHERE n = ?").get(n)?.op
    const claims = op
      ? this.db.query("SELECT c.line, c.n, c.session_id, c.message_id, c.seq FROM withdrawal_claims c JOIN core_withdrawals w ON w.n = c.n WHERE w.op = ? ORDER BY c.at").all(op)
      : this.db.query("SELECT line, n, session_id, message_id, seq FROM withdrawal_claims WHERE n = ? ORDER BY at").all(n)
    const held = claims.filter((c) => holds(c.line))
    const found = new Map()
    let unresolved = false
    for (const c of held) {
      found.set(`${c.session_id} ${c.message_id}`, { session_id: c.session_id, message_id: c.message_id })
      const more = copies(c.session_id, c.message_id, c.seq)
      if (more.unresolved) unresolved = true
      for (const m of more) found.set(`${m.session_id} ${m.message_id}`, m)
    }
    return { messages: [...found.values()], withdrawals: held.length, rows: [...new Set(held.map((c) => c.n))], ...(unresolved ? { unresolved: true } : {}) }
  }

  // A keep decision applies to every unsent row of an operation and its
  // receipt can name already delivered copies. Authorize the same set.
  heldVisible(n, reader, receipt, copies, how) {
    const root = this.db.query("SELECT op FROM core_withdrawals WHERE n=?").get(n)
    // Old claims can predate sequence numbers. Only an unrestricted KEEP may
    // leave an unknown historical copy alone. Never infer WHOLE from it.
    const keep = how === "keep" && reader.onlySession == null
    if (!root || (receipt?.unresolved && !keep) || receipt?.messages?.some((m) => !reader.session(m.session_id))) return false
    const rows = root.op
      ? this.db.query("SELECT n, session_id, seq FROM core_withdrawals WHERE op=?").all(root.op)
      : this.db.query("SELECT n, session_id, seq FROM core_withdrawals WHERE n=?").all(n)
    try {
      return rows.length > 0 && rows.every((r) => {
        if (!reader.session(r.session_id) || this.heldHoldersOf(r.n, { all: true }).some((s) => !reader.session(s))) return false
        const forks = copies(r.session_id, r.seq)
        return (!forks.unresolved || keep) && forks.every((c) => reader.session(c.session))
      })
    } catch { return false }
  }

  /** A held erase decided before, with what it said then (its receipt): {session_id, resolved, receipt} or null (213a 1). */
  heldDecision(n) {
    const row = this.db.query("SELECT session_id, resolved, receipt FROM core_withdrawals WHERE n = ?").get(n)
    if (!row?.resolved || row.receipt == null) return null
    let receipt = null
    try { receipt = JSON.parse(row.receipt) } catch { /* left null */ }
    return { session_id: row.session_id, resolved: row.resolved, receipt }
  }

  /**
   * Whether row n may still be recorded by Core: asked by Core last, in the hold its record runs in (Core withdraw `admit`), so a
   * decision to keep it, taken in the same hold, comes before or after, never between (210a 2). The line Core records it under is
   * noted (a claim): whether Core holds it is read from Core when it matters, never taken from the claim (211a 2).
   */
  admitWithdrawal(n, line, { session, message, seq } = {}) {
    return this.db.transaction(() => {
      const row = this.db.query("SELECT resolved, sent_at FROM core_withdrawals WHERE n = ?").get(n)
      if (!row || row.sent_at != null || row.resolved === "keep") return false
      if (typeof line === "string" && line)
        this.db.query("INSERT OR IGNORE INTO withdrawal_claims(line, n, session_id, message_id, at, seq) VALUES (?, ?, ?, ?, ?, ?)").run(line, n, String(session ?? ""), String(message ?? ""), Date.now(), Number.isInteger(seq) ? seq : null)
      this.db.query("UPDATE core_withdrawals SET claimed = 1 WHERE n = ?").run(n)
      return true
    }).immediate()
  }

  withdrawalState(n) {
    const row = this.db.query("SELECT session_id, scope, kind, COALESCE(recovered, 0) AS recovered, resolved, sent_at, outcome, planned FROM core_withdrawals WHERE n = ?").get(n)
    // a reviewed erase whose message changed under it waits for the user too (206a 2): told by its outcome, "held #N: …"
    const changed = !!row?.planned && row.sent_at == null && String(row.outcome ?? "").startsWith(`held #${n}:`)
    // an older Memory's erase whose fork copies cannot be told (withdraw.mjs deliver; 237a 2)
    const recovered = !!row?.recovered && row.scope === "turn" && row.kind === "erase" && row.sent_at == null && String(row.outcome ?? "").startsWith(`held #${n}:`)
    return row
      ? { session_id: row.session_id, held: changed || recovered, changed, resolved: row.resolved ?? null, sent: row.sent_at != null, outcome: row.outcome ?? null }
      : null
  }

  /**
   * The erases that wait for the user's decision: [{n, session_id, seq}]: a reviewed one whose message changed under it (206a 2),
   * and an older Memory's whose message is gone and whose fork copies cannot be told (237a 2). Any other older Memory's erase
   * waits for nobody: it goes whole (withdraw.mjs deliver; the user's decision of 2026-12-17).
   */
  heldErases() {
    return this.db.query("SELECT n, session_id, seq FROM core_withdrawals WHERE sent_at IS NULL AND kind = 'erase' AND resolved IS NULL AND (planned IS NOT NULL OR (COALESCE(recovered, 0) = 1 AND scope = 'turn')) AND substr(COALESCE(outcome, ''), 1, length('held #' || n || ':')) = 'held #' || n || ':' ORDER BY n").all()
  }

  /** The user's decision on a held erase: 'keep' (its words may stay). Whether it was this one's to make (none was made before). */
  // `receipt`: what of the erase Core held when it was decided, kept with the decision in the same transaction: a retry, or one after
  // a failure past the decision, says it again (213a 1)
  resolveHeld(n, how, receipt = null) {
    const said = receipt == null ? null : JSON.stringify(receipt)
    // a reviewed erase whose message changed: keep (nothing more is taken) or whole (the user agrees the message goes whole)
    if (this.withdrawalState(n)?.changed) {
      if (how !== "keep" && how !== "whole") throw new Error("a changed erase is decided keep or whole")
      // keep is the erase's, not one row's: nothing more of it is taken back, every row of it still unsent included (209a 2)
      const op = this.db.query("SELECT op FROM core_withdrawals WHERE n = ?").get(n)?.op
      return this.db.transaction(() => {
        const done = this.db.query("UPDATE core_withdrawals SET resolved = ?, receipt = ? WHERE n = ? AND sent_at IS NULL AND planned IS NOT NULL AND resolved IS NULL").run(how, said, n).changes > 0
        // over a whole decided for another row of it too: the erase's decision is the last one (210a 2). It runs in Core's hold
        // (memory.ordered), as every Core record does: a row Core is recording asked (admitWithdrawal) before this, or asks after
        if (done && how === "keep" && op) this.db.query("UPDATE core_withdrawals SET resolved = 'keep', receipt = CASE WHEN resolved = 'keep' THEN receipt ELSE ? END WHERE op = ? AND sent_at IS NULL").run(said, op)
        return done
      })()
    }
    // an older Memory's erase held because its fork copies cannot be told (237a 2): keep only, nothing is placed by a seq alone;
    // any other goes whole and waits for nobody (withdraw.mjs deliver; the user's decision of 2026-12-17)
    if (!this.withdrawalState(n)?.held) return false
    if (how !== "keep") throw new Error("an older Memory's held erase is decided keep; it is done otherwise once no conversation that may hold it is left")
    return this.db.query("UPDATE core_withdrawals SET resolved = ?, receipt = ? WHERE n = ? AND sent_at IS NULL AND recovered = 1 AND scope = 'turn' AND kind = 'erase' AND resolved IS NULL").run(how, said, n).changes > 0
  }
  /**
   * Read again what a partial forget asked for (a Memory before 2026-12-16; its rows are still read), once nothing waits to reach Core: the extraction sees a message as
   * Core screens it, and Core screens only what it holds. A session not read that far yet will be read anyway. Returns how many.
   */
  /** The re-reads waiting, in order ({ session, seq, after, upto }). */
  rereadsPending() {
    return this.db.query("SELECT session, seq, after, upto FROM rereads ORDER BY id").all()
  }
  /**
   * Re-reads applied, `limit` rows past id `from` looked at (rows by id: nothing else read; 272a 2): { done, last, more }. A
   * conversation is read again only once none of what waits to be read again in it waits, all of its rows asked (by its index).
   */
  applyRereads(limit = Infinity, from = 0) {
    // a whole pass (no limit: tests, the command line) looks at every watch due first; a paged one has had them looked at a step at a
    // time (withdraw.mjs advanceWatchesPaged), and one not looked at yet still waits
    if (!Number.isFinite(limit)) while (this.advanceWatches().more);
    return this.db.transaction(() => {
      const pending = Number.isFinite(limit)
        ? this.db.query("SELECT id, session, seq, after, upto FROM rereads WHERE id > ? ORDER BY id LIMIT ?").all(from, limit)
        : this.db.query("SELECT id, session, seq, after, upto FROM rereads WHERE id > ? ORDER BY id").all(from)
      let done = 0
      // each waits only on the withdrawals its own forget queued (75a 4: another one Core cannot take held every re-read); a
      // reader that read the cursor before is fenced by its generation (setProgress `gen`), whatever its lease says (76a 4, 5)
      // and a conversation is read again only once none of what waits to be read again in it waits: moving its cursor back reads
      // every message after, one whose withdrawal has not reached Core included (121a 1); asked of all its rows, wherever they are
      // nor while any withdrawal of it, whoever queued it, has not reached Core (122a 1)
      const heldOf = new Map()
      const held = (session) => {
        // one probe: a re-read of it watching a withdrawal (one sent, not looked at again yet, still counts: 273a 2)
        if (!heldOf.has(session)) heldOf.set(session, !!this.db.query("SELECT 1 FROM rereads WHERE session = ? AND waits_on IS NOT NULL LIMIT 1").get(session) || !!this.waitsIn(session))
        return heldOf.get(session)
      }
      const gone = this.db.query("DELETE FROM rereads WHERE id = ?")
      for (const r of pending) {
        if (held(r.session)) continue
        // a generation boundary whether the cursor moves or not: a reader that already holds the message beyond the cursor (and
        // read it while the reading taken back was still known) writes neither its results nor its cursor (77a 4)
        const at = this.progress(r.session)
        if (at && at.seq >= r.seq) this.setProgress(r.session, { seq: r.seq - 1, status: "pending", attempts: 0, timeouts: 0, backoff_count: 0, next_try_at: null, defer_reason: null, failure_kind: null, error: null })
        else if (!at) this.setProgress(r.session, {})
        this.db.query("UPDATE progress SET gen = gen + 1 WHERE session_id = ?").run(r.session)
        gone.run(r.id)
        done++
      }
      const last = pending.at(-1)?.id ?? from
      return Number.isFinite(limit) ? { done, last, more: pending.length === limit } : done
    })()
  }

  /** Whether an older Memory may have left anything to tell Core (one indexed probe each): none, the start's recovery has nothing to do. */
  anyEarlier() {
    return !!this.db.query("SELECT 1 FROM retracted_turns LIMIT 1").get() || !!this.db.query("SELECT 1 FROM forgotten WHERE erased = 1 AND seq IS NOT NULL AND shingles <> '[]' LIMIT 1").get()
  }



  /** Messages withdrawn whole because they had changed before a part of them was handed on, the user not told yet (limit 22). */
  /** At most `limit`, oldest first: the rest are told the next time (260a 2: what one answer tells is bounded). */
  wholeUntold(limit = 50) {
    return this.db.query("SELECT n, session_id AS session, seq, kind FROM core_withdrawals WHERE sent_at IS NOT NULL AND told_at IS NULL AND outcome LIKE 'message: it had changed%' ORDER BY n LIMIT ?").all(limit)
  }

  /** A message Core withdraws whole on its own (a fork's copy changed alone: core screen.ts), for the user to be told. */
  noteWhole(sessionID, seq, kind) {
    // +seq: by the index of open notices only, never the place's whole history (core_withdrawals_at_place; 269a 2)
    if (this.db.query("SELECT 1 FROM core_withdrawals WHERE session_id = ? AND +seq = ? AND (told_at IS NULL OR told_at = -1) AND outcome LIKE 'message: it had changed%'").get(sessionID, seq)) return
    this.db.query("INSERT INTO core_withdrawals(session_id, seq, scope, kind, part, digest, at, sent_at, outcome) VALUES (?, ?, 'turn', ?, NULL, NULL, ?, ?, 'message: it had changed before this was handed on (a fork''s copy)')").run(sessionID, seq, kind, now(), now())
  }

  toldWhole(rows) {
    // only what is still untold: one a forget's answer claimed meanwhile is that answer's to settle (269a 1)
    for (const { n } of rows) this.db.query("UPDATE core_withdrawals SET told_at = ? WHERE n = ? AND told_at IS NULL").run(now(), n)
  }

  /** How many are not sent yet, counted to `cap` at most (said to the user; never a walk of a long backlog: 269a 3). */
  waitingWithdrawals(cap = 1000) {
    return this.db.query("SELECT COUNT(*) AS n FROM (SELECT 1 FROM core_withdrawals WHERE sent_at IS NULL LIMIT ?)").get(cap).n
  }
  /** Whether any is not sent yet. */
  anyWaiting() {
    return !!this.db.query("SELECT 1 FROM core_withdrawals WHERE sent_at IS NULL LIMIT 1").get()
  }
  /**
   * The first withdrawal not sent yet (staged or not; a taking back holds nothing) that holds back this conversation: of it, or one
   * whose words it is noted as holding. By index, of this conversation only (269a 3).
   */
  waitingFor(sessionID) {
    return this.db.query("SELECT n, outcome FROM core_withdrawals WHERE session_id = ? AND sent_at IS NULL AND kind <> 'retract' LIMIT 1").get(sessionID)
      ?? this.db.query("SELECT w.n, w.outcome FROM held_holders h JOIN core_withdrawals w ON w.n = h.n WHERE h.session_id = ? AND h.gone = 0 AND h.open = 1 AND w.sent_at IS NULL AND w.kind <> 'retract' LIMIT 1").get(sessionID)
      ?? null
  }

  /** Core took it (or it has no such message). A failure stays pending, its reason noted. */
  markWithdrawal(n, outcome, sent = true) {
    if (sent) {
      this.db.query("UPDATE core_withdrawals SET sent_at = ?, outcome = ?, digest = NULL WHERE n = ?").run(now(), String(outcome).slice(0, 500), n)
      // a recent statement forgotten: once Core holds it, read again when Core gives it back (181a 4)
      const r = this.db.query("SELECT session_id, seq FROM core_withdrawals WHERE n = ? AND kind = 'forget'").get(n)
      if (r && this.get(`working_ignored:${r.session_id}:${r.seq}`) === `until:${n}`) this.rereadOnRestore([{ session_id: r.session_id, seq: r.seq }])
      // what watches this one (turn ranges, re-reads) looked at again: a few now, the rest as delivery goes on (advanceWatches;
      // 273a 3); until then each still waits, as it did. What else is open is not read (272a 3)
      this.advanceWatches()
    }
    else this.db.query("UPDATE core_withdrawals SET outcome = ? WHERE n = ?").run(String(outcome).slice(0, 500), n)
  }

  echoes(sessionID, seq, factText, { says = null } = {}) {
    const fact = says ? null : pairs(echoText(factText))
    const replies = []
    for (const turn of this.turnsAfter(sessionID, seq)) {
      if (turn.role !== "assistant" || replies.length >= 2) break
      replies.push(turn.seq)
    }
    return replies.flatMap((s) =>
      this.db
        .query("SELECT id, session_id, seq, part, text FROM chunks WHERE session_id = ? AND seq = ? AND role = 'assistant' ORDER BY part")
        .all(sessionID, s)
        .filter((c) => (says ? says(c.text) : restates(c.text, fact)))
        .map(({ text, ...c }) => c),
    )
  }

  /**
   * Whether a model's passage names an identifier of what the user took back and could have back (forgotten or retracted; an
   * erased one keeps no words): a retracted value is still shown to a model, marked, and its replies say it again later and in
   * other conversations, where neither its mark nor the replies right after its turn reach (12-17 gdel run). The user chose this
   * narrow rule over likeness: an identifier (identifiersOf) named as the same whole token; what is said in other words is not
   * found, and a passage naming the same identifier for another reason is held back as well, until the memory is restored. The
   * user's own words are theirs. Read as Memory stands when asked (no reader keeps an older answer, 277a 2): the identifiers
   * kept by token, and each fact changed since they were kept as it is now. A failure to read throws (277a 4): the caller holds
   * the passage back.
   */
  // A read-only client can be first to open an old file. Never require that
  // migration or background maintenance has completed before the first read.
  admittedPassage(alias) {
    const upgraded = this.replyProjectionKnown || !!this.db.query("SELECT 1 FROM pragma_table_info('chunks') WHERE name='reply_projection'").get()
    if (upgraded) this.replyProjectionKnown = true // a long-lived MCP reader can precede the writer's migration
    return `(${alias}.role != 'assistant'${upgraded ? ` OR ${alias}.reply_projection >= ${REPLY_PROJECTION}` : ""})`
  }

  legacyReply(id) {
    return !!this.db.query(`SELECT 1 FROM chunks WHERE id=? AND NOT ${this.admittedPassage("chunks")}`).get(id)
  }

  namesTakenBack(chunk) {
    if (chunk?.role !== "assistant" || typeof chunk.text !== "string") return false
    if (chunk.id != null && this.legacyReply(chunk.id)) return true
    const ids = [...identifiersOf(chunk.text)]
    if (!ids.length) return false
    // the kept identifiers and the facts changed since, read as one state of the file: a forget kept and its mark cleared between
    // the two reads is in one or the other (278a 1)
    return this.db.transaction(() => this.namesTakenBackNow(ids))()
  }

  namesTakenBackNow(ids) {
    for (let i = 0; i < ids.length; i += 400) {
      const part = ids.slice(i, i + 400)
      const marks = part.map(() => "?").join(", ")
      if (this.db.query(`SELECT 1 FROM taken_back_ids WHERE token IN (${marks}) AND fact_id NOT IN (SELECT fact_id FROM taken_back_dirty) LIMIT 1`).get(...part)) return true
    }
    const changed = this.db.query("SELECT f.text FROM taken_back_dirty d JOIN facts f ON f.id = d.fact_id WHERE f.status IN ('forgotten', 'retracted')").all()
    if (!changed.length) return false
    const want = new Set(ids)
    return changed.some(({ text }) => [...identifiersOf(text)].some((t) => want.has(t)))
  }

  /** Keeps the identifiers of the facts changed since they were last kept, as they stand now (a writer's step; bounded by them). */
  flushTakenBack(limit = 500) {
    const dirty = this.db.query("SELECT fact_id FROM taken_back_dirty LIMIT ?").all(limit).map((r) => r.fact_id)
    if (!dirty.length) return 0
    this.db.transaction(() => {
      for (const id of dirty) {
        this.db.query("DELETE FROM taken_back_ids WHERE fact_id = ?").run(id)
        const f = this.db.query("SELECT text FROM facts WHERE id = ? AND status IN ('forgotten', 'retracted')").get(id)
        if (f) for (const t of identifiersOf(f.text)) this.db.query("INSERT OR IGNORE INTO taken_back_ids(token, fact_id) VALUES (?, ?)").run(t, id)
        this.db.query("DELETE FROM taken_back_dirty WHERE fact_id = ?").run(id)
      }
    })()
    return dirty.length
  }

  /**
   * Whether a turn is hidden from conversation search: a fact the user took back came from it, or (given a passage's id) that
   * passage said such a fact again.
   */
  turnHidden(sessionID, seq, chunkID = null) {
    if (chunkID != null && this.legacyReply(chunkID)) return true
    // The read-only MCP server may read a file the plugin has not opened since this table came: nothing is hidden there yet.
    try {
      if (this.db.query(`SELECT 1 FROM retracted_turns WHERE session_id = ? AND seq = ?${this.untilKnown() ? " AND (until_n IS NULL OR until_n > 0)" : ""}`).get(sessionID, seq)) return true
    } catch {
      return false
    }
    try {
      return chunkID !== null && !!this.db.query("SELECT 1 FROM retracted_chunks WHERE chunk_id = ?").get(chunkID)
    } catch {
      return false
    }
  }

  /**
   * After an erase, the words leave the file as well as the tables (Claude review on #73, round 2): secure_delete has zeroed
   * what was deleted, and the facts' and summaries' indexes deleted the words themselves (FTS5 secure-delete); they are
   * small and merged too ('optimize', milliseconds). The cold layer's index is contentless: a delete there only leaves a
   * tombstone, the words stay in their segment until a merge, which costs some 10 ms per MB of index. It is merged here while
   * it is at most COLD_BLOCKS blocks (~16 MB), otherwise in steps right after (`later`: engine.mjs clearFile); until then the
   * words are not found, only still in the file. Then the file is written anew (`rewriteHere`), and last the WAL, which holds
   * the pages as they were, is checkpointed and truncated (a reader on an old snapshot can keep it). False when another program
   * kept it from any of this: `later` is asked to try again.
   *
   * Three pieces, so that whoever must not be held (engine.mjs clearFile) can do the middle one elsewhere: `tidy` (the
   * indexes), the rewrite, `settle` (the journal, and only then the notes that something is left).
   */
  scrub({ heavy = false, merged = false } = {}) {
    const state = this.tidy({ heavy, merged })
    if (state.done) {
      if (heavy || !this.large()) this.rewriteHere(state)
      else {
        // too long to hold everyone for: away from this thread, at once (engine.mjs)
        this.demandRewrite()
        this.later?.()
      }
    }
    const done = this.settle(state)
    if (!done && !merged) this.later?.()
    return done
  }

  /** The indexes cleared of deleted words. `merged`: the cold layer's was merged in steps before (mergeCold). */
  tidy({ heavy = false, merged = false } = {}) {
    // `due`: the word under which the file waits to be written anew, as it is when this clearing begins. Only that one is taken
    // back at its end: one that another program said meanwhile is for a rewrite that has not been made (12-14 review 22).
    const state = { done: true, anew: false, cold: false, note: this.left(), due: this.get("rewrite_due") }
    const tables = ["facts_fts", "episodes_fts"]
    if (!merged)
      try {
        if (heavy || this.db.query("SELECT COUNT(*) AS n FROM chunks_fts_data").get().n <= this.coldBlocks) {
          tables.push("chunks_fts")
          state.cold = true
        } else {
          if (!state.note) this.unclear()
          this.later?.() // too long to hold everyone for: in steps, at once (engine.mjs), not at the night's upkeep
        }
      } catch {
        state.done = false
      }
    for (const table of tables)
      try {
        this.db.query(`INSERT INTO ${table}(${table}) VALUES ('optimize')`).run()
      } catch {
        state.done = false
        break // another program is writing: the rest would each wait for it as long again
      }
    return state
  }

  /**
   * The file is to be written anew: from here until a rewrite that began after this has ended, nobody in any program hands Memory's
   * words over (`standing`). A word of its own, though one stands: a rewrite under way began before this.
   */
  demandRewrite() {
    const word = id("rw")
    this.set("rewrite_due", word)
    return word
  }

  /**
   * A rewrite begins: every one says so, a small one and the night's too (12-14 review 24: only the program that made it knew of
   * it), in a row of its own that no other rewrite takes back (rewriting.mjs).
   */
  beginRewrite(state) {
    this.immediateTx(() => {
      beginRewriting(this.db, (state.due = this.demandRewrite()))
      for (const word of this.unended) endRewriting(this.db, word)
    })
    this.unended.clear()
  }
  /** It ended, well or not. One that cannot be said now, the file being another's, is said before the next one begins. */
  endRewrite(state) {
    try {
      endRewriting(this.db, state.due)
    } catch {
      this.unended.add(state.due)
      state.done = false
      this.later?.()
    }
  }

  /**
   * Which writing of the file its readers read: the word of the rewrite that ended last, or null while it is to be written anew
   * or is being, by whoever. Who hands words over had the same one when it read them (ready.mjs, readLease).
   */
  standing() {
    const at = Object.fromEntries(this.db.query("SELECT key, value FROM meta WHERE key IN ('rewrite_due', 'rewritten')").all().map((r) => [r.key, r.value]))
    return (at.rewrite_due ?? "0") !== "0" || rewriting(this.db) ? null : (at.rewritten ?? "")
  }

  /**
   * The file written anew, on this thread: a row moved between pages leaves a copy in the space its old page has over, which
   * secure_delete does not zero (found in Core's file, 12-13). 4 ms per MB, in one piece, and nothing else runs meanwhile: for a
   * file up to REWRITE_BYTES; a larger one is written anew by rewrite.mjs, away from the thread that serves requests.
   */
  rewriteHere(state) {
    if (!state.done) return state
    try {
      this.beginRewrite(state)
    } catch {
      state.done = false
      return state
    }
    try {
      this.db.run("VACUUM")
      state.anew = true
    } catch {
      state.done = false
    }
    this.endRewrite(state)
    return state
  }

  /** Whether writing the file anew would hold this thread too long. */
  large() {
    return this.db.query("SELECT page_count * page_size AS n FROM pragma_page_count(), pragma_page_size()").get().n > this.rewriteBytes
  }

  /** The journal emptied; only when that is done too are the notes of what was left taken back. */
  settle(state) {
    let done = state.done
    try {
      // a reader on an old snapshot keeps the journal, and the pages as they were in it
      if (this.db.query("PRAGMA wal_checkpoint(TRUNCATE)").get()?.busy) done = false
      // not before the journal is gone too; and only the wait this rewrite began under
      if (done && state.anew)
        this.db.query("UPDATE meta SET value = '0' WHERE key = 'rewrite_due' AND value = ?").run(state.due ?? "0")
      if (done && state.note && state.cold) this.cleared(state.note)
    } catch {
      done = false
    }
    return done
  }

  /** Deleted words may still be in the file (see `open`): `left` gives the note of it, `cleared` ends that one. */
  unclear() {
    this.set("scrub_due", id("due"))
  }

  /** What of an erase is not finished in the file, in words for who asked, or null. */
  unfinished() {
    if (this.left()) return "Not finished yet: the words are out of everything Memory reads, and are being cleared from its file now."
    if (this.standing() === null) return "Not finished yet: the words are out of everything Memory reads and out of its indexes; bytes of them may stand in free space of its file until that is written anew, which is under way (Memory answers nothing while it lasts)."
    return null
  }

  /**
   * The file is up to date with what was removed from Core's database as that stands at the word `word` (removed.mjs): said by a
   * program whose catch-up began and ended under it. For who only reads the file and cannot bring it up to date (mcp.mjs).
   */
  caughtUp(word) {
    if (this.get("caught_up") !== `at:${word}`) this.set("caught_up", `at:${word}`)
  }
  /**
   * For who only reads: a lease, or null. It holds while Core's word (`removed`) is the one the file was brought up to date under:
   * a result got before a deletion is not handed over after it, whatever the program that takes it out has told anyone. And while
   * the file is the one it was read from: not waiting to be written anew, and not written anew since.
   * (A deletion's note, `left`, shuts nobody out: what is deleted is out of every table and index a reader asks at once; the note is of
   * bytes in free space, which no query gives anyone. Ordinary upkeep leaves it too.)
   */
  readLease(removed) {
    const at = () => `at:${removed()}`, mine = at(), file = this.standing()
    const holds = () => file !== null && at() === mine && this.get("caught_up") === mine && this.standing() === file
    return holds() ? { get live() { try { return holds() } catch { return false } } } : null
  }

  /**
   * The file still waits for a rewrite to begin: one this Memory has not cleaned before, or one too large to do it on this thread.
   * Not while another is merely at it: that one is waited for (`beingRewritten`), not made a second time (12-14 review 26).
   */
  get rewriteDue() {
    return (this.get("rewrite_due") ?? "0") !== "0"
  }
  /** Somebody writes the file anew now, here or in another program. */
  get beingRewritten() {
    return rewriting(this.db)
  }

  left() {
    const note = this.get("scrub_due")
    return note && note !== "0" ? note : null
  }

  cleared(note) {
    this.db.query("UPDATE meta SET value = '0' WHERE key = 'scrub_due' AND value = ?").run(note)
  }

  /** The cold layer's index merged, whatever its size, in pieces with `breathe` awaited between them. Throws when it cannot write. */
  async mergeCold(breathe) {
    const changes = () => this.db.query("SELECT total_changes() AS n").get().n
    const piece = (n) => this.db.query("INSERT INTO chunks_fts(chunks_fts, rank) VALUES ('merge', ?)").run(n)
    piece(-MERGE_PAGES)
    for (let before = -2; changes() - before >= 2; ) {
      await breathe()
      before = changes()
      piece(MERGE_PAGES)
    }
  }

  /**
   * How long a write waits for another program's before it fails. The wait holds this whole process: short while the gate is shut
   * (ready.mjs), when every request may be waiting and what failed is tried again.
   */
  patience(ms = this.busy ?? BUSY_MS) {
    const was = this.patient ?? this.busy ?? BUSY_MS
    this.db.run(`PRAGMA busy_timeout = ${(this.patient = this.db.patient = ms)}`)
    return was
  }

  /** The owner withdrew this entire recent utterance before it became a lasting fact. */
  workingIgnored(sessionID, seq) {
    if (seq == null) return false
    const v = this.get(`working_ignored:${sessionID}:${seq}`)
    if (v === "1") return true
    // forgotten (not erased): until Core holds the forget, which keeps it from then on (181a 4)
    const until = typeof v === "string" && v.startsWith("until:") ? Number(v.slice(6)) : null
    // +seq: by the index of unsent rows only, never the place's whole history (core_withdrawals_at_place)
    return until !== null && !!this.db.query("SELECT 1 FROM core_withdrawals WHERE n <= ? AND session_id = ? AND +seq = ? AND sent_at IS NULL LIMIT 1").get(until, sessionID, seq)
  }

  workingConsolidated(session, seq, at) {
    if ((this.progress(session)?.seq ?? -1) >= seq || (this.episode(session)?.ended_at ?? -1) >= at) return true
    return !!this.db.query(`SELECT 1 FROM evidence WHERE session_id=?1 AND seq=?2
      UNION ALL SELECT 1 FROM chunks WHERE session_id=?1 AND seq=?2
      UNION ALL SELECT 1 FROM affect WHERE session_id=?1 AND seq=?2
      UNION ALL SELECT 1 FROM thread_events WHERE session_id=?1 AND seq=?2 LIMIT 1`).get(session, seq)
  }

  forgetWorking({ session, seq, at, text }, erase) {
    return this.immediateTx(() => {
      // A background writer can classify the same statement between preview and confirmation. Its durable ID and privacy
      // tier then govern removal. Never erase newly classified data through an old working reference.
      if (this.workingConsolidated(session, seq, at)) return false
      // Core takes it back too, as any quote of the user's: its clause, or, not found, the message (180a 3)
      const said = String(text ?? "")
      const sent = said ? this.queued(() => this.queueWithdrawal(session, seq, "quote", erase ? "erase" : "forget", said.length, said)) : null
      this.dropConcepts(session)
      if (erase || !sent) {
        this.set(`working_ignored:${session}:${seq}`, "1")
        this.set(`working_through:${session}`, String(Math.max(seq, Number(this.get(`working_through:${session}`) ?? -1))))
        this.db.query("INSERT OR IGNORE INTO erased_turns(session_id,seq) VALUES (?,?)").run(session, seq)
        const signature = JSON.stringify(shingles(echoText(text)))
        this.db.query("INSERT INTO forgotten(session_id,seq,slot,shingles,at,fact_shingles,fact_id,erased) VALUES (?,?,NULL,?,?,?,NULL,1)")
          .run(session, seq, signature, Math.min(now(), this.askedAt ?? Infinity), signature) // dated when the erase was asked (196a 2)
        // The unclassified turn was never persisted. The existing cold layer suppresses its later replay and matching
        // assistant echoes. A preexisting unrelated episode remains available.
      } else {
        // A forget is Core's to keep from then on, and to give back if it is restored: Memory keeps the statement out only until
        // Core holds it, then reads the turn as Core keeps it (and again once Core gives it back: markWithdrawal). Nothing here
        // stays after a restore (181a 4).
        this.set(`working_ignored:${session}:${seq}`, `until:${sent.to}`)
        this.markTurn("erased_turns", session, seq, { ...sent, part: true })
      }
      this.log("user", erase ? "erase_working" : "forget_working", null, { session, seq })
      return true
    })
  }

  /**
   * A fact read from the turn where the user asked to forget something, without the value forgotten there (F-1 soak, 2026-12-11:
   * 「Please forget Anchor-X40's threshold」 was read as 「用户…取消 Anchor-X40 的阈值（原为 0.681），…不再使用」, and the agent
   * answered "you cancelled the old one (0.681)"). That the setting no longer holds is kept; the value goes, with a bracket it
   * leaves empty. Where the value's words are gone (erased) and the fact still says them, null: the fact is not written.
   */
  withoutForgotten(sessionID, fact) {
    const seqs = (fact.evidence ?? []).map((e) => e.seq).filter((q) => typeof q === "number")
    if (!seqs.length) return fact
    const marks = this.db
      .query(`SELECT fact_id, fact_shingles, erased FROM forgotten WHERE session_id = ? AND seq IN (${seqs.map(() => "?").join(",")}) AND slot IS NULL AND shingles = '[]' AND fact_shingles IS NOT NULL`)
      .all(sessionID, ...seqs)
    let text = String(fact.text ?? "")
    for (const row of marks) {
      const mark = JSON.parse(row.fact_shingles)
      // A mark of a fact that was not a value (pairs of its words): a candidate that restates an erased one is not written.
      if (Array.isArray(mark)) {
        if (row.erased && restates(text, mark)) return null
        continue
      }
      // A new value the user said in that turn is left whole, whatever it shares with the old (re-review G1/G2: 仿宋体 after
      // 宋体, 325 毫秒 after 325 秒, 简洁但完整 after 简洁). New means: a value-shaped fact (a value slot, or one short value
      // after 「：」), its value said word for word in the user's turn, and equal to none of the forgotten value's forms. Anything
      // else has the old value taken out (re-review H1: 「阈值：已取消（原为 0.681）」, 「超时：325秒」 kept the value whole).
      const shaped = fact.slot?.startsWith("value.") || /^[^：，,。；;]{1,60}：[^：，,。；;]+[。.]?$/.test(text)
      const own = shaped && text.includes("：") ? text.slice(text.indexOf("：") + 1).trim().replace(/[。.]$/, "").toLowerCase() : ""
      // A value that has the forgotten one inside it as a word (「阈值：0.681 作废了」 copied from 「阈值 0.681 作废了，忘掉吧」, re-review
      // H2; or 简洁但完整 after 简洁) is not written: rewording it would leave 「旧值但完整」, keeping it whole brings the value back.
      // The user's words stay in the conversation, where search finds them.
      if (own && this.valueSpans(own, mark).length) return null
      if (own && this.saidIn(sessionID, seqs, own) && !(mark.keys ?? []).some((k) => this.forgotKey(own) === k.h || this.forgotKey(own.replace(/\s+/g, "")) === k.h)) continue
      // Elsewhere, only where the exact value stands, as a whole token.
      const spans = this.valueSpans(text, mark)
      if (!spans.length) continue
      const zh = /[\u3400-\u9fff]/.test(text)
      let out = ""
      let at = 0
      for (const [i, j] of spans) {
        if (i < at) continue
        // A bracket that held only the value with a word or two ("（原为 0.681）", "(was 0.681)") goes whole; elsewhere the
        // value becomes "the old value", so the sentence still reads ("原来的 0.681 不再使用" → "原来的值不再使用").
        const open = text.slice(at, i).search(/\s*[（(][^（）()]{0,10}$/)
        const close = text.slice(j).match(/^[^（）()]{0,4}[）)]/)
        if (open >= 0 && close) {
          out += text.slice(at, at + open)
          at = j + close[0].length
          continue
        }
        const before = out + text.slice(at, i)
        const word = zh ? (/(旧|原来的|之前的)\s*$/.test(before) ? "值" : "旧值") : /\b(old|previous|former|earlier)\s*$/i.test(before) ? "value" : "the old value"
        out = (zh ? before.replace(/\s+$/, "") : before) + word
        at = j
        if (zh) while (/\s/.test(text[at] ?? "")) at++
      }
      text = (out + text.slice(at)).replace(/\s{2,}/g, " ").replace(/\s+([，。,.；;])/g, "$1").trim()
    }
    return text === fact.text ? fact : { ...fact, text }
  }
  /** The keyed hash a forget-request mark keeps for a form of a value. */
  forgotKey(form) {
    return createHmac("sha256", this.secret).update(`forgot:${form}`).digest("hex")
  }

  /** Whether the user said these words in one of these turns (case and spacing aside). */
  saidIn(sessionID, seqs, words) {
    const want = String(words).toLowerCase().replace(/\s+/g, "")
    if (!want) return false
    return seqs.some((seq) =>
      this.db
        .query("SELECT text FROM chunks WHERE session_id = ? AND seq = ? AND role = 'user' ORDER BY part")
        .all(sessionID, seq)
        .map((c) => c.text)
        .join("")
        .toLowerCase()
        .replace(/\s+/g, "")
        .includes(want),
    )
  }

  /**
   * The clauses a forget takes at one source, as keyed marks (no words): the quote's own clauses and the clauses it is widened to in
   * the message (planQuote, the rule delivery follows), JSON; "*" where the message goes whole (no quote, a quote that is not found
   * there, or one that is no part of it: withdrawalsOf). Null where it cannot be told now: the mark is then judged by likeness.
   */
  clausesGone(fact, e) {
    if (e.seq === null || e.seq === undefined) return null
    if (!e.quote) return JSON.stringify("*")
    try {
      const ways = this.withdrawalsOf(fact, e)
      if (ways.some((w) => w.scope === "turn")) return JSON.stringify("*")
      const keys = ways.map((w) => quoteKey(w.text).key).filter(Boolean)
      const mine = ways.flatMap((w) => this.clauseKeysOf(w.text)).map((k) => this.clauseMark(k))
      const strict = this.planStrict
      this.planStrict = false
      let placed
      try { placed = this.planQuote(e.session_id, e.seq, this.heardOf(e.session_id, e.seq), keys) } finally { this.planStrict = strict }
      const here = placed.filter((p) => p.session === e.session_id && p.seq === e.seq)
      if (here.some((p) => p.whole)) return JSON.stringify("*")
      return JSON.stringify([MARKS, ...new Set([...mine, ...here.flatMap((p) => p.pieces ?? []).map((k) => this.clauseMark(k)), ...this.statementMarks(fact.text)])])
    } catch {
      return null
    }
  }

  /**
   * Runs one plan (a review, a confirmation, a forget) with the bound on the messages it places quotes in, together (PLAN_CHARS; 249a
   * 2). Nested, it is the outer plan's.
   */
  placing(fn) {
    if (this.plan) return fn()
    // each message keyed once, each quote placed in it once, however often the plan asks (250a 1)
    // bounded by its work alone, never by the clock: an erase is worked out away from the thread that serves requests
    // (erase-apart.mjs), and a clock would refuse an ordinary one on a busy machine (257a 1)
    this.plan = { chars: 0, work: { left: PLAN_WORK }, seen: new Set(), placed: new Map() }
    keying.cache = new Map()
    keying.clauses = new Map()
    // Core's message read once per plan (251a 1: read and parsed again for each quote placed in it); one view of it for the plan
    const read = this.coreSaid
    if (read) {
      const said = new Map()
      this.coreSaid = (session, seq) => {
        const at = `${session}\u0000${seq}`
        if (!said.has(at)) said.set(at, read(session, seq))
        return said.get(at)
      }
    }
    try { return fn() } finally {
      this.plan = null
      keying.cache = null
      keying.clauses = null
      if (read) this.coreSaid = read
    }
  }

  /** Whether a quote is placed in this message within the plan's bound; a message met before is (it was counted then). */
  placeable(t) {
    const p = this.plan
    if (!p || p.seen.has(t)) return true
    if (p.chars + t.length > PLAN_CHARS) return false
    p.chars += t.length
    p.seen.add(t)
    return true
  }

  /**
   * One step of a plan's work, besides placing: an item looked at (a piece of evidence, a place, a row, a copy), charged STEP and
   * `chars` more for the text it reads. None left, the plan cannot be made: refused, nothing changed, the person asked to do it for
   * fewer memories at a time (254a 1: every loop of a review and a confirmation spends, not only placing). Outside a plan, nothing.
   */
  step(chars = 0) {
    if (!this.spend(STEP + chars)) throw unplannable("there is too much to work out at once; do it for fewer memories in one request")
  }

  /** A text's sha256, made once per plan and spent (254a 1: each queued row hashed its long message again). */
  textSha(t) {
    const p = this.plan
    if (!p) return createHash("sha256").update(t).digest("hex")
    p.hashes ??= new Map()
    let h = p.hashes.get(t)
    if (h === undefined) {
      this.step(t.length)
      p.hashes.set(t, (h = createHash("sha256").update(t).digest("hex")))
    }
    return h
  }

  /** The sha256 of a place's words in a message, made once per plan and spent, as pieceKey keys them. */
  pieceSha(t, from, to) {
    const p = this.plan
    if (!p) return createHash("sha256").update(t.slice(from, to)).digest("hex")
    p.shas ??= new Map()
    let mine = p.shas.get(t)
    if (!mine) p.shas.set(t, (mine = new Map()))
    const at = `${from}:${to}`
    if (!mine.has(at)) {
      this.step(to - from)
      mine.set(at, createHash("sha256").update(t.slice(from, to)).digest("hex"))
    }
    return mine.get(at)
  }

  /** A quote's key (quoteKey) within a plan, made once and spent at KEYING a character; outside a plan, made. */
  keyIn(q) {
    const p = this.plan
    if (!p) return quoteKey(q)
    p.quoteKeys ??= new Map()
    let k = p.quoteKeys.get(q)
    if (k === undefined) {
      this.step(q.length * KEYING)
      p.quoteKeys.set(q, (k = quoteKey(q)))
    }
    return k
  }

  /** Spends a plan's work (characters passed over): false when none is left. Outside a plan, always true. */
  spend(n) {
    const work = this.plan?.work
    return !work || (work.left -= n) >= 0
  }

  /** The key of a place's words, made once per plan (252a 1: a clause as long as its message, keyed again for each quote in it). */
  pieceKey(t, from, to) {
    const p = this.plan
    if (!p) return quoteKey(t.slice(from, to)).key
    p.pieces ??= new Map()
    let mine = p.pieces.get(t)
    if (!mine) p.pieces.set(t, (mine = new Map()))
    const at = `${from}:${to}`
    // keying costs far more than a pass (KEYING passes a character)
    if (!mine.has(at)) mine.set(at, this.spend((to - from) * KEYING) ? quoteKey(t.slice(from, to)).key : null)
    return mine.get(at)
  }

  /** quoteStretches within the plan's bound: null (not found) for a message past it. */
  stretchesIn(t, k) {
    if (!this.placeable(t)) return null
    const placed = this.plan?.placed
    if (!placed) return quoteStretches(t, k)
    let mine = placed.get(t)
    if (!mine) placed.set(t, (mine = new Map()))
    if (!mine.has(k)) {
      // each quote placed costs a pass over its message: past the plan's work (PLAN_WORK; 251a 1) not found, the message whole, the
      // same in the review and the confirmation, which place the same quotes in the same order
      mine.set(k, quoteStretches(t, k, this.plan.work))
    }
    return mine.get(k)
  }

  /**
   * Whether Core's messages that this conversation's forgotten marks are judged against can be read now; throws the fenced
   * CORE_UNREADABLE when one cannot (quoteGone's), so a read waits before its model is asked (246a 3).
   */
  coreReadable(sessionID) {
    if (!this.coreSaid) return true
    // bounded (247a 1): the message that could not be read last, then the latest few; one read after the model was asked that fails
    // still waits (quoteGone), and is the first read here next time
    const last = this.get(`core_unreadable:${sessionID}`)
    const seqs = [...new Set([...(last === null || last === undefined ? [] : [Number(last)]),
      ...this.db.query("SELECT DISTINCT seq FROM forgotten WHERE session_id = ? AND seq IS NOT NULL AND clauses IS NOT NULL AND clauses != '\"*\"' ORDER BY seq DESC LIMIT ?").all(sessionID, PROBES).map((r) => r.seq)])]
    for (const seq of seqs.slice(0, PROBES))
      try { this.coreSaid(sessionID, seq) } catch (error) {
        throw this.unreadable(sessionID, seq, error)
      }
    if (last !== null && last !== undefined) this.unset(`core_unreadable:${sessionID}`)
    return true
  }

  /** The fenced CORE_UNREADABLE for a message of Core's that could not be read, remembered to be read first next time. */
  unreadable(sessionID, seq, error) {
    try { this.set(`core_unreadable:${sessionID}`, String(seq)) } catch {}
    return Object.assign(new Error(`Core's message could not be read: ${error?.message ?? error}`), { code: "CORE_UNREADABLE", fenced: true })
  }

  /** The keys (quoteKey) of a text's clauses. */
  clauseKeysOf(text) {
    const t = String(text ?? "")
    return messageClauses(t).map((c) => quoteKey(t.slice(c.start, c.end)).key).filter(Boolean)
  }

  /** A statement as a forgotten mark keeps it (keyed, no words): its words as put, its subject ("I", "the user", 我, 用户) left out, so
   *  "The user bought a red car" read back is "I bought a red car" that went. */
  statementMark(text) {
    // as put: case and a closing "?" or "!" are part of what is said ("Turkey" is not "turkey"; 245a 2); only the subject and a
    // closing stop are left out
    const s = String(text ?? "").trim().replace(/^(?:the user|The user|User|user|I)\s+/, "").replace(/^(?:用户|我)/, "")
    return this.mark(`said:${quoteKey(s).key.replace(/[\s.。,，;；:：]+$/u, "")}`)
  }

  /** The marks of what a fact says: the whole of it and each statement in it, a clause at a time (245a 1: "I bought a red car;
   *  I collect stamps" erased, "I bought a red car" read back alone). */
  statementMarks(text) {
    const t = String(text ?? "")
    return [...new Set([this.statementMark(t), ...clauses(t).map((c) => this.statementMark(t.slice(c.start, c.end)))])]
  }

  /** A gone clause as a forgotten mark keeps it: one keyed mark of its key (no words; 242a 2: no run of it is kept). */
  clauseMark(key) {
    return this.mark(`clause:${key}`)
  }

  /**
   * Whether a quote read from a message that lost clauses stands only where they went (242a 1): each place it is said in the message
   * as Core holds it now (else as Memory holds it), widened to its clauses as delivery widens a quote (quoteStretches), is a gone
   * clause; or it is said nowhere there (its words went). One place in a clause that stays, and it is read from there. A message Core
   * cannot read: forgotten (nothing kept is told from what went without it); none to read (no Core file, no passages): by the marks.
   */
  quoteGone(session, e, gone) {
    const quoted = String(e.quote ?? "")
    const k = quoteKey(quoted).key
    if (!k) return true
    let texts, whole = true
    try {
      const said = this.coreSaid ? this.coreSaid(session, e.seq) : undefined
      if (typeof said !== "string") whole = false
      texts = typeof said === "string" ? [said] : this.db.query("SELECT text FROM chunks WHERE session_id = ? AND seq = ? ORDER BY part").all(session, e.seq).map((r) => r.text)
    } catch (error) {
      // Core's message cannot be read now: nothing is decided, the read waits and is done again (fenced: no strike against the
      // conversation, its cursor stays; 244a 3)
      throw this.unreadable(session, e.seq, error)
    }
    // by the marks alone: the quote or a clause of it is one that went
    // Old withdrawals kept the pre-split clause. Read both versions, write
    // only the reviewed version so a kept instruction gets no new mark.
    const byMarks = () => [k, ...this.clauseKeysOf(quoted), ...(filingBoundary(quoted) < 0 ? [] :
      clauses(quoted).map((c) => quoteKey(quoted.slice(c.start, c.end)).key))].some((x) => gone.has(this.clauseMark(x)))
    // no text of it to place the quote in (a host without Core's file, its passages gone with the erase)
    if (!texts.length) return byMarks()
    // a place is kept when no clause it spans went: a quote that holds a gone clause among kept ones is no kept place
    const goneHere = (t, from, to) => gone.has(this.clauseMark(quoteKey(t.slice(from, to)).key))
    for (const t of texts) {
      const parts = messageClauses(t)
      const legacy = filingBoundary(t) < 0 ? [] : clauses(t)
      const places = quoteStretches(t, k)
      // said at more places than a quote is placed at: judged by the marks (246a 2)
      if (places === null) return byMarks()
      for (const st of places)
        if (!goneHere(t, st.from, st.to) && ![...spanning(parts, st.from, st.to), ...spanning(legacy, st.from, st.to)]
            .some((c) => goneHere(t, c.start, c.end))) return false
    }
    // said nowhere in the message as Core holds it: its words went. Memory's passages are pieces of it, which a long quote may cross
    // (243a 2): not found there is no proof, the marks decide
    return whole ? true : byMarks()
  }

  /** Whether a candidate read from a session only repeats what the user took back from those very turns. */
  wasForgotten(sessionID, fact) {
    const items = (fact.evidence ?? []).filter((e) => typeof e.seq === "number")
    if (!items.length) return false
    // a turn a part was taken back from by the planner since removed is forgotten whole: a candidate with any evidence there is
    // refused, whatever else it stands on (193a 3)
    const partly = this.db.query("SELECT 1 FROM forgotten WHERE session_id = ? AND seq = ? AND places IS NOT NULL LIMIT 1")
    if (items.some((e) => partly.get(sessionID, e.seq))) return true
    const mine = shingles(`${items.map((e) => e.quote).join(" ")} ${fact.text}`)
    // marks of another version (written by a candidate before these: 246a 1) are none this one can read: the turn is forgotten whole
    const current = (gone) => gone === "*" || (Array.isArray(gone) && gone[0] === MARKS)
    // the statement itself that went, whatever its section, slot or quote (243a 1, 244a 1): by its keyed mark, never by likeness,
    // which cannot tell "a red cat" kept from "a red car" gone (244a 2)
    const statements = [this.statementMark(fact.text)]
    const clauseHit = (gone, e) => gone === "*" || !current(gone) || (Array.isArray(gone) && statements.some((m) => gone.includes(m))) || this.quoteGone(sessionID, e, new Set(Array.isArray(gone) ? gone : []))
    return items.every((e) =>
      this.db
        .query("SELECT slot, shingles, places, clauses, fact_shingles FROM forgotten WHERE session_id = ? AND seq = ?")
        .all(sessionID, e.seq)
        .some((row) =>
          // where the clauses that went are known: a candidate quoting one of them (241a 1); with the key gone, none can be told
          row.clauses
            ? this.keyLost || clauseHit(JSON.parse(row.clauses), e) || !!(fact.slot && (row.slot === fact.slot || row.slot === this.mark(fact.slot))) :
          // a part taken back by a planner since removed (places: keyed clauses, under keys and clause rules that changed from
          // candidate to candidate): which clause it was cannot be told for sure, so the whole turn is forgotten (192a 2; refused
          // above, whatever other turns it stands on: 193a 3)
          row.places
            ? true
            : (fact.slot && (row.slot === fact.slot || (!this.keyLost && row.slot === this.mark(fact.slot)))) || shareIn(mine, JSON.parse(row.shingles)) >= 0.6,
        ),
    )
  }

  /** Hard erasure also removes text derived from a fact. Recompute a surviving thread from its other events. */
  eraseProjections(factID, actor) {
    const evidence = this.q.evidenceOf.all(factID)
    const sources = new Set([factID, ...evidence.map((e) => e.session_id)])
    const found = []
    for (const table of ["affect", "thread_events"]) {
      if (!this.has(table)) continue
      // Older projections may identify their source only by the turn, with no fact_id.
      const rows = this.db.query(`SELECT id, thread_id, fact_id, session_id, seq FROM ${table} AS p WHERE fact_id = ?
        OR (fact_id IS NULL AND EXISTS (SELECT 1 FROM evidence AS e
            WHERE e.fact_id = ? AND e.session_id = p.session_id AND e.seq = p.seq))`).all(factID, factID)
      found.push(...rows.map(({ fact_id, session_id, seq, ...row }) => ({ table, ...row, unlinked: fact_id === null ? { session: session_id, seq } : null })))
    }
    // One with no fact names no words: it may be of what else the turn said. It goes, and the turn is read again as Core holds it
    // once this erase's withdrawals are in (rereadAt), so what stands there is made again and what was erased is not (180a 5).
    const turns = [...new Map(found.filter((r) => r.unlinked).map((r) => [`${r.unlinked.session} ${r.unlinked.seq}`, r.unlinked])).values()]
    this.eraseDerived(found.map(({ unlinked, ...row }) => row), actor, sources)
    if (turns.length) this.rereadAt(turns)
  }

  /** Rows of affect and thread_events ([{table, id, thread_id}]) go, with the reflections made from them; their threads are made again from what is left. */
  eraseDerived(rows, actor, sources = new Set()) {
    const threads = new Set()
    for (const { table, ...row } of rows) {
      this.db.query(`DELETE FROM ${table} WHERE id = ?`).run(row.id)
      this.db.query("UPDATE log SET detail = NULL WHERE fact_id = ?").run(row.id)
      sources.add(row.id)
      if (row.thread_id) sources.add(row.thread_id)
      if (table === "thread_events") threads.add(row.thread_id)
    }
    for (const thread of threads) {
      this.db.query("UPDATE log SET detail = NULL WHERE op = 'thread_recompute' AND json_extract(detail, '$.thread_id') = ?").run(thread)
      // These optional summaries have no event-level provenance from which to reconstruct them.
      this.db.query("UPDATE threads SET entity_name = NULL, unresolved_questions = '[]' WHERE thread_id = ?").run(thread)
      if (!this.recomputeThread(thread, actor)) {
        this.db.query("UPDATE affect SET thread_id = NULL WHERE thread_id = ?").run(thread)
        if (this.has("followup_log")) this.db.query("DELETE FROM followup_log WHERE thread_id = ?").run(thread)
      }
    }
    this.eraseReflections(sources)
  }

  eraseReflections(sources) {
    if (!this.has("reflection_sources")) return
    for (const id of sources) {
      this.db.query("DELETE FROM reflections WHERE id IN (SELECT reflection_id FROM reflection_sources WHERE source_id = ?)").run(id)
    }
    // These regenerable reports can contain quoted prompts even when no reflection was produced for them.
    this.db.query("DELETE FROM meta WHERE key GLOB 'm3.reflection_report.*' OR key GLOB 'm3.reflection_hash.*'").run()
  }

  /** Gone from memory, the text included (the user asked to erase it). The log keeps only that it happened. */
  erase(factID, actor, { reopen = true, sameText = true } = {}) {
    const outer = this.db.inTransaction
    this.db.transaction(() => {
      // The things it named: a name no other fact uses goes with it (Claude review on #73, round 2: an erased fact's entity
      // still matched in entitiesIn and its name went to the alias model).
      const named = [
        ...this.db.query("SELECT entity_id AS id FROM fact_entities WHERE fact_id = ?").all(factID).map((r) => r.id),
        ...this.edgeEnds(factID),
      ]
      this.eraseProjections(factID, actor)
      this.release(factID, actor, { reopen, sameText })
      this.q.ftsDelete.run(factID)
      this.db.query("DELETE FROM facts WHERE id = ?").run(factID)
      this.db.query("DELETE FROM retracted_turns WHERE fact_id = ?").run(factID)
      this.db.query("DELETE FROM retracted_chunks WHERE fact_id = ?").run(factID)
      this.db.query("DELETE FROM core_holds WHERE fact_id = ?").run(factID)
      this.db.query("DELETE FROM core_status WHERE fact_id = ?").run(factID)
      // its own pins stop backing it, here and in Core (pin_refs_core_drop queues the unpin): pins owned by others stay (202a 2)
      this.db.query("DELETE FROM pin_refs WHERE owner = ?").run(`fact:${factID}`)
      this.db.query("UPDATE log SET detail = NULL WHERE fact_id = ?").run(factID)
      this.q.log.run(now(), actor, "erase", factID, null)
      this.dropUnused(named)
    })()
    if (!outer) this.scrub()
  }

  edgeEnds(factID) {
    return this.db.query("SELECT src AS id FROM edges WHERE fact_id = ? UNION SELECT dst FROM edges WHERE fact_id = ?").all(factID, factID).map((r) => r.id)
  }

  // Older erases could drop a named entity and all incident edges before
  // collecting the other endpoints. Recheck ownership under the write lock.
  // Never discard a held fact or an endpoint still in use in either direction.
  recoverUnusedEndpoints() {
    const unused = this.db.query(`SELECT e.id FROM entities e
      WHERE NOT EXISTS (SELECT 1 FROM fact_entities WHERE entity_id = e.id)
      AND NOT EXISTS (SELECT 1 FROM edges WHERE src = e.id)
      AND NOT EXISTS (SELECT 1 FROM edges WHERE dst = e.id)
      AND e.created_at <= (SELECT MAX(at) FROM log WHERE op = 'erase')`)
    if (!unused.get()) return
    this.immediateTx(() => this.dropUnused(unused.all().map((row) => row.id)))
  }

  /** Entities (with their names and alias proposals) that no fact refers to any more, among `ids`. */
  dropUnused(ids) {
    const names = new Set()
    const key = (name) => String(name).normalize("NFKC").toLowerCase().trim()
    for (const id of new Set(ids)) {
      const used = this.db.query("SELECT 1 FROM fact_entities WHERE entity_id = ? UNION ALL SELECT 1 FROM edges WHERE src = ? OR dst = ? LIMIT 1").get(id, id, id)
      if (used) continue
      for (const row of this.db.query("SELECT name FROM entities WHERE id = ? UNION SELECT shown FROM entity_aliases WHERE entity_id = ?").all(id, id)) names.add(key(row.name))
      this.db.query("DELETE FROM alias_proposals WHERE keep = ? OR merge = ?").run(id, id)
      this.db.query("DELETE FROM entity_aliases WHERE entity_id = ?").run(id)
      this.dropEntityRelations(id)
      this.db.query("DELETE FROM entities WHERE id = ?").run(id)
    }
    // A proposal that listed a dropped entity among its names loses that name; one left with fewer than two goes (Claude review
    // on #73, round 3: an erased entity's name stayed in alias_proposals.names, shown by `aliases` and kept in the file).
    if (names.size) this.forgetNames((name) => names.has(key(name)))
    this.aliasCache = null
  }

  /** Names that go from the alias proposals: a proposal left with fewer than two goes. */
  forgetNames(goes) {
    for (const row of this.db.query("SELECT n, names FROM alias_proposals").all()) {
      const was = JSON.parse(row.names || "[]")
      const left = was.filter((name) => !goes(name))
      if (left.length === was.length) continue
      if (left.length < 2) this.db.query("DELETE FROM alias_proposals WHERE n = ?").run(row.n)
      else this.db.query("UPDATE alias_proposals SET names = ? WHERE n = ?").run(JSON.stringify(left), row.n)
    }
    this.aliasCache = null
  }

  facts({ status = ["active"], sections, kinds, asOfMs = null, limit = 10_000 } = {}) {
    const where = [`status IN (${status.map(() => "?").join(",")})`]
    const args = [...status]
    if (sections?.length) {
      where.push(`section IN (${sections.map(() => "?").join(",")})`)
      args.push(...sections)
    }
    if (kinds?.length) {
      where.push(`kind IN (${kinds.map(() => "?").join(",")})`)
      args.push(...kinds)
    }
    const rows = this.db
      .query(`SELECT * FROM facts WHERE ${where.join(" AND ")} ORDER BY recorded_at DESC LIMIT ?`)
      .all(...args, limit)
      .map(parse)
    if (Number.isFinite(asOfMs)) return rows.filter((f) => visibleAsOf(f, asOfMs))
    return rows
  }

  /** The facts holding a slot now, in one scope and under one condition (another project's value is another slot). */
  bySlot(slot, scope = "global", condition = null) {
    return this.db
      .query("SELECT * FROM facts WHERE slot = ? AND scope = ? AND condition IS ? AND status IN ('active', 'candidate') ORDER BY recorded_at DESC")
      .all(slot, scope ?? "global", condition ?? null)
      .map(parse)
  }

  /**
   * The slot's first value after a time, current or history: what a value said then gives way to. `candidates: false` leaves
   * unconfirmed candidates out, for placing a stated value (Claude review on #73, round 3).
   */
  slotNextAfter(slot, scope = "global", condition = null, at, { candidates = true } = {}) {
    const statuses = candidates ? "'active', 'candidate', 'superseded'" : "'active', 'superseded'"
    return parse(
      this.db
        .query(
          `SELECT * FROM facts WHERE slot = ? AND scope = ? AND condition IS ? AND status IN (${statuses})
             AND COALESCE(valid_from, recorded_at) > ? ORDER BY COALESCE(valid_from, recorded_at), id LIMIT 1`,
        )
        .get(slot, scope ?? "global", condition ?? null, at),
    ) ?? null
  }

  /** Superseded values of a slot whose window holds a time: what the slot said then. */
  slotHistoryAt(slot, scope = "global", condition = null, at) {
    return this.db
      .query(
        `SELECT * FROM facts WHERE slot = ? AND scope = ? AND condition IS ? AND status = 'superseded'
           AND COALESCE(valid_from, recorded_at) <= ? AND (valid_to IS NULL OR valid_to > ?)`,
      )
      .all(slot, scope ?? "global", condition ?? null, at, at)
      .map(parse)
  }

  /**
   * A fact goes (erased, retracted, its session deleted): what it had replaced holds again, or is replaced by what replaced
   * it (Claude review on #73: deleting the session that said "Berlin" left no city at all). `reopen: false` (the user erased
   * it): what it had replaced stays history, closed where it was (Claude review on #73, round 6). Facts it had replaced that are
   * of no one timeline (`apart`) are each seen to by themselves.
   */
  release(factID, actor, { reopen = true, sameText = true } = {}) {
    const gone = this.db.query("SELECT superseded_by, valid_to, replaces, text, status, slot, scope, condition, COALESCE(valid_from, recorded_at) AS start FROM facts WHERE id = ?").get(factID)
    if (!gone) return
    // A forgotten successor is still what came next: the slot was emptied there (Claude review on #73, round 27).
    const next =
      gone.superseded_by &&
      this.db.query("SELECT id FROM facts WHERE id = ? AND (status IN ('active', 'superseded') OR (status = 'forgotten' AND valid_to IS NOT NULL))").get(gone.superseded_by)
    // Deleting a session never undoes a forget: what a forgotten value had replaced is not reopened, nor one the user emptied
    // the slot after (round 27: Paris came back when Berlin's or Rome's session was deleted after Berlin was forgotten).
    // Weighed against when the user last said the row, not its stated date (round 28: a value said after the forget, dated
    // before it, was kept closed).
    const emptied = (row) => (gone.status === "forgotten" ? { at: gone.valid_to ?? now(), fact_id: null } : this.emptiedSince(row))
    // Only the nearest before it takes its place (the latest begun); the others it had replaced stay history, each ending where
    // the next of them began (Claude review on #73, round 14: every one reopened, and two were active; the user's decision of
    // 2026-12-01: one placed after it, history up to a forget, began after the one before it and is the nearer).
    // What the user took back never comes back in the same words (`sameText: false`, Claude review on #73, round 16): such a
    // predecessor is passed over for the one before it.
    const rows = this.before(factID)
    const copy = (row) => !sameText && textKey(row.text) === textKey(gone.text)
    for (const row of rows.filter(copy)) this.update(row.id, { superseded_by: next?.id ?? null }, actor, "supersede")
    const others = rows.filter((row) => !copy(row)), first = others[0] ?? null
    // A candidate waiting to replace it waits on what holds in its place now (Claude review on #73, round 14: its link
    // dangled once the fact was erased, and a fact said to replace the candidate replaced nothing).
    // A candidate gone (nothing before or after it) leaves them waiting on what it waited on (round 15).
    const fallback = gone.replaces && this.db.query("SELECT 1 FROM facts WHERE id = ?").get(gone.replaces) ? gone.replaces : null
    this.db.query("UPDATE facts SET replaces = ? WHERE replaces = ? AND id != ?").run(next?.id ?? first?.id ?? fallback, factID, factID)
    // what takes its place before the one that follows is in its lane there, unless it had one of its own
    const own = this.db.query("SELECT lane FROM successions WHERE fact_id = ?").get(factID)?.lane ?? null
    this.placeLanes(others, { next, until: gone.valid_to, reopen, own, emptied }, actor)
  }

  /** Whether the user emptied this fact's slot after they last said it. */
  emptiedSince(row) {
    const heard = () => Math.max(row.start, this.db.query("SELECT MAX(at) AS at FROM evidence WHERE fact_id = ? AND role != 'assistant'").get(row.id)?.at ?? row.start)
    return row.slot ? this.emptiedAfter(row.slot, row.scope, row.condition, heard()) : null
  }

  /** What one fact had taken the place of (`rows`, the latest begun first), now that it is gone: each lane for itself. */
  placeLanes(rows, { next, until, reopen, own = null, emptied = () => null }, actor) {
    const lanes = new Map()
    for (const row of rows) lanes.set(row.lane, [...(lanes.get(row.lane) ?? []), row])
    const leaves = this.db.query("DELETE FROM successions WHERE fact_id = ?")
    for (const [nearest, ...rest] of lanes.values()) {
      // The same value kept twice (a special copy beside it: Claude review on #73, round 16) comes back together with it.
      const twin = (row) => row.slot && row.slot === nearest.slot && row.scope === nearest.scope && row.condition === nearest.condition && textKey(row.text) === textKey(nearest.text)
      const older = rest.filter((row) => !twin(row))
      for (const row of [nearest, ...rest.filter(twin)]) {
        const shut = !next && reopen ? emptied(row) : null
        if (next) {
          this.update(row.id, { superseded_by: next.id, valid_to: until }, actor, "supersede")
          if (!row.slot && !row.lane && own) this.lane(row.id, own)
          continue
        }
        leaves.run(row.id)
        if (shut) this.update(row.id, { superseded_by: shut.fact_id && this.db.query("SELECT 1 FROM facts WHERE id = ?").get(shut.fact_id) ? shut.fact_id : null, valid_to: Math.max(row.start, Math.min(row.valid_to ?? Infinity, shut.at)) }, actor, "supersede")
        else if (reopen) this.update(row.id, { status: row.stood ?? "active", superseded_by: null, valid_to: null }, actor, "reopen")
        else this.update(row.id, { superseded_by: null }, actor, "supersede")
      }
      older.forEach((row, i) => {
        const after = i === 0 ? nearest : older[i - 1]
        leaves.run(row.id)
        this.update(row.id, { superseded_by: after.id, ...(row.valid_to == null || row.valid_to > after.start ? { valid_to: Math.max(after.start, row.start) } : {}) }, actor, "supersede")
      })
    }
  }

  /** BM25 over facts: [{id, score}] with the best first (score is positive, larger is better). */
  lexical(matchExpression, limit = 40) {
    if (!matchExpression) return []
    try {
      return this.db
        .query("SELECT fact_id AS id, -bm25(facts_fts) AS score FROM facts_fts WHERE facts_fts MATCH ? ORDER BY bm25(facts_fts) LIMIT ?")
        .all(matchExpression, limit)
    } catch {
      return []
    }
  }

  /**
   * The conversations what is handed to a model was said in, by the ids it names (facts, threads, feelings, reflections, pins).
   * A fact is told without naming them where the reader may not see its quote; Core has to know them all the same, to take the
   * words out of the session that was told when one of them is erased or deleted (gdel 5.156, 2026-12-13).
   */
  originsOf(value, { max = Infinity, all = false } = {}) {
    // `all`: every id named, read in batches (forget-plan.mjs, in its worker: what one forget tells, all of it; 261a 1). Otherwise
    // the first 400, as the request thread reads them
    const named = [...new Set((JSON.stringify(value ?? null).match(/\b[a-z]{1,4}_[a-z0-9]{6,}\b/g) ?? []))].filter((id) => !id.startsWith("ses_"))
    if (!named.length) return []
    if (all && named.length > 400) {
      const out = new Set()
      for (let i = 0; i < named.length; i += 400)
        for (const s of this.originsOf(named.slice(i, i + 400), { max })) {
          out.add(s)
          if (out.size > max) throw Object.assign(new Error(`what it would tell was said in more than ${max} conversations; do it for fewer memories in one request`), { code: "erase_not_plannable" })
        }
      return [...out]
    }
    const ids = named.slice(0, 400)
    const out = new Set()
    // `max`: more conversations than that is refused, read no further (forget-plan.mjs: all of them, or none told; 260a 2)
    const add = (s) => {
      out.add(s)
      if (out.size > max) throw Object.assign(new Error(`what it would tell was said in more than ${max} conversations; do it for fewer memories in one request`), { code: "erase_not_plannable" })
    }
    const at = ids.map(() => "?").join(",")
    // held evidence too: a conversation a memory is held from is where it was said (261a 1)
    for (const [table, column] of [["evidence", "fact_id"], ["core_holds", "fact_id"], ["affect", "id"], ["thread_events", "thread_id"], ["thread_events", "id"]])
      for (const r of this.db.query(`SELECT DISTINCT session_id AS s FROM ${table} WHERE ${column} IN (${at})`).iterate(...ids)) add(r.s)
    for (const r of this.db.query(`SELECT DISTINCT session_id AS s FROM pins WHERE id IN (${at}) AND kind = 'transcript'`).iterate(...ids)) add(r.s)
    for (const r of this.db.query(`SELECT source_sessions AS s FROM reflections WHERE id IN (${at})`).iterate(...ids)) {
      let list = []
      try { list = JSON.parse(r.s) } catch { /* not a list */ }
      if (Array.isArray(list)) for (const s of list) add(s)
    }
    return [...out].filter((s) => /^ses_\w+$/.test(String(s)))
  }

  evidenceSessions(factID) {
    return this.db.query("SELECT DISTINCT session_id FROM evidence WHERE fact_id = ?").all(factID).map((r) => r.session_id)
  }

  /**
   * A session whose stated words confirmed a candidate (promoted it, or said it again once promoted): kept on the fact, so that
   * deleting those sessions takes the promotion back (Claude review on #73, round 4). A fact written as stated keeps its session
   * here too (round 8): the list is the sessions that stated it. `promoted: true` records it only on a fact that has the list
   * already (a fact written before round 8 has none, and is never demoted by a deletion).
   */
  confirmedBy(factID, sessionID, { promoted = false } = {}) {
    const row = this.db.query("SELECT promoted_by FROM facts WHERE id = ?").get(factID)
    if (!row || (promoted && row.promoted_by === null)) return
    const list = JSON.parse(row.promoted_by || "[]")
    if (!list.includes(sessionID)) this.db.query("UPDATE facts SET promoted_by = ? WHERE id = ?").run(JSON.stringify([...list, sessionID]), factID)
  }

  /**
   * A session is gone: its evidence goes, and a fact that had no other is withdrawn (retracted, its text kept for the log). A
   * fact that no session left had stated is a candidate again, its other sightings kept (Claude review on #73, round 4: the
   * promotion outlived the deleted session that stated it; round 8: written as stated, then seen in another session).
   */
  withdrawSession(sessionID, actor = "deletion", { scrub = true } = {}) {
    // A reading another conversation stands on too keeps only what that one says itself: the deleted conversation's own items go
    // first, by the one reconciliation every other deletion uses (reconcileHeld), its evidence there standing or held (100a 2)
    this.dropWordsOf(sessionID)
    // nothing of a deleted conversation is read again when Core gives it back
    const waiting = JSON.parse(this.get("reread:onrestore") ?? "[]")
    if (waiting.some((p) => p.startsWith(`${sessionID} `))) this.set("reread:onrestore", JSON.stringify(waiting.filter((p) => !p.startsWith(`${sessionID} `))))
    const fresh = this.rereadsUnscreened()
    if (fresh.some((p) => p.startsWith(`${sessionID} `))) this.set("reread:unscreened", JSON.stringify(fresh.filter((p) => !p.startsWith(`${sessionID} `))))
    // a summary to be written anew of a conversation that is gone: nothing to write (121a)
    const rebuild = JSON.parse(this.get("episode:rebuild") ?? "[]")
    if (rebuild.some((r) => r.session === sessionID)) this.set("episode:rebuild", JSON.stringify(rebuild.filter((r) => r.session !== sessionID)))
    this.viewStamp(sessionID, "")
    const touched = this.db.query("SELECT DISTINCT fact_id FROM evidence WHERE session_id = ?").all(sessionID).map((r) => r.fact_id)
    let withdrawn = 0
    let demoted = 0
    this.db.transaction(() => {
      // nor is it read again once its withdrawals reach Core: a pending reread of it would make it progress anew (217a 2). In the
      // transaction that takes its progress: a release (applyRereads, one transaction too) comes wholly before or after
      this.db.query("DELETE FROM rereads WHERE session = ?").run(sessionID)
      this.db.query("DELETE FROM evidence WHERE session_id = ?").run(sessionID)
      // what Core's withdrawals held back of this conversation goes with it; a reading that stood on it alone goes too (settleHeld)
      const holding = this.db.query("SELECT DISTINCT fact_id FROM core_holds WHERE session_id = ?").all(sessionID).map((r) => r.fact_id)
      this.db.query("DELETE FROM core_holds WHERE session_id = ?").run(sessionID)
      for (const factID of holding) if (!touched.includes(factID)) this.settleHeld(factID, actor)
      for (const factID of touched) {
        const left = this.db.query("SELECT COUNT(*) AS n, MIN(at) AS first FROM evidence WHERE fact_id = ?").get(factID)
        // nothing of its own left, some of it only held back by Core: it waits, ended, for Core to restore that (85a 3)
        if (left.n === 0 && this.db.query("SELECT 1 FROM core_holds WHERE fact_id = ? LIMIT 1").get(factID)) {
          this.settleHeld(factID, actor)
          continue
        }
        if (left.n === 0) {
          this.erase(factID, actor)
          withdrawn++
          continue
        }
        const by = this.db.query("SELECT promoted_by, recorded_at, status, kind, section, memory_type, counted_from FROM facts WHERE id = ?").get(factID)
        // Only a promotion still in force is taken back: a fact the user took back stays taken back (Claude review, round 5).
        if (!by || !["active", "superseded"].includes(by.status)) continue
        // A pattern or type in force with no stating session was promoted by observation before consolidate() marked it.
        const list = by.promoted_by ? JSON.parse(by.promoted_by) : by.kind === "pattern" || by.section === "type" ? [OBSERVATION] : null
        if (!list) continue
        const rest = list.filter((s) => s !== sessionID)
        this.db.query("UPDATE facts SET promoted_by = ? WHERE id = ?").run(rest.length ? JSON.stringify(rest) : null, factID)
        // Promoted by observation (consolidate()), it holds only while its sightings left still meet the same threshold (Codex
        // on #73: with one session left it stayed active and was injected). A session's stated words keep it as before.
        if (rest.some((s) => s !== OBSERVATION) || (rest.includes(OBSERVATION) && this.sightings(factID, by).enough)) continue
        // What it had replaced holds again; it waits as the candidate it was, from its first sighting left.
        this.release(factID, actor)
        this.update(factID, { status: "candidate", certainty: "inferred", confirmed: false, superseded_by: null, valid_to: null, valid_from: left.first ?? by.recorded_at }, actor, "demote")
        this.db.query("UPDATE facts SET promoted_by = NULL WHERE id = ?").run(factID)
        demoted++
      }
      this.db.query("DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE session_id = ?)").run(sessionID)
      this.db.query("DELETE FROM chunks WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM withheld WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM contributions WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM withdrawal_claims WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM episodes WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM episodes_fts WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM progress WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM erased_turns WHERE session_id = ?").run(sessionID)
      const workingPrefix = `working_ignored:${sessionID}:`
      this.db.query("DELETE FROM meta WHERE key=? OR substr(key,1,length(?))=?").run(`working_through:${sessionID}`, workingPrefix, workingPrefix)
      this.db.query("DELETE FROM erased_passages WHERE session_id = ?").run(sessionID)
      for (const factID of touched) this.invalidateReflectionsForSource(factID, "session_withdrawn", actor)
      this.invalidateReflectionsForSource(sessionID, "session_withdrawn", actor)
      this.db.query("DELETE FROM retracted_turns WHERE session_id = ?").run(sessionID)
      // The reader may have supplied no evidence at all. Drop only its contribution,
      // never auto-promote a disputed fact or discard another reader's feedback.
      // Legacy writers could crash between settling a receipt and incrementing
      // its fact. Recount the surviving judgements instead of subtracting twice.
      const feedback = this.db.query("SELECT DISTINCT fact_id FROM injections WHERE session_id = ?").all(sessionID)
      this.db.query("DELETE FROM injections WHERE session_id = ?").run(sessionID)
      for (const { fact_id } of feedback) {
        this.db.query(`UPDATE facts SET (used, contradicted) = (
          SELECT coalesce(sum(used), 0), coalesce(sum(contradicted), 0)
          FROM injections WHERE fact_id = ? AND checked = 1
        ) WHERE id = ?`).run(fact_id, fact_id)
      }
      if (this.has("recalls")) this.db.query("DELETE FROM recalls WHERE session_id = ?").run(sessionID)
      if (this.has("affect")) {
        this.db
          .query("UPDATE affect SET status = 'retracted', retracted_at = ?, retraction_reason = 'session_withdrawn', updated_at = ? WHERE session_id = ? AND status NOT IN ('retracted', 'forgotten')")
          .run(now(), now(), sessionID)
      }
      if (this.has("thread_events")) {
        const affectedThreads = this.db.query("SELECT DISTINCT thread_id FROM thread_events WHERE session_id = ?").all(sessionID).map((r) => r.thread_id)
        this.db.query("DELETE FROM thread_events WHERE session_id = ?").run(sessionID)
        for (const tid of affectedThreads) this.recomputeThread(tid, actor)
      }
      this.dropSessionPins(sessionID)
      this.dropConcepts(sessionID)
    })()
    // A deleted session's words leave the file too (Claude review on #73, round 2); many at once scrub once, at the end.
    if (scrub) this.scrub()
    return { facts: touched.length, withdrawn, demoted }
  }

  // ---------------------------------------------------------------- entities

  /** The entity a name (with more names for it) stands for: an existing one by any of its names, else a new one. */
  resolveEntity(item) {
    const value = typeof item === "string" ? { name: item } : item ?? {}
    const name = String(value.name ?? "").trim().slice(0, 80)
    if (aliasKey(name).length < 2) return null
    const names = [name, ...(Array.isArray(value.aliases) ? value.aliases : [])].map((n) => String(n).trim().slice(0, 80)).filter((n) => aliasKey(n).length >= 2)
    let id = null
    for (const n of names) {
      id = this.db.query("SELECT entity_id FROM entity_aliases WHERE alias = ?").get(aliasKey(n))?.entity_id ?? null
      if (id) break
    }
    if (!id) {
      id = this.entityID()
      this.db.query("INSERT INTO entities(id, name, kind, created_at) VALUES (?, ?, ?, ?)").run(id, name, value.kind ? String(value.kind).slice(0, 20) : null, now())
    }
    for (const n of names) this.db.query("INSERT OR IGNORE INTO entity_aliases(alias, entity_id, shown) VALUES (?, ?, ?)").run(aliasKey(n), id, n)
    this.aliasCache = null
    return id
  }

  link(factID, entities) {
    const ids = [...new Set(entities.map((e) => this.resolveEntity(e)).filter(Boolean))]
    for (const id of ids) this.db.query("INSERT OR IGNORE INTO fact_entities(fact_id, entity_id) VALUES (?, ?)").run(factID, id)
    return ids
  }

  /** Two entities are one (a name the alias discovery found for the same thing): facts, names and edges move to `keep`. */
  mergeEntities(keep, gone, actor = "consolidate") {
    if (keep === gone) return
    this.db.transaction(() => {
      this.db.query("UPDATE OR IGNORE entity_aliases SET entity_id = ? WHERE entity_id = ?").run(keep, gone)
      this.db.query("UPDATE OR IGNORE fact_entities SET entity_id = ? WHERE entity_id = ?").run(keep, gone)
      this.db.query("DELETE FROM fact_entities WHERE entity_id = ?").run(gone)
      this.db.query("UPDATE edges SET src = ? WHERE src = ?").run(keep, gone)
      this.db.query("UPDATE edges SET dst = ? WHERE dst = ?").run(keep, gone)
      this.db.query("DELETE FROM entities WHERE id = ?").run(gone)
      this.q.log.run(now(), actor, "merge_entities", null, JSON.stringify({ keep, gone }))
    })()
    for (const row of this.db.query("SELECT fact_id FROM fact_entities WHERE entity_id = ?").all(keep)) {
      const fact = this.fact(row.fact_id)
      if (fact) this.reindex(fact)
    }
    this.aliasCache = null
  }

  /** The entities named in a text, longest names first, without overlaps: [{id, shown}]. */
  /** The project the text names first, by where its name stands; null when it names none (release review of 12b1746: with
   *  two projects named the label was whichever the database gave first). */
  projectNamedFirst(text) {
    const ids = this.entitiesIn(text).map((e) => e.id)
    if (!ids.length) return null
    const projects = this.db.query(`SELECT id, name FROM entities WHERE kind = 'project' AND id IN (${ids.map(() => "?").join(",")})`).all(...ids)
    if (projects.length <= 1) return projects[0]?.name ?? null
    const key = aliasKey(text)
    const at = (id) => Math.min(...this.aliasCache.filter((r) => r.entity_id === id).map((r) => key.indexOf(r.alias)).filter((i) => i >= 0), Infinity)
    return projects.sort((a, b) => at(a.id) - at(b.id))[0].name
  }
  entitiesIn(text) {
    // Another connection (the server writing while an MCP reader runs) changes the file: data_version tells (Codex on #73).
    const version = this.db.query("PRAGMA data_version").get()?.data_version
    if (version !== this.aliasVersion) {
      this.aliasCache = null
      this.aliasVersion = version
    }
    if (!this.aliasCache)
      this.aliasCache = this.db
        .query("SELECT alias, entity_id, shown FROM entity_aliases WHERE status = 'active'")
        .all()
        .filter((r) => r.alias.length >= (/[\u3400-\u9fff]/.test(r.alias) ? 2 : 3))
        .sort((a, b) => b.alias.length - a.alias.length)
    const key = aliasKey(text)
    const found = new Map()
    let rest = key
    for (const row of this.aliasCache) {
      if (!rest.includes(row.alias)) continue
      found.set(row.entity_id, row.shown)
      rest = rest.split(row.alias).join("\u0000")
      if (found.size >= 8) break
    }
    return [...found].map(([id, shown]) => ({ id, shown }))
  }

  /** Every active name of these entities (for widening a query). */
  namesOf(ids) {
    return ids.flatMap((id) => this.db.query("SELECT shown FROM entity_aliases WHERE entity_id = ? AND status = 'active'").all(id).map((r) => r.shown))
  }

  /**
   * Facts about these entities and about the entities one relation away (edges in force at `at`): [{id, hops}], the entity's
   * own facts first. One SQLite statement.
   */
  hop(ids, at = Date.now(), limit = 40) {
    if (!ids.length) return []
    const marks = ids.map(() => "?").join(",")
    return this.db
      .query(
        `WITH near(entity_id, hops) AS (
           SELECT value, 0 FROM json_each(?)
           UNION SELECT CASE WHEN e.src IN (${marks}) THEN e.dst ELSE e.src END, 1 FROM edges e
             -- a relation holds while the fact that said it does (Codex on #73: a superseded "Atlas uses PostgreSQL" was
             -- still walked); an edge of a fact taken back, replaced or gone leads nowhere
             LEFT JOIN facts src ON src.id = e.fact_id
             WHERE (e.src IN (${marks}) OR e.dst IN (${marks})) AND (e.valid_until IS NULL OR e.valid_until > ?)
               AND (e.fact_id IS NULL OR src.status IN ('active', 'disputed'))
         )
         SELECT fe.fact_id AS id, MIN(near.hops) AS hops FROM near JOIN fact_entities fe ON fe.entity_id = near.entity_id
         JOIN facts f ON f.id = fe.fact_id WHERE f.status IN ('active', 'disputed', 'superseded')
         GROUP BY fe.fact_id ORDER BY hops, f.recorded_at DESC LIMIT ?`,
      )
      .all(JSON.stringify(ids), ...ids, ...ids, ...ids, at, limit)
  }

  // ---------------------------------------------------------------- vectors

  vector(factID) {
    const row = this.db.query("SELECT model, dim, vec FROM vectors WHERE fact_id = ?").get(factID)
    return row ? { model: row.model, vec: new Float32Array(row.vec.buffer.slice(row.vec.byteOffset, row.vec.byteOffset + row.dim * 4)) } : null
  }
  setVector(factID, model, vec) {
    this.db
      .query("INSERT INTO vectors(fact_id, model, dim, vec) VALUES (?, ?, ?, ?) ON CONFLICT(fact_id) DO UPDATE SET model = excluded.model, dim = excluded.dim, vec = excluded.vec")
      .run(factID, model, vec.length, Buffer.from(vec.buffer, vec.byteOffset, vec.byteLength))
  }
  /** Active and candidate facts with no vector of this model yet. */
  /** Every conversation a fact stands in: its evidence and what Core's withdrawals hold back of it. */
  factSessions(factID) {
    return this.db.query("SELECT session_id AS s FROM evidence WHERE fact_id = ? UNION SELECT session_id FROM core_holds WHERE fact_id = ?").all(factID, factID).map((r) => r.s)
  }
  unembedded(model, limit = 256, skip = []) {
    // `skip`: facts left out (stated in a conversation not admitted now: embedMissing)
    return this.db
      .query(
        `SELECT f.id, f.text, f.condition, (SELECT json_group_array(DISTINCT x.s) FROM (SELECT e.session_id AS s FROM evidence e WHERE e.fact_id = f.id UNION SELECT h.session_id FROM core_holds h WHERE h.fact_id = f.id) x) AS sessions
         FROM facts f LEFT JOIN vectors v ON v.fact_id = f.id AND v.model = ?
         WHERE f.status IN ('active', 'candidate', 'superseded', 'disputed') AND v.fact_id IS NULL${skip.length ? ` AND f.id NOT IN (${skip.map(() => "?").join(",")})` : ""} LIMIT ?`,
      )
      .all(model, ...skip, limit)
      .map((r) => ({ ...r, sessions: JSON.parse(r.sessions ?? "[]") }))
  }
  /** Every vector of a model, for a scan: [{id, vec}]. */
  allVectors(model) {
    return this.db
      .query("SELECT fact_id AS id, dim, vec FROM vectors WHERE model = ?")
      .all(model)
      .map((row) => ({ id: row.id, vec: new Float32Array(row.vec.buffer.slice(row.vec.byteOffset, row.vec.byteOffset + row.dim * 4)) }))
  }

  // ---------------------------------------------------------------- conversations

  /** A turn kept whole (the assistant's with what it did), as passages of the cold layer. */
  addTurn(sessionID, seq, role, at, text) {
    // A turn whose words the user had erased is not written back by a later read (Codex on #73).
    if (this.db.query("SELECT 1 FROM erased_turns WHERE session_id = ? AND seq = ?").get(sessionID, seq)) return
    const exists = this.db.query("SELECT 1 FROM chunks WHERE session_id = ? AND seq = ? LIMIT 1").get(sessionID, seq)
    if (exists) return
    // The assistant's restatement of a fact forgotten before this conversation was read in: erased, its passages are not
    // written; taken back, they are written hidden (Claude review on #73, round 3; forget() handles the turns already in). The
    // passages that say the fact again only, in the two replies after the turn it came from at most, by the fact's own words
    // (round 4: an unrelated reply was refused whole and marked erased for good).
    const taken = []
    if (role === "assistant")
      for (const row of this.db
        .query(
          // Per fact (its own mark), not per turn; a mark written before the column existed keeps the turn-wide reading.
          `SELECT f.seq, f.fact_shingles, f.at,
             CASE WHEN f.fact_id IS NOT NULL THEN f.erased
                  ELSE EXISTS (SELECT 1 FROM erased_turns x WHERE x.session_id = f.session_id AND x.seq = f.seq) END AS erased,
             COALESCE(CASE WHEN f.fact_id IS NOT NULL AND f.erased = 0 THEN f.fact_id END,
                      CASE WHEN f.fact_id IS NULL THEN (SELECT r.fact_id FROM retracted_turns r WHERE r.session_id = f.session_id AND r.seq = f.seq LIMIT 1) END) AS fact_id
           FROM forgotten f WHERE f.session_id = ? AND f.seq < ? AND f.fact_shingles IS NOT NULL`,
        )
        .all(sessionID, seq)) {
        if (!row.erased && !row.fact_id) continue
        const between = this.turnsAfter(sessionID, row.seq, seq)
        if (between.length >= 2 || between.some((t) => t.role !== "assistant")) continue
        taken.push({ erased: !!row.erased, fact_id: row.fact_id, fact: JSON.parse(row.fact_shingles), at: row.at })
      }
    const gone = new Set(this.db.query("SELECT part FROM erased_passages WHERE session_id = ? AND seq = ?").all(sessionID, seq).map((r) => r.part))
    this.db.transaction(() => {
      passages(text).forEach((part, i) => {
        if (gone.has(i)) return
        const says = taken.filter((t) => this.markSays(part, t.fact))
        if (says.some((t) => t.erased)) {
          this.db.query("INSERT OR IGNORE INTO erased_passages(session_id, seq, part) VALUES (?, ?, ?)").run(sessionID, seq, i)
          // asked when the erase it copies was, whenever it is read (5.194 run)
          if (role === "assistant") this.queueWithdrawal(sessionID, seq, "passage", "erase", i, part, null, null, { asked: Math.min(...says.filter((t) => t.erased).map((t) => t.at ?? Infinity)) })
          return
        }
        const row = this.db.query("INSERT INTO chunks(session_id, seq, part, role, at, text, reply_projection) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id").get(sessionID, seq, i, role, at, part, REPLY_PROJECTION)
        this.db.query("INSERT INTO chunks_fts(rowid, body) VALUES (?, ?)").run(row.id, indexed(part))
        for (const t of says) this.db.query("INSERT OR IGNORE INTO retracted_chunks(chunk_id, fact_id) VALUES (?, ?)").run(row.id, t.fact_id)
      })
    })()
  }

  chunk(id) {
    return this.db.query("SELECT * FROM chunks WHERE id = ?").get(id) ?? null
  }
  /** BM25 over passages, the session left out and the dates applied before the limit (Codex on #73: they crowded others out). */
  lexicalChunks(matchExpression, limit = 40, { since = null, until = null, excludeSession = null } = {}) {
    if (!matchExpression) return []
    // Turns of a retracted fact, and passages that said it again, are not returned (see turnHidden; a file without the tables
    // yet has none).
    const has = (name) => !!this.db.query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?").get(name)
    const hidden = [
      `AND ${this.admittedPassage("chunks")}`,
      // a turn of which only some words were taken back shows again once Core holds that (until_n -1: 83a 3)
      has("retracted_turns") ? `AND NOT EXISTS (SELECT 1 FROM retracted_turns r WHERE r.session_id = chunks.session_id AND r.seq = chunks.seq${this.untilKnown() ? " AND (r.until_n IS NULL OR r.until_n > 0)" : ""})` : "",
      has("retracted_chunks") ? "AND NOT EXISTS (SELECT 1 FROM retracted_chunks rc WHERE rc.chunk_id = chunks.id)" : "",
    ].join(" ")
    try {
      return this.db
        .query(
          `SELECT chunks_fts.rowid AS id, -bm25(chunks_fts) AS score FROM chunks_fts JOIN chunks ON chunks.id = chunks_fts.rowid
           WHERE chunks_fts MATCH ? AND (? IS NULL OR chunks.at >= ?) AND (? IS NULL OR chunks.at < ?) AND (? IS NULL OR chunks.session_id != ?)
             ${hidden}
           ORDER BY bm25(chunks_fts) LIMIT ?`,
        )
        .all(matchExpression, since, since, until, until, excludeSession, excludeSession, limit)
    } catch {
      return []
    }
  }
  /** `skip`: conversations left out (not admitted now: embedChunks), so the rest are not held up behind them. */
  unembeddedChunks(model, limit = 256, skip = [], after = null) {
    return this.db
      .query(`SELECT c.id, c.session_id, c.seq, c.role, c.text FROM chunks c LEFT JOIN chunk_vectors v ON v.chunk_id = c.id AND v.model = ? WHERE v.chunk_id IS NULL AND ${this.admittedPassage("c")}${skip.length ? ` AND c.session_id NOT IN (${skip.map(() => "?").join(",")})` : ""}${after == null ? "" : " AND c.id > ?"} ORDER BY c.id LIMIT ?`)
      .all(model, ...skip, ...(after == null ? [] : [after]), limit)
  }
  /** int8 with a scale per vector: a quarter of the room, the order of the cosine kept. */
  setChunkVector(id, model, vec, shown = null) {
    let max = 1e-9
    for (const x of vec) max = Math.max(max, Math.abs(x))
    const q = new Int8Array(vec.length)
    for (let i = 0; i < vec.length; i++) q[i] = Math.round((vec[i] / max) * 127)
    this.db
      .query("INSERT INTO chunk_vectors(chunk_id, model, scale, vec) VALUES (?, ?, ?, ?) ON CONFLICT(chunk_id) DO UPDATE SET model = excluded.model, scale = excluded.scale, vec = excluded.vec")
      .run(id, model, max / 127, Buffer.from(q.buffer))
    if (shown) this.db.query("INSERT INTO chunk_vector_shown(chunk_id, shown) VALUES (?, ?) ON CONFLICT(chunk_id) DO UPDATE SET shown = excluded.shown").run(id, shown)
    else this.db.query("DELETE FROM chunk_vector_shown WHERE chunk_id = ?").run(id)
  }
  /** Conversations that have passage vectors. */
  vectoredSessions() {
    return this.db.query("SELECT DISTINCT c.session_id AS s FROM chunk_vectors v JOIN chunks c ON c.id = v.chunk_id").all().map((r) => r.s)
  }
  /** A conversation's passages with vectors, the digest of the words each was made from (null: not known). */
  sessionVectors(sessionID, limit = 256, after = 0) {
    return this.db
      .query(`SELECT c.id, c.session_id, c.seq, c.role, c.text, s.shown FROM chunk_vectors v JOIN chunks c ON c.id = v.chunk_id LEFT JOIN chunk_vector_shown s ON s.chunk_id = c.id WHERE c.session_id = ? AND c.id > ? AND ${this.admittedPassage("c")} ORDER BY c.id LIMIT ?`)
      .all(sessionID, after, limit)
  }
  /** A passage's vector goes, to be made again (embedChunks). */
  dropChunkVector(id) {
    this.db.query("DELETE FROM chunk_vectors WHERE chunk_id = ?").run(id)
    this.db.query("DELETE FROM chunk_vector_shown WHERE chunk_id = ?").run(id)
  }
  /** Every passage vector of a model as one Int8Array (n × dim) with its scales and ids: an exact scan over it is a few ms. */
  chunkMatrix(model) {
    const rows = this.db.query(`SELECT chunk_id, scale, vec FROM chunk_vectors v JOIN chunks c ON c.id = v.chunk_id WHERE model = ? AND ${this.admittedPassage("c")} ORDER BY chunk_id`).all(model)
    const dim = rows[0] ? rows[0].vec.byteLength : 0
    const data = new Int8Array(rows.length * dim)
    const scales = new Float32Array(rows.length)
    const ids = new Int32Array(rows.length)
    rows.forEach((row, i) => {
      data.set(new Int8Array(row.vec.buffer, row.vec.byteOffset, dim), i * dim)
      scales[i] = row.scale
      ids[i] = row.chunk_id
    })
    return { data, scales, ids, dim }
  }
  /** Passages by words only (the command line's `chats`): [{session_id, seq, role, at, text, score}]. */
  searchTurns(matchExpression, { since, until, limit = 20 } = {}) {
    return this.lexicalChunks(matchExpression, limit, { since, until })
      .map((row) => ({ ...this.chunk(row.id), score: row.score }))
      .filter((row) => row.session_id)
  }

  /** The folder a conversation ran in: from its summary, else from the host's own session record (`sessionFolder`, set by
   *  whoever opened the store: the plugin's engine and the MCP server do), else null. */
  folderOf(sessionID) {
    const known = this.db.query("SELECT directory FROM episodes WHERE session_id = ?").get(sessionID)?.directory
    if (known) return known
    try {
      return this.sessionFolder?.(sessionID) ?? null
    } catch {
      return null
    }
  }
  episode(sessionID) {
    const row = this.db.query("SELECT * FROM episodes WHERE session_id = ?").get(sessionID)
    return row ? { ...row, topics: JSON.parse(row.topics || "[]") } : null
  }
  setEpisode(value) {
    // A summary the user had forgotten is not written again when the conversation is read later; its dates still are.
    // The title too (Claude review on #73, round 2: a forgotten conversation's title still showed beside its passages).
    // Nor one read while a withdrawal of its words has not reached Core: it is written once Core holds it (rebuildEpisode; 184a 5)
    if (this.get(`episode_forgotten:${value.session_id}`) === "1" || this.waitsIn(value.session_id)) value = { ...value, title: null, digest: null, topics: [], mood: null, chain: null }
    this.db
      .query(
        `INSERT INTO episodes(session_id, title, directory, started_at, ended_at, digest, topics, mood, messages, updated_at, chain)
         VALUES ($session_id, $title, $directory, $started_at, $ended_at, $digest, $topics, $mood, $messages, $updated_at, $chain)
         ON CONFLICT(session_id) DO UPDATE SET title = excluded.title, directory = excluded.directory, started_at = excluded.started_at,
           ended_at = excluded.ended_at, digest = COALESCE(excluded.digest, episodes.digest), topics = excluded.topics,
           mood = excluded.mood, messages = excluded.messages, updated_at = excluded.updated_at, chain = COALESCE(excluded.chain, episodes.chain)`,
      )
      .run({
        $session_id: value.session_id,
        $title: value.title ?? null,
        $directory: value.directory ?? null,
        $started_at: value.started_at ?? null,
        $ended_at: value.ended_at ?? null,
        $digest: value.digest ?? null,
        $topics: JSON.stringify(value.topics ?? []),
        $mood: value.mood ?? null,
        $messages: value.messages ?? 0,
        $updated_at: now(),
        $chain: value.chain ?? null,
      })
    const row = this.episode(value.session_id)
    this.db.query("DELETE FROM episodes_fts WHERE session_id = ?").run(value.session_id)
    if (row?.digest) this.db.query("INSERT INTO episodes_fts(session_id, body) VALUES (?, ?)").run(value.session_id, indexed([row.title ?? "", row.digest, row.chain ?? "", ...(row.topics ?? [])].join(" ")))
  }
  /** The user had a conversation's summary forgotten: title, digest, topics, mood and chain go, and stay gone (Codex on #73). */
  /**
   * The summary of a conversation a reading that goes came from: it goes as it is, with no mark, and the conversation's next
   * reading writes one anew from what Core holds then, the rest of what it said included (119a 1, 184a 5). `again` is kept for
   * callers; it no longer changes this.
   */
  summaryGoes(sessionID, actor, again, { seq = null, after = 0 } = {}) {
    // A memory erased or forgotten is one thing the conversation said, not the conversation: its summary is written anew from
    // what Core holds once the words are taken back, the rest of what was said kept (184a 5). Forgetting the summary for good is
    // asked of the summary itself (an ep: id: forgetEpisode).
    const e = this.episode(sessionID)
    // none written yet, or nothing in it (every field: a title or a mood may say it with no digest; 120a 1): the summary is written
    // once Core holds the withdrawal, from what it holds then
    if (!e || (![e.title, e.digest, e.mood, e.chain].some((x) => x) && !(e.topics ?? []).length)) {
      this.rebuildEpisode(sessionID, { after })
      return false
    }
    this.db.transaction(() => {
      // and written anew from all of the conversation, once Core holds what this forget asked for: an obligation of its own, kept
      // until the new summary is written with it (summarize; 120a 2, 121a 2, 3)
      this.rebuildEpisode(sessionID, { after })
      this.db.query("DELETE FROM episodes_fts WHERE session_id = ?").run(sessionID)
      this.db.query("UPDATE episodes SET title = NULL, digest = NULL, topics = '[]', mood = NULL, chain = NULL, updated_at = ? WHERE session_id = ?").run(now(), sessionID)
      this.q.log.run(now(), actor, "episode_again", null, JSON.stringify({ session: sessionID }))
    })()
    return true
  }
  forgetEpisode(sessionID, actor = "user") {
    // No summary yet (the session not read): the mark alone, so the first read writes none (Codex on #73).
    if (!this.episode(sessionID)) {
      this.set(`episode_forgotten:${sessionID}`, "1")
      return false
    }
    this.db.transaction(() => {
      this.set(`episode_forgotten:${sessionID}`, "1")
      this.db.query("DELETE FROM episodes_fts WHERE session_id = ?").run(sessionID)
      this.db.query("UPDATE episodes SET title = NULL, digest = NULL, topics = '[]', mood = NULL, chain = NULL, updated_at = ? WHERE session_id = ?").run(now(), sessionID)
      this.q.log.run(now(), actor, "forget_episode", null, JSON.stringify({ session: sessionID }))
    })()
    return true
  }
  searchEpisodes(matchExpression, limit = 10) {
    if (!matchExpression) return []
    try {
      return this.db
        .query("SELECT session_id, -bm25(episodes_fts) AS score FROM episodes_fts WHERE episodes_fts MATCH ? ORDER BY bm25(episodes_fts) LIMIT ?")
        .all(matchExpression, limit)
    } catch {
      return []
    }
  }

  episodes({ since, until, limit = 20 } = {}) {
    const where = ["digest IS NOT NULL"]
    const args = []
    if (since && until) {
      // Interval overlap captures cross-midnight sessions started on the asked evening and ended early next morning
      where.push("ended_at >= ?")
      args.push(since)
      where.push("COALESCE(started_at, ended_at) < ?")
      args.push(until)
    } else if (since) {
      where.push("ended_at >= ?")
      args.push(since)
    } else if (until) {
      where.push("COALESCE(started_at, ended_at) < ?")
      args.push(until)
    }
    return this.db
      .query(`SELECT * FROM episodes WHERE ${where.join(" AND ")} ORDER BY ended_at DESC LIMIT ?`)
      .all(...args, limit)
      .map((row) => ({ ...row, topics: JSON.parse(row.topics || "[]") }))
  }

  /** Takes a session for reading, unless another reader holds it. A claim is a lease ("lease:<renewed at>:<holder>") that its
   *  reader renews while it reads (renewClaim, every LEASE_RENEW_MS); one not renewed for `leaseMs` is a reader that is gone, and
   *  the session is free (F-1 soak, 2026-12-11: a reader killed with Core mid-read left a correction unread for the hour of
   *  CLAIM_MS). No process id is trusted: across pid namespaces a live holder looks dead, and a restarted reader may get its old
   *  pid back (release review of 8947236). `staleMs` still bounds every claim, and a claim of the old form (a time alone, from
   *  an older reader that never renews) keeps that rule alone. */
  claim(sessionID, staleMs, leaseMs = LEASE_MS) {
    return this.db
      .transaction(() => {
        const held = String(this.get(`reading:${sessionID}`) ?? "")
        const [kind, renewed] = held.split(":")
        const age = now() - Number(kind === "lease" ? renewed : kind)
        if (held && age < (kind === "lease" ? Math.min(staleMs, leaseMs) : staleMs)) return false
        const holder = randomUUID()
        this.set(`reading:${sessionID}`, `lease:${now()}:${holder}`)
        this.claims.set(sessionID, holder)
        return true
      })
      .immediate()
  }
  /** The holder token of the claim this store took last on a session (right after claim(): its reader keeps it). */
  claimHolder(sessionID) {
    return this.claims.get(sessionID) ?? null
  }
  /** Renews a reader's lease on a session; false when it is no longer that reader's (taken over after it lapsed). */
  renewClaim(sessionID, holder = this.claims.get(sessionID)) {
    if (!holder) return false
    return this.db
      .transaction(() => {
        const held = String(this.get(`reading:${sessionID}`) ?? "")
        if (!held.endsWith(`:${holder}`)) return false
        // a lapsed lease is over for good: the session may have been taken or moved back meanwhile (76a 4)
        const [kind, renewed] = held.split(":")
        if (kind === "lease" && now() - Number(renewed) >= LEASE_MS) return false
        this.set(`reading:${sessionID}`, `lease:${now()}:${holder}`)
        return true
      })
      .immediate()
  }
  /** Whether `holder` still holds the session with time to spare: renewed less than `withinMs` ago, so no other reader can take
   *  it before the writes that follow (synchronous, with no wait between) are done (release re-review of ff9ce17: a reader that
   *  stalled past its lease kept writing beside its successor). */
  holdsClaim(sessionID, holder, withinMs) {
    const [kind, renewed, ...rest] = String(this.get(`reading:${sessionID}`) ?? "").split(":")
    return kind === "lease" && rest.join(":") === holder && now() - Number(renewed) < withinMs
  }
  /** Lets the session go, if the claim is still `holder`'s: a reader whose lease lapsed does not remove its successor's. */
  unclaim(sessionID, holder = this.claims.get(sessionID)) {
    if (this.claims.get(sessionID) === holder) this.claims.delete(sessionID)
    const held = String(this.get(`reading:${sessionID}`) ?? "")
    if (!held.startsWith("lease:") || (holder && held.endsWith(`:${holder}`)))
      this.db.query("DELETE FROM meta WHERE key = ?").run(`reading:${sessionID}`)
  }
  progress(sessionID) {
    return this.db.query("SELECT * FROM progress WHERE session_id = ?").get(sessionID) ?? null
  }
  /**
   * `gen`: the generation of the cursor the writer read (progress().gen). The cursor moved back since (applyRereads) refuses it
   * with code REWOUND, in the same transaction as the write, so whoever read before a re-read cannot write over it: a reader of
   * this process or another, its lease lapsed or not, the scheduler and the assistant-only path alike.
   */
  setProgress(sessionID, patch, { gen } = {}) {
    if (gen !== undefined)
      return this.db.transaction(() => {
        if ((this.progress(sessionID)?.gen ?? 0) !== gen) throw Object.assign(new Error(`the cursor of ${sessionID} was moved back to read it again`), { code: "REWOUND" })
        return this.setProgress(sessionID, patch)
      }).immediate()
    const current = this.progress(sessionID) ?? {
      seq: -1, last_at: null, extracted_at: null, status: "pending", attempts: 0, error: null,
      failed_seq: null, timeouts: 0, failed_at: null, poison_seq: null, poison_count: 0,
      timeout_at: null, indexed_at: null, next_try_at: null, defer_reason: null, failure_kind: null, backoff_count: 0,
    }
    const next = { ...current, ...patch }
    this.db
      .query(
        `INSERT INTO progress(session_id, seq, last_at, extracted_at, status, attempts, error, failed_seq, timeouts, failed_at, poison_seq, poison_count, timeout_at, indexed_at, next_try_at, defer_reason, failure_kind, backoff_count)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
         ON CONFLICT(session_id) DO UPDATE SET seq = excluded.seq, last_at = excluded.last_at, extracted_at = excluded.extracted_at,
           status = excluded.status, attempts = excluded.attempts, error = excluded.error, failed_seq = excluded.failed_seq, timeouts = excluded.timeouts,
           failed_at = excluded.failed_at, poison_seq = excluded.poison_seq, poison_count = excluded.poison_count, timeout_at = excluded.timeout_at,
           indexed_at = excluded.indexed_at, next_try_at = excluded.next_try_at, defer_reason = excluded.defer_reason,
           failure_kind = excluded.failure_kind, backoff_count = excluded.backoff_count`,
      )
      .run(
        sessionID, next.seq, next.last_at, next.extracted_at, next.status, next.attempts, next.error,
        next.failed_seq ?? null, next.timeouts ?? 0, next.failed_at ?? null, next.poison_seq ?? null,
        next.poison_count ?? 0, next.timeout_at ?? null, next.indexed_at ?? null,
        next.next_try_at ?? null, next.defer_reason ?? null, next.failure_kind ?? null, next.backoff_count ?? 0,
      )
  }

  /** Deterministic idempotency check for retries/re-reads: finds an existing live/candidate fact backed by the same turn or message. */
  findDuplicateTurnFact(sessionID, seqOrEvidence, { slot = null, section = null, kind = null, condition = null, occurred = null, text = "", quotes = [], entities = [] } = {}) {
    if (!sessionID) return null
    const evList = Array.isArray(seqOrEvidence)
      ? seqOrEvidence.filter((e) => e && (e.seq != null || e.source_message_id))
      : seqOrEvidence != null
        ? [{ seq: seqOrEvidence }]
        : []
    if (!evList.length) return null

    const seqs = [...new Set(evList.map((e) => e.seq).filter((s) => s != null))]
    const msgIds = [...new Set(evList.map((e) => e.source_message_id).filter(Boolean))]
    const clauses = []
    const params = [sessionID]
    if (seqs.length) {
      clauses.push(`e.seq IN (${seqs.map(() => "?").join(",")})`)
      params.push(...seqs)
    }
    if (msgIds.length) {
      clauses.push(`e.source_message_id IN (${msgIds.map(() => "?").join(",")})`)
      params.push(...msgIds)
    }
    if (!clauses.length) return null

    const rows = this.db
      .query(
        `SELECT DISTINCT f.* FROM facts f JOIN evidence e ON e.fact_id = f.id
         WHERE e.session_id = ? AND (${clauses.join(" OR ")}) AND f.status IN ('active', 'candidate', 'disputed')`,
      )
      .all(...params)
      .map(parse)
    if (!rows.length) return null

    const norm = (s) => String(s ?? "").normalize("NFKC").toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, "")
    const bigrams = (s) => {
      const n = norm(s)
      const out = new Set()
      for (let i = 0; i < n.length - 1; i++) out.add(n.slice(i, i + 2))
      return out
    }
    const sim = (aSet, bSet) => {
      if (!aSet.size || !bSet.size) return 0
      let hit = 0
      for (const g of aSet) if (bSet.has(g)) hit++
      return hit / Math.min(aSet.size, bSet.size)
    }
    const normCond = (c) => norm(c ?? "")
    const target = norm(text)
    const tSet = bigrams(text)
    const inQuotes = [
      ...quotes,
      ...evList.map((e) => e.quote),
    ]
      .filter(Boolean)
      .map((q) => ({ raw: norm(q), bg: bigrams(q) }))
    const inEnts = new Set(
      (entities ?? [])
        .map((e) => norm(typeof e === "string" ? e : e?.name))
        .filter((s) => s.length >= 2),
    )

    const asciiTerms = (s) => new Set((String(s ?? "").toLowerCase().match(/[a-z0-9_.-]{2,}/g) ?? []))
    const cjkBigrams = (s) => bigrams(String(s ?? "").replace(/[^\u3400-\u9fff]/g, ""))
    const tAscii = asciiTerms(text)
    const tCjk = cjkBigrams(text)
    // Whether this row's own quotes from the session say the same words as the new fact's: 1 for a re-read, 0 for another
    // statement, null without quotes. Where both quotes are found in the user's turn (the cold layer keeps its text), where they
    // stand decides: overlapping words are one statement read again, words apart are two, even in one clause (release re-review
    // of ff9ce17: 「先给结论再给依据并且时间一律用整秒 mm:ss」 is two rules; a re-read quoting another clause of one statement is
    // kept as a visible second copy rather than risk a lost statement). Otherwise the quotes are compared
    // with the names both carry taken out: two statements about one project share its name and nothing else (release review
    // of 2540bbf: 「Canary-K 的验收线是 OCR 至少 15/16」 and 「Canary-K 的关键帧是第 304 帧」 scored 0.4 on the name alone).
    // The user's turn, normalised as quotes are.
    const turnText = new Map()
    const turnOf = (seq) => {
      if (seq == null) return null
      if (!turnText.has(seq)) {
        const parts = this.db.query("SELECT text FROM chunks WHERE session_id = ? AND seq = ? AND role = 'user' ORDER BY part").all(sessionID, seq)
        turnText.set(seq, parts.length ? { text: norm(parts.map((p) => p.text).join("")) } : null)
      }
      return turnText.get(seq)
    }
    const spanIn = (turn, q) => {
      if (!turn || !q) return null
      const at = turn.text.indexOf(q)
      return at >= 0 && turn.text.indexOf(q, at + 1) < 0 ? [at, at + q.length] : null
    }
    const names = (q) => new Set(String(q ?? "").normalize("NFKC").toLowerCase().match(/[a-z0-9][a-z0-9_.\/-]*[a-z0-9]/g)?.filter((w) => w.length >= 3) ?? [])
    const without = (q, drop) => {
      let t = String(q ?? "").normalize("NFKC").toLowerCase()
      for (const w of drop) t = t.split(w).join(" ")
      return t
    }
    const newQuotes = [
      ...quotes.map((q) => ({ quote: q, seq: evList.length === 1 ? evList[0].seq : null })),
      ...evList.map((e) => ({ quote: e.quote, seq: e.seq ?? null })),
    ].filter((q) => q.quote)
    const quoteMatch = (row) => {
      if (!newQuotes.length) return null
      const rowQ = this.db.query("SELECT quote, seq FROM evidence WHERE fact_id = ? AND session_id = ? AND quote IS NOT NULL AND quote != ''").all(row.id, sessionID)
      if (!rowQ.length) return null
      let best = 0
      for (const r of rowQ) {
        const rn = norm(r.quote)
        for (const iq of newQuotes) {
          const qn = norm(iq.quote)
          if (rn && qn && (rn === qn || rn.includes(qn) || qn.includes(rn))) return 1
          const turn = r.seq != null && r.seq === iq.seq ? turnOf(r.seq) : null
          const x = spanIn(turn, rn), y = spanIn(turn, qn)
          if (x && y) {
            if (x[0] < y[1] && y[0] < x[1]) return 1
            continue
          }
          const shared = [...names(r.quote)].filter((w) => names(iq.quote).has(w))
          best = Math.max(best, sim(bigrams(without(iq.quote, shared)), bigrams(without(r.quote, shared))))
        }
      }
      return best
    }
    for (const row of rows) {
      if (slot ? normCond(row.condition) !== normCond(condition) : (condition && row.condition && normCond(row.condition) !== normCond(condition))) continue
      // A re-read quotes the same words. Two statements of one message quote different words, however alike the model's
      // sentences about them are (round 11, 2026-12-11: 「先给结论、再给依据」 was merged into 「时间统一用 mm:ss.s 格式」 —
      // both written as 「用户要求 Canary-K 的视频分析报告…」, text similarity 0.68, quotes 0.00 — and the rule was lost).
      const q = quoteMatch(row)
      if (q !== null && q < 0.35) {
        if (target && norm(row.text) === target) return row
        continue
      }
      if (occurred && row.occurred && row.occurred !== occurred) continue
      if (slot && row.slot && row.slot !== slot) continue
      const rSet = bigrams(row.text)
      const textSim = sim(tSet, rSet)
      if (slot && row.slot === slot) {
        const rAscii = asciiTerms(row.text)
        const asciiConflict = tAscii.size > 0 && rAscii.size > 0 && [...tAscii].some((w) => !rAscii.has(w)) && [...rAscii].some((w) => !tAscii.has(w))
        const rCjk = cjkBigrams(row.text)
        const cjkSim = tCjk.size >= 4 && rCjk.size >= 4 ? sim(tCjk, rCjk) : 0
        if ((!asciiConflict && textSim >= 0.52) || textSim >= 0.65 || cjkSim >= 0.62 || (!asciiConflict && target && (norm(row.text).includes(target) || target.includes(norm(row.text))))) return row
        continue
      }
      if (target && norm(row.text) === target) return row

      if (tSet.size >= 4 && textSim >= 0.52) return row
      if (section && kind && row.section === section && row.kind === kind && tSet.size >= 4 && textSim >= 0.35) return row

      // Same-quote + semantic/entity paraphrase across re-reads where kind/section or phrasing shifted
      if (inQuotes.length && tSet.size >= 4) {
        const rowEv = this.db.query("SELECT quote, source_message_id FROM evidence WHERE fact_id = ? AND session_id = ?").all(row.id, sessionID)
        let maxQ = 0
        let msgMatch = false
        for (const re of rowEv) {
          if (re.source_message_id && msgIds.includes(re.source_message_id)) msgMatch = true
          if (!re.quote) continue
          const rQ = bigrams(re.quote)
          const rnQ = norm(re.quote)
          for (const iq of inQuotes) {
            if (rnQ && iq.raw && (rnQ === iq.raw || rnQ.includes(iq.raw) || iq.raw.includes(rnQ))) {
              maxQ = 1
              break
            }
            maxQ = Math.max(maxQ, sim(iq.bg, rQ))
          }
        }
        let entMatch = 0
        if (inEnts.size) {
          const rowTextNorm = norm(row.text)
          for (const en of inEnts) if (rowTextNorm.includes(en)) entMatch++
        }
        const sameCat = (section && row.section === section) || (kind && row.kind === kind)
        if ((maxQ >= 0.75 && (textSim >= 0.14 || entMatch >= 1) && sameCat) || ((maxQ >= 0.58 || (msgMatch && maxQ >= 0.35)) && (textSim >= 0.22 || (entMatch >= 1 && textSim >= 0.14)))) {
          return row
        }
      }
    }
    return null
  }

  bumpMetric(name, delta = 1) {
    let cur = {}
    try {
      cur = JSON.parse(this.get("extract_metrics") ?? "{}")
    } catch {}
    cur[name] = (Number(cur[name]) || 0) + delta
    cur.updated_at = now()
    this.set("extract_metrics", JSON.stringify(cur))
    return cur
  }

  extractMetrics({ since = now() - 7 * 86_400_000 } = {}) {
    let counters = {}
    try {
      counters = JSON.parse(this.get("extract_metrics") ?? "{}")
    } catch {}
    const progressByStatus = Object.fromEntries(
      this.db.query("SELECT status, COUNT(*) AS n FROM progress GROUP BY status").all().map((r) => [r.status, r.n]),
    )
    const deferredByReason = Object.fromEntries(
      this.db.query("SELECT defer_reason AS r, COUNT(*) AS n FROM progress WHERE status = 'pending' AND defer_reason IS NOT NULL GROUP BY defer_reason").all().map((r) => [r.r, r.n]),
    )
    const deferredCount = Object.values(deferredByReason).reduce((a, b) => a + b, 0)
    const ledgerRows = this.db
      .query("SELECT ok, ms, error FROM ledger WHERE purpose IN ('memory_extract', 'memory_reconcile') AND at >= ?")
      .all(since)
    const latencies = ledgerRows.map((r) => r.ms).filter((x) => typeof x === "number").sort((a, b) => a - b)
    const p = (q) => (latencies.length ? latencies[Math.min(latencies.length - 1, Math.floor(q * latencies.length))] : null)
    const failures = {}
    for (const r of ledgerRows) {
      if (r.ok) continue
      const msg = String(r.error ?? "")
      const kind = /credit balance|insufficient[_ ]?(?:quota|credit|funds)/i.test(msg)
        ? "quota_exhausted"
        : /tool_choice/i.test(msg)
          ? "tool_choice"
          : /did not return the structured result/i.test(msg)
            ? "structured_result_missing"
            : /gateway_stopping/i.test(msg)
              ? "gateway_stopping"
              : /gaming_mode_active|model_temporarily_unavailable/i.test(msg)
                ? "gaming_mode_active"
                : /the answer is not JSON|has no facts list/i.test(msg)
                  ? "non_json"
                  : /no answer within|aborted/i.test(msg)
                    ? "timeout"
                    : "other"
      failures[kind] = (failures[kind] ?? 0) + 1
    }
    return {
      counters: {
        enqueued: counters.enqueued ?? 0,
        attempted: counters.attempted ?? 0,
        succeeded: counters.succeeded ?? 0,
        failed: counters.failed ?? 0,
        deferred: counters.deferred ?? 0,
        retried: counters.retried ?? 0,
      },
      backlog: {
        pending: Math.max(0, (progressByStatus.pending ?? 0) - deferredCount),
        deferred: deferredCount,
        failed: progressByStatus.failed ?? 0,
        total_unextracted: (progressByStatus.pending ?? 0) + (progressByStatus.failed ?? 0),
        deferred_by_reason: deferredByReason,
      },
      calls_7d: {
        total: ledgerRows.length,
        ok: ledgerRows.filter((r) => r.ok).length,
        failed: ledgerRows.filter((r) => !r.ok).length,
        latency_p50_ms: p(0.5),
        latency_p95_ms: p(0.95),
        failure_breakdown: failures,
      },
    }
  }

  // ---------------------------------------------------------------- accounting

  ledger(entry) {
    this.db
      .query("INSERT INTO ledger(at, purpose, model, input_tokens, output_tokens, ms, ok, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?)")
      .run(now(), entry.purpose, entry.model ?? null, entry.input_tokens ?? null, entry.output_tokens ?? null, entry.ms ?? null, entry.ok ? 1 : 0, entry.error ?? null)
  }

  /** Whether the file has a table (a file opened read only may be older than the table). */
  has(table) {
    return !!this.db.query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?").get(table)
  }

  /**
   * One recall for a message of the user's, as it was decided: {session, message, project, reason (null when facts were chosen),
   * candidates [{id, relevance}], picked [ids], retrieval_ms, judge_ms, settled_ms}. Returns its number. The table keeps the
   * newest RECALLS_KEPT rows (no log grows without bound).
   */
  recordRecall(entry) {
    const row = this.db
      .query(
        `INSERT INTO recalls(at, session_id, message_id, project, reason, shortlist, candidates, picked, retrieval_ms, judge_ms, settled_ms)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING n`,
      )
      .get(
        entry.at ?? now(),
        entry.session ?? null,
        entry.message ?? null,
        entry.project ?? null,
        entry.reason ?? null,
        entry.candidates?.length ?? 0,
        entry.candidates?.length ? JSON.stringify(entry.candidates.slice(0, 12)) : null,
        entry.picked?.length ? JSON.stringify(entry.picked) : null,
        entry.retrieval_ms ?? null,
        entry.judge_ms ?? null,
        entry.settled_ms ?? null,
      )
    if (row.n % 200 === 0) this.db.query("DELETE FROM recalls WHERE n <= ?").run(row.n - RECALLS_KEPT)
    return row.n
  }

  /** The request that carried a recall's facts: the first step of the turn that did, and how long after the recall began. */
  recallDelivered(n, { step, ms, picked } = {}) {
    this.db
      .query("UPDATE recalls SET delivered = 1, step = COALESCE(step, ?), delivered_ms = COALESCE(delivered_ms, ?), picked = COALESCE(?, picked) WHERE n = ?")
      .run(step ?? null, ms ?? null, picked?.length ? JSON.stringify(picked) : null, n)
  }

  /** The latest recall decisions, newest first (no words: ids, scores, times). */
  recalls({ limit = 20 } = {}) {
    if (!this.has("recalls")) return []
    const list = (text) => (text ? JSON.parse(text) : [])
    return this.db
      .query("SELECT * FROM recalls ORDER BY n DESC LIMIT ?")
      .all(limit)
      .map((r) => ({ ...r, candidates: list(r.candidates), picked: list(r.picked), delivered: !!r.delivered }))
  }

  /** Auto-recall as it went since `since` (ms): how many messages, why nothing came, what was chosen and what reached a request. */
  recallStats({ since = now() - 7 * 86_400_000 } = {}) {
    if (!this.has("recalls")) return null
    const rows = this.db.query("SELECT reason, picked, delivered, step, retrieval_ms, judge_ms, settled_ms FROM recalls WHERE at >= ?").all(since)
    const reasons = {}
    for (const r of rows) reasons[r.reason ?? "chosen"] = (reasons[r.reason ?? "chosen"] ?? 0) + 1
    const chosen = rows.filter((r) => r.picked)
    const median = (list) => {
      const sorted = list.filter((x) => typeof x === "number").sort((a, b) => a - b)
      return sorted.length ? sorted[Math.floor(sorted.length / 2)] : null
    }
    return {
      messages: rows.length,
      reasons,
      chosen: chosen.length,
      delivered: chosen.filter((r) => r.delivered).length,
      delivered_at_first_step: chosen.filter((r) => r.delivered && r.step === 1).length,
      chosen_too_late: chosen.filter((r) => !r.delivered).length,
      retrieval_ms_median: median(rows.map((r) => r.retrieval_ms)),
      judge_ms_median: median(rows.map((r) => r.judge_ms)),
      settled_ms_median: median(rows.map((r) => r.settled_ms)),
    }
  }

  /** Why reading conversations is paused for the tombstone key, in plain words, or null. */
  pausedReason() {
    if (!this.keyLost) return null
    return `Memory reading is paused: the tombstone key file ${this.keyFile ?? "(beside memory.db)"} is ${this.keyWhy ?? "missing"}. Restore it from backup; until then no conversation is read and nothing can be forgotten.`
  }

  stats() {
    const count = (sql, ...args) => this.db.query(sql).get(...args).n
    return {
      reading: this.pausedReason() ?? "on",
      facts: Object.fromEntries(this.db.query("SELECT status, COUNT(*) AS n FROM facts GROUP BY status").all().map((r) => [r.status, r.n])),
      sections: Object.fromEntries(
        this.db.query("SELECT section, COUNT(*) AS n FROM facts WHERE status = 'active' GROUP BY section").all().map((r) => [r.section, r.n]),
      ),
      vectors: count("SELECT COUNT(*) AS n FROM vectors"),
      episodes: count("SELECT COUNT(*) AS n FROM episodes WHERE digest IS NOT NULL"),
      turns: count("SELECT COUNT(*) AS n FROM (SELECT DISTINCT session_id, seq FROM chunks)"),
      chunks: count("SELECT COUNT(*) AS n FROM chunks"),
      chunk_vectors: count("SELECT COUNT(*) AS n FROM chunk_vectors"),
      sessions_done: count("SELECT COUNT(*) AS n FROM progress WHERE status = 'done'"),
      entities: count("SELECT COUNT(*) AS n FROM entities"),
      aliases: count("SELECT COUNT(*) AS n FROM entity_aliases"),
      edges: count("SELECT COUNT(*) AS n FROM edges"),
      llm_calls: count("SELECT COUNT(*) AS n FROM ledger"),
      llm_failed: count("SELECT COUNT(*) AS n FROM ledger WHERE ok = 0"),
      // What came unasked in the last seven days, and why not (recalls; null in a file from before the table).
      auto_recall_7d: this.recallStats(),
      extraction: this.extractMetrics(),
      ...(this.has("affect")
        ? {
            affect: Object.fromEntries(this.db.query("SELECT evidence_type, COUNT(*) AS n FROM affect WHERE status NOT IN ('retracted', 'forgotten') GROUP BY evidence_type").all().map((r) => [r.evidence_type, r.n])),
          }
        : {}),
      ...(this.has("threads")
        ? {
            threads: Object.fromEntries(this.db.query("SELECT status, COUNT(*) AS n FROM threads GROUP BY status").all().map((r) => [r.status, r.n])),
          }
        : {}),
    }
  }

  // ---------------------------------------------------------------- M1: affect & life-event threads

  addAffect(entry, actor = "extract") {
    if (!this.has("affect")) return { inserted: false, id: null, reason: "m1_tables_missing" }
    const evidenceType = entry.evidence_type === "explicit" ? "explicit" : "observed"
    const quote = String(entry.evidence_quote ?? "").trim().slice(0, 400)
    const quoteWhole = entry.quote_whole === true && String(entry.evidence_quote ?? "").trim().length <= 400 ? 1 : null
    const emotion = String(entry.emotion ?? "").trim().slice(0, 40)
    if (!quote || !emotion || !entry.session_id) return { inserted: false, id: null, reason: "invalid_affect_entry" }
    const valence = ["positive", "negative", "neutral", "mixed"].includes(entry.valence) ? entry.valence : "neutral"
    const intensity = Math.max(0, Math.min(1, Number.isFinite(Number(entry.intensity)) ? Number(entry.intensity) : 0.5))
    const occurredAt = Number.isFinite(Number(entry.occurred_at)) ? Number(entry.occurred_at) : now()
    const recordedAt = Number.isFinite(Number(entry.recorded_at)) ? Number(entry.recorded_at) : now()
    // observed affect is strictly uncertain observation and NEVER auto-persisted as a confirmed/active fact.
    const persistPolicy = evidenceType === "explicit" && entry.persist_policy !== "observation_only" ? "fact_candidate" : "observation_only"
    const status = evidenceType === "observed" ? "candidate" : (["active", "candidate", "expired"].includes(entry.status) ? entry.status : "candidate")
    const dedupSeed = `${entry.session_id}|${entry.seq ?? ""}|${evidenceType}|${textKey(emotion)}|${textKey(quote)}`
    const dedupKey = createHash("sha256").update(dedupSeed).digest("hex")

    return this.immediateTx(() => {
      const existing = this.db.query("SELECT * FROM affect WHERE dedup_key = ? AND status NOT IN ('retracted', 'forgotten')").get(dedupKey)
      if (existing) return { inserted: false, deduped: true, id: existing.id, row: existing }
      if (entry.seq != null) {
        const turnRows = this.db
          .query("SELECT * FROM affect WHERE session_id = ? AND seq IS ? AND status NOT IN ('retracted', 'forgotten')")
          .all(entry.session_id, entry.seq)
        const sameTurn = turnRows.filter((r) => r.evidence_type === evidenceType)
        const myTokens = shingles(`${emotion} ${entry.cause ?? ""} ${quote}`)
        const near = sameTurn.find((r) => textKey(r.emotion) === textKey(emotion) && overlap(myTokens, shingles(`${r.emotion} ${r.cause ?? ""} ${r.evidence_quote}`)) >= 0.45)
        if (near) return { inserted: false, deduped: true, id: near.id, row: near }
        // The same words of the same message, read again, are the same feeling whatever the model calls it this time
        // ("不满" / "轻度不满" / "不耐烦"; M1 re-read audit 2026-12-07: 2 such rows per re-read of 6 sessions). Only a feeling of
        // the same valence: one message may say two opposite things. An observation adds nothing where the user's own words
        // about it are already kept as explicit.
        const myQuote = shingles(quote)
        const sameWords = turnRows.find(
          (r) =>
            r.valence === valence &&
            (r.evidence_type === evidenceType || (r.evidence_type === "explicit" && evidenceType === "observed")) &&
            overlap(myQuote, shingles(r.evidence_quote)) >= 0.6,
        )
        if (sameWords) return { inserted: false, deduped: true, id: sameWords.id, row: sameWords }
      }
      const aid = entry.id ?? id("af")
      const row = {
        id: aid,
        session_id: entry.session_id,
        source_message_id: entry.source_message_id ?? null,
        seq: entry.seq ?? null,
        emotion,
        valence,
        intensity,
        cause: entry.cause ? String(entry.cause).trim().slice(0, 240) : null,
        context: entry.context ? String(entry.context).trim().slice(0, 240) : null,
        evidence_quote: quote,
        occurred_at: occurredAt,
        occurred: entry.occurred ?? null,
        date_precision: DATE_PRECISIONS.has(entry.date_precision) ? entry.date_precision : "day",
        event_tz: entry.event_tz ? normalizeTimezone(entry.event_tz) : null,
        recorded_at: recordedAt,
        updated_at: recordedAt,
        evidence_type: evidenceType,
        confidence: Math.max(0, Math.min(1, Number.isFinite(Number(entry.confidence)) ? Number(entry.confidence) : evidenceType === "explicit" ? 0.85 : 0.6)),
        persist_policy: persistPolicy,
        status,
        retracted_at: null,
        retraction_reason: null,
        sensitivity: entry.sensitivity === "special" ? "special" : entry.sensitivity === "personal" ? "personal" : "normal",
        fact_id: evidenceType === "explicit" ? (entry.fact_id ?? null) : null,
        thread_id: entry.thread_id ?? null,
        dedup_key: dedupKey,
      }
      this.db
        .query(
          `INSERT INTO affect(id, session_id, source_message_id, seq, emotion, valence, intensity, cause, context, evidence_quote,
             occurred_at, occurred, date_precision, event_tz, recorded_at, updated_at, evidence_type, confidence, persist_policy,
             status, retracted_at, retraction_reason, sensitivity, fact_id, thread_id, dedup_key, quote_whole)
           VALUES ($id, $session_id, $source_message_id, $seq, $emotion, $valence, $intensity, $cause, $context, $evidence_quote,
             $occurred_at, $occurred, $date_precision, $event_tz, $recorded_at, $updated_at, $evidence_type, $confidence, $persist_policy,
             $status, $retracted_at, $retraction_reason, $sensitivity, $fact_id, $thread_id, $dedup_key, $quote_whole)`,
        )
        .run(Object.fromEntries(Object.entries({ ...row, quote_whole: quoteWhole }).map(([k, v]) => [`$${k}`, v])))
      this.q.log.run(now(), actor, "affect_add", aid, JSON.stringify({ emotion: row.emotion, valence: row.valence, evidence_type: row.evidence_type, persist_policy: row.persist_policy }))
      return { inserted: true, deduped: false, id: aid, row }
    })
  }

  retractAffect(affectID, { reason = "user_retracted", hardDelete = false, actor = "user" } = {}) {
    if (!this.has("affect")) return false
    const row = this.db.query("SELECT * FROM affect WHERE id = ?").get(affectID)
    if (!row) return false
    return this.immediateTx(() => {
      if (hardDelete) {
        this.db.query("DELETE FROM affect WHERE id = ?").run(affectID)
        this.db.query("UPDATE log SET detail = NULL WHERE fact_id = ?").run(affectID)
        this.eraseReflections([affectID, row.session_id, row.thread_id].filter(Boolean))
      } else {
        const t = now()
        this.db
          .query("UPDATE affect SET status = 'retracted', retracted_at = ?, retraction_reason = ?, updated_at = ? WHERE id = ?")
          .run(t, String(reason).slice(0, 120), t, affectID)
      }
      this.invalidateReflectionsForSource(affectID, `affect_${reason}`, actor)
      this.q.log.run(now(), actor, hardDelete ? "affect_delete" : "affect_retract", affectID, JSON.stringify({ reason }))
      return true
    })
  }

  affects({ evidenceTypes, statuses = ["active", "candidate"], sessionID = null, asOfMs = null, sinceMs = null, untilMs = null, includeSensitivity = ["normal", "personal"], limit = 200 } = {}) {
    if (!this.has("affect")) return []
    const where = [`status IN (${statuses.map(() => "?").join(",")})`, `sensitivity IN (${includeSensitivity.map(() => "?").join(",")})`]
    const args = [...statuses, ...includeSensitivity]
    if (evidenceTypes?.length) {
      where.push(`evidence_type IN (${evidenceTypes.map(() => "?").join(",")})`)
      args.push(...evidenceTypes)
    }
    if (sessionID) {
      where.push("session_id = ?")
      args.push(sessionID)
    }
    if (Number.isFinite(asOfMs)) {
      where.push("recorded_at <= ? AND occurred_at <= ?")
      args.push(asOfMs, asOfMs)
    }
    if (Number.isFinite(sinceMs)) {
      where.push("occurred_at >= ?")
      args.push(sinceMs)
    }
    if (Number.isFinite(untilMs)) {
      where.push("occurred_at <= ?")
      args.push(untilMs)
    }
    return this.db
      .query(`SELECT * FROM affect WHERE ${where.join(" AND ")} ORDER BY occurred_at DESC, recorded_at DESC LIMIT ?`)
      .all(...args, limit)
  }

  topicKey(topic) {
    return aliasKey(String(topic ?? "").replace(/(?:计划|打算|安排|事情|后续|进展|记录|的|了)/g, "")) || aliasKey(topic)
  }

  findMatchingThread({ thread_id = null, topic, scope = "global", entity_name = null } = {}) {
    if (!this.has("threads")) return null
    if (thread_id) {
      const exactId = this.db.query("SELECT * FROM threads WHERE thread_id = ?").get(thread_id)
      if (exactId) return exactId
    }
    const key = this.topicKey(topic)
    if (!key) return null
    // Every thread but one replaced by another: a cancelled or paused plan taken up again continues its own timeline (M4).
    const candidates = this.db
      .query("SELECT * FROM threads WHERE scope = ? AND status != 'superseded' ORDER BY last_event_at DESC LIMIT 100")
      .all(scope)
    const exact = candidates.find((c) => c.topic_key === key)
    if (exact) return exact
    // Not by similar words alone (M4 event identity): a name contained in the other is the same thread unless the two name
    // different things; words in common only, when they name the same thing.
    const ent = entity_name ? aliasKey(entity_name) : null
    const entOf = (c) => (c.entity_name ? aliasKey(c.entity_name) : null)
    const myShingles = shingles(topic)
    return (
      candidates.find((c) => {
        const differ = ent && entOf(c) && ent !== entOf(c)
        if (differ) return false
        if (c.topic_key.includes(key) || key.includes(c.topic_key)) return Math.min(c.topic_key.length, key.length) >= 2
        return !!ent && ent === entOf(c) && overlap(myShingles, shingles(c.topic)) >= 0.45
      }) ?? null
    )
  }

  recomputeThread(threadID, actor = "extract") {
    const events = this.db
      .query("SELECT * FROM thread_events WHERE thread_id = ? AND status NOT IN ('retracted', 'forgotten')")
      .all(threadID)
    if (!events.length) {
      this.db.query("DELETE FROM threads WHERE thread_id = ?").run(threadID)
      return null
    }
    // The state is the fold of its events in valid time (temporal.mjs, foldThreadState): never the order they were read in.
    const fold = foldThreadState(events)
    const corrected = new Set(fold.corrected)
    const head = fold.head ?? events.sort(compareEvents).at(-1)
    for (const ev of events) {
      const target = corrected.has(ev.id) ? "corrected" : ev.id === head.id ? "active" : "superseded"
      if (ev.status !== target) this.db.query("UPDATE thread_events SET status = ? WHERE id = ?").run(target, ev.id)
    }
    const prior = this.db.query("SELECT status, stale_at FROM threads WHERE thread_id = ?").get(threadID)
    let threadStatus = fold.status ?? "open"
    // Stale is a flag on a live thread, kept while nothing newer than the moment it went stale has come (a late message about
    // an older day does not freshen it).
    if (prior?.status === "stale" && prior.stale_at != null && ["open", "in_progress"].includes(threadStatus) && (fold.last_at ?? 0) < prior.stale_at) threadStatus = "stale"
    const followupEligible = LIVE_THREAD_STATUSES.includes(threadStatus) ? 1 : 0
    const t = now()
    const conflict = fold.pending.length ? JSON.stringify(fold.pending.slice(-4)) : null
    const currentSummary = threadStatus === "unknown" ? "记录有冲突，当前状态待确认" : head.summary
    const currentState = threadStatus === "unknown" ? null : head.state ?? head.summary
    this.db
      .query(
        `UPDATE threads
         SET status = ?, current_summary = ?, current_state = ?, first_seen_at = ?, last_updated_at = ?, last_event_at = ?, followup_eligible = ?, conflict = ?, updated_at = ?
         WHERE thread_id = ?`,
      )
      .run(threadStatus, currentSummary, currentState, fold.first_at ?? head.occurred_at, t, fold.last_at ?? head.occurred_at, followupEligible, conflict, t, threadID)
    this.q.log.run(t, actor, "thread_recompute", null, JSON.stringify({ thread_id: threadID, status: threadStatus, state: head.state, events: events.length, pending: fold.pending.length }))
    return this.db.query("SELECT * FROM threads WHERE thread_id = ?").get(threadID)
  }

  /**
   * A thread's state at a time (M4): validAt — what was true then, as known now; knownAt — what the memory knew then.
   * Returns the fold (status, head, chain with valid_from/valid_to, corrected, pending) with the thread's row, or null.
   */
  threadState(threadID, { validAt = null, knownAt = null, nowMs = now(), staleDays = 14 } = {}) {
    if (!this.has("threads")) return null
    const row = this.db.query("SELECT * FROM threads WHERE thread_id = ?").get(threadID)
    if (!row) return null
    const events = this.db.query("SELECT * FROM thread_events WHERE thread_id = ? AND status NOT IN ('retracted', 'forgotten')").all(threadID)
    const fold = foldThreadState(events, { validAt, knownAt })
    if (!fold.head) return { thread: row, ...fold, status: null, stale: false }
    const at = Number.isFinite(validAt) ? validAt : nowMs
    return { thread: row, ...fold, stale: isStale(fold.status, fold.last_at, at, staleDays) }
  }

  upsertThreadEvent(entry, actor = "extract") {
    if (!this.has("threads") || !this.has("thread_events")) return { inserted: false, reason: "m1_tables_missing" }
    const topic = String(entry.topic ?? "").trim().slice(0, 100)
    const summary = String(entry.summary ?? entry.text ?? "").trim().slice(0, 240)
    const quote = String(entry.evidence_quote ?? "").trim().slice(0, 400)
    if (!topic || !summary || !quote || !entry.session_id) return { inserted: false, reason: "invalid_thread_event" }
    const scope = entry.scope ?? "global"
    const transition = THREAD_TRANSITIONS.includes(entry.transition) ? entry.transition : "progress"
    const state = entry.state ? String(entry.state).trim().slice(0, 80) : summary.slice(0, 80)
    const occurredAt = Number.isFinite(Number(entry.occurred_at)) ? Number(entry.occurred_at) : now()
    const recordedAt = Number.isFinite(Number(entry.recorded_at)) ? Number(entry.recorded_at) : now()
    const tKey = this.topicKey(topic)

    return this.immediateTx(() => {
      let existingThread = this.findMatchingThread({ thread_id: entry.thread_id ?? null, topic, scope, entity_name: entry.entity_name ?? null })
      // A topic named anew for a turn already read: the model names the same thread differently from read to read ("黑五显示器
      // 选购" / "显示屏选购与防烧屏配置"; M1 re-read audit 2026-12-07). The same turn's event saying the same, or resting on the same
      // words, belongs to that event's thread, not to a new one.
      if (!existingThread && !entry.thread_id && entry.seq != null) {
        const turnEvents = this.db
          .query(
            `SELECT e.* FROM thread_events e JOIN threads t ON t.thread_id = e.thread_id
             WHERE e.session_id = ? AND e.seq IS ? AND e.status NOT IN ('retracted', 'forgotten') AND t.scope = ?`,
          )
          .all(entry.session_id, entry.seq, scope)
        const mine = shingles(`${state} ${summary}`)
        const myQuote = shingles(quote)
        const same =
          turnEvents.find((r) => overlap(mine, shingles(`${r.state ?? ""} ${r.summary}`)) >= 0.4) ??
          turnEvents.find((r) => overlap(myQuote, shingles(r.evidence_quote)) >= 0.6)
        if (same) existingThread = this.db.query("SELECT * FROM threads WHERE thread_id = ?").get(same.thread_id)
      }
      const threadID = existingThread?.thread_id ?? entry.thread_id ?? id("th")
      const dedupSeed = `${threadID}|${entry.session_id}|${entry.seq ?? ""}|${textKey(state)}|${textKey(summary)}`
      const dedupKey = createHash("sha256").update(dedupSeed).digest("hex")
      const exactDup = this.db.query("SELECT * FROM thread_events WHERE dedup_key = ? AND status NOT IN ('retracted', 'forgotten')").get(dedupKey)
      if (exactDup) return { inserted: false, deduped: true, thread_id: threadID, event_id: exactDup.id, thread: existingThread }
      if (entry.seq != null) {
        const sameTurn = this.db
          .query("SELECT * FROM thread_events WHERE thread_id = ? AND session_id = ? AND seq IS ? AND status NOT IN ('retracted', 'forgotten')")
          .all(threadID, entry.session_id, entry.seq)
        const myShingles = shingles(`${state} ${summary}`)
        const near = sameTurn.find((r) => overlap(myShingles, shingles(`${r.state ?? ""} ${r.summary}`)) >= 0.4)
        if (near) return { inserted: false, deduped: true, thread_id: threadID, event_id: near.id, thread: existingThread }
      }
      if (!existingThread) {
        const expiresAt = Number.isFinite(Number(entry.expires_at)) ? Number(entry.expires_at) : occurredAt + 14 * 86_400_000
        const unresolved = JSON.stringify(Array.isArray(entry.unresolved_questions) ? entry.unresolved_questions.slice(0, 6) : [])
        this.db
          .query(
            `INSERT INTO threads(thread_id, topic, topic_key, category, scope, status, current_summary, current_state,
               first_seen_at, last_updated_at, last_event_at, followup_eligible, expires_at, entity_name, unresolved_questions, recorded_at, updated_at)
             VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)`,
          )
          .run(threadID, topic, tKey, entry.category ?? "life_event", scope, summary, state, occurredAt, recordedAt, occurredAt, expiresAt, entry.entity_name ?? null, unresolved, recordedAt, recordedAt)
      } else {
        if (Number.isFinite(Number(entry.expires_at))) {
          this.db.query("UPDATE threads SET expires_at = ? WHERE thread_id = ?").run(Number(entry.expires_at), threadID)
        }
        if (entry.entity_name && !existingThread.entity_name) {
          this.db.query("UPDATE threads SET entity_name = ? WHERE thread_id = ?").run(String(entry.entity_name).slice(0, 80), threadID)
        }
        if (Array.isArray(entry.unresolved_questions)) {
          this.db.query("UPDATE threads SET unresolved_questions = ? WHERE thread_id = ?").run(JSON.stringify(entry.unresolved_questions.slice(0, 6)), threadID)
        }
      }
      const eventID = entry.id ?? id("te")
      // A correction names the event it takes back; only one of this thread's (never another thread's).
      let supersedes =
        entry.supersedes && this.db.query("SELECT 1 FROM thread_events WHERE id = ? AND thread_id = ?").get(String(entry.supersedes), threadID) ? String(entry.supersedes) : null
      // "其实没买": the user corrects what they said before. Which event that was is decided here, never by the model: the latest
      // state-changing event of this thread in valid time up to this one's (an explicit one before an inferred one).
      if (!supersedes && entry.corrects && existingThread) {
        const prior = this.db
          .query("SELECT * FROM thread_events WHERE thread_id = ? AND status NOT IN ('retracted', 'forgotten', 'corrected') AND transition NOT IN ('note', 'corrected')")
          .all(threadID)
          .filter((e) => (e.event_start_at ?? e.occurred_at) <= (entry.event_start_at ?? occurredAt))
          .sort(compareEvents)
        const target = prior.at(-1)
        if (target) supersedes = target.id
      }
      this.db
        .query(
          `INSERT INTO thread_events(id, thread_id, session_id, source_message_id, seq, summary, state, transition, evidence_quote,
             occurred_at, occurred, date_precision, event_start_at, event_end_at, event_tz, recorded_at, confidence, evidence_type, status, fact_id, dedup_key, supersedes)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)`,
        )
        .run(
          eventID,
          threadID,
          entry.session_id,
          entry.source_message_id ?? null,
          entry.seq ?? null,
          summary,
          state,
          transition,
          quote,
          occurredAt,
          entry.occurred ?? null,
          DATE_PRECISIONS.has(entry.date_precision) ? entry.date_precision : "day",
          entry.event_start_at ?? null,
          entry.event_end_at ?? null,
          entry.event_tz ? normalizeTimezone(entry.event_tz) : null,
          recordedAt,
          Math.max(0, Math.min(1, Number.isFinite(Number(entry.confidence)) ? Number(entry.confidence) : 0.8)),
          entry.evidence_type === "observed" ? "observed" : "explicit",
          entry.fact_id ?? null,
          dedupKey,
          supersedes,
        )
      const thread = this.recomputeThread(threadID, actor)
      return { inserted: true, deduped: false, thread_id: threadID, event_id: eventID, thread }
    })
  }

  threadEvents(threadID, { asOfMs = null, includeSuperseded = true } = {}) {
    if (!this.has("thread_events")) return []
    const statuses = includeSuperseded ? "('active', 'superseded', 'corrected')" : "('active')"
    const where = [`thread_id = ?`, `status IN ${statuses}`]
    const args = [threadID]
    if (Number.isFinite(asOfMs)) {
      where.push("recorded_at <= ? AND occurred_at <= ?")
      args.push(asOfMs, asOfMs)
    }
    return this.db
      .query(`SELECT * FROM thread_events WHERE ${where.join(" AND ")} ORDER BY occurred_at ASC, COALESCE(seq, 0) ASC, recorded_at ASC`)
      .all(...args)
  }

  threads({ statuses = ["open", "in_progress", "paused", "stale", "unknown", "completed", "superseded", "cancelled"], scope = null, asOfMs = null, nowMs = now(), limit = 100 } = {}) {
    if (!this.has("threads")) return []
    const parseQ = (raw) => {
      try { const v = JSON.parse(raw || "[]"); return Array.isArray(v) ? v : [] } catch { return [] }
    }
    const where = Number.isFinite(asOfMs) ? [] : [`status IN (${statuses.map(() => "?").join(",")})`]
    const args = Number.isFinite(asOfMs) ? [] : [...statuses]
    if (scope) {
      where.push("scope = ?")
      args.push(scope)
    }
    const sqlWhere = where.length ? `WHERE ${where.join(" AND ")}` : ""
    const rows = this.db.query(`SELECT * FROM threads ${sqlWhere} ORDER BY last_event_at DESC LIMIT ?`).all(...args, limit)
    if (!Number.isFinite(asOfMs)) {
      return rows.map((r) => ({
        ...r,
        unresolved_questions: parseQ(r.unresolved_questions),
        followup_eligible: !!r.followup_eligible && r.followup_preference !== "muted",
        stale_followup: LIVE_THREAD_STATUSES.includes(r.status) && r.expires_at != null && nowMs > r.expires_at,
      }))
    }
    const out = []
    for (const r of rows) {
      if (r.recorded_at > asOfMs && r.first_seen_at > asOfMs) continue
      // As of then, as known then (foldThreadState with validAt and knownAt both at asOfMs).
      const all = this.db.query("SELECT * FROM thread_events WHERE thread_id = ? AND status NOT IN ('retracted', 'forgotten')").all(r.thread_id)
      const fold = foldThreadState(all, { validAt: asOfMs, knownAt: asOfMs })
      if (!fold.head || !fold.status) continue
      const head = fold.head
      let st = fold.status
      if (["open", "in_progress"].includes(st) && r.status === "stale" && r.stale_at != null && asOfMs >= r.stale_at && (fold.last_at ?? 0) < r.stale_at) st = "stale"
      if (!statuses.includes(st)) continue
      out.push({
        ...r,
        status: st,
        unresolved_questions: parseQ(r.unresolved_questions),
        current_summary: st === "unknown" ? "记录有冲突，当前状态待确认" : head.summary,
        current_state: st === "unknown" ? null : head.state ?? head.summary,
        first_seen_at: fold.first_at,
        last_event_at: fold.last_at,
        conflict: fold.pending.length ? JSON.stringify(fold.pending.slice(-4)) : null,
        followup_eligible: LIVE_THREAD_STATUSES.includes(st) && r.followup_preference !== "muted",
        stale_followup: LIVE_THREAD_STATUSES.includes(st) && r.expires_at != null && asOfMs > r.expires_at,
      })
    }
    return out
  }

  thread(threadID, opts = {}) {
    if (!this.has("threads")) return null
    const list = this.threads({ statuses: THREAD_STATUSES, asOfMs: opts.asOfMs ?? null, nowMs: opts.nowMs ?? now(), limit: 500 })
    const th = list.find((t) => t.thread_id === threadID) ?? null
    if (!th) return null
    return { ...th, events: this.threadEvents(threadID, { asOfMs: opts.asOfMs ?? null, includeSuperseded: true }), affects: this.threadAffects(threadID, { asOfMs: opts.asOfMs ?? null }) }
  }

  /** Transition inactive open threads to explicit 'stale' state (stale !== completed). */
  markStaleThreads({ at = now(), staleDays = 14 } = {}) {
    if (!this.has("threads")) return { marked: 0, ids: [] }
    const cutoff = at - staleDays * 86_400_000
    const due = this.db.query("SELECT thread_id FROM threads WHERE status IN ('open', 'in_progress') AND last_event_at < ?").all(cutoff)
    if (!due.length) return { marked: 0, ids: [] }
    this.immediateTx(() => {
      for (const row of due) {
        this.db
          .query("UPDATE threads SET status = 'stale', stale_at = ?, updated_at = ? WHERE thread_id = ?")
          .run(at, at, row.thread_id)
        this.q.log.run(at, "consolidate", "thread_stale", row.thread_id, JSON.stringify({ stale_days: staleDays }))
      }
    })
    return { marked: due.length, ids: due.map((r) => r.thread_id) }
  }

  /** Mute or adjust follow-up eligibility when user declines, avoids, or pauses a topic. */
  setThreadFollowup(threadID, { preference = "muted", cooldownMs = null, reason = "user_preference", actor = "user" } = {}) {
    if (!this.has("threads")) return false
    const t = now()
    const eligible = preference === "muted" || preference === "paused" ? 0 : 1
    const until = Number.isFinite(cooldownMs) ? t + cooldownMs : null
    const res = this.db
      .query("UPDATE threads SET followup_preference = ?, followup_eligible = ?, followup_cooldown_until = COALESCE(?, followup_cooldown_until), updated_at = ? WHERE thread_id = ?")
      .run(preference, eligible, until, t, threadID)
    if (res.changes > 0) this.q.log.run(t, actor, "thread_followup_policy", threadID, JSON.stringify({ preference, reason }))
    return res.changes > 0
  }

  recordFollowupImpression({ thread_id, session_id, policy = "contextual", score = 0, trigger_reason = null, cooldownDays = 3, at = now() } = {}) {
    if (!this.has("followup_log") || !thread_id || !session_id) return false
    return this.immediateTx(() => {
      this.db
        .query("INSERT INTO followup_log(thread_id, session_id, policy, score, trigger_reason, status, at) VALUES (?, ?, ?, ?, ?, 'shown', ?)")
        .run(thread_id, session_id, policy, score, trigger_reason, at)
      this.db
        .query("UPDATE threads SET last_followed_up_at = ?, followup_count = followup_count + 1, followup_cooldown_until = ?, updated_at = ? WHERE thread_id = ?")
        .run(at, at + cooldownDays * 86_400_000, at, thread_id)
      return true
    })
  }

  recentFollowups({ sessionID = null, threadID = null, sinceMs = 0, limit = 50 } = {}) {
    if (!this.has("followup_log")) return []
    const where = ["at >= ?"]
    const args = [sinceMs]
    if (sessionID) {
      where.push("session_id = ?")
      args.push(sessionID)
    }
    if (threadID) {
      where.push("thread_id = ?")
      args.push(threadID)
    }
    return this.db.query(`SELECT * FROM followup_log WHERE ${where.join(" AND ")} ORDER BY at DESC LIMIT ?`).all(...args, limit)
  }

  /** Link an affect record to a life-event thread (M3-F emotion-thread continuity). */
  linkAffectToThread(affectID, threadID, actor = "extract") {
    if (!this.has("affect") || !this.has("threads")) return false
    const res = this.db.query("UPDATE affect SET thread_id = ?, updated_at = ? WHERE id = ?").run(threadID, now(), affectID)
    if (res.changes > 0) this.q.log.run(now(), actor, "affect_link_thread", affectID, JSON.stringify({ thread_id: threadID }))
    return res.changes > 0
  }

  threadAffects(threadID, { asOfMs = null, includeSensitivity = ["normal", "personal"] } = {}) {
    if (!this.has("affect") || !threadID) return []
    const where = ["thread_id = ?", "status IN ('active', 'candidate')", `sensitivity IN (${includeSensitivity.map(() => "?").join(",")})`]
    const args = [threadID, ...includeSensitivity]
    if (Number.isFinite(asOfMs)) {
      where.push("recorded_at <= ? AND occurred_at <= ?")
      args.push(asOfMs, asOfMs)
    }
    return this.db.query(`SELECT * FROM affect WHERE ${where.join(" AND ")} ORDER BY occurred_at ASC, recorded_at ASC`).all(...args)
  }

  /** M3 Level 3 Derived Reflections (never promoted to stated facts; traceable exclusively to Level 1/2 sources). */
  addReflection(entry, actor = "consolidate") {
    if (!this.has("reflections") || !this.has("reflection_sources")) return { inserted: false, reason: "m3_tables_missing" }
    const title = String(entry.title ?? "").trim().slice(0, 120)
    const summary = String(entry.summary ?? "").trim().slice(0, 500)
    const rawSources = Array.isArray(entry.derived_from) ? entry.derived_from.filter(Boolean) : []
    // Anti-drift invariant: Level 3 reflections may ONLY derive from Level 1/2 IDs (never ref_* reflection chains)
    const derivedFrom = [...new Set(rawSources.map(String).filter((sid) => !sid.startsWith("ref_")))]
    if (!title || !summary || !derivedFrom.length) return { inserted: false, reason: "invalid_reflection_or_missing_evidence" }

    const reflectionType = ["weekly", "pattern", "contradiction_prompt", "preference_shift", "followup_hint"].includes(entry.reflection_type)
      ? entry.reflection_type
      : "pattern"
    const scope = entry.scope ?? "global"
    const weekKey = entry.week_key ? String(entry.week_key).slice(0, 24) : null
    const sensitivity = entry.sensitivity === "special" ? "special" : entry.sensitivity === "personal" ? "personal" : "normal"
    const sessions = [...new Set((Array.isArray(entry.source_sessions) ? entry.source_sessions : []).filter(Boolean).map(String))]
    const t = now()
    const validFrom = Number.isFinite(Number(entry.valid_from)) ? Number(entry.valid_from) : t
    const validUntil = Number.isFinite(Number(entry.valid_until)) ? Number(entry.valid_until) : null
    const confidence = Math.max(0.1, Math.min(0.95, Number.isFinite(Number(entry.confidence)) ? Number(entry.confidence) : 0.65))
    const dedupSeed = entry.dedup_seed ?? `${reflectionType}|${weekKey ?? ""}|${scope}|${textKey(title)}|${derivedFrom.slice().sort().join(",")}`
    const dedupKey = createHash("sha256").update(dedupSeed).digest("hex")

    return this.immediateTx(() => {
      const existing = this.db.query("SELECT * FROM reflections WHERE dedup_key = ? AND status IN ('active', 'stale')").get(dedupKey)
      if (existing) {
        return { inserted: false, deduped: true, id: existing.id, row: existing }
      }
      const rid = entry.id ?? id("ref")
      this.db
        .query(
          `INSERT INTO reflections(id, reflection_type, week_key, title, summary, derived_from, source_sessions, scope, sensitivity,
             certainty, confidence, status, valid_from, valid_until, generated_at, updated_at, supersedes_id, retraction_reason, dedup_key)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'derived', ?, 'active', ?, ?, ?, ?, ?, NULL, ?)`,
        )
        .run(
          rid,
          reflectionType,
          weekKey,
          title,
          summary,
          JSON.stringify(derivedFrom),
          JSON.stringify(sessions),
          scope,
          sensitivity,
          confidence,
          validFrom,
          validUntil,
          entry.generated_at ?? t,
          t,
          entry.supersedes_id ?? null,
          dedupKey,
        )
      for (const sid of derivedFrom) {
        const sk = sid.startsWith("th_") ? "thread" : sid.startsWith("af_") ? "affect" : sid.startsWith("ep:") ? "episode" : sid.startsWith("ses_") ? "session" : "fact"
        this.db.query("INSERT OR IGNORE INTO reflection_sources(reflection_id, source_kind, source_id) VALUES (?, ?, ?)").run(rid, sk, sid)
      }
      for (const sess of sessions) {
        this.db.query("INSERT OR IGNORE INTO reflection_sources(reflection_id, source_kind, source_id) VALUES (?, 'session', ?)").run(rid, sess)
      }
      if (entry.supersedes_id) {
        this.db.query("UPDATE reflections SET status = 'superseded', updated_at = ? WHERE id = ? AND status IN ('active', 'stale')").run(t, entry.supersedes_id)
      }
      this.q.log.run(t, actor, "reflection_add", rid, JSON.stringify({ type: reflectionType, week_key: weekKey, sources: derivedFrom.length }))
      return { inserted: true, deduped: false, id: rid, row: this.db.query("SELECT * FROM reflections WHERE id = ?").get(rid) }
    })
  }

  reflections({ types = null, statuses = ["active"], weekKey = null, scope = null, asOfMs = null, includeSensitivity = ["normal", "personal"], limit = 50 } = {}) {
    if (!this.has("reflections")) return []
    const where = [`status IN (${statuses.map(() => "?").join(",")})`, `sensitivity IN (${includeSensitivity.map(() => "?").join(",")})`]
    const args = [...statuses, ...includeSensitivity]
    if (types?.length) {
      where.push(`reflection_type IN (${types.map(() => "?").join(",")})`)
      args.push(...types)
    }
    if (weekKey) {
      where.push("week_key = ?")
      args.push(weekKey)
    }
    if (scope) {
      where.push("scope = ?")
      args.push(scope)
    }
    if (Number.isFinite(asOfMs)) {
      where.push("generated_at <= ? AND valid_from <= ? AND (valid_until IS NULL OR valid_until >= ?)")
      args.push(asOfMs, asOfMs, asOfMs)
    }
    return this.db
      .query(`SELECT * FROM reflections WHERE ${where.join(" AND ")} ORDER BY generated_at DESC LIMIT ?`)
      .all(...args, limit)
      .map((r) => ({
        ...r,
        derived_from: JSON.parse(r.derived_from || "[]"),
        source_sessions: JSON.parse(r.source_sessions || "[]"),
      }))
  }

  retractReflection(reflectionID, { reason = "user_retracted", actor = "user" } = {}) {
    if (!this.has("reflections")) return false
    const t = now()
    const res = this.db
      .query("UPDATE reflections SET status = 'retracted', retraction_reason = ?, updated_at = ? WHERE id = ? AND status NOT IN ('retracted')")
      .run(String(reason).slice(0, 120), t, reflectionID)
    if (res.changes > 0) this.q.log.run(t, actor, "reflection_retract", reflectionID, JSON.stringify({ reason }))
    return res.changes > 0
  }

  invalidateReflectionsForSource(sourceId, reason = "source_updated", actor = "store") {
    if (!this.has("reflections") || !this.has("reflection_sources") || !sourceId) return 0
    const ids = this.db.query("SELECT DISTINCT reflection_id FROM reflection_sources WHERE source_id = ?").all(sourceId).map((r) => r.reflection_id)
    if (!ids.length) return 0
    const t = now()
    let count = 0
    for (const rid of ids) {
      const res = this.db
        .query("UPDATE reflections SET status = 'invalidated', retraction_reason = ?, updated_at = ? WHERE id = ? AND status IN ('active', 'stale')")
        .run(String(reason).slice(0, 120), t, rid)
      if (res.changes > 0) {
        count++
        this.q.log.run(t, actor, "reflection_invalidate", rid, JSON.stringify({ source_id: sourceId, reason }))
      }
    }
    return count
  }
}

// The erase writer must see withdrawn provenance that a request reader cannot see. Its only read
// interface is this closed set of prepared operations. No request-supplied identifiers or SQL.
// Prepare lazily because older databases may lack some of the projection tables and columns.
export const eraseMaintenance = Object.freeze({
  entityUsedByFact: (db) => db.query("SELECT 1 FROM fact_entities WHERE entity_id = ? LIMIT 1"),
  entityUsedByEdge: (db) => db.query("SELECT 1 FROM edges WHERE src = ? OR dst = ? LIMIT 1"),
  entityName: (db) => db.query("SELECT name FROM entities WHERE id = ?"),
  aliasNames: (db) => db.query("SELECT shown FROM entity_aliases WHERE entity_id = ?"),
  proposals: (db) => db.query("SELECT n, names FROM alias_proposals"),
  factEntities: (db) => db.query("SELECT entity_id FROM fact_entities WHERE fact_id = ?"),
  factEdges: (db) => db.query("SELECT src, dst FROM edges WHERE fact_id = ?"),
  ownerPins: (db) => db.query("SELECT DISTINCT pin_id FROM pin_refs WHERE owner = ?"),
  pinUsed: (db) => db.query("SELECT 1 FROM pin_refs WHERE pin_id = ? LIMIT 1"),
  eventThread: (db) => db.query("SELECT thread_id FROM thread_events WHERE id = ?"),
  latestEvent: (db) => db.query("SELECT summary, state, occurred_at FROM thread_events WHERE thread_id = ? AND status NOT IN ('retracted', 'forgotten') ORDER BY occurred_at DESC, recorded_at DESC, id DESC LIMIT 1"),
  visibleEventPage: (db) => db.query("SELECT rowid AS _cursor, id FROM thread_events WHERE thread_id = ? AND status NOT IN ('retracted', 'forgotten') AND rowid > ? ORDER BY rowid ASC LIMIT ?"),
  factSlot: (db) => db.query("SELECT slot, text, scope, condition FROM facts WHERE id = ?"),
  holdsForCleanup: (db) => db.query("SELECT n, session_id, evidence FROM core_holds WHERE fact_id = ?"),
  fact: (db) => db.query("SELECT * FROM facts WHERE id = ?"),
  evidenceForSync: (db) => db.query("SELECT fact_id, session_id, seq, role, quote, at FROM evidence WHERE fact_id = ? ORDER BY session_id ASC, seq ASC, COALESCE(role, '') ASC, COALESCE(quote, '') ASC, COALESCE(at, 0) ASC"),
  holdsForSync: (db) => db.query("SELECT n, fact_id, session_id, evidence FROM core_holds WHERE fact_id = ? ORDER BY n ASC"),
  entitiesForSync: (db) => db.query("SELECT fe.fact_id, fe.entity_id, e.name FROM fact_entities fe LEFT JOIN entities e ON e.id = fe.entity_id WHERE fe.fact_id = ? ORDER BY fe.entity_id ASC"),
  entityIdsForSync: (db) => db.query("SELECT fact_id, entity_id, NULL AS name FROM fact_entities WHERE fact_id = ? ORDER BY entity_id ASC"),
  turnChunks: (db) => db.query("SELECT id FROM chunks WHERE session_id = ? AND seq = ?"),
  turnContributions: (db) => db.query("SELECT DISTINCT fact_id FROM contributions WHERE session_id = ? AND seq = ?"),
  evidencePage: (db) => db.query("SELECT rowid AS _cursor, session_id, seq, role, quote, at FROM evidence WHERE fact_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?"),
  holdPage: (db) => db.query("SELECT n AS _cursor, session_id, evidence FROM core_holds WHERE fact_id = ? AND n > ? ORDER BY n ASC LIMIT ?"),
  entityDetails: (db) => db.query("SELECT fe.entity_id, e.name FROM fact_entities fe LEFT JOIN entities e ON e.id = fe.entity_id WHERE fe.fact_id = ? ORDER BY fe.entity_id ASC"),
  orderedEntities: (db) => db.query("SELECT entity_id FROM fact_entities WHERE fact_id = ? ORDER BY entity_id ASC"),
  otherSlotFacts: (db) => db.query("SELECT id, text, slot, scope, condition FROM facts WHERE slot = ? AND id != ?"),
  eventPage: (db) => db.query("SELECT rowid AS _cursor, id FROM thread_events WHERE thread_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?"),
  reflectionSourcePage: (db) => db.query("SELECT rowid AS _cursor, source_kind, source_id FROM reflection_sources WHERE reflection_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?"),
  chunk: (db) => db.query("SELECT * FROM chunks WHERE id = ?"),
  episode: (db) => db.query("SELECT * FROM episodes WHERE session_id = ?"),
  affect: (db) => db.query("SELECT * FROM affect WHERE id = ?"),
  event: (db) => db.query("SELECT * FROM thread_events WHERE id = ?"),
  thread: (db) => db.query("SELECT * FROM threads WHERE thread_id = ?"),
  reflection: (db) => db.query("SELECT * FROM reflections WHERE id = ?"),
  chunksAfter: (db) => db.query("SELECT id, session_id, seq, part, role, at, text FROM chunks WHERE id > ? ORDER BY id ASC LIMIT ?"),
  factsAfter: (db) => db.query("SELECT rowid AS _rid, * FROM facts WHERE rowid > ? ORDER BY rowid ASC LIMIT ?"),
  supersededAfter: (db) => db.query("SELECT rowid AS _rid, id, slot, text, scope, condition, superseded_by FROM facts WHERE superseded_by IS NOT NULL AND rowid > ? ORDER BY rowid ASC LIMIT ?"),
  episodesAfter: (db) => db.query("SELECT rowid AS _rid, * FROM episodes WHERE rowid > ? ORDER BY rowid ASC LIMIT ?"),
  affectAfter: (db) => db.query("SELECT rowid AS _rid, * FROM affect WHERE rowid > ? ORDER BY rowid ASC LIMIT ?"),
  eventsAfter: (db) => db.query("SELECT rowid AS _rid, * FROM thread_events WHERE rowid > ? ORDER BY rowid ASC LIMIT ?"),
  threadsAfter: (db) => db.query("SELECT rowid AS _rid, * FROM threads WHERE rowid > ? ORDER BY rowid ASC LIMIT ?"),
  reflectionsAfter: (db) => db.query("SELECT rowid AS _rid, * FROM reflections WHERE rowid > ? ORDER BY rowid ASC LIMIT ?"),
  moreChunks: (db) => db.query("SELECT 1 FROM chunks WHERE id > ? LIMIT 1"),
  moreFacts: (db) => db.query("SELECT 1 FROM facts WHERE rowid > ? LIMIT 1"),
  moreSuperseded: (db) => db.query("SELECT 1 FROM facts WHERE superseded_by IS NOT NULL AND rowid > ? LIMIT 1"),
  moreEpisodes: (db) => db.query("SELECT 1 FROM episodes WHERE rowid > ? LIMIT 1"),
  moreAffect: (db) => db.query("SELECT 1 FROM affect WHERE rowid > ? LIMIT 1"),
  moreEvents: (db) => db.query("SELECT 1 FROM thread_events WHERE rowid > ? LIMIT 1"),
  moreThreads: (db) => db.query("SELECT 1 FROM threads WHERE rowid > ? LIMIT 1"),
  moreReflections: (db) => db.query("SELECT 1 FROM reflections WHERE rowid > ? LIMIT 1"),
  evidenceForFact: (db) => db.query("SELECT session_id, seq, role, quote, at FROM evidence WHERE fact_id = ?"),
  holdsForFact: (db) => db.query("SELECT session_id, evidence FROM core_holds WHERE fact_id = ?"),
  unnamedEntities: (db) => db.query("SELECT entity_id, NULL AS name FROM fact_entities WHERE fact_id = ? ORDER BY entity_id ASC"),
  factExists: (db) => db.query("SELECT 1 FROM facts WHERE id = ? LIMIT 1"),
  turnEvidence: (db) => db.query("SELECT DISTINCT fact_id FROM evidence WHERE session_id = ? AND seq = ?"),
  predecessors: (db) => db.query("SELECT id FROM facts WHERE superseded_by = ?"),
  factsInSlot: (db) => db.query("SELECT id, text, slot, scope, condition FROM facts WHERE slot = ?"),
  evidenceTurns: (db) => db.query("SELECT DISTINCT session_id, seq FROM evidence WHERE fact_id = ?"),
  allHoldsPage: (db) => db.query("SELECT n AS _cursor, fact_id, session_id, evidence FROM core_holds WHERE n > ? ORDER BY n ASC LIMIT ?"),
  contributionPage: (db) => db.query("SELECT rowid AS _cursor, id, contributions FROM facts WHERE contributions IS NOT NULL AND rowid > ? ORDER BY rowid ASC LIMIT ?"),
  ftsPage: (db) => db.query("SELECT id, text FROM chunks WHERE id > ? ORDER BY id ASC LIMIT 500"),
  links(db, claim, basis) {
    const columns = ["n", "src", "dst", "evidence"]
    if (claim) columns.push("claim")
    if (basis) columns.push("verify_basis")
    return db.query(`SELECT ${columns.join(", ")} FROM links`)
  },
})

export function installLegacyDirtyTriggers(db) {
  const hasTable = (db, name) => !!db.query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?").get(name)
  const specs = [
    ["facts", "id", "facts"],
    ["evidence", "fact_id", "facts"],
    ["core_holds", "fact_id", "facts"],
    ["fact_entities", "fact_id", "facts"],
    ["chunks", "id", "chunks"],
    ["episodes", "session_id", "episodes"],
    ["affect", "id", "affect"],
    ["thread_events", "id", "thread_events"],
    ["threads", "thread_id", "threads"],
    ["reflections", "id", "reflections"],
    ["reflection_sources", "reflection_id", "reflections"],
    ["recalls", "n", "recalls"],
  ]
  for (const [tbl, keyCol, logicalTbl] of specs) {
    if (!hasTable(db, tbl)) continue
    for (const op of ["INSERT", "UPDATE", "DELETE"]) {
      const trgName = `erase_dirty_${tbl}_${op.toLowerCase()}`
      const stmts =
        op === "UPDATE"
          ? `
          INSERT INTO erase_legacy_dirty(tbl, row_key, changed_at)
          VALUES ('${logicalTbl}', CAST(OLD.${keyCol} AS TEXT), CAST(unixepoch('now') * 1000 AS INTEGER));
          INSERT INTO erase_legacy_dirty(tbl, row_key, changed_at)
          VALUES ('${logicalTbl}', CAST(NEW.${keyCol} AS TEXT), CAST(unixepoch('now') * 1000 AS INTEGER));`
          : `
          INSERT INTO erase_legacy_dirty(tbl, row_key, changed_at)
          VALUES ('${logicalTbl}', CAST(${op === "DELETE" ? "OLD" : "NEW"}.${keyCol} AS TEXT), CAST(unixepoch('now') * 1000 AS INTEGER));`
      db.exec(`
        CREATE TRIGGER IF NOT EXISTS ${trgName} AFTER ${op} ON ${tbl}
        BEGIN
          ${stmts}
        END;
      `)
    }
  }
  if (hasTable(db, "entities") && hasTable(db, "fact_entities")) {
    for (const op of ["INSERT", "UPDATE", "DELETE"]) {
      const trgName = `erase_dirty_entities_${op.toLowerCase()}`
      const stmts =
        op === "UPDATE"
          ? `
          INSERT INTO erase_legacy_dirty(tbl, row_key, changed_at)
          SELECT 'facts', CAST(fe.fact_id AS TEXT), CAST(unixepoch('now') * 1000 AS INTEGER)
          FROM fact_entities fe WHERE fe.entity_id = OLD.id OR fe.entity_id = NEW.id;`
          : `
          INSERT INTO erase_legacy_dirty(tbl, row_key, changed_at)
          SELECT 'facts', CAST(fe.fact_id AS TEXT), CAST(unixepoch('now') * 1000 AS INTEGER)
          FROM fact_entities fe WHERE fe.entity_id = ${op === "DELETE" ? "OLD" : "NEW"}.id;`
      db.exec(`
        CREATE TRIGGER IF NOT EXISTS ${trgName} AFTER ${op} ON entities
        BEGIN
          ${stmts}
        END;
      `)
    }
  }
}

function isForgetReceipt(value) {
  const pairs = (rows) => Array.isArray(rows) && rows.every((pair) => Array.isArray(pair) && pair.length === 2 && typeof pair[0] === "string")
  return pairs(value?.done) && pairs(value.besides) && Array.isArray(value.stale) && Array.isArray(value.missing)
}

function mixedProof(receipt, ids, sessionId) {
  if (!isForgetReceipt(receipt) || (receipt.session ?? null) !== (sessionId ?? null) || receipt.stale.length || receipt.missing.length) return false
  if (!Array.isArray(ids) || !ids.length || !ids.every((id) => typeof id === "string" && id.length)) return false
  const done = new Set(receipt.done.map(([id]) => id))
  return ids.every((id) => done.has(id))
}
