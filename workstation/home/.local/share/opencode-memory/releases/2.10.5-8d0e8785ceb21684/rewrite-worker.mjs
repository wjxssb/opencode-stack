// The worker of rewrite.mjs: writes the file anew and empties its journal, on a connection of its own.
import { Database } from "bun:sqlite"
import { parentPort, workerData } from "node:worker_threads"
import { assertWritableInTest } from "./guard.mjs"
import { endRewriting } from "./rewriting.mjs"

let answer
try {
  assertWritableInTest(workerData.file, "memory database")
  const db = new Database(workerData.file)
  try {
    db.exec(`PRAGMA busy_timeout=${Number(workerData.busyMs) || 5000}; PRAGMA secure_delete=ON;`)
    db.run("VACUUM")
    // the journal emptied here too (it now holds the whole file); a reader on an old snapshot is waited for only briefly, and what
    // it keeps is left: the caller empties the journal again, and judges by that
    try {
      db.exec(`PRAGMA busy_timeout=${Number(workerData.journalMs) || 500};`)
      db.query("PRAGMA wal_checkpoint(TRUNCATE)").get()
    } catch {}
    answer = { ok: true }
  } finally {
    // said here too, where it ended: whoever asked for it may be closed by now
    try {
      if (workerData.word) endRewriting(db, workerData.word)
    } catch {}
    db.close()
  }
} catch (error) {
  answer = { ok: false, error: String(error?.message ?? error).slice(0, 200) }
}
parentPort.postMessage(answer)
