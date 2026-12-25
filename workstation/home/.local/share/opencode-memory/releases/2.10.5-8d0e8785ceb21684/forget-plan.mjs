// memory_forget's work on Memory's file: the review of an erase, and the forget or erase itself in one transaction (server.mjs
// memory_forget). The same code wherever it runs: away from the thread that serves requests, in a worker with connections of its
// own (erase-apart.mjs; 257a 1: a long review or confirmation held every request of the process), or on that thread where a test
// asks for it. Nothing in it waits for the clock: it is bounded by its work (store.placing, store.step). What it queues for Core is
// staged and published by the caller as Core records a withdrawal (store.publishStaged; 132a 2, 133a 2).
//
// env: { store, reader, input, sessionID, working: Map of a recent statement's id to its row, askedAt: {at, turn}, reviewed: the
// bound of the review being confirmed, core(): Core's database (readonly) or null, coreExpected, beforeTransaction?() }.
// Returns { review } (to be told: its token made by the caller) or { done, stale, missing, besides, dropping, staged }; refusals
// are thrown (`refused`: the code the caller tells).
import { createHash, randomUUID } from "node:crypto"
import { ratifiedPair, separateValues } from "./split.mjs"
import { userText, isolatedReads, permanentErasureRequested } from "./sessions.mjs"
import { source } from "./working.mjs"

/**
 * The most memories one forget takes (what is asked, with what goes with it), and the most it names as kept: each is told to the
 * person by name, and the request thread makes the answer (258a 2). More is refused, nothing changed: done for fewer at a time.
 */
export const TAKEN_MAX = 1000
/** The most conversations what one forget tells was said in (its provenance, handed with it: store.originsOf; 260a 2). */
export const SOURCES_MAX = 2000
/** The conversations what is told was said in, worked out here, bounded: the request thread reads none of them (260a 2). */
const sourcesOf = (store, value, working = null) => {
  const out = new Set(store.originsOf(value, { max: SOURCES_MAX, all: true }))
  // a recent statement told (working:…) was said in its own conversation: it has no evidence row to find it by (262a 1)
  if (working?.size) {
    const told = JSON.stringify(value ?? null)
    for (const [id, row] of working) if (row?.session && told.includes(JSON.stringify(id))) out.add(row.session)
  }
  if (out.size > SOURCES_MAX) throw Object.assign(new Error(`what it would tell was said in more than ${SOURCES_MAX} conversations; do it for fewer memories in one request`), { code: "erase_not_plannable" })
  return [...out]
}

/** The most characters an answer carries back to the request thread (what is told, by name and words; 259a 3). */
export const ANSWER_CHARS = 1 << 20
const tooLong = () => Object.assign(new Error("what it would tell is too long to tell at once; do it for fewer memories in one request"), { code: "erase_not_plannable" })
/** `answer`, or refused when it carries more than ANSWER_CHARS. */
const bounded = (answer) => {
  if (JSON.stringify(answer).length > ANSWER_CHARS) throw tooLong()
  return answer
}
/** A kept memory named, or the whole forget refused when it would name more than TAKEN_MAX: never one left out (261a 2). */
const keep = (map, id, text) => {
  if (!map.has(id) && map.size >= TAKEN_MAX) throw tooMany()
  map.set(id, text)
}
const tooMany = () => Object.assign(new Error(`more than ${TAKEN_MAX} memories would go with it at once; do it for fewer memories in one request`), { code: "erase_not_plannable" })
// The closure grows monotonically. Refuse at the first distinct excess reading,
// before expanding any of its copies. Do not truncate it to the display budget.
const boundPlan = (selected) => (additional) => {
  if (selected + additional > TAKEN_MAX) throw tooMany()
}


const refuse = (message, code = "invalid_arguments") =>
  Object.assign(new Error(message), { metadata: { failure: { kind: code === "invalid_arguments" ? "invalid_arguments" : "refused_policy", code } } })

/** Core's readers the planner places by, made on `store` once (as server.mjs did for its own): one that cannot be made is said. */
export async function coreReaders(store, core) {
  if (!core) return
  store.coreExpected = true
  if (!store.forkCopies) {
    try {
      const { copiesIn } = await import("./withdraw.mjs")
      const copies = copiesIn(core(), (s, q) => store.heardOf(s, q))
      store.forkCopies = (s, q) => copies(s, q)
    } catch (error) { store.coreReadersError = `Core's conversations could not be opened: ${error?.message ?? error}` }
  }
  if (!store.coreSaid) {
    try {
      const { saidIn } = await import("./withdraw.mjs")
      store.coreSaid = saidIn(core())
    } catch (error) { store.coreReadersError = `Core's conversations could not be opened: ${error?.message ?? error}` }
  }
}

