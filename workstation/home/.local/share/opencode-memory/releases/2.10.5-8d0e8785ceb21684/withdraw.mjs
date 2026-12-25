// L3 Stage A: what the user took back here also leaves what Core hands a model (ACP originals, Trace evidence). Memory queues
// it in core_withdrawals inside the forget's own transaction; this sends it through the plugin withdrawal API.
import { createHash } from "node:crypto"
import { assistantText } from "./sessions.mjs"
import { passages } from "./store.mjs"
import { clauses, quoteKey, whole as words } from "./split.mjs"
import { QUOTE_CHARS, quotedIn, quotedInAsync } from "./quote-places.mjs"

// where the user decides what waits for them with no model (cli.mjs held)
const CLI = new URL("./cli.mjs", import.meta.url).pathname

const sha256 = (text) => createHash("sha256").update(text).digest("hex")

/** Core's basis for a span: the message's text parts joined with "\n" (core session/withdrawal.ts basis). */
export const basis = (data) =>
  (Array.isArray(data?.content) ? data.content : [])
    .filter((part) => part?.type === "text" && typeof part.text === "string")
    .map((part) => part.text)
    .join("\n")

/** A message as Core holds it and a span is counted in, by session and seq; null when it has none. */
export const saidIn = (core) => (session, seq) => {
  const row = core.query("SELECT data FROM session_message WHERE session_id = ? AND seq = ?").get(session, seq)
  if (!row) return null
  const data = JSON.parse(row.data)
  return typeof data?.text === "string" ? data.text : basis(data)
}

/**
 * Where else Core holds a message: [{session, seq}]. A fork copies the messages before its boundary under their seq and time, each
 * with an id of the fork's own that ends in that seq (core session/projector.ts): from the session at hand this goes to the one it
 * was forked from only for a message it copied, and to a fork only where that holds the copy. Words that are merely alike, or
 * were said at the same moment in a fork of its own, are another message.
 */
// `heard(session, seq)`: when and as whom it was said, as Memory keeps it (store.heardOf), for a message Core no longer holds.
//
// The message is followed along its fork family by how Core forks (core session/projector.ts): a fork copies every settled
// message of its parent up to its boundary, each under an id of its own that ends in its seq, keeping its time. So a conversation's
// message at that seq came from its parent's when its id ends so; when it holds none there (taken out since), it did when the
// seq is within the fork's boundary (the boundary message, where the parent still holds it), or when it still holds a later copy.
// The line is followed up to where the message was first said and down every fork that took it, through conversations that hold
// it no more (81a 1, 82a 2, 3). Where it cannot be told whether a fork took it, its messages there are taken as copies only when
// said at the same time as the same kind; with that unknown too, none is, and the result is `unresolved`: the caller does not count
// the withdrawal as done.
export const copiesIn = (core, heard = null) => (session, seq) => {
  if (!core.query("SELECT 1 FROM pragma_table_info('session_v2') WHERE name = 'fork_session_id'").get()) return [] // a Core before forks
  const msg = core.query("SELECT id, type, time_created AS at FROM session_message WHERE session_id = ? AND seq = ?")
  const mine = msg.get(session, seq) ?? heard?.(session, seq) ?? null
  const bounded = !!core.query("SELECT 1 FROM pragma_table_info('session_v2') WHERE name = 'fork_boundary'").get()
  const parentOf = core.query(`SELECT fork_session_id AS id${bounded ? ", fork_boundary AS b" : ""} FROM session_v2 WHERE id = ?`)
  const forksOf = core.query("SELECT id FROM session_v2 WHERE fork_session_id = ?")
  const seqOf = core.query("SELECT seq FROM session_message WHERE session_id = ? AND id = ?")
  const copiedAfter = core.query("SELECT id, seq FROM session_message WHERE session_id = ? AND seq > ?")
  const same = (m) => !mine || (m.type === mine.type && m.at === mine.at)
  // whether this conversation's message at seq came from its parent's: true, false, or null (cannot be told)
  const took = (id) => {
    const m = msg.get(id, seq)
    if (m) return m.id.endsWith(`_${seq}`)
    const p = parentOf.get(id)
    if (!p?.id) return false
    if (p.b)
      try {
        const b = JSON.parse(p.b), at = seqOf.get(p.id, b.messageID)?.seq
        if (at !== undefined) return b.type === "before" ? seq < at : seq <= at
      } catch { /* not a boundary */ }
    if (copiedAfter.all(id, seq).some((c) => c.id.endsWith(`_${c.seq}`))) return true
    return null
  }
  const holds = (id, seen = new Set()) => !seen.has(id) && (seen.add(id), !!msg.get(id, seq) || forksOf.all(id).some((f) => holds(f.id, seen)))
  let unresolved = false
  // up, to where it was first said
  const line = new Set([session])
  for (let at = session; ; ) {
    const t = took(at), up = parentOf.get(at)?.id
    if (t === false || !up || line.has(up)) break
    if (t === null && !mine) {
      if (holds(up, new Set([at]))) unresolved = true
      break
    }
    line.add(up)
    at = up
  }
  // down, every fork that took it
  for (const id of line)
    for (const f of forksOf.all(id)) {
      if (line.has(f.id)) continue
      const t = took(f.id)
      if (t === true || (t === null && mine)) line.add(f.id)
      else if (t === null && holds(f.id)) unresolved = true
    }
  const out = [...line].filter((id) => id !== session).flatMap((id) => {
    const m = msg.get(id, seq)
    return m && same(m) ? [{ session: id, seq }] : []
  })
  if (unresolved) out.unresolved = true
  return out
}

/**
 * The span of a queued passage in Core's message, or null (then the whole message is withdrawn: never less than asked).
 * The passage is found again by its index in passages(assistantText) and checked against the keyed digest it was queued with.
 */
export function spanOf(store, row, data) {
  if (!row.digest || !Number.isInteger(row.part)) return null
  if (row.scope === "quote") return quoted(store, row, data, quotedIn)[0] ?? null
  if (row.scope !== "passage") return null
  const words = passages(assistantText(data))[row.part]
  if (!words || store.withdrawalDigest(words) !== row.digest) return null
  const text = basis(data)
  const start = text.indexOf(words)
  if (start < 0 || text.indexOf(words, start + 1) >= 0) return null
  return { start, end: start + words.length, sha256: sha256(words) }
}

