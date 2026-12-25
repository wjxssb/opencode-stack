// L3: what Memory derives from Core's record, made again from it and compared.
//
// Core's transcript is the one record of what was said. The passages of the cold layer (chunks, their word index, which of
// them are hidden) are a projection of it: read part by part as conversations go on (engine.mjs), up to `progress.seq`. This
// makes the same from the record and the marks of what was taken back, in a store of its own in memory, and either says where
// the two differ or puts Memory right. Found on the first comparison (2026-12-13, 331 conversations, 14,720 passages): 202
// conversations differed. Passages kept the redactions and image labels of rules since corrected, and a reply that went on after
// it had been read stood in two pieces under two positions.
//
// Nothing here asks a model or runs a tool: it is given two databases. What models made (facts, summaries) is not made again;
// a passage whose words are the same keeps its row and its vector.
import { RETRACTED } from "./split.mjs"
import { indexTurns } from "./extract.mjs"
import { session as sessionMeta, turns as readTurns, ofTurn, forScreen, fromScreen } from "./sessions.mjs"
import { indexed } from "./segment.mjs"
import { scratch, REPLY_PROJECTION } from "./store.mjs"

/** The rules passages are made by (turns, permittedTurns, redact, passages). Raised when one of them changes what it makes. */
export const PASSAGES = REPLY_PROJECTION

/**
 * Turns without what Core holds erased: `screen(id, values, only)` is Core's (withdrawal.screen). Every write of the cold layer is
 * made from these, never from the record as it is (77a 2): erased words are never kept, even while the record still has them. A
 * forget or a retract is restorable and stays marked as Memory marks it (MARKS), not cut. Without a screen (no Core to ask:
 * tests, tools), the record.
 */
export async function screenTurns(screen, sessionID, turns, only = "erase") {
  if (!screen || !turns.length) return turns
  // each user turn named by its place in the conversation: Core screens it as that message is, by its own withdrawn places,
  // never by what a passage of it said (165a 3: the kept "red mountain bicycle" was screened beside the erased blue one)
  const [, ...out] = await screen(sessionID, ["", ...turns.map(forScreen)], only, [undefined, ...turns.map(ofTurn)])
  return turns.map((t, i) => fromScreen(t, out[i]))
}

/** What was taken back: the other half of what passages are made from. */
const MARKS = ["erased_turns", "erased_passages", "forgotten", "retracted_turns"]
const copy = (from, to, sql, args, table) => {
  const rows = from.db.query(sql).all(...args)
  if (!rows.length) return
  const columns = Object.keys(rows[0])
  const put = to.db.query(`INSERT INTO ${table}(${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`)
  for (const row of rows) put.run(...columns.map((c) => row[c]))
}

const passagesOf = (store, id, from) => {
  const hidden = new Map()
  for (const r of store.db.query("SELECT r.chunk_id, r.fact_id FROM retracted_chunks r JOIN chunks c ON c.id = r.chunk_id WHERE c.session_id = ? AND c.seq >= ? ORDER BY r.fact_id").all(id, from))
    hidden.set(r.chunk_id, [...(hidden.get(r.chunk_id) ?? []), r.fact_id])
  return store.db
    .query("SELECT id, seq, part, role, at, text, reply_projection FROM chunks WHERE session_id = ? AND seq >= ? ORDER BY seq, part")
    .all(id, from)
    .map((r) => ({ ...r, hidden: hidden.get(r.id) ?? [], key: JSON.stringify([r.seq, r.part, r.role, r.at, r.text, (hidden.get(r.id) ?? []).length > 0]) }))
}

/**
 * One conversation's passages as a read from `from` (a user turn's seq; 0 = the start) would write them, against what is kept:
 * {missing, extra, held}. `bare`: the scratch store it is made in. A reply with an erased passage is left as it is (`held`): its
 * passages are marked by their place in it, and made again they could stand in another.
 */
