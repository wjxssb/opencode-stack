// W5: what the user had erased leaves Memory's own file too. Memory erases the fact it was asked to, with the words it came from
// and the passages close to it. Other passages can say the same value again (an answer two turns on, a subagent's report, a
// session that recalled it), and the erase may have been asked for elsewhere, or the session it was said in deleted. Core
// decides what says it again (its screen, one rule for every reader) and takes it out of the transcript when the user runs
// `opencode session erase --apply` or deletes a session; then it names the sessions (withdrawal.purged, the event
// session.content.purged), and what is kept of them here is made again or goes. Found by the end-to-end deletion test
// (2026-12-13): three passages still held an erased host name, and the next conversation search copied it into a new session.
//
// Nothing here asks a model. A forget can be restored: its words stay in the file, withheld.
import { PASSAGES, rederive, screenTurns } from "./project.mjs"
import { turns as readTurns, ofTurn } from "./sessions.mjs"
import { breather } from "./ready.mjs"
import { scratch, sourcesIn, EXCERPTS } from "./store.mjs"
import { copiesIn } from "./withdraw.mjs"
import { RETRACTED, clauses, namesIn, tokens, tokensWhole } from "./split.mjs"

const MOST = 400

const unfenced = () => Object.assign(new Error("Core offers no stamp or stable commit: what its screen decided is not written"), { code: "UNFENCED" })
/** Core's stamp of each conversation, taken before what is decided from its screen. Without stamps nothing is decided (117a 4). */
export async function stampsOf(withdrawal, sessions, only) {
  if (typeof withdrawal?.stamp !== "function" || typeof withdrawal?.stable !== "function") throw unfenced()
  const out = {}
  for (const s of sessions) out[s] = (await withdrawal.stamp(s, only)) ?? ""
  return out
}
/**
 * Every write decided from Core's screen of conversations is committed through here: inside Core's own write transaction, only
 * while each conversation's stamp is still the one it was decided under (withdrawal.stable; 116a, 117a 2, 3). No change of what
 * Core withholds, from any process, lands between that check and the commit. A Core without it writes nothing (117a 4: no
 * silent fallback); a moved stamp writes nothing (WITHDRAWN: the work stays pending and is judged again).
 */
export async function underViews(withdrawal, stamps, commit, only) {
  if (typeof withdrawal?.stable !== "function") throw unfenced()
  const r = await withdrawal.stable(stamps, commit, only)
  if (r === undefined || r === null) throw unfenced()
  if (!r.held) throw Object.assign(new Error("a conversation's view moved while it was judged"), { code: "WITHDRAWN" })
  if ("error" in r) throw r.error
  return r.value
}
/** Which of these texts Core's screen changes for this session: they say what was erased. */
// `ofRow`: the user's message a row is the text of or a part of (withdrawal.screen's `of`), screened as that message is (166a)
async function saying(withdrawal, sessionID, rows, textOf, ofRow = null) {
  const out = []
  for (let i = 0; i < rows.length; i += MOST) {
    const part = rows.slice(i, i + MOST)
    const values = part.map(textOf)
    const screened = ofRow ? await withdrawal.screen(sessionID, values, "erase", part.map(ofRow)) : await withdrawal.screen(sessionID, values, "erase")
    part.forEach((row, k) => JSON.stringify(screened[k]) !== JSON.stringify(values[k]) && out.push(row))
  }
  return out
}

/**
 * Every table that names a session, and what is done about its words here (a test holds this list against the schema): what
 * follows one session out, or why there is nothing in it to take out.
 */
export const TABLES = {
  chunks: "made again from Core's record, or the passage goes",
  evidence: "goes with its fact, or alone where another conversation states the fact",
  episodes: "the summary goes",
  affect: "the row goes",
  thread_events: "the event goes, and its thread is made again from the others",
  ueg_concepts: "what a question led to goes with the session's learned links",
  tombstones: "the words are hashed; a condition that says it is dropped",
  progress: "no words: how far it was read",
  forgotten: "no words: hashed shingles",
  injections: "no words: ids",
  recalls: "no words: ids, scores and times",
  core_withdrawals: "no words: positions and keyed digests",
  withheld: "no words: a digest of Core's withdrawals; the row goes with the session",
  core_holds: "what a withdrawal made in Core held back of a reading, to be put back if Core restores it: goes with the session; held words Core erases go",
  erased_turns: "no words: positions",
  erased_passages: "no words: positions",
  retracted_turns: "no words: positions",
  told_places: "no words: positions of what was queued for Core whole",
  held_holders: "no words: which conversations may hold a held erase's words; a row goes once its conversation is gone",
  followup_log: "no words: a policy's name and score",
  pins: "no words: positions and hashes",
  contributions: "no words: who added to a reading where; goes with the session, and with the reading",
  withdrawal_claims: "no words: the Core lines a queued withdrawal was admitted under; goes with the session",
}
const DERIVED = {
  affect: ["emotion", "cause", "context", "evidence_quote"],
  thread_events: ["summary", "state", "evidence_quote", "occurred"],
}