/**
 * The quote of a fact in the user's message: only its length and keyed digest are kept, so every place of that length is tried.
 * It is widened to the clauses it stands in (half a clause quoted takes the clause; another thing said in the same sentence
 * stays), and Core takes back what else in the message says it. Every place it is found at goes: a quote said twice in a message
 * is taken back at both (176a 3). Not found (the model quoted it a little differently): none, and the whole message goes. A stretch (a part taken back by a Memory before 2026-12-16; still sent) is every place that says it, and never the whole.
 */
/** The longest message a quote is looked for in, a place at a time. */
export const SCAN_MAX = 4_000_000
function quoted(store, row, data, scan = quotedInAsync) {
  const text = typeof data?.text === "string" ? data.text : basis(data)
  const found = []
  if (row.part < 1) return found
  // a quote is not placed in a message longer than QUOTE_CHARS (quotedIn; 248a 1): not found, so its message goes whole, however
  // long (249a 1: one over SCAN_MAX waited for ever)
  if (row.scope === "quote" && text.length > QUOTE_CHARS) return found
  // a long message is scanned too, a place at a time (about a second a million characters); one too long to scan is not taken for
  // a quote that is not there: it waits, said why, and the conversations that may hold it stay out of every model's reach (180a 2)
  if (text.length > SCAN_MAX) throw new Error(`its message is too long to find the quote in (${text.length} characters): it waits`)
  // A pending review must use the exact boundaries its user confirmed.
  const legacy = row.scope === "quote" && row.planned && JSON.parse(row.planned)?.clauses !== 2
  return scan(text, row.part, row.digest, (t) => store.withdrawalDigest(t), row.scope, null, legacy)
}

/**
 * What was forgotten, taken back or erased here by a Memory that did not tell Core (before 2.10, or an older one running after a
 * rollback): each place (a session's message, per fact and kind) not told yet. Read from the file every time; nothing kept between.
 */
export function owedEarlier(store) {
  const { retracted, erased } = owedReader(store)
  const owed = []
  for (const r of store.db.query(`${RETRACTED} ORDER BY r.rowid`).all()) {
    const o = retracted(r)
    if (o) owed.push(o)
  }
  for (const r of store.db.query(`${ERASED} ORDER BY rowid`).all()) {
    const o = erased(r)
    if (o) owed.push(o)
  }
  return owed
}

/** Re-reads looked at between two turns of the event loop (flushWithdrawals). */
const REREADS = 50
/** Every re-read waiting looked at, REREADS rows at a time by id with a turn of the event loop between (272a 2). */
export async function applyRereadsPaged(store) {
  if (!store.applyRereads) return 0
  let from = 0, done = 0
  for (;;) {
    const r = store.applyRereads(REREADS, from)
    done += r.done
    from = r.last
    if (!r.more) return done
    await turn()
  }
}
const RETRACTED = "SELECT r.rowid AS id, r.session_id, r.seq, r.fact_id, f.status FROM retracted_turns r JOIN facts f ON f.id = r.fact_id WHERE f.status IN ('forgotten', 'retracted')"
const ERASED = "SELECT rowid AS id, session_id, seq, fact_id, fact_shingles, at FROM forgotten WHERE erased = 1 AND seq IS NOT NULL AND shingles <> '[]'"
/** A real turn of the event loop. */
const turn = () => new Promise((done) => setImmediate(done))

/**
 * owedEarlier a span of rows at a time (`span` rowids, whatever of them qualify), with a real turn of the event loop between: the
 * start's recovery on the thread that serves requests never holds it longer than one span, however long the history (270a 4).
 */
export async function owedEarlierPaged(store, { span = 500 } = {}) {
  const { retracted, erased } = owedReader(store)
  const owed = []
  const parts = [
    [store.db.query("SELECT COALESCE(MAX(rowid), 0) AS n FROM retracted_turns"), store.db.query(`${RETRACTED} AND r.rowid > ? AND r.rowid <= ? ORDER BY r.rowid`), retracted],
    [store.db.query("SELECT COALESCE(MAX(rowid), 0) AS n FROM forgotten"), store.db.query(`${ERASED} AND rowid > ? AND rowid <= ? ORDER BY rowid`), erased],
  ]
  for (const [last, rows, owe] of parts) {
    const top = last.get().n
    for (let from = 0; from < top; from += span) {
      for (const r of rows.all(from, from + span)) {
        const o = owe(r)
        if (o) owed.push(o)
      }
      await turn()
    }
  }
  return owed
}

function owedReader(store) {
  const db = store.db
  // Told already: noted whole (told_places: every passage of the place queued in one transaction), of the same or a stronger kind.
  // A place an older Memory left without that note is reconciled from what it queued: an erase of the fact there, or a
  // whole-message row of the place, the same or stronger, tells it all; else each passage of a forget or take-back is told only
  // by a row of the fact itself with its keyed digest (no length, no row of another fact: 137a 1). One sent has no digest any
  // more: it is queued again, and reconciled with Core's message when delivered (what Core carried out is not taken again).
  const RANKED = "CASE kind WHEN 'erase' THEN 3 WHEN 'forget' THEN 2 ELSE 1 END"
  const noted = db.query(`SELECT 1 FROM told_places WHERE fact_id = ?1 AND session_id = ?2 AND seq = ?3 AND ${RANKED} >= ?4 LIMIT 1`)
  const rowsAt = db.query(`SELECT scope, digest, fact_id, ${RANKED} AS r FROM core_withdrawals WHERE (fact_id = ?1 OR fact_id IS NULL) AND session_id = ?2 AND seq = ?3`)
  const retracted = (r) => {
    const kind = r.status === "retracted" ? "retract" : "forget"
    if (noted.get(r.fact_id, r.session_id, r.seq, RANK[kind])) return null
    // what it said there is known only by its evidence; none left there, nothing is known to take back (as before 2.10)
    const fact = store.fact(r.fact_id)
    const expected = (fact?.evidence ?? []).filter((e) => e.session_id === r.session_id && e.seq === r.seq).flatMap((e) => store.withdrawalsOf(fact, e))
    if (!expected.length) return null
    const rows = rowsAt.all(r.fact_id, r.session_id, r.seq).filter((w) => w.r >= RANK[kind])
    if (rows.some((w) => (w.r === RANK.erase && w.fact_id === r.fact_id) || w.scope === "turn")) return null
    const own = rows.filter((w) => w.scope === "quote" && w.fact_id === r.fact_id && w.digest)
    const missing = expected.filter((w) => w.scope !== "quote" || !own.some((x) => String(x.digest).split(".")[0] === store.withdrawalDigest(w.text)))
    return { session_id: r.session_id, seq: r.seq, fact_id: r.fact_id, kind, missing }
  }
  const erased = (r) => {
    if (noted.get(r.fact_id, r.session_id, r.seq, RANK.erase)) return null
    if (rowsAt.all(r.fact_id, r.session_id, r.seq).some((w) => w.r >= RANK.erase && (w.fact_id === r.fact_id || w.scope === "turn"))) return null
    return { session_id: r.session_id, seq: r.seq, fact_id: r.fact_id, kind: "erase", pairs: r.fact_shingles, asked: r.at }
  }
  return { retracted, erased }
}