function compare(store, core, bare, id, from = 0, shown = null, checked = null) {
  const now = passagesOf(store, id, from)
  const upTo = Math.max(store.progress(id)?.seq ?? -1, now.at(-1)?.seq ?? -1)
  // Once Core holds every withdrawal of the conversation and the turns come screened for its erasures (`shown`), a reply with an
  // erased passage is made again too: its erased words are Core's notice there, so the places of erased passages are not needed
  // (and would fall on other words now: 81a 5). Before that, it is left as it is, and the conversation is not counted as made by
  // these rules while a forget's notice stays in it.
  const settled = !!shown && !store.waitingIn(id)
  for (const table of MARKS) if (!(settled && table === "erased_passages")) copy(store, bare, `SELECT * FROM ${table} WHERE session_id = ?`, [id], table)
  // every mark the turns are read by (extract.mjs permittedTurns): what the user had Memory ignore, the turns that asked for a
  // forget or an erase, and the replies an erased memory was served in. Without them the scratch read made again what the
  // conversation's own read leaves out, and this put it back (the ae41eee run: a served reply back in the index, the car with it)
  copy(store, bare, "SELECT key, value FROM meta WHERE key = ?", [`working_through:${id}`], "meta")
  for (const prefix of [`working_ignored:${id}:`, `request_turn:${id} `, `served_erased:${id} `])
    copy(store, bare, "SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?", [prefix.length, prefix], "meta")
  // `shown`: the turns from `from` on as Core would hand them to a model now (screened by the caller, 77a 2); else the record
  const turns = shown ? shown.filter((t) => t.seq <= upTo) : readTurns(core, id, from - 1, { assistantChars: Infinity, maxActions: Infinity, beforeSeq: upTo + 1 })
  indexTurns(bare, id, turns)
  const fresh = passagesOf(bare, id, from)
  for (const table of ["chunks", ...MARKS]) bare.db.query(`DELETE FROM ${table} WHERE session_id = ?`).run(id)
  const asked = turns.filter((t) => t.role === "user").map((t) => t.seq)
  const reply = (row) => (row.role === "assistant" ? (asked.findLast((s) => s < row.seq) ?? -1) : null)
  const erased = new Set(store.db.query("SELECT DISTINCT seq FROM erased_passages WHERE session_id = ?").all(id).map((r) => reply({ role: "assistant", seq: r.seq })))
  const open = (row) => settled || !erased.has(reply(row))
  const kept = new Map(now.filter(open).map((r) => [r.key, r]))
  const matched = []
  const missing = fresh.filter(open).filter((r) => {
    const previous = kept.get(r.key)
    if (!previous) return true
    if (previous.role === "assistant" && previous.reply_projection < PASSAGES) matched.push(previous.id)
    kept.delete(r.key)
    return false
  })
  const notice = (t) => t.includes("[withdrawn: the user asked not to recall this]") || t.includes(RETRACTED)
  // A passage of a reply left as it was goes if Core's erasures change its words (`checked`: id → unchanged, by the caller's
  // screen); one not checked leaves the conversation not made under the withdrawals of now (`held`: 83a 4).
  const left = now.filter((r) => !open(r))
  const gone = left.filter((r) => checked?.get(r.id) === false)
  return { now, matched, missing, extra: [...kept.values(), ...gone], held: left.filter((r) => !checked?.has(r.id)).length, pending: left.some((r) => notice(r.text)) }
}

/**
 * Puts one conversation's passages right, in one transaction: {added, removed}. Rows that are right stay (with their ids and
 * vectors); a passage that only moved takes its vector with it.
 */
export function rederive(store, core, id, { from = 0, bare = scratch(store), shown = null, checked = null } = {}) {
  const own = bare
  return store.db
    .transaction(() => {
      if (!sessionMeta(core, id)) return { added: 0, removed: 0 }
      const { matched, missing, extra, pending, held } = compare(store, core, own, id, from, shown, checked)
      // Only rows reproduced exactly by this read can be promoted. A reply
      // held by an erasure is not proof of equality and stays quarantined.
      for (const n of matched) store.db.query("UPDATE chunks SET reply_projection=? WHERE id=?").run(PASSAGES, n)
      // The vector bytes did not change, but readers must refresh their visible matrix.
      if (matched.length) store.db.run("INSERT INTO meta(key,value) VALUES ('chunk_vectors_rev','1') ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")
      const vectors = new Map()
      for (const row of extra) {
        const v = store.db.query("SELECT model, scale, vec FROM chunk_vectors WHERE chunk_id = ?").get(row.id)
        if (v) vectors.set(row.text, v)
        store.db.query("DELETE FROM chunks_fts WHERE rowid = ?").run(row.id)
        store.db.query("DELETE FROM chunks WHERE id = ?").run(row.id)
      }
      for (const row of missing) {
        const at = store.db.query("INSERT INTO chunks(session_id, seq, part, role, at, text, reply_projection) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id").get(id, row.seq, row.part, row.role, row.at, row.text, PASSAGES).id
        store.db.query("INSERT INTO chunks_fts(rowid, body) VALUES (?, ?)").run(at, indexed(row.text))
        for (const fact of row.hidden) store.db.query("INSERT OR IGNORE INTO retracted_chunks(chunk_id, fact_id) VALUES (?, ?)").run(at, fact)
        const v = vectors.get(row.text)
        if (v) store.db.query("INSERT INTO chunk_vectors(chunk_id, model, scale, vec) VALUES (?, ?, ?, ?)").run(at, v.model, v.scale, v.vec)
      }
      if (from === 0 && !pending) store.db.query("UPDATE progress SET passages = ? WHERE session_id = ?").run(PASSAGES, id)
      // `held`: a reply left as it was (not all made anew: the caller does not count the conversation as made under Core's
      // withdrawals now: 83a 4)
      return { added: missing.length, removed: extra.length, held: held > 0 }
    })
    .immediate()
}