/** One session: {passages, facts, summary, derived} that said it. */
async function purgeSession(store, core, withdrawal, sessionID) {
  const db = store.db
  const done = { passages: 0, facts: 0, summary: 0, derived: 0 }
  // what Core withholds of the conversation as everything below is judged; each write is committed only while it still holds
  // (117a 3): a link that goes meanwhile leaves the purge to be done again, nothing written of the stale judgement
  const views = await stampsOf(withdrawal, [sessionID])
  // one Memory transaction inside Core's: what is compared and what is written go together (119a 2)
  const under = (fn) => underViews(withdrawal, views, () => store.immediateTx(fn))
  const passages = () => db.query("SELECT id, seq, part, role, text FROM chunks WHERE session_id = ?").all(sessionID)
  // what Core holds back of a reading's evidence here is judged with the rest of its evidence (reconcileReadings, below), never
  // dropped ahead of it (99a 2: the reading could then no longer be found through it)
  let said = await saying(withdrawal, sessionID, passages(), (r) => r.text, ofTurn)
  // passages that older rules cut may hold half a word, which nobody finds by the whole one: they are made again too
  const older = (db.query("SELECT passages AS n FROM progress WHERE session_id = ?").get(sessionID)?.n ?? PASSAGES) < PASSAGES
  if (said.length || older) {
    done.passages = said.length
    // Core's record is without the words: the passages are made from it again, and keep their place in it
    const bare = scratch(store)
    try {
      // from the record as Core would hand it to a model now: what it still holds of other withdrawals is not put back (77a 2)
      const pre = await store.stampOf?.(sessionID)
      const shown = await screenTurns((id, values, only, of) => withdrawal.screen(id, values, only, of), sessionID, readTurns(core, sessionID, -1, { assistantChars: Infinity, maxActions: Infinity }))
      await under(() => store.coldWrite(sessionID, pre, () => rederive(store, core, sessionID, { bare, shown }), { full: (out) => !out?.held }))
    } finally {
      bare.db.close()
    }
    // a reply that had a passage erased before is left as it was by that; and the record may still say it (Core was not done)
    said = await saying(withdrawal, sessionID, passages(), (r) => r.text, ofTurn)
    await under(db.transaction(() => {
      for (const r of said) {
        // the same row: the conversation may have been read on meanwhile
        if (!db.query("SELECT 1 FROM chunks WHERE id = ? AND text = ?").get(r.id, r.text)) continue
        db.query("DELETE FROM chunks_fts WHERE rowid = ?").run(r.id)
        db.query("DELETE FROM chunks WHERE id = ?").run(r.id)
        db.query("INSERT OR IGNORE INTO erased_passages(session_id, seq, part) VALUES (?, ?, ?)").run(sessionID, r.seq, r.part)
        store.dropPins(sessionID, r.seq)
      }
    }))
  }
  // the readings with evidence here: by the one decision catch-up makes too (reconcileReadings), never a coarser one of its own
  // (98a 1: a whole reading kept because another conversation said part of it)
  done.facts += (await reconcileReadings(store, withdrawal, new Set([sessionID]), new Set(), store.withdrawalsNow?.(), { core, viewsAt: new Map(Object.entries(views)) })).facts
  // Everything below is judged from one look at Memory's rows (`scan`), taken once the readings are settled and before any screen
  // is asked. Each write compares the rows it changes with that look, in the same transaction, and notes what it left; at the end
  // the look is compared with the rows as they are: a row another writer added or changed meanwhile, judged or not, has the
  // purge done again (119a 2-4, 120a 4)
  const eventsOf = (thread) => db.query("SELECT * FROM thread_events WHERE thread_id = ? ORDER BY id").all(thread)
  const scan = () => {
    const out = new Map()
    const e = store.episode(sessionID)
    if (e) out.set("episode", e)
    for (const [table, columns] of Object.entries(DERIVED))
      if (store.has(table)) for (const r of db.query(`SELECT id, thread_id, seq, ${columns.join(", ")} FROM ${table} WHERE session_id = ?`).all(sessionID)) out.set(`${table}:${r.id}`, r)
    if (store.has("threads"))
      for (const t of db.query("SELECT thread_id AS id, topic, current_summary, current_state, entity_name, unresolved_questions FROM threads WHERE thread_id IN (SELECT thread_id FROM thread_events WHERE session_id = ?)").all(sessionID))
        out.set(`thread:${t.id}`, { ...t, events: eventsOf(t.id) })
    if (store.has("reflections"))
      for (const r of db.query("SELECT id, title, summary, derived_from FROM reflections WHERE instr(source_sessions, ?) > 0 OR id IN (SELECT reflection_id FROM reflection_sources WHERE source_id = ?)").all(sessionID, sessionID))
        out.set(`reflection:${r.id}`, r)
    // a relation as a whole, but when it was last looked at (reading it moves that, not what it says)
    if (store.has("links"))
      for (const { checked_at, ...l } of db.query("SELECT * FROM links WHERE claim IS NOT NULL AND instr(COALESCE(sessions, ''), ?) > 0").all(JSON.stringify(sessionID))) out.set(`link:${l.n}`, l)
    for (const t of db.query("SELECT n, condition FROM tombstones WHERE session_id = ? AND condition IS NOT NULL").all(sessionID)) out.set(`tomb:${t.n}`, t)
    return out
  }
  const seen = scan()
  const changed = () => Object.assign(new Error("Memory's rows changed while they were judged"), { code: "WITHDRAWN" })
  // in a commit: the rows it changes are as they were seen; after its writes, what it left is what is seen of them
  const commit = (keys, write) =>
    under(() => {
      const now = scan()
      for (const k of keys) if (JSON.stringify(now.get(k)) !== JSON.stringify(seen.get(k))) throw changed()
      write()
      // what the write changed: its own rows, and others it moved (a thread an event of it went from, a relation a concept took)
      const after = scan()
      for (const k of new Set([...keys, ...now.keys(), ...after.keys()])) {
        const mine = keys.includes(k)
        if (!mine && JSON.stringify(after.get(k)) === JSON.stringify(now.get(k))) continue
        if (!mine && JSON.stringify(now.get(k)) !== JSON.stringify(seen.get(k))) throw changed()
        after.has(k) ? seen.set(k, after.get(k)) : seen.delete(k)
      }
    })
  const of = (prefix) => [...seen].filter(([k]) => k.startsWith(prefix)).map(([k, v]) => ({ key: k, ...v }))
  // the summary: every field of it (a title or a mood may say it with no digest: 120a 1)
  const summary = seen.get("episode")
  const told = (e) => [e.title ?? "", e.digest ?? "", JSON.stringify(e.topics ?? []), e.mood ?? "", e.chain ?? ""]
  if (summary && told(summary).some((x) => x && x !== "[]") && (await saying(withdrawal, sessionID, [summary], told)).length) {
    // cleared, and written anew from the conversation as Core holds it now: the rest of what it said comes back in it; the
    // user forgot no summary (121a 4)
    await commit(["episode"], () => store.summaryGoes(sessionID, "user", true))
    done.summary = 1
  }
  // what was noted of moods and ongoing matters, the threads they make up, and what was reflected from any of it
  const rows = []
  for (const [table, columns] of Object.entries(DERIVED)) rows.push(...(await saying(withdrawal, sessionID, of(`${table}:`), (r) => columns.map((c) => r[c] ?? ""))).map((r) => ({ table, ...r })))
  if (rows.length) await commit(rows.map((r) => r.key), () => store.eraseDerived(rows.map(({ table, id, thread_id }) => ({ table, id, thread_id })), "user"))
  done.derived += rows.length
  // named after it, or still telling it in what is left: the thread goes with its events; those of its events that say nothing of
  // it themselves are read again from their own messages, as Core holds them then (120a 3)
  const gone = new Set(rows.map((r) => r.key))
  for (const t of await saying(withdrawal, sessionID, of("thread:").filter((t) => seen.has(t.key)), (t) => [t.topic, t.current_summary ?? "", t.current_state ?? "", t.entity_name ?? "", t.unresolved_questions ?? ""])) {
    const { key, id: thread, events } = t
    await commit([key, ...events.filter((e) => e.session_id === sessionID).map((e) => `thread_events:${e.id}`)], () => {
      store.eraseDerived(events.map((e) => ({ table: "thread_events", id: e.id, thread_id: e.thread_id })), "user")
      db.query("DELETE FROM threads WHERE thread_id = ?").run(thread)
      store.rereadAt(events.filter((e) => !gone.has(`thread_events:${e.id}`) && e.seq !== null && e.seq !== undefined).map((e) => ({ session: e.session_id, seq: e.seq })))
    })
    done.derived++
  }
  for (const r of await saying(withdrawal, sessionID, of("reflection:"), (r) => [r.title, r.summary, r.derived_from])) {
    await commit([r.key], () => db.query("DELETE FROM reflections WHERE id = ?").run(r.id))
    done.derived++
  }
  for (const l of await saying(withdrawal, sessionID, of("link:"), (r) => r.claim)) {
    await commit([l.key], () => store.dropRelation(l.n))
    done.derived++
  }
  for (const t of await saying(withdrawal, sessionID, of("tomb:"), (r) => r.condition)) {
    await commit([t.key], () => db.query("UPDATE tombstones SET condition = NULL WHERE n = ?").run(t.n))
    done.derived++
  }
  // what an earlier question led to here is kept under the words it was asked with
  if (done.passages || done.facts || done.summary || done.derived) await commit([], () => store.dropConcepts(sessionID))
  // and nothing else changed meanwhile, judged or not (120a 4)
  await under(() => {
    const now = scan()
    if (JSON.stringify([...now].sort(([a], [b]) => (a < b ? -1 : 1))) !== JSON.stringify([...seen].sort(([a], [b]) => (a < b ? -1 : 1)))) throw changed()
  })
  return done
}

