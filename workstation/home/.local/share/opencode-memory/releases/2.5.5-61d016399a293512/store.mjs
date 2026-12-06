// The memory itself: one SQLite file. Facts are short, dated, attributed statements about the user (what they are, want, do,
// decided, felt), each with the user's own words as evidence. Nothing is ever overwritten: a fact that stops being true is
// superseded (with the time it stopped) and stays as history; a fact the user takes back is retracted; only `erase` removes text.

import { Database } from "bun:sqlite"
import { mkdirSync, chmodSync, existsSync, readFileSync, writeFileSync, linkSync, unlinkSync } from "node:fs"
import path from "node:path"
import { createHash, createHmac, randomBytes } from "node:crypto"
import { indexed, words } from "./segment.mjs"

export const KINDS = ["profile", "preference", "feedback", "fact", "event", "decision", "emotion", "pattern", "habit", "plan", "relationship", "anti_pattern"]
export const SECTIONS = ["identity", "work", "communication", "preferences", "habits", "type", "emotional", "relationships", "health"]
// forgotten: the user said to forget it (the user's decision of 2026-12-01: forgetting empties the value, it never brings an
// older one back); retracted: taken back as a mistake (an explicit revert), the value before it holds again.
export const STATUSES = ["active", "candidate", "superseded", "disputed", "retracted", "forgotten", "expired"]
/** Statuses of a fact that is gone for the user: never shown, never matched, never waited on. */
export const GONE = ["retracted", "forgotten"]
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
const SCHEMA = 1

const now = () => Date.now()
/** Recall decisions kept (the newest): some months of messages. */
const RECALLS_KEPT = 5000
/** Blocks of the cold layer's full-text index (~4 KB each) up to which an erase merges it at once (store.scrub). */
const COLD_BLOCKS = 4000
const id = (prefix) => `${prefix}_${now().toString(36)}${Math.random().toString(36).slice(2, 10)}`