/**
 * Queues what owedEarlier finds, each place in one transaction, noted whole (told_places), the rows marked recovered. Of a fact
 * still kept its quote is known, and its passages go as any quote does. Of an erased one no exact place is: its whole message goes,
 * the user told (deliver; the user's decision of 2026-12-17). Returns how many rows were queued.
 */
export function queueEarlier(store, core, owed = owedEarlier(store), holders = null) {
  const db = store.db
  // the rows numbered past the last one now: how many were queued, read by key, never a count of the whole outbox
  const before = db.query("SELECT COALESCE(MAX(n), 0) AS n FROM core_withdrawals").get().n
  const n = () => before + db.query("SELECT COUNT(*) AS n FROM core_withdrawals WHERE n > ?").get(before).n
  for (const o of owed) queueOne(store, core, o, holders)
  return n() - before
}

/** queueEarlier a few places at a time, with a real turn of the event loop between (270a 4). */
/**
 * The start's recovery, all of it in the worker (272a 4, 273a 4): what an older Memory did not tell (owedEarlier: every place's
 * history read here) queued staged, an erase's holders found (holdersView: all of Core's messages read here) and noted with it, in
 * one transaction, as an erase's worker stages its withdrawals (257a 1). Staged, each is never sent and holds back its
 * conversations and its noted holders, from the moment it is written; the server publishes them a few at a time as Core records a
 * withdrawal (publishPaged). { owed, staged } (counts).
 */
export function findEarlier(store, core) {
  const owed = owedEarlier(store)
  const before = store.db.query("SELECT COALESCE(MAX(n), 0) AS n FROM core_withdrawals").get().n
  store.db.transaction(() => {
    store.staging = "recovery"
    try { for (const o of owed) queueOne(store, core, o) } finally { store.staging = null }
  })()
  return { owed: owed.length, staged: store.db.query("SELECT COUNT(*) AS n FROM core_withdrawals WHERE n > ? AND staged = 'recovery'").get(before).n }
}
/** Holders of a held erase looked at per step (deliver). */
const HOLDERS = 200
/** Staged withdrawals published per step (publishPaged). */
const PUBLISH = 200
/** `op`'s staged rows (none: every one left) published PUBLISH at a time, oldest first: one step (in the caller's ordering). */
function publishStagedPaged(store, op = null) {
  return store.publishStaged(op, PUBLISH)
}
/**
 * Staged withdrawals published PUBLISH at a time, each step as Core records a withdrawal (`under`), the event loop free between
 * (273a 5): what is left stays staged, waiting and never sent, until its own step.
 */
export async function publishPaged(store, op = null, under = (fn) => fn()) {
  let published = 0
  for (;;) {
    const n = await under(() => publishStagedPaged(store, op))
    published += n
    if (n < PUBLISH) return published
    await turn()
  }
}
/** Every watch of a withdrawal sent or deleted looked at again (store.advanceWatches), a step at a time, the event loop free between. */
export async function advanceWatchesPaged(store) {
  if (!store.advanceWatches) return
  while (store.advanceWatches().more) await turn()
}
export async function queueEarlierPaged(store, core, owed, { batch = 20, under = (fn) => fn(), holders = null } = {}) {
  // each batch queued as Core records a withdrawal (`under`: the server's memory.ordered; 133a 2), the event loop free between
  let queued = 0
  for (let i = 0; i < owed.length; i += batch) {
    const some = owed.slice(i, i + batch)
    queued += await under(() => queueEarlier(store, core, some, holders))
    await turn()
  }
  return queued
}

function queueOne(store, core, o, holders = null) {
  const db = store.db
  db.transaction(() => {
      // a forget or take-back: the passages not told yet (137a 1); an erase: the message, held until it can be placed (138a 3)
      // marked recovered as they are written: no row of another writer is (139a 3)
      if (o.kind !== "erase") for (const w of o.missing) store.queueWithdrawal(o.session_id, o.seq, w.scope, o.kind, w.text?.length ?? null, w.text, o.fact_id, null, { recovered: true })
      else {
        store.queueWithdrawal(o.session_id, o.seq, "turn", "erase", null, null, o.fact_id, null, { recovered: true, asked: o.asked ?? null })
        // its holders noted with it, before any request is admitted (the start's recovery runs before the gate opens): a link
        // deleted later loses none of them (143a 1)
        const row = db.query("SELECT n, session_id FROM core_withdrawals WHERE n = last_insert_rowid() AND session_id = ? AND seq = ? AND kind = 'erase' AND recovered = 1").get(o.session_id, o.seq)
        // its holders as found away from this thread where they were (holders: the session's view; 271a 2)
        if (row) heldHolders(store, core, row, holders?.get(o.session_id) ?? null)
      }
      store.toldPlace(o.fact_id, o.session_id, o.seq, o.kind)
    })()
}