/** Conversations whose passages older rules made, made again, newest first, for at most `budgetMs`: {sessions, added, removed, left}. */
export async function rederiveOld(store, core, { budgetMs = 500, at = () => performance.now(), screen = null, current = null } = {}) {
  // Passages once made from words screened for every withdrawal hold the notice of a forget or a retract in place of words that
  // can be restored: made again, once, from Core's words as the cold layer keeps them (only erasures taken out; 80a 4).
  store.rebuildRestorableNotices()
  const old = store.db.query("SELECT session_id AS id FROM progress WHERE seq >= 0 AND (passages < ? OR session_id IN (SELECT session_id FROM chunks WHERE role='assistant' AND reply_projection < ?)) ORDER BY last_at DESC").all(PASSAGES, PASSAGES)
  const out = { sessions: 0, added: 0, removed: 0, left: old.length }
  if (!old.length) return out
  const bare = scratch(store)
  const until = at() + budgetMs
  try {
    for (const { id } of old) {
      if (out.sessions && at() >= until) break
      // `screen(id, turns)`: the turns as Core would hand them to a model now (engine.mjs screened)
      // `current(id)`: the conversation's admission (engine.mjs): null while a withdrawal that bears on its words has not reached
      // Core, and it is left (125a 1); moved while it was screened, it is left for the next time (78a 4); asked again right before
      // the write, nothing awaited between
      const before = current?.(id)
      if (current && before === null) continue
      const pre = await store.stampOf?.(id)
      const shown = screen ? await screen(id, readTurns(core, id, -1, { assistantChars: Infinity, maxActions: Infinity })) : null
      if (current && current(id) !== before) continue
      let done
      try {
        done = store.coldWrite(id, pre, () => {
          if (current && current(id) !== before) throw Object.assign(new Error("withdrawals moved while this was screened"), { code: "WITHDRAWN" })
          return rederive(store, core, id, { bare, shown })
        }, { full: (out) => !out?.held })
      } catch (error) {
        if (error?.code === "WITHDRAWN") continue
        throw error
      }
      out.sessions++
      out.left--
      out.added += done.added
      out.removed += done.removed
    }
  } finally {
    bare.db.close()
  }
  return out
}

/**
 * Compares everything, changes nothing: {sessions, passages, missing, extra, held, differ, gone, index}. `index`: passages the
 * word index has too many or too few of. `only`: these conversations.
 */
export function verify(store, core, { only = null, most = 50 } = {}) {
  const out = { sessions: 0, passages: 0, missing: 0, extra: 0, held: 0, differ: [], gone: [], index: 0 }
  const bare = scratch(store)
  try {
    for (const { id } of store.db.query("SELECT session_id AS id FROM progress WHERE seq >= 0 UNION SELECT DISTINCT session_id FROM chunks ORDER BY 1").all()) {
      if (only && !only.includes(id)) continue
      if (!sessionMeta(core, id)) {
        if (store.db.query("SELECT 1 FROM chunks WHERE session_id = ?").get(id)) out.gone.push(id)
        continue
      }
      const { now, missing, extra, held } = compare(store, core, bare, id)
      out.sessions++
      out.passages += now.length
      out.held += held
      if (!missing.length && !extra.length) continue
      out.missing += missing.length
      out.extra += extra.length
      if (out.differ.length < most) out.differ.push({ session: id, missing: missing.map((r) => [r.seq, r.part, r.role]), extra: extra.map((r) => [r.seq, r.part, r.role]) })
    }
  } finally {
    bare.db.close()
  }
  out.index = store.db.query("SELECT (SELECT COUNT(*) FROM chunks WHERE id NOT IN (SELECT id FROM chunks_fts_docsize)) + (SELECT COUNT(*) FROM chunks_fts_docsize WHERE id NOT IN (SELECT id FROM chunks)) AS n").get().n
  return out
}