export function open(file) {
  mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
  const fresh = !existsSync(file)
  const db = new Database(file, { create: true })
  if (fresh) chmodSync(file, 0o600)
  // secure_delete: what is deleted is overwritten in the file, not left in free pages for anyone to read back (Claude review
  // on #73, round 2: an erased fact's words were still in memory.db).
  db.exec("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000; PRAGMA secure_delete=ON;")
  db.exec(`
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS facts(
      id TEXT PRIMARY KEY, kind TEXT NOT NULL, section TEXT NOT NULL, slot TEXT, text TEXT NOT NULL, lang TEXT,
      certainty TEXT NOT NULL DEFAULT 'stated', confidence REAL NOT NULL DEFAULT 0.8,
      occurred TEXT, valid_from INTEGER, valid_to INTEGER, recorded_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
      status TEXT NOT NULL DEFAULT 'active', superseded_by TEXT, condition TEXT, scope TEXT NOT NULL DEFAULT 'global',
      sensitivity TEXT NOT NULL DEFAULT 'normal', ttl_days INTEGER, entities TEXT NOT NULL DEFAULT '[]', extractor TEXT,
      confirmed INTEGER NOT NULL DEFAULT 0, recalled INTEGER NOT NULL DEFAULT 0, injected INTEGER NOT NULL DEFAULT 0, last_recalled INTEGER);
    CREATE INDEX IF NOT EXISTS facts_status ON facts(status, section);
    CREATE INDEX IF NOT EXISTS facts_slot ON facts(slot) WHERE slot IS NOT NULL;
    CREATE TABLE IF NOT EXISTS evidence(
      fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE, session_id TEXT NOT NULL, seq INTEGER, role TEXT NOT NULL DEFAULT 'user',
      quote TEXT NOT NULL, at INTEGER, verified INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(fact_id, session_id, seq));
    CREATE INDEX IF NOT EXISTS evidence_session ON evidence(session_id);
    CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(fact_id UNINDEXED, body, tokenize='unicode61 remove_diacritics 2');
    CREATE TABLE IF NOT EXISTS vectors(fact_id TEXT PRIMARY KEY REFERENCES facts(id) ON DELETE CASCADE, model TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS episodes(
      session_id TEXT PRIMARY KEY, title TEXT, directory TEXT, started_at INTEGER, ended_at INTEGER, digest TEXT, topics TEXT NOT NULL DEFAULT '[]',
      mood TEXT, messages INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS progress(session_id TEXT PRIMARY KEY, seq INTEGER NOT NULL DEFAULT -1, last_at INTEGER, extracted_at INTEGER,
      status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, error TEXT);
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
      role TEXT NOT NULL, at INTEGER NOT NULL, text TEXT NOT NULL, UNIQUE(session_id, seq, part));
    -- Contentless: the passages' text is in chunks already; the index keeps only what it needs (rowid = chunks.id).
    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(body, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2');
    CREATE TABLE IF NOT EXISTS chunk_vectors(chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE, model TEXT NOT NULL,
      scale REAL NOT NULL, vec BLOB NOT NULL);
  `)
  db.query("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema', ?)").run(String(SCHEMA))
  db.exec(`CREATE TABLE IF NOT EXISTS injections(n INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, fact_id TEXT NOT NULL,
      at INTEGER NOT NULL, checked INTEGER NOT NULL DEFAULT 0, used INTEGER, contradicted INTEGER);
    CREATE INDEX IF NOT EXISTS injections_open ON injections(checked, at);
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
    CREATE TABLE IF NOT EXISTS erased_turns(session_id TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY(session_id, seq));
    CREATE TABLE IF NOT EXISTS forgotten(session_id TEXT NOT NULL, seq INTEGER, slot TEXT, shingles TEXT NOT NULL, at INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS forgotten_turn ON forgotten(session_id, seq);
    CREATE TABLE IF NOT EXISTS alias_proposals(n INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, keep TEXT NOT NULL,
      merge TEXT NOT NULL, names TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'proposed', decided_at INTEGER);
    -- Turns a retracted fact came from: kept, but not returned by conversation search (Claude review on #73, round 2).
    -- What the user forgot, by value: the hash of its words (never the words), where it was (slot, or section), and when. A
    -- later read of an older conversation does not bring it back; an older other value of an emptied slot read late ends
    -- there (the user's decision of 2026-12-01). empties: the value was in force, so the slot was left empty.
    CREATE TABLE IF NOT EXISTS tombstones(n INTEGER PRIMARY KEY AUTOINCREMENT, slot TEXT, section TEXT, scope TEXT NOT NULL,
      condition TEXT, key TEXT NOT NULL, at INTEGER NOT NULL, fact_id TEXT, empties INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS tombstones_key ON tombstones(key);
    CREATE TABLE IF NOT EXISTS retracted_turns(session_id TEXT NOT NULL, seq INTEGER NOT NULL, fact_id TEXT NOT NULL,
      PRIMARY KEY(session_id, seq, fact_id));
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
    CREATE INDEX IF NOT EXISTS recalls_at ON recalls(at);`)
  migrate(db)
  validFromSaid(db)
  // The full-text indexes delete a row's words from the index itself, not only mark them deleted (FTS5 'secure-delete'): an
  // erased fact's words are not left in an index segment until the next merge (Claude review on #73, round 2).
  for (const table of ["facts_fts", "episodes_fts", "chunks_fts"])
    if (Number(db.query(`SELECT v FROM ${table}_config WHERE k = 'secure-delete'`).get()?.v) !== 1)
      db.query(`INSERT INTO ${table}(${table}, rank) VALUES ('secure-delete', 1)`).run()
  const store = new Store(db, tombstoneSecret(db, file))
  store.fillGists()
  return store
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
const COLUMNS = {
  facts: [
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
  ],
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
    ["indexed_at", "INTEGER"]],
  // Why a proposal was closed without a merge (its entity gone, the two already one).
  alias_proposals: [["reason", "TEXT"]],
  // The forgotten fact's own words as hashed pairs (without the user's quote): what an assistant passage is compared with.
  forgotten: [["fact_shingles", "TEXT"], ["fact_id", "TEXT"], ["erased", "INTEGER NOT NULL DEFAULT 0"]],
  // The keyed hash of the forgotten value's gist (its words without the way of liking): a reworded copy read later is matched
  // on it, with no words kept and no need of the fact's row, which an erase or a deleted conversation takes away (Claude
  // review on #73, round 31).
  tombstones: [["gist", "TEXT"]],
}
function migrate(db) {
  for (const [table, columns] of Object.entries(COLUMNS)) {
    const have = new Set(db.query(`PRAGMA table_info(${table})`).all().map((c) => c.name))
    for (const [name, type] of columns) if (!have.has(name)) db.exec(`ALTER TABLE ${table} ADD COLUMN ${name} ${type}`)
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

/** A turn cut into passages of some 700 characters that overlap by 120, at paragraph or sentence ends where it can. */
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
    }
    out.push(t.slice(start, end).trim())
    if (end >= t.length) break
    start = end - overlap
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
function restates(passage, fact) {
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
export const factShown = (fact, allowSpecial = [], quotes = (fact?.evidence ?? []).map((e) => e.quote)) =>
  !!fact &&
  !(fact.sensitivity === "special" && !allowSpecial.includes(fact.section)) &&
  specialAllowed(
    [fact.text, fact.condition ?? "", ...(fact.detail && typeof fact.detail === "object" ? Object.values(fact.detail).filter((v) => typeof v === "string") : []), ...quotes].join(" "),
    allowSpecial,
  )

const parse = (row) =>
  row && {
    ...row,
    detail: row.detail ? JSON.parse(row.detail) : null,
    entities: JSON.parse(row.entities || "[]"),
    extractor: row.extractor ? JSON.parse(row.extractor) : null,
    confirmed: !!row.confirmed,
  }

export class Store {
  constructor(db, { secret = randomBytes(32), keyLost = false, keyFile = null, keyWhy = null } = {}) {
    this.db = db
    this.secret = secret
    this.keyLost = keyLost
    this.keyFile = keyFile
    this.keyWhy = keyWhy
    this.q = {
      fact: db.query("SELECT * FROM facts WHERE id = ?"),
      evidenceOf: db.query("SELECT session_id, seq, role, quote, at, verified FROM evidence WHERE fact_id = ? ORDER BY at"),
      ftsDelete: db.query("DELETE FROM facts_fts WHERE fact_id = ?"),
      ftsInsert: db.query("INSERT INTO facts_fts(fact_id, body) VALUES (?, ?)"),
      log: db.query("INSERT INTO log(at, actor, op, fact_id, detail) VALUES (?, ?, ?, ?, ?)"),
    }
  }

  close() {
    this.db.close()
  }

  get(key) {
    return this.db.query("SELECT value FROM meta WHERE key = ?").get(key)?.value ?? null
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

  /** factShown() for a row that may not carry its evidence: the quotes are read here. */
  shown(fact, allowSpecial = []) {
    if (!fact) return false
    const quotes = fact.evidence ? fact.evidence.map((e) => e.quote) : this.db.query("SELECT quote FROM evidence WHERE fact_id = ?").all(fact.id).map((r) => r.quote)
    return factShown(fact, allowSpecial, quotes)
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
    }
    this.db.transaction(() => {
      this.db
        .query(
          `INSERT INTO facts(id, kind, section, slot, text, lang, certainty, confidence, occurred, valid_from, valid_to, recorded_at, updated_at,
             status, superseded_by, condition, scope, sensitivity, ttl_days, entities, extractor, confirmed, memory_type, provenance, detail, replaces, gate)
           VALUES ($id, $kind, $section, $slot, $text, $lang, $certainty, $confidence, $occurred, $valid_from, $valid_to, $recorded_at, $updated_at,
             $status, $superseded_by, $condition, $scope, $sensitivity, $ttl_days, $entities, $extractor, $confirmed, $memory_type, $provenance, $detail, $replaces, $gate)`,
        )
        .run(Object.fromEntries(Object.entries(row).map(([k, v]) => [`$${k}`, v])))
      for (const item of fact.evidence ?? []) this.addEvidence(factID, item)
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

  addEvidence(factID, item) {
    this.db
      .query("INSERT OR IGNORE INTO evidence(fact_id, session_id, seq, role, quote, at, verified) VALUES (?, ?, ?, ?, ?, ?, ?)")
      .run(factID, item.session_id, item.seq ?? null, item.role ?? "user", String(item.quote).slice(0, 400), item.at ?? null, item.verified === false ? 0 : 1)
  }

  /** Changes fields of a fact (status, valid_to, condition, text …), logged with what they were. */
  update(factID, patch, actor, op = "update") {
    const before = this.fact(factID)
    if (!before) return false
    const allowed = ["status", "valid_from", "valid_to", "superseded_by", "condition", "text", "confidence", "certainty", "section", "slot", "confirmed", "ttl_days", "sensitivity", "kind", "memory_type", "scope", "replaces", "gate", "provenance", "counted_from"]
    const keys = Object.keys(patch).filter((k) => allowed.includes(k))
    if (!keys.length) return false
    const values = keys.map((k) => (k === "confirmed" ? (patch[k] ? 1 : 0) : patch[k]))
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
    return true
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
    this.splitChainAt(oldID, at, actor, factID)
    this.placeOn(factID, this.chainFrom(oldID, factID), at, actor)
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
  forget(factID, { erase = false, revert = false, actor = "user", copies = true } = {}) {
    // A tombstone made without the key would not match once the key is back (Claude review on #73, round 29): none is made.
    if (this.keyLost) throw Object.assign(new Error(this.pausedReason()), { code: "TOMBSTONE_KEY_MISSING" })
    const fact = this.fact(factID)
    if (!fact) return false
    if (revert) erase = false
    // The value goes with its copies: the same words kept as history of the same slot or replacement chain (a value said
    // earlier but read later, a split, a lapsed one), erased or taken back with it (Claude review on #73, round 15: an erased
    // city stayed as "~~用户住在柏林~~" on the card; round 16: taken back, its February copy became the current value).
    const twins = copies ? this.copiesOf(fact).filter((f) => !GONE.includes(f.status) || erase) : []
    // Every fact it took, the one asked for first: said back to the user (round 30).
    const taken = [{ id: factID, text: fact.text }, ...twins.map((t) => ({ id: t.id, text: t.text }))]
    this.db.transaction(() => {
      for (const twin of twins) this.forget(twin.id, { erase, revert, actor, copies: false })
      // The tombstone: by the hash of its words, so an erase keeps none of them. The first one keyed holds the key to this
      // database from now on (its fingerprint: tombstoneKeyState).
      if (!this.db.query("SELECT 1 FROM meta WHERE key = 'tombstone_key'").get())
        this.db.query("INSERT INTO meta(key, value) VALUES ('tombstone_key', ?)").run(fingerprint(this.secret))
      this.db
        .query("INSERT INTO tombstones(slot, section, scope, condition, key, at, fact_id, empties, gist) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)")
        .run(fact.slot ?? null, fact.section, fact.scope ?? "global", fact.condition ?? null, this.valueKey(fact.text), now(), erase ? null : factID, !revert && ["active", "disputed"].includes(fact.status) ? 1 : 0, revert ? null : this.gistKey(fact.text))
      if (fact.promoted_by) this.db.query("UPDATE facts SET promoted_by = NULL WHERE id = ?").run(factID)
      const echo = JSON.stringify(shingles(echoText(fact.text)))
      for (const e of fact.evidence)
        // Each mark knows its fact and whether it was erased: two facts of one turn are told apart (Claude review, round 5).
        this.db
          .query("INSERT INTO forgotten(session_id, seq, slot, shingles, at, fact_shingles, fact_id, erased) VALUES (?, ?, ?, ?, ?, ?, ?, ?)")
          .run(e.session_id, e.seq ?? null, fact.slot ?? null, JSON.stringify(shingles(`${e.quote} ${fact.text}`)), now(), echo, factID, erase ? 1 : 0)
      // The assistant's passages right after a turn it came from that repeat the fact ("好的，记住了：你住在 …") go or are hidden
      // with that turn (Claude review on #73, round 3), those passages only (round 4: the whole reply went, and was marked
      // erased for good, for sharing three character pairs with the user's message).
      const echoes = fact.evidence.filter((e) => e.seq !== null && e.seq !== undefined).flatMap((e) => this.echoes(e.session_id, e.seq, fact.text))
      if (erase) {
        // The user's words it came from go from the cold layer too: an erased fact must not come back as a passage.
        for (const e of fact.evidence)
          if (e.seq !== null && e.seq !== undefined) {
            this.db.query("DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE session_id = ? AND seq = ?)").run(e.session_id, e.seq)
            this.db.query("DELETE FROM chunks WHERE session_id = ? AND seq = ?").run(e.session_id, e.seq)
            this.db.query("INSERT OR IGNORE INTO erased_turns(session_id, seq) VALUES (?, ?)").run(e.session_id, e.seq)
          }
        for (const c of echoes) {
          this.db.query("DELETE FROM chunks_fts WHERE rowid = ?").run(c.id)
          this.db.query("DELETE FROM chunks WHERE id = ?").run(c.id)
          this.db.query("INSERT OR IGNORE INTO erased_passages(session_id, seq, part) VALUES (?, ?, ?)").run(c.session_id, c.seq, c.part)
        }
        // The summaries of the conversations it came from may say it too: they go, and are not written back (Codex on #73).
        for (const sessionID of new Set(fact.evidence.map((e) => e.session_id))) this.forgetEpisode(sessionID, actor)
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
        for (const e of fact.evidence)
          if (e.seq !== null && e.seq !== undefined) this.db.query("INSERT OR IGNORE INTO retracted_turns(session_id, seq, fact_id) VALUES (?, ?, ?)").run(e.session_id, e.seq, factID)
        for (const c of echoes) this.db.query("INSERT OR IGNORE INTO retracted_chunks(chunk_id, fact_id) VALUES (?, ?)").run(c.id, factID)
        for (const sessionID of new Set(fact.evidence.map((e) => e.session_id))) this.forgetEpisode(sessionID, actor)
      }
    })()
    if (erase && copies) this.scrub()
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

  tombstoned(fact, at) {
    const scope = fact.scope ?? "global"
    const where = "scope = ? AND condition IS ? AND (slot = ? OR (slot IS NULL AND ? IS NULL AND section = ?)) AND at > ?"
    const args = [scope, fact.condition ?? null, fact.slot ?? null, fact.slot ?? null, fact.section, at]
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
  emptiedAfter(slot, scope, condition, at) {
    return this.db.query("SELECT at, fact_id FROM tombstones WHERE slot = ? AND scope = ? AND condition IS ? AND empties = 1 AND at > ? ORDER BY at LIMIT 1").get(slot, scope ?? "global", condition ?? null, at) ?? null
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
    const same = (f) => textKey(f.text) === textKey(fact.text) || (!!mine && ["superseded", "expired"].includes(f.status) && gist(f.text) === mine)
    const seen = new Set()
    return near.filter((f) => f.id !== fact.id && same(f) && !seen.has(f.id) && seen.add(f.id))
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
  echoes(sessionID, seq, factText) {
    const fact = pairs(echoText(factText))
    const replies = []
    for (const turn of this.turnsAfter(sessionID, seq)) {
      if (turn.role !== "assistant" || replies.length >= 2) break
      replies.push(turn.seq)
    }
    return replies.flatMap((s) =>
      this.db
        .query("SELECT id, session_id, seq, part, text FROM chunks WHERE session_id = ? AND seq = ? AND role = 'assistant' ORDER BY part")
        .all(sessionID, s)
        .filter((c) => restates(c.text, fact))
        .map(({ text, ...c }) => c),
    )
  }

  /**
   * Whether a turn is hidden from conversation search: a fact the user took back came from it, or (given a passage's id) that
   * passage said such a fact again.
   */
  turnHidden(sessionID, seq, chunkID = null) {
    // The read-only MCP server may read a file the plugin has not opened since this table came: nothing is hidden there yet.
    try {
      if (this.db.query("SELECT 1 FROM retracted_turns WHERE session_id = ? AND seq = ?").get(sessionID, seq)) return true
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
   * it is at most COLD_BLOCKS blocks (~16 MB), otherwise by the nightly upkeep (`heavy`); until then the words are not found,
   * only still in the file. Last, the WAL, which holds the pages as they were, is checkpointed and truncated (a reader on an
   * old snapshot can keep it; the next erase or the upkeep tries again).
   */
  scrub({ heavy = false } = {}) {
    const tables = ["facts_fts", "episodes_fts"]
    try {
      if (heavy || this.db.query("SELECT COUNT(*) AS n FROM chunks_fts_data").get().n <= COLD_BLOCKS) tables.push("chunks_fts")
    } catch {}
    for (const table of tables)
      try {
        this.db.query(`INSERT INTO ${table}(${table}) VALUES ('optimize')`).run()
      } catch {}
    try {
      this.db.query("PRAGMA wal_checkpoint(TRUNCATE)").get()
    } catch {}
  }

  /** Whether a candidate read from a session only repeats what the user took back from those very turns. */
  wasForgotten(sessionID, fact) {
    const items = (fact.evidence ?? []).filter((e) => typeof e.seq === "number")
    if (!items.length) return false
    const mine = shingles(`${items.map((e) => e.quote).join(" ")} ${fact.text}`)
    return items.every((e) =>
      this.db
        .query("SELECT slot, shingles FROM forgotten WHERE session_id = ? AND seq = ?")
        .all(sessionID, e.seq)
        .some((row) => (fact.slot && row.slot === fact.slot) || overlap(mine, JSON.parse(row.shingles)) >= 0.6),
    )
  }

  /** Gone from memory, the text included (the user asked to erase it). The log keeps only that it happened. */
  erase(factID, actor, { reopen = true, sameText = true } = {}) {
    const outer = this.db.inTransaction
    this.db.transaction(() => {
      // The things it named: a name no other fact uses goes with it (Claude review on #73, round 2: an erased fact's entity
      // still matched in entitiesIn and its name went to the alias model).
      const named = [
        ...this.db.query("SELECT entity_id AS id FROM fact_entities WHERE fact_id = ?").all(factID),
        ...this.db.query("SELECT src AS id FROM edges WHERE fact_id = ? UNION SELECT dst FROM edges WHERE fact_id = ?").all(factID, factID),
      ].map((r) => r.id)
      this.release(factID, actor, { reopen, sameText })
      this.q.ftsDelete.run(factID)
      this.db.query("DELETE FROM facts WHERE id = ?").run(factID)
      this.db.query("DELETE FROM retracted_turns WHERE fact_id = ?").run(factID)
      this.db.query("DELETE FROM retracted_chunks WHERE fact_id = ?").run(factID)
      this.db.query("UPDATE log SET detail = NULL WHERE fact_id = ?").run(factID)
      this.q.log.run(now(), actor, "erase", factID, null)
      this.dropUnused(named)
    })()
    if (!outer) this.scrub()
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
      this.db.query("DELETE FROM entities WHERE id = ?").run(id)
    }
    // A proposal that listed a dropped entity among its names loses that name; one left with fewer than two goes (Claude review
    // on #73, round 3: an erased entity's name stayed in alias_proposals.names, shown by `aliases` and kept in the file).
    if (names.size)
      for (const row of this.db.query("SELECT n, names FROM alias_proposals").all()) {
        const was = JSON.parse(row.names || "[]")
        const left = was.filter((name) => !names.has(key(name)))
        if (left.length === was.length) continue
        if (left.length < 2) this.db.query("DELETE FROM alias_proposals WHERE n = ?").run(row.n)
        else this.db.query("UPDATE alias_proposals SET names = ? WHERE n = ?").run(JSON.stringify(left), row.n)
      }
    this.aliasCache = null
  }

  facts({ status = ["active"], sections, kinds, limit = 10_000 } = {}) {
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
    return this.db
      .query(`SELECT * FROM facts WHERE ${where.join(" AND ")} ORDER BY recorded_at DESC LIMIT ?`)
      .all(...args, limit)
      .map(parse)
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
   * it): what it had replaced stays history, closed where it was (Claude review on #73, round 6).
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
    const heard = (row) => Math.max(row.start, this.db.query("SELECT MAX(at) AS at FROM evidence WHERE fact_id = ? AND role != 'assistant'").get(row.id)?.at ?? row.start)
    const emptied = (row) => (gone.status === "forgotten" ? { at: gone.valid_to ?? now(), fact_id: null } : row.slot ? this.emptiedAfter(row.slot, row.scope, row.condition, heard(row)) : null)
    // Only the nearest before it takes its place (the latest begun); the others it had replaced stay history, each ending where
    // the next of them began (Claude review on #73, round 14: every one reopened, and two were active; the user's decision of
    // 2026-12-01: one placed after it, history up to a forget, began after the one before it and is the nearer).
    // What the user took back never comes back in the same words (`sameText: false`, Claude review on #73, round 16): such a
    // predecessor is passed over for the one before it.
    const rows = this.db
      .query(
        `SELECT id, valid_to, text, slot, scope, condition, COALESCE(valid_from, recorded_at) AS start FROM facts WHERE superseded_by = ? AND status = 'superseded'
         ORDER BY COALESCE(valid_from, recorded_at) DESC, id DESC`,
      )
      .all(factID)
    const copy = (row) => !sameText && textKey(row.text) === textKey(gone.text)
    for (const row of rows.filter(copy)) this.update(row.id, { superseded_by: next?.id ?? null }, actor, "supersede")
    const [nearest, ...rest] = rows.filter((row) => !copy(row))
    // The same value kept twice (a special copy beside it: Claude review on #73, round 16) comes back together with it.
    const twin = (row) => nearest && row.slot && row.slot === nearest.slot && row.scope === nearest.scope && row.condition === nearest.condition && textKey(row.text) === textKey(nearest.text)
    const older = rest.filter((row) => !twin(row))
    // A candidate waiting to replace it waits on what holds in its place now (Claude review on #73, round 14: its link
    // dangled once the fact was erased, and a fact said to replace the candidate replaced nothing).
    // A candidate gone (nothing before or after it) leaves them waiting on what it waited on (round 15).
    const fallback = gone.replaces && this.db.query("SELECT 1 FROM facts WHERE id = ?").get(gone.replaces) ? gone.replaces : null
    this.db.query("UPDATE facts SET replaces = ? WHERE replaces = ? AND id != ?").run(next?.id ?? nearest?.id ?? fallback, factID, factID)
    if (!nearest) return
    for (const row of [nearest, ...rest.filter(twin)]) {
      const shut = !next && reopen ? emptied(row) : null
      if (next) this.update(row.id, { superseded_by: next.id, valid_to: gone.valid_to }, actor, "supersede")
      else if (shut) this.update(row.id, { superseded_by: shut.fact_id && this.db.query("SELECT 1 FROM facts WHERE id = ?").get(shut.fact_id) ? shut.fact_id : null, valid_to: Math.max(row.start, Math.min(row.valid_to ?? Infinity, shut.at)) }, actor, "supersede")
      else if (reopen) this.update(row.id, { status: "active", superseded_by: null, valid_to: null }, actor, "reopen")
      else this.update(row.id, { superseded_by: null }, actor, "supersede")
    }
    older.forEach((row, i) => {
      const after = i === 0 ? nearest : older[i - 1]
      this.update(row.id, { superseded_by: after.id, ...(row.valid_to == null || row.valid_to > after.start ? { valid_to: Math.max(after.start, row.start) } : {}) }, actor, "supersede")
    })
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
    const touched = this.db.query("SELECT DISTINCT fact_id FROM evidence WHERE session_id = ?").all(sessionID).map((r) => r.fact_id)
    let withdrawn = 0
    let demoted = 0
    this.db.transaction(() => {
      this.db.query("DELETE FROM evidence WHERE session_id = ?").run(sessionID)
      for (const factID of touched) {
        const left = this.db.query("SELECT COUNT(*) AS n, MIN(at) AS first FROM evidence WHERE fact_id = ?").get(factID)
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
      this.db.query("DELETE FROM episodes WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM episodes_fts WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM progress WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM erased_turns WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM erased_passages WHERE session_id = ?").run(sessionID)
      this.db.query("DELETE FROM retracted_turns WHERE session_id = ?").run(sessionID)
      if (this.has("recalls")) this.db.query("DELETE FROM recalls WHERE session_id = ?").run(sessionID)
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
      id = `e_${slug(name)}`
      for (let i = 2; this.db.query("SELECT 1 FROM entities WHERE id = ?").get(id); i++) id = `e_${slug(name)}${i}`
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
  unembedded(model, limit = 256) {
    return this.db
      .query(
        `SELECT f.id, f.text, f.condition FROM facts f LEFT JOIN vectors v ON v.fact_id = f.id AND v.model = ?
         WHERE f.status IN ('active', 'candidate', 'superseded', 'disputed') AND v.fact_id IS NULL LIMIT ?`,
      )
      .all(model, limit)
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
  /** The assistant's passages of a session between two seqs (exclusive, inclusive) go, to be written again as they are now. */
  dropAssistantTurns(sessionID, after, upTo) {
    this.db.transaction(() => {
      this.db.query("DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE session_id = ? AND role = 'assistant' AND seq > ? AND seq <= ?)").run(sessionID, after, upTo)
      this.db.query("DELETE FROM chunks WHERE session_id = ? AND role = 'assistant' AND seq > ? AND seq <= ?").run(sessionID, after, upTo)
    })()
  }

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
          `SELECT f.seq, f.fact_shingles,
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
        taken.push({ erased: !!row.erased, fact_id: row.fact_id, fact: JSON.parse(row.fact_shingles) })
      }
    const gone = new Set(this.db.query("SELECT part FROM erased_passages WHERE session_id = ? AND seq = ?").all(sessionID, seq).map((r) => r.part))
    this.db.transaction(() => {
      passages(text).forEach((part, i) => {
        if (gone.has(i)) return
        const says = taken.filter((t) => restates(part, t.fact))
        if (says.some((t) => t.erased)) {
          this.db.query("INSERT OR IGNORE INTO erased_passages(session_id, seq, part) VALUES (?, ?, ?)").run(sessionID, seq, i)
          return
        }
        const row = this.db.query("INSERT INTO chunks(session_id, seq, part, role, at, text) VALUES (?, ?, ?, ?, ?, ?) RETURNING id").get(sessionID, seq, i, role, at, part)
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
      has("retracted_turns") ? "AND NOT EXISTS (SELECT 1 FROM retracted_turns r WHERE r.session_id = chunks.session_id AND r.seq = chunks.seq)" : "",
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
  unembeddedChunks(model, limit = 256) {
    return this.db
      .query("SELECT c.id, c.text FROM chunks c LEFT JOIN chunk_vectors v ON v.chunk_id = c.id AND v.model = ? WHERE v.chunk_id IS NULL LIMIT ?")
      .all(model, limit)
  }
  /** int8 with a scale per vector: a quarter of the room, the order of the cosine kept. */
  setChunkVector(id, model, vec) {
    let max = 1e-9
    for (const x of vec) max = Math.max(max, Math.abs(x))
    const q = new Int8Array(vec.length)
    for (let i = 0; i < vec.length; i++) q[i] = Math.round((vec[i] / max) * 127)
    this.db
      .query("INSERT INTO chunk_vectors(chunk_id, model, scale, vec) VALUES (?, ?, ?, ?) ON CONFLICT(chunk_id) DO UPDATE SET model = excluded.model, scale = excluded.scale, vec = excluded.vec")
      .run(id, model, max / 127, Buffer.from(q.buffer))
  }
  /** Every passage vector of a model as one Int8Array (n × dim) with its scales and ids: an exact scan over it is a few ms. */
  chunkMatrix(model) {
    const rows = this.db.query("SELECT chunk_id, scale, vec FROM chunk_vectors WHERE model = ? ORDER BY chunk_id").all(model)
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

  episode(sessionID) {
    const row = this.db.query("SELECT * FROM episodes WHERE session_id = ?").get(sessionID)
    return row ? { ...row, topics: JSON.parse(row.topics || "[]") } : null
  }
  setEpisode(value) {
    // A summary the user had forgotten is not written again when the conversation is read later; its dates still are.
    // The title too (Claude review on #73, round 2: a forgotten conversation's title still showed beside its passages).
    if (this.get(`episode_forgotten:${value.session_id}`) === "1") value = { ...value, title: null, digest: null, topics: [], mood: null, chain: null }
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
    if (since) {
      where.push("ended_at >= ?")
      args.push(since)
    }
    if (until) {
      where.push("ended_at < ?")
      args.push(until)
    }
    return this.db
      .query(`SELECT * FROM episodes WHERE ${where.join(" AND ")} ORDER BY ended_at DESC LIMIT ?`)
      .all(...args, limit)
      .map((row) => ({ ...row, topics: JSON.parse(row.topics || "[]") }))
  }

  /** Takes a session for reading, unless another reader holds it (and is not older than `staleMs`). */
  claim(sessionID, staleMs) {
    return this.db
      .transaction(() => {
        const held = Number(this.get(`reading:${sessionID}`) ?? 0)
        if (held && now() - held < staleMs) return false
        this.set(`reading:${sessionID}`, String(now()))
        return true
      })
      .immediate()
  }
  unclaim(sessionID) {
    this.db.query("DELETE FROM meta WHERE key = ?").run(`reading:${sessionID}`)
  }
  progress(sessionID) {
    return this.db.query("SELECT * FROM progress WHERE session_id = ?").get(sessionID) ?? null
  }
  setProgress(sessionID, patch) {
    const current = this.progress(sessionID) ?? { seq: -1, last_at: null, extracted_at: null, status: "pending", attempts: 0, error: null, failed_seq: null, timeouts: 0, failed_at: null, poison_seq: null, poison_count: 0, timeout_at: null, indexed_at: null }
    const next = { ...current, ...patch }
    this.db
      .query(
        `INSERT INTO progress(session_id, seq, last_at, extracted_at, status, attempts, error, failed_seq, timeouts, failed_at, poison_seq, poison_count, timeout_at, indexed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
         ON CONFLICT(session_id) DO UPDATE SET seq = excluded.seq, last_at = excluded.last_at, extracted_at = excluded.extracted_at,
           status = excluded.status, attempts = excluded.attempts, error = excluded.error, failed_seq = excluded.failed_seq, timeouts = excluded.timeouts,
           failed_at = excluded.failed_at, poison_seq = excluded.poison_seq, poison_count = excluded.poison_count, timeout_at = excluded.timeout_at,
           indexed_at = excluded.indexed_at`,
      )
      .run(sessionID, next.seq, next.last_at, next.extracted_at, next.status, next.attempts, next.error, next.failed_seq ?? null, next.timeouts ?? 0, next.failed_at ?? null, next.poison_seq ?? null, next.poison_count ?? 0, next.timeout_at ?? null, next.indexed_at ?? null)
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
    }
  }
}