const RANK = { retract: 1, forget: 2, erase: 3 }
/**
 * How a stretch's places stand now ({ send, whole }): each place it had in the message when it was asked (keyed digests, kept
 * with it: store.queueWithdrawal) is there whole and is sent, or Core carried it out already (a span of it is marked), or it is
 * there no more as it was: something else was taken out of it first, and which of what is left is its own cannot be told from
 * here (68a-70a: by words beside Core's notice, kept words went and departing ones stayed). Then the whole message is withdrawn,
 * never less than asked, as for a quote not found; the user is told so (DELETION.md limit 22).
 */
function accounted(store, core, row, message, found, sessionID = row.session_id) {
  const places = String(row.digest).split(".")[3]?.split(",").filter(Boolean)
  if (!places?.length) return null // queued before places were kept
  const of = (sha) => store.withdrawalDigest(sha).slice(0, 16)
  let rows = []
  try {
    rows = core.query("SELECT span, kind FROM session_withdrawal WHERE session_id = ? AND message_id = ? AND marks IS NOT NULL").all(sessionID, message)
  } catch { /* a Core before withdrawals */ }
  const strong = rows.filter((w) => RANK[w.kind] >= RANK[row.kind])
  // the whole message taken out already
  if (strong.some((w) => !w.span)) return { send: [], whole: false }
  const marked = strong.map((w) => of(String(w.span).split(":")[2] ?? ""))
  const need = new Map()
  for (const p of places) need.set(p, (need.get(p) ?? 0) + 1)
  const send = []
  for (const span of found) {
    // the place as now, or as it was bounded when the stretch was queued (quotedIn `then`; 216a 2): the one its digest names
    const at = [span, span.then].find((s) => s && (need.get(of(s.sha256)) ?? 0) > 0)
    if (at) need.set(of(at.sha256), need.get(of(at.sha256)) - 1), send.push({ start: at.start, end: at.end, sha256: at.sha256 })
  }
  for (const p of marked) if ((need.get(p) ?? 0) > 0) need.set(p, need.get(p) - 1)
  const missing = [...need.values()].some((n) => n > 0)
  // Core rewrites a user's message only when it carries a withdrawal out: with none carried out, the words were never in it as Core
  // holds it, and the stretch waits, its reason said (carriedOut)
  if (missing && !rows.length) throw new Error("the words to take back were not found in their message")
  return { send, whole: missing }
}

/** Copies predicted to go whole with this withdrawal, told now that Core holds it. */
function confirmWhole(store, row) {
  const key = `whole-pending:${row.n}`, pending = JSON.parse(store.get(key) ?? "[]")
  for (const c of pending) store.noteWhole(c.session, c.seq, c.kind)
  if (pending.length) store.set(key, "[]")
}

/** Whether Core places a passage in a copy: the same occurrence of its words is there (core session/withdrawal.ts moved). */
function placed(before, after, span) {
  const words = before.slice(span.start, span.end)
  if (!words) return true
  let nth = 0
  for (let i = before.indexOf(words); i >= 0 && i < span.start; i = before.indexOf(words, i + 1)) nth++
  for (let i = after.indexOf(words); i >= 0; i = after.indexOf(words, i + 1)) if (nth-- === 0) return true
  return false
}

/**
 * Whether Core took these words out of the message for good. A user's message is written by Core only when it is stored and when
 * a withdrawal is carried out (core session/purge.ts; projector.ts updates assistant, shell and compaction messages only): words
 * of it that are there no more were taken out by Core, which marks what it carried out (marks: core session/withdrawal.ts). With no
 * such mark the words were never in this message as Core holds it, and the stretch waits, its reason said.
 */
/** Whether Core holds a withdrawal of this message at this place: start, end and the hash of its words (core withdrawal.ts spanKey). */
const holdsSpan = (core, sessionID, message, key) => {
  try {
    return !!core.query("SELECT 1 FROM session_withdrawal WHERE session_id = ? AND message_id = ? AND span = ?").get(sessionID, message, key)
  } catch {
    return false
  }
}
/**
 * Whether Core holds the withdrawal it recorded under `line` (the id it gave admit): its row names the line, or its pending note
 * stands (a record Core stopped in the middle of, done at its next start). Read from Core, never from Memory's note of it; a read
 * that fails throws: what Core holds is then not known, and is not said to be nothing (212a 2).
 */
export const holdsLine = (core) => (line) =>
  !!(core.query("SELECT 1 FROM session_withdrawal WHERE line = ? LIMIT 1").get(line) ?? core.query("SELECT 1 FROM kv WHERE key = ? LIMIT 1").get(`withdrawal-pending/${line}`))

/**
 * The fork copies of a message Core's view takes back with it: [{session_id, message_id}] (`unresolved` as copiesIn says), by
 * the message's id, or the place it was recorded at (`at`) once Core no longer holds it (reverted past: its forks' copies were
 * taken back all the same, 214a 2). With neither, which forks hold a copy is not known: `unresolved`, never none.
 */
export const forkCopiesOf = (core, heard = null) => {
  const copies = copiesIn(core, heard)
  const seqOf = core.query("SELECT seq FROM session_message WHERE session_id = ? AND id = ?")
  const idAt = core.query("SELECT id FROM session_message WHERE session_id = ? AND seq = ?")
  return (session, message, at = null) => {
    const seq = seqOf.get(session, message)?.seq ?? (Number.isInteger(at) ? at : undefined)
    if (seq === undefined) return Object.assign([], { unresolved: true })
    const found = copies(session, seq)
    const out = found.flatMap((c) => {
      const m = idAt.get(c.session, c.seq)
      return m ? [{ session_id: c.session, message_id: m.id }] : []
    })
    if (found.unresolved) out.unresolved = true
    return out
  }
}

