// Memory's file written anew away from the thread that serves requests (2026-12-14 review: at the first start on a large file the
// rewrite held the whole process, requests and their timers with it, for 4 ms per MB). A worker thread with a connection of its
// own does it, and empties the journal after; the caller waits for it with the event loop free, and keeps everyone out meanwhile
// (ready.mjs shut). Its answer: { ok: true } when the file is written anew; { ok: false } when it is not: another program kept it
// from it, or no worker could be had (`none`). Either way it is tried again later, and until then nobody is let in: a large file is
// never written anew on the thread that serves requests (12-14 review 20).
import { Worker } from "node:worker_threads"
import { fileURLToPath } from "node:url"

export function rewriteApart(file, { busyMs = 5000, journalMs = 500, word = null } = {}) {
  return new Promise((done) => {
    const none = (error) => done({ ok: false, none: true, error: String(error?.message ?? error ?? "the worker ended without an answer").slice(0, 200) })
    try {
      const worker = new Worker(fileURLToPath(new URL("./rewrite-worker.mjs", import.meta.url)), { workerData: { file, busyMs, journalMs, word } })
      worker.once("message", done)
      worker.once("error", none)
      // its answer may come a moment after its end
      worker.once("exit", () => setTimeout(none, 200))
    } catch (error) {
      none(error)
    }
  })
}
