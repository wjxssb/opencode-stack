// memory_forget's work on Memory's file away from the thread that serves requests (257a 1: a review or a confirmation worked out
// there held every request of the process, Core's own too, for as long as it took). A worker thread with connections of its own
// to Memory's file and to Core's (erase-worker.mjs) runs forget-plan.mjs, one job at a time; the caller waits with the event loop
// free. What a forget queues for Core it stages in its own transaction; the caller publishes it as Core records a withdrawal
// (store.publishStaged). A worker that ends answers each job it held with `lost`: whether its transaction was written is read from
// the forget's receipt (store.forgetReceiptOf; 258a 1), by the caller. A new worker is made for the next job.
import { Worker } from "node:worker_threads"
import { fileURLToPath } from "node:url"

export function createEraseApart({ file, opencodeDB = null, test = false, holdMs = 0, busyMs = 30_000 }) {
  // the worker now, and the jobs each worker holds: a worker's end answers its own jobs only (258a 1)
  let worker = null, closed = false, stopping = null
  let next = 0
  const held = new WeakMap()
  let line = Promise.resolve()
  // the worker has ended: whether its forget was written is not known here; the caller reads its receipt (store.forgetReceiptOf)
  const lost = (jobs, error) => {
    const message = `the forget's worker ended before it answered (${String(error?.message ?? error ?? "it stopped").slice(0, 200)})`
    for (const done of jobs.values()) done({ lost: true, error: { message, metadata: { failure: { kind: "refused_policy", code: "erase_not_plannable" } }, code: "worker_lost" } })
    jobs.clear()
  }
  const start = () => {
    const w = new Worker(fileURLToPath(new URL("./erase-worker.mjs", import.meta.url)), { workerData: { file, opencodeDB, test, busyMs } })
    const jobs = new Map()
    held.set(w, jobs)
    let failure = null
    w.on("message", (m) => {
      const done = jobs.get(m?.id)
      if (!done) return
      jobs.delete(m.id)
      const { id, ...answer } = m
      done(answer)
    })
    // an error ends the worker: its jobs are answered once it has (its thread gone, nothing of it can still be written)
    w.on("error", (error) => {
      failure = error
      if (worker === w) worker = null
    })
    w.on("exit", () => {
      if (worker === w) worker = null
      lost(jobs, failure)
    })
    // it keeps no process alive by itself: whoever waits for an answer does
    w.unref?.()
    return w
  }
  /** One job (forget-plan.mjs runForget's env, without store, reader or Core: those are the worker's): its answer. */
  const run = (job) => {
    const mine = line.then(
      () =>
        new Promise((done) => {
          // A queued job may get its turn only after the old worker exits.
          // Once the host is closing, that must not create a new DB writer.
          if (closed) return lost(new Map([[0, done]]), "host stopped")
          try {
            worker ??= start()
            const id = ++next
            held.get(worker).set(id, done)
            worker.postMessage({ ...job, id, holdMs: test ? holdMs : 0 })
          } catch (error) {
            // never sent: nothing of it was written
            done({ error: { message: `the forget could not be worked out (${String(error?.message ?? error).slice(0, 200)}); nothing was changed`, metadata: { failure: { kind: "refused_policy", code: "erase_not_plannable" } }, code: "erase_not_plannable" } })
          }
        }),
    )
    line = mine.catch(() => {})
    return mine
  }
  const close = ({ permanent = false } = {}) => {
    if (permanent) closed = true
    const w = worker
    worker = null
    if (w) stopping = Promise.resolve(w.terminate())
    return closed ? Promise.all([stopping, line]) : stopping
  }
  return { run, close }
}
