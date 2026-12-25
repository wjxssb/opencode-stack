// The worker of erase-apart.mjs: memory_forget's work on Memory's file (forget-plan.mjs runForget), on connections of its own to
// Memory's file and to Core's (readonly), away from the thread that serves requests (257a 1). One job at a time, as sent.
import { Database } from "bun:sqlite"
import { parentPort, workerData } from "node:worker_threads"
import { open } from "./store.mjs"
import { readerFor } from "./access.mjs"
import { coreReaders, inventoryReceipts, recoverForget, resolveWorking, runForget } from "./forget-plan.mjs"
import { findEarlier, holdersView } from "./withdraw.mjs"
import { writeCards } from "./profile.mjs"

let store = null
let core = null
let later = false
// Core's file, opened when first read and again after any failure (as server.mjs opens its own; 244a 3)
const coreDB = () => {
  if (!workerData.opencodeDB) return null
  return (core ??= new Database(workerData.opencodeDB, { readonly: true }))
}

const setUp = async () => {
  if (store) return store
  // as the request thread opens it: the same tables, triggers and key. A write here waits for another connection's as long as it
  // takes (nobody waits on this thread but the erase itself)
  store = open(workerData.file, { busyMs: workerData.busyMs ?? 30_000, patientMs: workerData.busyMs ?? 30_000 })
  // every withdrawal for Core is staged here (forget-plan.mjs), never queued outside Core's withdrawal order
  store.requireOrdered = true
  store.later = () => void (later = true)
  if (workerData.opencodeDB) {
    store.userTurnNow = (id) => coreDB().query("SELECT MAX(seq) AS seq FROM session_message WHERE session_id = ? AND type = 'user'").get(id)?.seq ?? null
    store.sessionFolder = (id) => coreDB().query("SELECT directory FROM session_v2 WHERE id = ?").get(id)?.directory ?? null
    // both of Core's readers on the one handle, made when first read and made again after any failure of either: a failure is
    // the job's (refused, nothing written), never the worker's from then on (261a 3)
    const { saidIn, copiesIn } = await import("./withdraw.mjs")
    let read = null, copies = null
    const reset = () => {
      read = null
      copies = null
      try { core?.close() } catch {}
      core = null
    }
    const reading = (fn) => {
      try { return fn() } catch (error) { reset(); throw error }
    }
    store.coreSaid = (session, seq) => reading(() => (read ??= saidIn(coreDB()))(session, seq))
    store.forkCopies = (session, seq) => reading(() => (copies ??= copiesIn(coreDB(), (s, q) => store.heardOf(s, q)))(session, seq))
    await coreReaders(store, () => coreDB())
  }
  return store
}

// what crosses back: a refusal with its code, or an error by its message
const failed = (error) => ({ error: { message: String(error?.message ?? error), metadata: error?.metadata ?? null, code: error?.code ?? null } })

// the cards written anew, as engine.mjs refreshCards writes them: true, or why not (the forget stands either way)
const writeCardsNow = (s, cards) => {
  try {
    s.immediateTx(() => {
      s.set("cards_allow_special", JSON.stringify(cards.allowSpecial ?? []))
      writeCards(s, cards.dir, { allowSpecial: cards.allowSpecial ?? [], habits: s.get("habits_line") })
    })
    return true
  } catch (error) {
    return String(error?.message ?? error).slice(0, 200)
  }
}

parentPort.on("message", async (job) => {
  later = false
  let answer
  try {
    const s = await setUp()
    if (job.kind === "inventory") {
      // test runs only: held this long first, as a slow stock-taking at a start (266a 4)
      if (job.pauseMs && workerData.test) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, job.pauseMs)
      // forgets' receipts: retired where Core holds their answer, told where their Memory has gone (265a)
      answer = { inventory: inventoryReceipts(s, (() => { try { return coreDB() } catch { return null } })()) }
    } else if (job.kind === "earlier") {
      // the start's recovery worked out here, left in the store's rows (272a 4)
      answer = { earlier: findEarlier(s, coreDB()) }
    } else if (job.kind === "attach") {
      // a held erase's holders found and noted here, from every one noted before: none of it on the request thread (274a 2)
      const roots = [job.session, ...s.heldHoldersOf(job.n, { all: true })]
      const view = holdersView(coreDB(), roots)
      s.noteHeldHolders(job.n, view[0], view[1])
      answer = { attached: view[0].length + view[1].length }
    } else if (job.kind === "holders") {
      // who holds a held erase's words: a read of all of Core's messages, here, never on the thread that serves requests (271a 2)
      answer = { views: (job.roots ?? []).map((roots) => holdersView(coreDB(), roots)) }
    } else if (job.kind === "cards") {
      // the cards alone: written again after they could not be (263a 1)
      answer = { cards: job.cards?.dir ? writeCardsNow(s, job.cards) : true }
    } else if (job.kind === "recover") {
      // a forget whose worker ended before it answered: what its receipt says it wrote (263a 2)
      const out = recoverForget(s, job.op, job.erasing)
      answer = { recovered: out }
      if (out?.done?.length && job.cards?.dir) answer.cards = writeCardsNow(s, job.cards)
    } else {
      // test runs only: the work held this long first, to show the thread that serves requests is not
      if (job.holdMs && workerData.test) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, job.holdMs)
      const reader = readerFor(s, { ...job.reader, core: (() => { try { return coreDB() } catch { return null } })() })
      // the recent statements named, read from Core here (263a 2)
      const working = (() => { try { return resolveWorking(coreDB(), s, job.workingRefs) } catch { return new Map() } })()
      const out = runForget({ store: s, reader, input: job.input, sessionID: job.sessionID, working, askedAt: job.askedAt, reviewed: job.reviewed, op: job.op, owner: job.owner ?? null, core: () => coreDB() })
      answer = { ...out, later }
      // test runs only: the worker ends after the forget was written, or the review made, before it answers (258a 1, 259a 2)
      if (job.endAfter && workerData.test && (out.done || out.review)) process.exit(1)
      // the cards, written anew here once the forget is: the request thread does not (262a 2). A failure is said, the forget stands
      if (out.done?.length && job.cards?.dir) answer.cards = writeCardsNow(s, job.cards)
      // test runs only: the worker is held after it wrote, before it answers (263a 3)
      if (job.holdAfterMs && workerData.test && out.done) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, job.holdAfterMs)
    }
  } catch (error) {
    answer = failed(error)
  }
  parentPort.postMessage({ id: job.id, ...answer })
})