/** Whether Core holds the whole message withdrawn, as strong as `kind` or stronger. */
const holdsWhole = (core, sessionID, message, kind) => {
  try {
    return core.query("SELECT kind FROM session_withdrawal WHERE session_id = ? AND message_id = ? AND span = ''").all(sessionID, message).some((w) => RANK[w.kind] >= RANK[kind])
  } catch {
    return false
  }
}
const carriedOut = (core, row, message, sessionID = row.session_id) => {
  let rows = []
  try { rows = core.query("SELECT kind FROM session_withdrawal WHERE session_id = ? AND message_id = ? AND marks IS NOT NULL").all(sessionID, message) } catch { /* a Core before withdrawals */ }
  return rows.some((w) => RANK[w.kind] >= RANK[row.kind])
}
/**
 * One queued withdrawal, sent: to its message, or, where Core holds that no more (taken out of its session: a revert), to every
 * copy forks still hold (copiesIn, found by when and as whom it was said: store.heardOf). Each message is accounted for the same
 * way (81a 3): each place of a stretch found whole and sent, or carried out by Core, or the message changed under it and goes
 * whole, which the user is told once Core holds it (whole-pending, confirmWhole). Returns {said, sent}; throws to keep it waiting.
 */
// A Core before forks has no copies; any other failure to find them keeps the withdrawal waiting (136a 2): "no copies" is said only
// of a search that ended.
const beforeForks = (error) => {
  if (!/no such (table|column)/i.test(String(error?.message ?? error))) throw error
}

// A reviewed erase's message (or a copy) changed after the review so that its quote is not where it was: taking the whole message
// would take what the user was not shown (206a 2: another erase took the clause, leaving "I keep bees"). It waits for the user,
// as a held erase does: refused requests say "held #N", and memory_forget held N resolve keep (nothing more goes) or whole.
const changedUnder = (row) =>
  new Error(`held #${row.n}: the message changed after this erase was reviewed and its words are not where they were, so nothing wider than reviewed was taken. Ask the user: memory_forget held ${row.n} with resolve "whole" (each changed message goes whole) or "keep" (nothing more of this erase is taken back: its words stay where they still are, in the message and its copies).`)