/**
 * Readings kept in step with the withdrawals Core holds now, whoever made them (the user in Core, or this file put back from a
 * copy). Core's withdrawal is of a message (some of its words, or all), not of a reading. Each time Core's set of withdrawals
 * differs from the one this file last took in, every reading with evidence, held back or not, in a message whose withdrawals
 * changed (or in its copies in forks: Core withholds it there too) is made again from what Core holds now: each evidence row there
 * judged by Core's screen in its own conversation, and the reading's evidence, what is held back of it and its standing written
 * together, in one transaction, refused if withdrawals moved meanwhile (store.reconcileHeld; 88a 2, 3, 4, 7). Another conversation
 * that said the same is not touched; nothing is sent to Core. Only when all of them are done is the new set noted as taken in;
 * a pass stopped or refused part way is done again from the start next time (each reading's result depends only on what Core
 * holds then). {facts, passages, restored}
 */
export async function catchUpWithdrawn(store, core, withdrawal, { views = false } = {}) {
  const db = store.db
  const done = { facts: 0, passages: 0, restored: 0 }
  if (typeof withdrawal?.screen !== "function" || !core.query("SELECT 1 FROM sqlite_master WHERE name = 'session_withdrawal'").get()) return done
  const at = store.withdrawalsNow?.()
  const known = db.query("SELECT 1 FROM core_withdrawals WHERE session_id = ? AND seq = ? AND kind = ?")
  // Each of Core's withdrawals by a keyed hash of where and what it is, never its words; noted with the message it is of (ids)
  const seen = (r) => `core-seen:${store.mark(`${r.session}|${r.message}|${r.span ?? ""}|${r.kind}`)}`
  const spans = !!core.query("SELECT 1 FROM pragma_table_info('session_withdrawal') WHERE name = 'span'").get() // an older Core: whole messages
  const rows = core.query(`SELECT w.session_id AS session, w.message_id AS message, ${spans ? "w.span" : "NULL"} AS span, m.seq, w.kind FROM session_withdrawal w JOIN session_message m ON m.id = w.message_id AND m.session_id = w.session_id`).all()
  const now = new Map(rows.map((r) => [seen(r), r]))
  const before = store.seenWithdrawals()
  const added = [...now].filter(([k]) => !before.has(k)).map(([, r]) => r)
  const removed = [...before].filter(([k]) => !now.has(k)).map(([, where]) => where)
  // a pass that did not finish, or a set noted by an older Memory (no places): judged again though the set is as noted (89a 1)
  const pending = store.catchUpPending()
  const legacy = [...before.values()].some((where) => typeof where !== "string" || where.lastIndexOf(" ") <= 0)
  const unscreened = store.rereadsUnscreened?.() ?? []
  // Core's own stamp of the view of every conversation Memory reads from: it follows what screen follows (forks, recall results,
  // plugin sources, subagents), so a conversation handed another's words, no fork of it, whose view changed since its readings
  // were last judged is judged too (111a 2). Taken on every pass, when asked (`views`: Core changed, the server asks now and then),
  // and once at least on a file never taken stock of (112a 1: a withdrawal noted by an older Memory that did not look there).
  const viewed = new Map(), moved = []
  if (typeof withdrawal.stamp === "function" && (views || added.length || removed.length || pending.length || legacy || unscreened.length || !store.get("catchup:views"))) {
    // and of every conversation a message waits in to be read again once Core gives it back: a view that changes there with no
    // reading left in it is found too (117a 2)
    const placed = (p) => p.slice(0, p.lastIndexOf(" "))
    for (const s of new Set([...store.readingSessions(), ...(store.rereadsWaiting?.() ?? []).map(placed), ...unscreened.map(placed)])) {
      const v = (await withdrawal.stamp(s)) ?? ""
      viewed.set(s, v)
      if (v !== store.viewStamp(s)) moved.push(s)
    }
  }
  // Recover older databases where the withdrawal was noted but an unaffected
  // quote still points at a removed pin. Only a new stable screen can admit it.
  if (views) {
    const repair = store.unboundSiblings(rows)
    for (const id of repair) if (!moved.includes(id)) moved.push(id)
  }
  if (!added.length && !removed.length && !pending.length && !legacy && !unscreened.length && !moved.length) {
    if (viewed.size || typeof withdrawal.stamp === "function") store.set("catchup:views", "1")
    return done
  }
  // the conversations whose withdrawals changed, and those their messages were copied into (Core's screen of a conversation
  // takes all its withdrawals at once: what one message's withdrawal holds back of the same words elsewhere in it changes too);
  // one noted by an older Memory without where it was: every conversation something is held back of
  const copies = copiesIn(core)
  const turns = new Set(), changedAt = new Set()
  const add = (session, seq) => {
    for (const t of [{ session, seq }, ...copies(session, seq)]) turns.add(t.session), changedAt.add(`${t.session} ${t.seq}`)
  }
  for (const r of added) add(r.session, r.seq)
  for (const where of removed) {
    const cut = typeof where === "string" ? where.lastIndexOf(" ") : -1
    if (cut > 0) add(where.slice(0, cut), Number(where.slice(cut + 1)))
  }
  if (legacy) {
    for (const t of store.heldSessions()) turns.add(t)
    for (const r of now.values()) add(r.session, r.seq)
  }
  // a conversation whose view changed is judged; of its messages only those Core's view changes now, whole (any part of the
  // message, not only the quote a reading cites: limit 21), lose their pins (112a 2, 113a 3)
  for (const s of moved) {
    turns.add(s)
    for (const seq of store.seqsIn(s)) {
      const turn = readTurns(core, s, seq - 1, { beforeSeq: seq + 1, assistantChars: Infinity, maxActions: Infinity }).find((t) => t.seq === seq), text = turn?.text
      if (typeof text !== "string" || (await withdrawal.screen(s, [text], undefined, [ofTurn(turn)]))[0] !== text) changedAt.add(`${s} ${seq}`)
    }
  }
  for (const t of pending) turns.add(t)
  for (const m of store.catchUpChanged()) changedAt.add(m)
  // noted before anything is written: a pass stopped part way is judged again, all of it, and the messages Core changed in it
  // lose their pins then, whatever the set is then (92a 3)
  store.catchUpPending([...turns], [...changedAt])
  // each reading written only under the views it was judged under (113a 2), asked again only when Core's database changed
  let version = null
  const cache = new Map()
  const viewOf =
    typeof withdrawal.stamp === "function"
      ? async (s) => {
          const v = (() => {
            try {
              return core.query("PRAGMA data_version").get()?.data_version
            } catch {
              return undefined
            }
          })()
          if (v === undefined || v !== version) cache.clear(), (version = v)
          if (!cache.has(s)) cache.set(s, (await withdrawal.stamp(s)) ?? "")
          return cache.get(s)
        }
      : null
  // (the views as stock was taken, before the messages above were screened: a change since then refuses the write too)
  const out = await reconcileReadings(store, withdrawal, turns, changedAt, at, { core, affectedIn: new Set(moved), viewOf, viewsAt: viewed })
  // a view judged that moved meanwhile: the pass stays pending and is judged again (112a 1); one not judged that moved is found
  // by the next stock-taking (its stamp is noted as it was before the pass)
  for (const s of moved)
    if (((await withdrawal.stamp(s)) ?? "") !== viewed.get(s)) throw Object.assign(new Error("a conversation's view moved while its readings were judged"), { code: "WITHDRAWN" })
  done.facts += out.facts
  done.restored += out.restored
  // Of the messages to read again once Core gives them back, those Core's own screen still withholds something of: by what Core
  // makes of the message as it holds it (marks of other messages, a conversation's or an inherited one, all count: 104a 2), an
  // erase apart (what it took never comes back; the rest is readable)
  // each judged under its conversation's stamp, taken before it is screened; the list is written only while those still hold,
  // with the stamps the stock-taking noted (117a 2)
  const stamps = Object.fromEntries(viewed)
  const stillHeld = new Set(), screened = new Set()
  for (const p of store.rereadsWaiting()) {
    screened.add(p)
    const cut = p.lastIndexOf(" "), session = p.slice(0, cut), seq = Number(p.slice(cut + 1))
    if (!(session in stamps)) stamps[session] = (await stampsOf(withdrawal, [session]))[session]
    else if (((await withdrawal.stamp(session)) ?? "") !== stamps[session]) throw Object.assign(new Error("a conversation's view moved while its readings were judged"), { code: "WITHDRAWN" })
    const turn = readTurns(core, session, seq - 1, { beforeSeq: seq + 1, assistantChars: Infinity, maxActions: Infinity }).find((t) => t.seq === seq), text = turn?.text
    if (typeof text !== "string") continue // gone from Core: nothing to hold back, nothing to read
    const [erased, any] = [(await withdrawal.screen(session, [text], "erase", [ofTurn(turn)]))[0], (await withdrawal.screen(session, [text], undefined, [ofTurn(turn)]))[0]]
    if (JSON.stringify(any) !== JSON.stringify(erased)) stillHeld.add(p)
  }
  // Memory notes Core's new withdrawals as Core's own, for each message and its copies (nothing to send), and the set as taken in
  await underViews(withdrawal, stamps, db.transaction(() => {
    // what was judged was judged under the withdrawals of `at`: moved meanwhile, nothing of this pass is noted (pending stays: 105a 3)
    if (at !== undefined && store.withdrawalsNow && store.withdrawalsNow() !== at) throw Object.assign(new Error("withdrawals moved while readings were judged"), { code: "WITHDRAWN" })
    const top = db.query("SELECT COALESCE(MAX(n), 0) AS n FROM core_withdrawals").get().n
    // Core's own withdrawals, recorded by Core under its hand-off protocol: noted here inside Core's stable commit (133a 2)
    store.ordering(() => {
      for (const r of added)
        for (const t of [{ session: r.session, seq: r.seq }, ...copies(r.session, r.seq)])
          if (!known.get(t.session, t.seq, r.kind)) store.queueWithdrawal(t.session, t.seq, "turn", r.kind)
    })
    db.query("UPDATE core_withdrawals SET sent_at = ?, outcome = 'from Core', digest = NULL WHERE n > ? AND sent_at IS NULL AND scope = 'turn' AND part IS NULL").run(Date.now(), top)
    store.noteWithdrawals(new Map([...now].map(([k, r]) => [k, `${r.session} ${r.seq}`])))
    // a message a reading taken back whole was held back on, that Core gives back now: read again (102a 2)
    store.rereadsRestored((p) => stillHeld.has(p), screened)
    for (const [s, v] of viewed) store.viewStamp(s, v)
    if (viewed.size) store.set("catchup:views", "1")
    store.catchUpPending(null)
  }))
  // The passages are made again by the engine from the words as Core keeps them (rewithhold: Core's stamp of the conversation
  // changed), not hidden or cut here: a forget can be restored (82a 6).
  // passages an older catch-up hid for a forget made in Core, with no fact to restore them by: shown again, Core withholding them
  db.query("DELETE FROM retracted_chunks WHERE fact_id = ''").run()
  if (done.facts) store.scrub()
  return done
}

