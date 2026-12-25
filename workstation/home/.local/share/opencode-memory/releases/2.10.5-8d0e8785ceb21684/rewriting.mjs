// Who is writing Memory's file anew at this moment, said in the file itself (table `meta`, one row for each: `rewriting:<word>`).
//
// Nobody hands Memory's words over while the file waits to be written anew (`rewrite_due`, store.mjs) or is being. The first is one
// note: whichever rewrite began after it makes good for it, whoever makes it. The second is each rewriter's own, and only its own
// end takes it back: a program that had said it would begin, was held up, and came to it after another program's rewrite had
// begun and ended, wrote the file with nothing to say so (12-14 review 25: one note served for both).
//
// A rewriter that was stopped writes nothing any more: a row counts while the process that wrote it lives.
import { readFileSync } from "node:fs"

const PREFIX = "rewriting:"
const ROWS = `SELECT key, value FROM meta WHERE key >= '${PREFIX}' AND key < 'rewriting;'`

/** When that process began, so that another one under its number is not taken for it; "" where the system does not say. */
const began = (pid) => {
  try {
    const stat = readFileSync(`/proc/${pid}/stat`, "utf8")
    return stat.slice(stat.lastIndexOf(")") + 2).split(" ")[19] ?? ""
  } catch {
    return ""
  }
}
const ME = `${process.pid}:${began(process.pid)}`
const lives = (owner) => {
  if (owner === ME) return true
  const [pid, start] = String(owner).split(":")
  try {
    process.kill(Number(pid), 0)
  } catch (error) {
    if (error?.code !== "EPERM") return false
  }
  return began(pid) === start
}

/** Whether anyone is. */
export const rewriting = (db) => db.query(ROWS).all().some((row) => lives(row.value))
/** Before a rewrite, under the word it is known by; with it go the rows of those that were stopped. */
export function beginRewriting(db, word) {
  for (const row of db.query(ROWS).all()) if (!lives(row.value)) db.query("DELETE FROM meta WHERE key = ?").run(row.key)
  db.query("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value").run(PREFIX + word, ME)
}
/** After it, however it ended: the file is another one now for whoever read it before (store.mjs standing). In one transaction. */
export const endRewriting = (db, word) =>
  db.transaction(() => {
    if (!db.query("DELETE FROM meta WHERE key = ?").run(PREFIX + word).changes) return
    db.query("INSERT INTO meta(key, value) VALUES ('rewritten', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value").run(word)
  }).immediate()