async function deliver(store, withdrawal, core, row, { holdersApart = null } = {}) {
  // An erase an older Memory did not tell (recovered: Memory 2.7.1 kept no Core withdrawals, and one running after a rollback
  // keeps none): of its words only hashed pairs of the fact's are left, so no exact place in its message. Nothing is placed by
  // likeness (138a 3): the whole message goes, with its copies, never less than asked, and the user is told it went whole, as for
  // a quote not found (the user's decision of 2026-12-17, in place of holding its conversations from every model until they
  // resolved it, which nothing ended on its own: after a rollback and back the erased words stayed in Core). What was made from
  // it elsewhere Core cannot screen without the words; a later erase takes it (DELETION.md). One the user let stay stays.
  if (row.recovered && row.scope === "turn" && row.kind === "erase") {
    if (row.resolved === "keep") return { said: "kept: the user decided its words may stay", sent: false }
    // until Core holds it, the conversations noted as holding its words wait (undelivered, waitsIn); one deleted is noted gone
    // a page of them at a time, the event loop free between: one erase's holders, however many, never in one step (274a 2)
    const there = haveSession(core)
    for (let after = ""; ; ) {
      const page = store.heldHoldersPage(row.n, after, HOLDERS)
      if (!page.length) break
      const gone = page.filter((id) => !there(id))
      if (gone.length) store.noteHeldHolders(row.n, [], gone)
      after = page.at(-1)
      await turn()
    }
    // none noted that is there: found now (a row queued before 143a 1), and noted, in the worker (271a 2, 274a 2)
    if (!store.anyHolderThere(row.n)) {
      if (holdersApart) await holdersApart({ n: row.n, session: row.session_id })
      else heldHolders(store, core, row)
    }
  }
  const at = core.query("SELECT id, data FROM session_message WHERE session_id = ? AND seq = ?")
  const message = at.get(row.session_id, row.seq)
  let targets = message ? [{ session: row.session_id, seq: row.seq, message }] : []
  if (!message) {
    let copies = []
    try { copies = copiesIn(core, (s, q) => store.heardOf(s, q))(row.session_id, row.seq) } catch (error) { beforeForks(error) }
    // An older Memory's erase whose message is gone and whose fork copies cannot be told (no time of it kept): no message is taken
    // by its seq alone (237a 2). It waits for the person, as a held erase: listed (cli.mjs held, memory_forget held), decided keep
    // (nothing more taken), or done once every conversation that may hold its words is deleted. Its conversations wait meanwhile.
    if (copies.unresolved && row.recovered && row.scope === "turn" && row.kind === "erase") {
      // just looked at above, each one there or noted gone: one probe
      if (!store.anyHolderThere(row.n)) return { said: "no conversation that may hold its words is left", sent: false }
      throw new Error(`held #${row.n}: erased while an older Memory ran; its message is gone and which messages of its forks are copies of it cannot be told, so nothing was taken; kept from every model while any conversation that may hold it is there. Delete them, or let its words stay (memory_forget held ${row.n} resolve keep, or cli.mjs held ${row.n} --keep)`)
    }
    if (copies.unresolved) throw new Error("its message is gone, and which messages of its forks are copies of it cannot be told: when it was said is not known")
    targets = copies.map((c) => ({ session: c.session, seq: c.seq, message: at.get(c.session, c.seq) })).filter((t) => t.message)
    if (!targets.length) return { said: "no-message", sent: false }
  }
  // what each message is sent, worked out before anything is (a stop between loses no notice: 72a 5, 73a 4)
  const plans = [], whole = []
  const planned = (() => { try { return row.planned ? JSON.parse(row.planned) : null } catch { return null } })()
  // A reviewed erase the user decided to leave once its message changed: nothing more of it is taken back, anywhere (Core passes a
  // message's withdrawal on to every copy, and takes a copy that no longer holds the words whole, so one target cannot be left
  // while another goes: 208a 1). Said so.
  if ((planned?.targets || row.op) && row.resolved === "keep")
    return { said: "kept: the user decided nothing more of this erase is taken back; its words stay where they still are, in the message and its copies", sent: false }
  // what the review placed at a target: {spans: its clauses' digests or "whole", text: its text's digest}; at a target it did not
  // know (a fork made since), what it placed anywhere, with no text to hold it to; undefined without a plan
  const reviewed = (t) => {
    if (!planned?.targets) return undefined
    const mine = planned.targets[`${t.session} ${t.seq}`]
    if (mine !== undefined) return mine
    const all = Object.values(planned.targets).map((p) => p.spans)
    return { spans: all.includes("whole") ? "whole" : [...new Set(all.flat())], text: undefined }
  }
  for (const t of targets) {
    let data = null
    try {
      data = JSON.parse(t.message.data)
    } catch {}
    const stretch = row.scope === "stretch"
    const was = reviewed(t)
    // a quote, at every place it is found; a passage, at its one place; a message reviewed whole is not looked through (249a 1)
    const reviewedWhole = was?.spans === "whole" && was.text !== undefined
    let found = !data || reviewedWhole ? [] : stretch ? await quoted(store, row, data) : row.scope === "quote" ? await quoted(store, row, data) : [spanOf(store, row, data)]
    // a reviewed whole message: as reviewed, held to its text where Core records it (expect); another text now waits for the user,
    // and goes whole only on their word (208a 3)
    let expect = undefined
    if (was?.spans === "whole" && was.text !== undefined) {
      // Core holds it whole already, as strong: taken out before, the answer lost on the way (its text may be Core's notice now)
      if (holdsWhole(core, t.session, t.message.id, row.kind)) {
        plans.push({ t, spans: [], said: "taken out before" })
        continue
      }
      const now = data ? (typeof data.text === "string" ? data.text : basis(data)) : ""
      if (sha256(now) === was.text) expect = was.text
      else if (row.resolved !== "whole") throw changedUnder(row)
      found = [null]
      if (row.scope === "quote") whole.push({ session: t.session, seq: t.seq, kind: row.kind })
    }
    if (row.scope === "quote" && data && !found.length) {
      // Not there. Sent before (its places noted before they went) and Core holds each of them: taken out by Core since, the
      // answer lost on the way (177a 3: a retry took the whole message). Otherwise the whole message, never less than asked;
      // where Core changed the message meanwhile, the user is told it went whole.
      // its own places only: a fork's copy has its own (178a 2), each by where and what it is
      const before = (JSON.parse(store.get(`quote-sent:${row.n}`) ?? "null") ?? {})[`${t.session} ${t.message.id}`]
      if (Array.isArray(before) && before.length && before.every((key) => holdsSpan(core, t.session, t.message.id, key))) {
        plans.push({ t, spans: [], said: "taken out before" })
        continue
      }
      // reviewed as clauses of this message, which changed since: never wider than reviewed without the user (206a 2)
      if (Array.isArray(was?.spans) && row.resolved !== "whole") throw changedUnder(row)
      // the user is told it went whole, whatever the reason (181a 1)
      found = [null]
      whole.push({ session: t.session, seq: row.seq, kind: row.kind })
    }
    // found, each clause as reviewed, or more than was (207a 1: the clause grown since, "I like cats at my farm"): not without the
    // user, and on their word the whole message, as they were told (208a 2)
    if (row.scope === "quote" && found.some(Boolean) && Array.isArray(was?.spans) && found.some((s) => s && !was.spans.includes(s.sha256))) {
      if (row.resolved !== "whole") throw changedUnder(row)
      found = [null]
      whole.push({ session: t.session, seq: t.seq, kind: row.kind })
    }
    // A recovered forget or take-back still has its fact's quote and goes as any quote does (found, its clause; not found, the
    // whole message: never less than asked; 138a 2).
    const stand = stretch ? accounted(store, core, row, t.message.id, found, t.session) : null
    const spans = stand ? (stand.whole ? [null] : stand.send) : found
    if (stand && !stand.whole && !spans.length) {
      plans.push({ t, spans: [], said: "taken out before" })
      continue
    }
    if (stretch && !spans.length) {
      if (!carriedOut(core, row, t.message.id, t.session)) throw new Error("the words to take back were not found in their message")
      plans.push({ t, spans: [], said: "taken out before" })
      continue
    }
    // Core passes a passage on to the copies in forks, placing it by which occurrence of its words it is (core withdrawal.ts
    // moved); a copy where that occurrence is not there goes whole (core screen.ts). Told as any message gone whole.
    if (spans[0]) {
      const text = typeof data?.text === "string" ? data.text : basis(data)
      let copies = []
      try { copies = copiesIn(core, (s, q) => store.heardOf(s, q))(t.session, row.seq) } catch (error) { beforeForks(error) }
      const changed = copies.filter((c) => !targets.some((o) => o.session === c.session) && spans.some((s) => !placed(text, saidIn(core)(c.session, c.seq) ?? "", s)))
      // a copy the review took as a clause, changed since: Core would take it whole; not without the user (206a 2)
      if (planned?.targets && changed.some((c) => !(planned.whole ?? []).includes(`${c.session} ${c.seq}`)) && row.resolved !== "whole") throw changedUnder(row)
      for (const c of changed) whole.push({ ...c, kind: row.kind })
    } else if (!message || (row.scope === "turn" && (row.fact_id || row.recovered))) whole.push({ session: t.session, seq: row.seq, kind: row.kind }) // a copy, gone whole; a memory's message whose share could not be told (184a 2), an older Memory's erase among them (2026-12-17)
    // Every copy the withdrawal reaches, held to its text as reviewed, by Core too where it is recorded (family): Core takes a copy
    // that no longer holds the words whole, so one changed since would go unseen (209a 1). A copy made since is held to the
    // message's own text. Changed: it waits for the user; on their word whole, as each is now.
    let family = undefined
    if (planned?.copies) {
      let copies = []
      try { copies = copiesIn(core, (s, q) => store.heardOf(s, q))(t.session, row.seq) } catch (error) { beforeForks(error) }
      const own = sha256(data ? (typeof data.text === "string" ? data.text : basis(data)) : "")
      family = {}
      for (const c of copies) {
        if (c.session === t.session) continue
        const said = saidIn(core)(c.session, c.seq)
        if (typeof said === "string") family[c.session] = sha256(said)
      }
      if (Object.entries(family).some(([s, d]) => d !== (planned.copies[s] ?? own)) && row.resolved !== "whole") throw changedUnder(row)
    }
    plans.push({ t, spans, expect, family, said: spans[0] ? row.scope : stand?.whole ? "message: it had changed before this was handed on" : "message" })
  }
  // a prediction until Core holds the withdrawal: told only then (74a 6), also when that is learnt on a later try
  if (whole.length) store.set(`whole-pending:${row.n}`, JSON.stringify(whole))
  // a quote's places, noted before any goes: a retry tells them from a change Core made since
  const placesSent = Object.fromEntries(plans.filter((p) => p.spans.some(Boolean)).map((p) => [`${p.t.session} ${p.t.message.id}`, p.spans.filter(Boolean).map((s) => `${s.start}:${s.end}:${s.sha256}`)]))
  // kept with what earlier tries noted: a copy accounted for on this try keeps its places for the next (179a 2)
  if (row.scope === "quote" && Object.keys(placesSent).length)
    store.set(`quote-sent:${row.n}`, JSON.stringify({ ...(JSON.parse(store.get(`quote-sent:${row.n}`) ?? "null") ?? {}), ...placesSent }))
  for (const { t, spans, expect, family } of plans)
    // when it was asked (queued): sent later, the request it answers is still what the user said by then, never what they said
    // next (5.184 run: the stamps said again after the erase were taken for its request)
    for (const span of spans) await withdrawal.withdraw({ sessionID: t.session, messageID: t.message.id, kind: row.kind, actor: "user", ...(span ? { span } : { ...(expect ? { expect } : {}) }), ...(family ? { family } : {}), admit: (line) => store.admitWithdrawal(row.n, line, { session: t.session, message: t.message.id, seq: row.seq }), ...(Number.isFinite(row.at) ? { asked: Math.max(0, Math.trunc(row.at)) } : {}) })
  confirmWhole(store, row)
  const sent = plans.some((p) => p.spans.length)
  if (message) return { said: plans[0].said, sent }
  return { said: `no-message: withdrawn in its copies (${plans.map((p) => p.said).join(", ")})`, sent }
}