/**
 * The readings with evidence, standing or held back, in conversations `turns`, each made again from what Core holds now (the one
 * decision of what a withdrawal leaves of a reading: catch-up, and a conversation Core says it purged, 98a 1): each evidence row
 * there judged by Core's screen of its own quote; the reading's clauses and the words it is filed under taken out where Core's
 * erase screen takes them out and no other conversation (standing or held) says them itself; the rest, with its evidence, kept.
 * Messages in `changedAt` lose their pins. {facts, restored}
 */
export async function reconcileReadings(store, withdrawal, turns, changedAt = new Set(), at = store.withdrawalsNow?.(), { core = null, affectedIn = new Set(), viewOf = typeof withdrawal?.stamp === "function" ? async (s) => (await withdrawal.stamp(s)) ?? "" : null, viewsAt = new Map() } = {}) {
  // nothing decided from a screen is written without a stamp to write it under (117a 4)
  if (turns.size && (typeof withdrawal?.stamp !== "function" || typeof withdrawal?.stable !== "function" || !viewOf)) throw unfenced()
  /** What Core's screen in `where` makes of these texts: "erase", "forget", "retract" (the words left, marked) or null. An
   * evidence row is judged by its own quote (89a 2: the reading's words may say what another row of it said). */
  // each quote as the words of its own message (withdrawal.screen's `from`): a clause the user kept beside one they erased is
  // theirs there, not a saying again of it (166a 2)
  const judge = async (where, texts, seq) => {
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)
    const of = Number.isInteger(seq) ? [sourcesIn(texts.map((quote) => ({ session_id: where, seq, quote })), where)] : undefined
    const [erased, any] = [(await withdrawal.screen(where, [texts], "erase", of))[0], (await withdrawal.screen(where, [texts], undefined, of))[0]]
    if (!same(erased, texts)) return "erase"
    if (same(any, texts)) return null
    return texts.every((t, i) => String(any[i]).includes(t)) ? "retract" : "forget"
  }
  const done = { facts: 0, restored: 0 }
  const breathe = breather()
  try {
    for (const id of store.readingsAt(turns)) {
      await breathe()
      const fact = store.fact(id)
      if (!fact) continue
      // what the reading was when it was judged: written over only as it was (108a 2: another writer meanwhile)
      const seen = store.readingStamp(id)
      // and Core's view of each conversation it is judged in, as it was before it was judged (113a 2)
      const judgedIn = [...new Set([...fact.evidence, ...store.heldOf(id)].filter((e) => turns.has(e.session_id)).map((e) => e.session_id))]
      const viewsBefore = viewOf ? await Promise.all(judgedIn.map((s) => (viewsAt.has(s) ? viewsAt.get(s) : viewOf(s)))) : []
      const decisions = new Map()
      const rows = [...fact.evidence, ...store.heldOf(id)].filter((e) => turns.has(e.session_id))
      for (const e of rows) decisions.set(`${e.session_id} ${e.seq} ${e.quote ?? ""}`, await judge(e.session_id, [e.quote ?? ""], e.seq))
      // what an erased quote keeps: its clauses (of each excerpt) that Core's erase screen leaves as they are, said where they were
      const survivors = new Map()
      for (const e of rows) {
        if (decisions.get(`${e.session_id} ${e.seq} ${e.quote ?? ""}`) !== "erase" || !Number.isInteger(e.seq)) continue
        const pieces = String(e.quote ?? "").split(EXCERPTS).flatMap((x) => clauses(x).map((c) => x.slice(c.start, c.end).trim())).filter(Boolean)
        if (pieces.length < 2) continue
        const out = (await withdrawal.screen(e.session_id, [pieces], "erase", [sourcesIn([e], e.session_id)]))[0]
        const kept = pieces.filter((p, i) => Array.isArray(out) && out[i] === p)
        if (!kept.length || kept.length === pieces.length) continue
        // and where it stands now in Core's full view: as it is, or held by a forget or a retract that still holds it (168a 1)
        const quote = [...new Set(kept)].join(EXCERPTS), kind = await judge(e.session_id, [quote], e.seq)
        if (kind !== "erase") survivors.set(`${e.session_id} ${e.seq} ${e.quote ?? ""}`, { quote, kind })
      }
      // The reading's own words, where one of its rows was erased: its clauses that Core's screen there leaves as they are
      // (the memory's own words, as a forget of part of it keeps them); none, and it says only what was erased (89a 2)
      let text = null
      const erasedIn = [...new Set(rows.filter((e) => decisions.get(`${e.session_id} ${e.seq} ${e.quote ?? ""}`) === "erase").map((e) => e.session_id))]
      // and where any item of the reading says what was erased there, though no quote of it does: its own words (98a 1), its slot,
      // condition, details and the names it is filed under (99a 3)
      const items = [fact.text, ...store.wordsOf(id)]
      for (const where of new Set(rows.map((e) => e.session_id)))
        if (!erasedIn.includes(where) && JSON.stringify((await withdrawal.screen(where, [items], "erase", [sourcesIn(rows, where)]))[0]) !== JSON.stringify(items)) erasedIn.push(where)
      // A word erased in one conversation that another said too, by itself, stays: it is still that one's (92a 2). Said there means
      // the other's quote holds every word the erase screen takes out of this one (93a 1: not merely some erased word); held rows
      // count, they may come back.
      const tagOf = (e) => `${e.session_id} ${e.seq} ${e.quote ?? ""}`
      const others = [...fact.evidence, ...store.heldOf(id)].filter((e) => decisions.get(tagOf(e)) !== "erase")
      const cut = async (w) => {
        for (const where of erasedIn) {
          // with the user's words the reading stands on there, each excerpt and clause Core still keeps as it was said: a clause
          // they kept beside the one they erased is theirs (167a 3)
          const after = (await withdrawal.screen(where, [[w]], "erase", [sourcesIn(rows, where)]))[0]
          if (JSON.stringify(after) === JSON.stringify([w])) continue
          // Core's own notices put in its place are not words of it (94a 1: "erased" in the notice is no word the user kept)
          let rest = String(after?.[0] ?? "")
          for (const n of CORE_NOTICES) if (!w.includes(n)) rest = rest.split(n).join(" ")
          const was = tokens(w), left = tokens(rest)
          const taken = [...was].filter((t) => !left.has(t))
          // nothing it can tell apart was taken (a mark put in): it goes unless another said all of it
          const need = taken.length ? taken : [...was]
          // and the words of it the tokenizer does not give ("Q", "猫"), taken out: named by that other too (108a 1)
          // (a piece with a symbol beside its letters, "Project🐈", is that piece whole: its token "project" is not all of it: 109a 1)
          // (110a 1: every piece the tokenizer does not keep whole, "عليّ" whose mark it drops included: tokensWhole)
          const bare = String(w).split(/[\s,;:!?，；：！？。、()（）"'“”‘’\[\]]+/u).filter((x) => x && !tokensWhole(x) && !namesIn(rest, x))
          if ((!need.length && !bare.length) || !others.some((e) => e.session_id !== where && (() => { const has = tokens(e.quote ?? ""); return need.every((t) => has.has(t)) && bare.every((x) => namesIn(e.quote ?? "", x)) })())) return true
        }
        return false
      }
      if (erasedIn.length) {
        const parts = clauses(fact.text).map(({ start, end }) => fact.text.slice(start, end))
        const stays = []
        for (const c of parts) if (!(await cut(c))) stays.push(c)
        if (stays.length < parts.length) text = stays.map((c) => c.trim().replace(/[;；。.]+$/u, "")).join("; ")
      }
      // what else of it names what was erased (its slot, condition, details, the names it is filed under): taken off with it,
      // whether or not its text changed (90a 2)
      const gone = new Set()
      if (erasedIn.length) for (const w of store.wordsOf(id)) if (await cut(w)) gone.add(w)
      // in a conversation judged for its view: the messages Core's screen changes now are those changed (112a 2)
      const changedHere = new Set(changedAt)
      for (const e of rows) if (affectedIn.has(e.session_id) && decisions.get(tagOf(e))) changedHere.add(`${e.session_id} ${e.seq}`)
      // written only under the views it was judged under (113a 2): asked of Core first (cheap, cached); then committed inside Core's own write transaction while it checks every stamp again (withdrawal.stable), so no change of what
      // Core withholds lands between the check and this commit, whichever process writes Core (114a 3, 115a 3, 116a): any change
      // to the reading a view decided, its text, names, chain or pins included, a stale erase or not (116a 1)
      const moved = () => Object.assign(new Error("a conversation's view moved while a reading was judged"), { code: "WITHDRAWN" })
      if (viewOf) {
        const viewsNow = await Promise.all(judgedIn.map((s) => viewOf(s)))
        if (viewsNow.some((v, i) => v !== viewsBefore[i])) throw moved()
      }
      // An erased quote stands on what it keeps only where the reading says nothing else: every clause of what stays of its text
      // is, word for word, a clause the user kept (a survivor, or of a quote that stands). A reading that put the erased words in
      // its own ("fond of cats") goes and is read again from what Core keeps, as before (84a 3).
      if (survivors.size) {
        const plain = (t) => String(t).normalize("NFC").replace(/\s+/g, " ").trim().replace(/[.;；。]+$/u, "")
        const keptPieces = new Set([
          ...[...survivors.values()].flatMap((v) => v.quote.split(EXCERPTS)),
          ...rows.filter((e) => !decisions.get(`${e.session_id} ${e.seq} ${e.quote ?? ""}`)).flatMap((e) => String(e.quote ?? "").split(EXCERPTS).flatMap((x) => clauses(x).map((c) => x.slice(c.start, c.end)))),
          ...[...fact.evidence, ...store.heldOf(id)].filter((e) => !turns.has(e.session_id)).flatMap((e) => String(e.quote ?? "").split(EXCERPTS).flatMap((x) => clauses(x).map((c) => x.slice(c.start, c.end)))),
        ].map(plain))
        const finalText = text ?? fact.text
        if (!finalText || !clauses(finalText).every((c) => keptPieces.has(plain(finalText.slice(c.start, c.end))))) survivors.clear()
      }
      const approved = rows.filter(e => decisions.get(tagOf(e)) === null)
      const commit = () => store.reconcileHeld(id, turns, decisions, at, text, gone, changedHere, seen, survivors)
      const out = await underViews(withdrawal, Object.fromEntries(judgedIn.map((s, i) => [s, viewsBefore[i]])), () => {
        if (!core || !approved.length) return commit()
        return store.immediateTx(() => {
          const result = commit()
          if (store.rebindKept(core, id, approved)) result.changed = true
          return result
        })
      })
      if (out.changed) done.facts++
      if (out.restored) done.restored++
    }
  } catch (error) {
    // withdrawals moved while these were judged: none of the new set is noted, what was begun stays pending, and the caller is
    // told it is not done (90a 4: a caller that took it as done skipped the pass when Core went back to the set it began from)
    throw error
  }
  return done
}

/** What Core puts where the user took words back (core session/statement.ts NOTICE): never words of what it screened. */
export const CORE_NOTICES = ["[withdrawn: the user erased this]", "[withdrawn: the user asked not to recall this]", RETRACTED]

/** These sessions, or every one Core names: {sessions, passages, facts, summary, derived} of those that still said it. */
export async function purgeErased(store, core, withdrawal, sessions = null) {
  const total = { sessions: 0, passages: 0, facts: 0, summary: 0, derived: 0 }
  if (typeof withdrawal?.purged !== "function") return total
  const breathe = breather()
  for (const id of sessions ?? (await withdrawal.purged())) {
    await breathe()
    const done = await purgeSession(store, core, withdrawal, id)
    if (!done.passages && !done.facts && !done.summary && !done.derived) continue
    total.sessions++
    for (const k of ["passages", "facts", "summary", "derived"]) total[k] += done[k]
  }
  if (total.sessions) store.scrub()
  return total
}