/**
 * The recent statements a forget names, read from Core where the forget is worked out (263a 2): [id, { refs, allow, directory }] as
 * server.mjs gives them (working.mjs refsOf: nothing of Core read there) → a Map of id → row, as working.mjs `match` gives it.
 */
export function resolveWorking(db, store, specs) {
  const out = new Map()
  if (!db) return out
  for (const [id, spec] of specs ?? [])
    for (const { ref, session } of spec?.refs ?? []) {
      const row = source(db, store, ref, session, spec.allow, true)
      if (row && row.directory === spec.directory) {
        out.set(String(id), row)
        break
      }
    }
  return out
}

/**
 * A forget whose worker ended before it answered, read from its receipt where the forget is worked out (263a 2): what it wrote, its
 * texts only where they are still what it wrote; null when there is no receipt (nothing was written).
 */
export function recoverForget(store, op, erasing) {
  const was = store.forgetReceiptOf(op)
  if (!was) return null
  return {
    done: was.done.map(([id, mark]) => {
      const text = erasing ? null : store.textIfSame(id, mark)
      return { id, ...(text != null ? { text } : !erasing && mark ? { changed: true } : {}) }
    }),
    stale: was.stale,
    missing: was.missing.map((id) => ({ id })),
    besides: was.besides.map(([id, mark]) => [id, store.textIfSame(id, mark)]),
    dropping: was.dropping,
    sources: was.sources,
    staged: op,
    later: true,
  }
}

/**
 * Every forget's receipt taken stock of (store.untellForgets), in a worker: retired where Core holds its answer, the conversation's
 * assistant message whose tool result carries its forget_op (265a 1); told where its Memory has gone without it (store.ownerGone).
 */
/**
 * Where the answer to a request now being sent is to be found in Core (270a 1): its conversation's last assistant message, if
 * that is still under way (this request's own step), else the next one after it.
 */
export function answerMark(core, session) {
  const r = core.query("SELECT seq, json_extract(data, '$.time.completed') IS NOT NULL AS done FROM session_message WHERE session_id = ? AND type = 'assistant' ORDER BY seq DESC LIMIT 1").get(session)
  return r ? { seq: r.seq, open: !r.done } : { seq: 0, open: false }
}

/**
 * That answer: the first model step at or after the mark (one that read a prompt: tokens taken in; a step Core made with no model,
 * a host's call, is passed over: 271a 1). true, finished without error; false, ended with one; null, none finished yet (or nothing
 * to find it by).
 */
export function answerOf(core, session, mark) {
  if (!session || !mark || !Number.isInteger(mark.seq)) return null
  for (const row of core.query(`SELECT data FROM session_message WHERE session_id = ? AND type = 'assistant' AND seq ${mark.open ? ">=" : ">"} ? ORDER BY seq LIMIT 50`).all(session, mark.seq)) {
    let data = null
    try { data = typeof row.data === "string" ? JSON.parse(row.data) : row.data } catch { return null }
    if (data?.time?.completed == null) return null
    if (data.error || data.finish === "error") return false
    const t = data.tokens
    if ((Number(t?.input) || 0) + (Number(t?.cache?.read) || 0) + (Number(t?.cache?.write) || 0) > 0) return true
  }
  return null
}

export function inventoryReceipts(store, core) {
  // every open turn range looked at here, away from the request thread: one whose withdrawals went without being sent let back in, one
  // written before its watch given one (store.sweepTurns; delivery looks only at what waits on the row it sent: 272a 3)
  try {
    store.sweepTurns?.()
    while (store.advanceWatches?.().more);
  } catch (error) { console.error("memory: turn ranges not looked at yet:", String(error?.message ?? error).slice(0, 200)) }
  // Core not readable: nothing decided, all kept for the next time (266a 3)
  if (!core) return store.untellForgets(null)
  const ask = core ? core.query("SELECT 1 AS x FROM session_message WHERE session_id = ? AND type = 'assistant' AND instr(data, ?) > 0 LIMIT 1") : null
  const anyAsk = core ? core.query("SELECT 1 AS x FROM session_message WHERE type = 'assistant' AND instr(data, ?) > 0 LIMIT 1") : null
  const delivered = (op, session, was) => {
    if (was?.prompt) return answerOf(core, session, was.mark)
    const mark = JSON.stringify(op)
    return !!(session ? ask.get(session, mark) : anyAsk.get(mark))
  }
  return store.untellForgets(delivered)
}