/**
 * Send what is queued, all of it, `limit` at a time (a history taken over can hold hundreds: 12-13 review, only the first 400 had
 * reached Core when the first request went out). `withdrawal` is the plugin context's domain (absent on a Core without it:
 * everything stays queued); `core` a read-only handle on Core's database. Returns {sent, failed, waiting}.
 */
export async function flushWithdrawals(store, withdrawal, core, { limit = 200, holdersApart = null } = {}) {
  const waiting = () => store.waitingWithdrawals()
  if (typeof withdrawal?.withdraw !== "function") return { sent: 0, failed: 0, waiting: waiting() }
  let sent = 0,
    failed = 0,
    last = 0
  for (let rows = store.pendingWithdrawals(limit); rows.length; rows = store.pendingWithdrawals(limit, last))
    for (const row of rows) {
      last = row.n
      try {
        const outcome = await deliver(store, withdrawal, core, row, { holdersApart })
        store.markWithdrawal(row.n, outcome.said)
        if (outcome.sent) sent++
      } catch (error) {
        store.markWithdrawal(row.n, error?.message ?? String(error), false)
        failed++
      }
      // a real turn of the event loop after each: a request's deadline and every timer run between them, however long the queue
      // and however soon each fails (270a 3)
      await new Promise((done) => setImmediate(done))
    }
  // what watched what was sent looked at again, a step at a time (273a 3); then what a partial forget (before 2026-12-16) asked
  // to be read again is read once Core holds it all (store.applyRereads), a few at a time with a turn of the event loop between
  await advanceWatchesPaged(store)
  await applyRereadsPaged(store)
  return { sent, failed, waiting: waiting() }
}

/**
 * The conversations that may hold a held erase's words, now: every one noted before and every one that reaches one of those
 * or its own conversation now (holdersOf), only those still there; noted (held_holders), so that one stays held when a link
 * to it is deleted (142a 1). What every gate of it reads: delivery, undelivered, store.waitsIn, cli.mjs held.
 */
/**
 * What holds a held erase's words, as one read of Core's ([there, gone]): from `roots`, whatever names, forks or is a subagent of
 * them or of a conversation that is no more. It reads all of Core's messages: the server asks it of the worker (271a 2).
 */
export function holdersView(core, roots) {
  const read = () => {
    const there = haveSession(core)
    // A link deleted cannot be followed: whatever names, or was forked from or is a subagent of, a conversation that is no more
    // may have had the words through it, and is held too (144a 1, 145a 1). Admission refuses the same while it waits
    // (heldBlocks), so what changes between this view and a request is refused there (145a 2).
    const found = new Set([...roots, ...dangling(core, there)])
    for (const id of [...found]) for (const h of holdersOf(core, id, { all: true })) found.add(h)
    return [...found].sort().reduce((o, id) => (o[there(id) ? 0 : 1].push(id), o), [[], []])
  }
  // One read transaction of Core's; a failure of any read is thrown (the row stays held, its holders too: 144a 2)
  return core.transaction(read)()
}

export function heldHolders(store, core, row, view = null) {
  // from every one noted, gone ones too (what reached the rest through one deleted is found from it), in one view of Core's
  const v = view ?? holdersView(core, [row.session_id, ...store.heldHoldersOf(row.n, { all: true })])
  store.noteHeldHolders(row.n, v[0], v[1])
  return store.heldHoldersOf(row.n)
}

/** Conversations that name a conversation that is there no more (messages, or plugin sources). */
function dangling(core, there) {
  const out = new Set(), known = new Map()
  const gone = (id) => (known.has(id) ? known.get(id) : (known.set(id, !there(id)), known.get(id)))
  const rows = [ask(core, "SELECT session_id AS s, data AS t FROM session_message WHERE instr(data, 'ses_') > 0"), ask(core, "SELECT substr(key, 17) AS s, value AS t FROM kv WHERE key LIKE 'session-sources/%'"),
    ask(core, "SELECT id AS s, COALESCE(parent_id, '') || ' ' || COALESCE(fork_session_id, '') AS t FROM session_v2 WHERE parent_id IS NOT NULL OR fork_session_id IS NOT NULL")]
  for (const q of rows) if (q) for (const r of q.iterate()) {
    if (out.has(r.s)) continue
    for (const id of String(r.t ?? "").match(/\bses_\w+/g) ?? []) if (id !== r.s && gone(id)) { out.add(r.s); break }
  }
  return out
}

/** A statement on Core's database, or null where an older Core has no such table or column; any other failure is thrown. */
function ask(core, sql) {
  try {
    return core.query(sql)
  } catch (error) {
    beforeForks(error)
    return null
  }
}

/**
 * Whether a request or read of a conversation with this reach is held back by a held erase: while one waits for the user, a
 * reach that comes to a conversation noted as holding its words, or to one that is there no more (a link deleted: what came
 * through it cannot be told), is refused. Read from Core as it stands at admission, so no change since a discovery lets one
 * through (145a 2). Null when nothing is held back.
 */
export function heldBlocks(store, reach, there) {
  // by index, of these conversations only (269a 3)
  if (!store.anyHeld()) return null
  for (const id of reach) {
    const row = store.heldFor(id)
    if (row) return row
  }
  for (const id of reach) if (!there(id)) return store.anyHeld()
  return null
}

/** Whether a conversation is there: a message of it, or its record. */
export const haveSession = (core) => {
  const said = core.query("SELECT 1 FROM session_message WHERE session_id = ? LIMIT 1"), record = ask(core, "SELECT 1 FROM session_v2 WHERE id = ?")
  return (id) => !!said?.get(id) || !!record?.get(id)
}

/**
 * The conversations that may hold what was said in `sessionID`: those whose reach (below) comes to it. The same relation read
 * the other way: itself, kin and forks either way, the ones whose messages or plugin sources name one of these (a name being a
 * session id, as reaches reads them), and theirs in turn; only those still there.
 */
export function holdersOf(core, sessionID, { all = false } = {}) {
  const kin = ["SELECT id FROM session_v2 WHERE parent_id = ?", "SELECT parent_id AS id FROM session_v2 WHERE id = ?", "SELECT id FROM session_v2 WHERE fork_session_id = ?", "SELECT fork_session_id AS id FROM session_v2 WHERE id = ?"].map((q) => ask(core, q)).filter(Boolean)
  const naming = [core.query("SELECT DISTINCT session_id AS id FROM session_message WHERE instr(data, ?) > 0"), ask(core, "SELECT substr(key, 17) AS id FROM kv WHERE key LIKE 'session-sources/%' AND instr(value, ?) > 0")].filter(Boolean)
  const out = new Set([sessionID])
  for (const id of out) {
    for (const q of kin) for (const r of q.all(id)) if (r.id) out.add(r.id)
    if (/^ses_\w+$/.test(id)) for (const q of naming) for (const r of q.all(id)) if (r.id) out.add(r.id)
  }
  return all ? [...out] : [...out].filter(haveSession(core))
}

/**
 * The sessions whose words this one may hold: itself, subagents and what they report to, forks either way; those its results name
 * (a recall answers with where it was said), those plugins put into its requests (Core's session-sources), and theirs in turn.
 * The one reach both a request (undelivered) and every background read of a conversation (store.waitsIn) are admitted by (124a 1).
 */
export function reaches(core, sessionID, messages) {
  const out = new Set([sessionID])
  // an older Core has no forks, no sources: only that is let pass; any other failure is thrown, to every admission (146a 2)
  const kin = ["SELECT id FROM session_v2 WHERE parent_id = ?", "SELECT parent_id AS id FROM session_v2 WHERE id = ?", "SELECT id FROM session_v2 WHERE fork_session_id = ?", "SELECT fork_session_id AS id FROM session_v2 WHERE id = ?"].map((q) => ask(core, q)).filter(Boolean)
  const said = ask(core, "SELECT data AS t FROM session_message WHERE session_id = ?"), put = ask(core, "SELECT value AS t FROM kv WHERE key = 'session-sources/' || ?")
  const name = (text) => { for (const id of String(text ?? "").match(/\bses_\w+/g) ?? []) out.add(id) }
  name(JSON.stringify(messages ?? []))
  for (const id of out) {
    for (const q of kin) for (const r of q.all(id)) if (r.id) out.add(r.id)
    for (const q of [said, put]) if (q) for (const r of q.iterate(id)) name(r.t)
  }
  return out
}
/**
 * Why a request of this session may not go out: something the user asked to forget or erase has not reached Core, which keeps it
 * from every model, and this session may hold the words: it is the one they were said in, or related to it, or it recalled that one
 * at some time (`reaches`). Null when nothing is in the way. What else says the words cannot be told from here:
 * a name of plain words looks like any other (12-13 review). Only these sessions wait, and only until Core takes it.
 */
export function undelivered(store, core, sessionID, messages, { recovered = true, owed: owedSessions = null } = {}) {
  // and, until the start's recovery has queued it, what an older Memory took back and did not tell: waited for the same (135a 1).
  // Read before the queue: what moves from one to the other meanwhile is in one of them. The server passes the conversations the
  // recovery found (worked out in its worker: 270a 4); read here only where none is given
  // (a probe by key, `owed(id)`, where the server's recovery left them in rows: 272a 4)
  const owedIn = recovered ? new Set() : typeof owedSessions === "function" ? { size: 1, has: owedSessions } : (owedSessions ?? new Set(owedEarlier(store).filter((o) => o.kind !== "retract").map((o) => o.session_id)))
  if (!store.anyWaiting() && !owedIn.size) return null
  // the request's own reach first, then each of its conversations asked by index: the work is its own conversations', never the
  // backlog's (269a 3). Staged ones count (259a 1), a held erase's noted holders too (142a 1); a taking back holds nothing
  const held = reaches(core, sessionID, messages)
  const why = []
  for (const id of held) {
    const row = store.waitingFor(id)
    if (row) why.push(row.outcome ?? null)
    else if (owedIn.has(id)) why.push(null)
  }
  if (!why.length) {
    const blocked = heldBlocks(store, held, haveSession(core))
    if (blocked) why.push(blocked.outcome ?? `held #${blocked.n}`)
  }
  return why.length ? `What you asked to be forgotten could not be handed on yet, so this was not sent to a model: it might have been told again. Send it again; another conversation is not affected.${why.find(Boolean) ? ` (${why.find(Boolean)})` : ""}` : null
}