export function runForget(env) {
  const { store, reader, input, sessionID, askedAt, reviewed } = env
  // Private tier access never widens an explicit source boundary. This
  // applies to indirect withdrawals (copies and whole turns) as well as IDs.
  const across = reader.privateAccess && reader.onlySession == null
  const outside = (session) => reader.onlySession != null && !reader.session(session)
  const spansSessions = (places) => reader.onlySession != null && places?.some((p) => outside(p.session) ||
    // Matching partial quotes propagate too, even when they have no copyState.
    (!(Array.isArray(p.copies) && !p.copies.length) && store.copiesKnown(p.session, p.seq).some((c) => outside(c.session))) ||
    p.copyState?.some((copy) => outside(copy.split(" ")[0])))
  const workingOf = (id) => {
    const row = env.working?.get(String(id))
    return row && !outside(row.session) ? row : null
  }
  const coreDB = () => env.core()
  // An asynchronous worker may have queued behind another writer. A change
  // since admission invalidates the whole transaction, never just one ID.
  const checkAdmission = () => {
    if (!sessionID || reader.onlySession != null) return
    try {
      const db = coreDB()
      if (db && !isolatedReads(db, sessionID)) return
    } catch { /* cannot establish the current policy */ }
    throw refuse("Read access changed before the withdrawal. Nothing changed.", "memory_access_changed")
  }
  // what cannot be read is never taken for nothing found: the review (or the confirmation's review again) is refused (200a 4)
  const unread = (error) => Object.assign(new Error(`Core's conversations could not be read (${error?.message ?? error})`), { code: "erase_not_plannable" })
  const messageIdOf = (turn) => {
    if (!turn?.session || !Number.isInteger(turn.seq)) return null
    try { return coreDB()?.query("SELECT id FROM session_message WHERE session_id = ? AND seq = ?").get(turn.session, turn.seq)?.id ?? null } catch (error) { throw unread(error) }
  }
  // the request's own words, as the extraction read them: a name it gave a reading goes with it, whatever evidence row was kept
  // for the reading there (205a 3: the user's shorter quote stood where the extraction's longer one was absorbed)
  const requestWordsOf = (messageID) => {
    if (!messageID) return ""
    try {
      const row = coreDB()?.query("SELECT data FROM session_message WHERE id = ?").get(messageID)
      return row ? userText(JSON.parse(row.data)) : ""
    } catch (error) { throw unread(error) }
  }

  // `outside`: the erase's own conversation from its request on is left out: the replies telling the user what goes name it,
  // and are part of the erase (the 643d8b1 run: each review's reply was found served by the next, and no confirmation held)
  const servedIn = (ids, { outside = null, only = null } = {}) => {
    const out = new Map()
    const db = coreDB()
    if (!db) return []
    try {
      for (const id of new Set(ids.map(String))) {
        // a pass over Core's replies for each: the plan's work (255a 1)
        store.step(65536)
        if (!/^f_[A-Za-z0-9]+$/.test(id)) continue
        // row by row, each a step of the plan (256a 1): its clock ends a long scan's tail
        for (const r of db.query("SELECT session_id, seq FROM session_message WHERE type = 'assistant' AND instr(data, ?) > 0").iterate(id)) (store.step(), out.set(`${r.session_id} ${r.seq}`, { session: r.session_id, seq: r.seq }))
        for (const r of store.db.query("SELECT message_id FROM recalls WHERE instr(picked, ?) > 0 AND message_id IS NOT NULL").iterate(id)) {
          store.step()
          const m = db.query("SELECT session_id, seq FROM session_message WHERE id = ?").get(r.message_id)
          const reply = m && db.query("SELECT seq FROM session_message WHERE session_id = ? AND seq > ? AND type = 'assistant' ORDER BY seq LIMIT 1").get(m.session_id, m.seq)
          if (reply) out.set(`${m.session_id} ${reply.seq}`, { session: m.session_id, seq: reply.seq })
        }
      }
      // and the whole reply it is part of, every step of it between the user's message and the next: the steps after it work
      // from it (the 5.199 run: the next step said "minivan 类" with no id in it), and Memory reads a reply as one turn
      for (const p of [...out.values()]) {
        store.step()
        const prev = db.query("SELECT MAX(seq) AS seq FROM session_message WHERE session_id = ? AND seq < ? AND type = 'user'").get(p.session, p.seq)?.seq ?? -1
        const next = db.query("SELECT MIN(seq) AS seq FROM session_message WHERE session_id = ? AND seq > ? AND type = 'user'").get(p.session, p.seq)?.seq ?? Number.MAX_SAFE_INTEGER
        for (const r of db.query("SELECT seq FROM session_message WHERE session_id = ? AND seq > ? AND seq < ? AND type = 'assistant'").all(p.session, prev, next)) out.set(`${p.session} ${r.seq}`, { session: p.session, seq: r.seq })
      }
    } catch (error) { throw error?.code === "erase_not_plannable" ? error : unread(error) }
    const ours = (p) => outside && p.session === outside.session && Number.isInteger(outside.seq) && p.seq > outside.seq
    return [...out.values()].filter((p) => (only ? ours(p) : !ours(p))).sort((a, b) => a.session.localeCompare(b.session) || a.seq - b.seq)
  }
  const erasing = !!input.erase && !input.revert
  if (!erasing && askedAt?.turn && permanentErasureRequested(requestWordsOf(messageIdOf(askedAt.turn))))
    throw refuse("The user requested permanent erasure. A normal forget would retain the words. Do not downgrade or claim success. Use erase:true only for authorized IDs or explain why it was refused.", "permanent_erasure_required")
  // An erase takes the user's words back from the conversation. A summary (ep:) or a mood reading (af:) is Memory's reading,
  // with no words of its own to take back: erasing one would tell of words erased that are still there (184a 6). Refused
  // before anything changes; forgetting them stays.
  const readings = erasing ? input.ids.filter((id) => /^(ep:|af[_:])/.test(String(id))) : []
  if (readings.length)
    throw refuse(
      `Nothing was erased: ${readings.join(", ")} ${readings.length > 1 ? "are" : "is"} Memory's own reading (a conversation's summary or a mood), not words of the user's. Forget ${readings.length > 1 ? "them" : "it"} without erase; to take back what the user said, erase the memories that say it (memory_search), or the user deletes that conversation.`,
      "erase_not_for_readings",
    )
  // what a reviewed erase takes is decided by the reading and the words it stands on, standing and held: any of them changed
  // (evidence added, gone or widened) is reviewed again (182a 6)
  const words = (f) =>
    f.status === "recent"
      ? []
      : [...(f.evidence ?? []), ...store.heldOf(f.id)].map((e) => [e.session_id, e.seq ?? null, e.quote ?? null, e.kind ?? null]).map((x) => JSON.stringify(x)).sort()
  // the whole memory as it goes: its details, entities, kind, scope and section too (188a 2); any of them changed is reviewed again
  const linked = (f) => (f.status === "recent" ? [] : store.linkedEntities(f.id))
  const version = (f) =>
    createHash("sha256")
      .update(JSON.stringify([f.id, f.text, f.status, f.slot ?? null, f.condition ?? null, f.superseded_by ?? null, f.detail ?? null, f.entities ?? null, linked(f), f.kind ?? null, f.scope ?? null, f.section ?? null, words(f)]))
      .digest("hex")
  // what the user is told each memory says: its words, and its details where it has any
  const shown = (f) => ({ id: f.id, text: f.text, ...(f.detail && typeof f.detail === "object" && Object.keys(f.detail).length ? { detail: f.detail } : {}), ...(f.condition ? { condition: f.condition } : {}) })
  const reviewing = () => {
    // planned as delivery will do it, or not at all: a copy whose fate cannot be told refuses the erase (196a 1)
    const was = store.planStrict
    store.planStrict = true
    // the messages one review places quotes in are bounded together (store.placing; 249a 2)
    try { return store.placing(reviewOnce) } catch (error) {
      if (error?.code === "erase_not_plannable") throw refuse(`Nothing was erased: ${error.message}. Try again in a moment; if it persists, tell the user the erase could not be prepared.`, "erase_not_plannable")
      throw error
    } finally { store.planStrict = was }
  }
  // An inherited wide quote can withdraw neighbouring facts even when the
  // selected row says just one thing. Check the authorized selection before
  // issuing a token and again inside the serialized write, including retries.
  const checkScope = (facts, recent) => {
    const broad = (text) => {
      store.step(String(text ?? "").length)
      return separateValues(text)
    }
    if (facts.some((f) => (broad(f.text) && !ratifiedPair(f.kind, f.provenance, f.evidence)) || [...(f.evidence ?? []), ...store.heldOf(f.id)].some((e) => broad(e.quote))) ||
        recent.some((w) => broad(w.row.text)))
      throw refuse("Nothing changed. A selected memory or quote covers separate statements. Search for the ID with just the requested statement. Do not confirm or remove a combined record.", "separate_statements")
  }
  // An identical copy may carry a wider quote than the chosen ID. Read its
  // evidence too, except where an existing plan already limits its withdrawal.
  const checkCopies = (rows, within, dropped) => {
    for (const row of rows) {
      if (dropped?.has(row.id) || within.has(row.id)) continue
      const fact = row.evidence ? row : store.fact(row.id)
      if (fact) checkScope([fact], [])
    }
  }
  const reviewOnce = () => {
    const facts = input.ids.filter((id) => !/^(working:|ep:|af[_:])/.test(String(id))).map((id) => store.fact(id)).filter((f) => f && reader.mayForget(f))
    // a recent statement not yet a memory is reviewed the same way, by its words (180a 3), with the same planner (197a 2)
    const recent = input.ids.filter((id) => String(id).startsWith("working:")).map((id) => ({ id: String(id), row: workingOf(id) })).filter((w) => w.row)
    checkScope(facts, recent)
    const told = [...facts, ...recent.map((w) => ({ id: w.id, text: w.row.text, status: "recent", slot: `${w.row.session} ${w.row.seq}` }))]
    // Everything that goes, to a fixed point (198a 1): each memory's copies and history, and every reading whose words all lie
    // in what goes, each one's own withdrawals counted in turn.
    // What is told is what is erased, and nothing else (the confirmation takes exactly these).
    // what was read from the message asking for this erase before it was marked: an instruction, by where it came from (199a 3).
    // All of it goes from Memory; one the user said elsewhere too is read again from there (201a 1, 200a 2)
    // the request itself, from Core's own messages: not found (the turn unreadable, or no message there) is no review, never a
    // review of no request (201a 2: a failed read gave a turn with no seq, and nothing from the request was looked for)
    const requestID = messageIdOf(askedAt.turn)
    if (told.length && store.coreExpected && sessionID && !requestID)
      throw Object.assign(new Error("the message that asks for this erase could not be found in the conversation"), { code: "erase_not_plannable" })
    // only with a memory to erase: nothing reviewed is nothing erased, of the request's readings too (205a 2)
    const fromRequest = told.length ? store.readingsFromRequest(requestID, askedAt.turn) : { only: [], mixed: [] }
    const requestWords = fromRequest.only.length || fromRequest.mixed.length ? requestWordsOf(requestID) : ""
    const { goes: all, places, dropped, within } = (() => {
      const plan = store.goesWithAll(facts, {
        places: recent.flatMap((w) => store.workingPlan({ ...w.row, id: w.id }).places),
        request: [...fromRequest.only, ...fromRequest.mixed],
        checkCount: boundPlan(told.length),
      })
      if (told.length + plan.goes.length > TAKEN_MAX) throw tooMany()
      return plan
    })()
    const unmoored = fromRequest.mixed.filter((f) => dropped.has(f.id))
    // what must go with it this conversation may not change: nothing is erased, and nothing of it is told (204a 3)
    if ([...fromRequest.only, ...fromRequest.mixed].some((f) => !(across || reader.mayForget(f))))
      throw refuse("Nothing was erased: what this request was read into includes memories this conversation may not change. Ask the user to erase it from a conversation that may (one with access to all of their memories).", "erase_not_permitted")
    // and the same for every other reading that must go with it, its copies first (206a 1: a private copy in the same
    // words stayed, unreviewed and untold, after an engineering agent erased the shared one)
    if (spansSessions(places) || all.some((c) => !(across || reader.mayForget(c))))
      throw refuse("Nothing was erased: what must go with it includes memories this conversation may not change. Ask the user to erase it from a conversation that may (one with access to all of their memories).", "erase_not_permitted")
    checkCopies(all, within, dropped)
    const goes = all
    // and how each message goes, as delivery would take it now: a message that changed so that a quote is no longer found
    // there (it would go whole) is reviewed again, never erased wider than reviewed (194a 2)
    const plan = places.map((p) => JSON.stringify([p.session, p.seq, p.whole, [...p.pieces].sort(), store.wholeState(p)])).sort()
    // where what goes was handed to a model: part of the review, read as strictly as the rest (200a 4)
    const served = servedIn([...told, ...goes].map((f) => f.id), { outside: askedAt.turn })
    const bound = JSON.stringify([sessionID ?? null, [...input.ids].map(String).sort(), [...told, ...goes, ...unmoored].map(version).sort(), plan, unmoored.map((f) => f.id).sort(), served.map((p) => `${p.session} ${p.seq}`)])
    return { facts: told, goes, bound: JSON.stringify([bound, createHash("sha256").update(requestWords).digest("hex")]), places, within, dropped, unmoored, served, requestWords }
  }
  // the user's turn now, in this conversation (a forget records it; store.forget's `during`)
  const turnNow = () => (sessionID ? { session: sessionID, seq: (() => { try { return store.userTurnNow?.(sessionID) ?? null } catch { return null } })() } : null)
  // what a review says goes with it and stays is planned within one bound too (besides; 250a 1)
  const reviewOf = (seen, again) => {
    try { return store.placing(() => reviewOfIn(seen, again)) } catch (error) {
      if (error?.code === "erase_not_plannable") throw refuse(`Nothing was erased: ${error.message}. Try again in a moment; if it persists, tell the user the erase could not be prepared.`, "erase_not_plannable")
      throw error
    }
  }
  const reviewOfIn = (seen, again) => {
    const kept = new Map()
    const going = new Set([...seen.facts, ...seen.goes].map((f) => f.id))
    for (const f of seen.facts.filter((x) => !String(x.id).startsWith("working:"))) for (const b of store.besides(f).map(reader.keptForReview).filter(Boolean)) if (!going.has(b.id) && !input.ids.includes(b.id)) keep(kept, b.id, b.text)
    // a message going whole, and each copy of it Core takes with it, by name (199a 4)
    const wholes = [...new Map(seen.places.filter((p) => p.whole).flatMap((p) => [p, ...(p.copyState ?? []).map((c) => ({ session: c.split(" ")[0], seq: Number(c.split(" ")[1]) }))]).map((p) => [`${p.session} ${p.seq}`, { session: p.session, seq: p.seq }])).values()]
    // what the user is told: the token is made where the review is kept, and the turn that asks for it marked there (server.mjs),
    // once this has answered: a review that never comes back changed nothing (259a 2)
    const review = {
      bound: seen.bound,
      forgotten: [],
      review: seen.facts.map(shown),
      ...(seen.goes.length ? { goes_with: seen.goes.map(shown) } : {}),
      ...(kept.size ? { still_kept: [...kept].map(([id, text]) => ({ id, text })) } : {}),
      // a message whose words to take back cannot be told apart goes whole: said before, not after (184a 2)
      ...(wholes.length ? { whole_messages: wholes, whole_messages_note: "Each of these messages goes whole, everything else the user said in it too: the memory's quote does not hold all it says. Tell the user which messages (by what they said) before they confirm." } : {}),
      ...(again ? { review_note: "The confirmation was not of these memories as they are now (another review, other ids, or they or what goes with them changed): review them again." } : {}),
      note: "Nothing was erased yet. Review the full scope, including goes_with and whole_messages. If it includes anything else, stop and select narrower IDs. Only confirm an exact match to the user's request with the same ids, erase and confirm: review_token.",
    }
    return bounded({ review, sources: sourcesOf(store, review, env.working) })
  }
  const firstLook = erasing ? reviewing() : null
  if (firstLook?.facts.length && reviewed !== firstLook.bound) return reviewOf(firstLook, !!input.confirm)
  const goesWith = new Set(firstLook?.goes.map((f) => f.id) ?? [])
  // a forget too: what goes with a memory is decided whole, and where any of it is this conversation's not to change, nothing
  // is forgotten and nothing of it is told, as for an erase (214a 1: a private copy stayed active, untold). Decided in the
  // transaction that forgets, before anything changes: a copy written while this waited is in it too (215a 1); here first
  // so that nothing waits for a call that is refused anyway
  // planned as delivery will take it, or not at all, as an erase's review is: a message Core holds that cannot be read
  // refuses the forget, never planned from Memory's own reading, which may take less (222a 1)
  const strictly = (fn) => {
    const was = store.planStrict
    store.planStrict = true
    try { return fn() } finally { store.planStrict = was }
  }
  // what goes with the memories of a forget, all of them together, as an erase's review plans them (reviewOnce): a reading
  // that stands on two of them goes when both do, never when each is planned alone (223a 1); recent statements' places count
  const jointPlan = () =>
    strictly(() => {
      const facts = input.ids.filter((id) => !/^(working:|ep:|af[_:])/.test(String(id))).map((id) => store.fact(id)).filter((f) => f && reader.mayForget(f))
      const recent = input.ids.filter((id) => String(id).startsWith("working:")).map((id) => ({ id: String(id), row: workingOf(id) })).filter((w) => w.row)
      checkScope(facts, recent)
      // the whole plan: what goes, and what each reading that goes along was found covered by (239a 2)
      const plan = store.goesWithAll(facts, {
        places: recent.flatMap((w) => store.workingPlan({ ...w.row, id: w.id }).places),
        checkCount: boundPlan(facts.length + recent.length),
      })
      if (facts.length + recent.length + plan.goes.length > TAKEN_MAX) throw tooMany()
      plan.foreign = spansSessions(plan.places)
      if (across || plan.goes.every((f) => reader.mayForget(f))) checkCopies(plan.goes, plan.within)
      return plan
    })
  const NO_PLAN = { goes: [], within: new Map() }
  const forgetBlocked = (plan = erasing ? NO_PLAN : jointPlan()) => !erasing && !across && (plan.foreign || plan.goes.some((c) => !reader.mayForget(c)))
  const unplannable = (error) => refuse(`Nothing was ${erasing ? "erased" : "forgotten"}: ${error.message}. Try again in a moment; if it persists, tell the user it could not be prepared.`, erasing ? "erase_not_plannable" : "forget_not_plannable")
  const notPermitted = () => refuse("Nothing was forgotten: what goes with it includes memories this conversation may not change. Ask the user to forget it from a conversation that may (one with access to all of their memories).", "forget_not_permitted")
  try { if (store.placing(() => forgetBlocked())) throw notPermitted() } catch (error) { throw error?.code === "erase_not_plannable" ? unplannable(error) : error }
  let changed = null
  const done = []
  const stale = []
  const missing = [] // not there, or not this session's to forget: which of the two is not said
  const besides = new Map()
  let sources = []
  // what Memory queues for Core is ordered with every request being handed to a model, as Core's own withdrawals are: written
  // here staged, it is published once none admitted before is still going, and none is admitted until it is (the caller,
  // store.publishStaged; 132a 2). Until then it is never sent, and holds back whatever Memory would read of those words.
  // every id of the call in one transaction: all of them are forgotten, or none (a failure, or a stop, between two
  // leaves nothing half done; 137a 5). What is kept in memory only is let go once it is.
  const dropping = []
  // the caller's name for this forget: its staged withdrawals and its receipt are found by it (258a 1)
  const stage = env.op ?? randomUUID()
  const forgetting = (() => {
    try {
      // what is queued for Core was asked when the erase was reviewed (queueWithdrawal)
      store.askedAt = erasing ? askedAt.at : null
      // every row this erase queues is one decision: a keep for one is a keep for all (209a 2)
      store.eraseOp = erasing ? randomUUID() : null
      store.planStrict = true
      // what it queues for Core is staged with it, published as Core records a withdrawal (store.publishStaged; 257a 1)
      store.staging = stage
      env.beforeTransaction?.()
      // the confirmation's plan bounded as its review's was, the same messages met in the same order (249a 2). Immediate: what it
      // reads is what it writes over, whoever else writes the file (another connection: this one may be a worker's, erase-apart.mjs)
      store.placing(() => store.db.transaction(() => {
        checkAdmission()
        // planned once, before anything of it changes, and checked whole (215a 1, 223a 1)
        const joint = erasing ? NO_PLAN : jointPlan()
        if (forgetBlocked(joint)) throw notPermitted()
      // as reviewed, where it is done: changed while this waited for its turn, nothing goes (179a 4)
      if (firstLook?.facts.length) {
        const now = reviewing()
        if (now.bound !== reviewed) return void (changed = now)
      }
      for (const id of input.ids) {
        if (String(id).startsWith("working:")) {
          const row = workingOf(id)
          if (row && store.forgetWorking(row, !!input.erase)) {
            dropping.push(row.session)
            done.push({ id })
            // the turn that asked for it is an instruction to Memory, never read for memories, a forget's too (199a 2)
            store.markRequestTurn(erasing ? askedAt.turn : turnNow())
          } else stale.push(id)
          continue
        }
        // A conversation's summary, as the searches offer it (ep:<session>).
        if (String(id).startsWith("ep:")) {
          const session = String(id).slice(3)
          ;(reader.session(session) && store.forgetEpisode(session, "user") ? done : missing).push({ id })
          continue
        }
        if (String(id).startsWith("af_") || String(id).startsWith("af:")) {
          const aid = String(id).startsWith("af:") ? String(id).slice(3) : String(id)
          ;(reader.mayForgetAffect(aid) && store.retractAffect?.(aid, { hardDelete: !!input.erase && !input.revert, actor: "user" }) ? done : missing).push({ id })
          continue
        }
        const fact = store.fact(id)
        if (!reader.mayForget(fact)) {
          missing.push({ id })
          continue
        }
        // A copy might be private even if the selected fact is shared. Determine visibility before forgetting clears its evidence.
        // erased: only the readings the review told go with it (179a 1)
        // a request's reading goes from Memory alone, as reviewed (eraseFromRequest below), never as a copy of this one with
        // its own words taken back (205a 1: a copy of it queued a whole message the review had not named)
        const visibleIDs = erasing ? new Set([fact.id, ...[...goesWith].filter((g) => !firstLook.dropped.has(g))]) : across ? null : new Set([fact, ...store.goesWith(fact)].filter(reader.mayForget).map((row) => row.id))
        for (const f of store.besides(fact).map(reader.keptForReview).filter(Boolean)) keep(besides, f.id, f.text)
        const erase = !!input.erase && !input.revert
        const during = erasing ? askedAt.turn : turnNow()
        for (const gone of store.forget(id, { erase, revert: !!input.revert, actor: "user", allowedCopies: visibleIDs, during }) || [])
          if ((!visibleIDs || visibleIDs.has(gone.id)) && !done.some((d) => d.id === gone.id))
            done.push({ id: gone.id, ...(erase ? {} : { text: gone.text }) })
        if (!done.some((d) => d.id === id)) missing.push({ id })
      }
      // a forget: everything of the joint plan goes, each told, what stands on several of them too (223a 1)
      if (!erasing)
        for (const g of joint.goes) {
          if (done.some((d) => d.id === g.id)) continue
          const now = store.fact(g.id)
          if (!now || store.endedByUser(now)) continue
          for (const gone of store.forget(g.id, { revert: !!input.revert, actor: "user", allowedCopies: new Set([g.id]), during: turnNow(), within: joint.within?.get(g.id) ?? null }) || [])
            if (!done.some((d) => d.id === gone.id)) done.push({ id: gone.id, text: gone.text })
        }
      // and every reading the review told goes with them, each as it was told: nothing more, nothing less (198a 1)
      if (erasing && firstLook)
        for (const g of firstLook.goes) {
          if (done.some((d) => d.id === g.id) || !store.fact(g.id)) continue
          // Memory's own wording of what goes (it names it, the user's words do not): from Memory alone (5.198 run)
          if (firstLook.dropped.has(g.id)) store.eraseFromRequest(g.id, askedAt.turn, { mixed: firstLook.unmoored.some((f) => f.id === g.id), words: firstLook.requestWords })
          else store.forget(g.id, { erase: true, actor: "user", allowedCopies: new Set([g.id]), during: askedAt.turn, within: firstLook.within?.get(g.id) ?? null })
          done.push({ id: g.id })
        }
      // where Memory handed what goes to a model, what the model said there is not read again: out of the index and the
      // summaries (199a 3, the 5.198 run)
      // and the erase's own replies since the request, which named it to the user (read now, inside the transaction)
      if (erasing && firstLook && done.length)
        store.markServed([...firstLook.served, ...servedIn([...firstLook.facts, ...firstLook.goes].map((f) => f.id), { outside: askedAt.turn, only: true })])
      // as many as reviewed, and as much to tell as an answer carries, or refused whole (rolled back)
      if (done.length > TAKEN_MAX) throw tooMany()
      // where what it tells was said, as it stands now: worked out here, in the transaction (260a 2)
      sources = sourcesOf(store, { done, besides: [...besides], stale, missing }, env.working)
      bounded({ done, besides: [...besides], sources })
      // what was done, by id, in the same transaction: a caller whose worker ended before it answered finds it (258a 1). No words:
      // each text by its fingerprint, told only if it is still the same when read (260a 3)
      store.forgetReceipt(stage, {
        done: done.map((d) => [d.id, store.textMark(d.text)]),
        stale,
        missing: missing.map((m) => m.id),
        besides: [...besides].map(([id, text]) => [id, store.textMark(text)]),
        dropping,
        sources,
        // whose it is: the process (and the Memory in it) that answers it; no other takes it while that one can (264a 1)
        owner: env.owner ?? null,
        // where its answer is to be found once Core holds it (inventoryReceipts)
        session: sessionID ?? null,
      })
      checkAdmission()
      }).immediate())
    } catch (error) {
      return { error: error?.code === "erase_not_plannable" ? unplannable(error) : error }
    } finally {
      store.askedAt = null
      store.eraseOp = null
      store.planStrict = false
      store.staging = null
    }
    return null
  })()
  if (forgetting?.error) throw forgetting.error
  if (changed) return reviewOf(changed, true)
  return { done, stale, missing, besides: [...besides], dropping, staged: stage, sources }

}
