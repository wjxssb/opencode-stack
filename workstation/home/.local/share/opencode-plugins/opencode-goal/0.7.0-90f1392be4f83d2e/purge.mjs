// What the user had erased is taken out of the goal's own files too (W5). Core takes the raw words out of the transcript
// when the user runs `opencode session erase --apply`, then says which sessions (withdrawal.purged, the event
// session.content.purged). A goal's record repeats the conversation (its condition, milestones, findings): the statements
// that say the erased words again are replaced by Core's mark. A forget can be restored, so its words stay here and Core
// withholds them from the model; only an erase reaches the disk.
import fs from "node:fs"

/** The goal's own numbers (times, counts, budgets) are nobody's words: kept, whatever they are equal to. */
function withNumbers(before, after) {
  if (typeof before === "number") return before
  if (Array.isArray(before) && Array.isArray(after)) return after.map((v, i) => withNumbers(before[i], v))
  if (before && after && typeof before === "object" && typeof after === "object") return Object.fromEntries(Object.entries(after).map(([k, v]) => [k, withNumbers(before[k], v)]))
  return after
}

/** Rewrite one goal's record without the erased words. A record that changes meanwhile is read again. Returns whether it changed. */
export async function purgeState(withdrawal, sid, { read, write }) {
  for (let attempt = 0; attempt < 8; attempt++) {
    const state = read(sid)
    if (!state) return false
    const was = JSON.stringify(state)
    const [screened] = await withdrawal.screen(sid, [state], "erase")
    const next = withNumbers(state, screened)
    if (JSON.stringify(next) === was) return false
    if (JSON.stringify(read(sid)) !== was) continue
    write(sid, next)
    return true
  }
  throw new Error("the goal's record kept changing while erased words were taken out of it")
}

/** Lines of the log leave it; what is written to it meanwhile is kept. */
function dropLines(file, gone) {
  const now = fs.readFileSync(file, "utf8").split("\n").filter((line) => line && !gone(line))
  fs.writeFileSync(`${file}.purge`, now.length ? now.join("\n") + "\n" : "", { mode: 0o600 })
  fs.renameSync(`${file}.purge`, file)
}

/** A session the user deleted: its record and the log's lines about it go. Nothing of the conversation is left to keep a goal for. */
/** The sessions the logs name, read once. */
export function loggedSessions(files) {
  const named = new Set()
  for (const file of files)
    try {
      for (const m of fs.readFileSync(file, "utf8").matchAll(/ses_[0-9A-Za-z_-]+/g)) named.add(m[0])
    } catch {}
  return named
}

export function dropSession(sid, { record, logs }) {
  fs.rmSync(record, { force: true })
  for (const file of logs) {
    let text
    try {
      text = fs.readFileSync(file, "utf8")
    } catch {
      continue
    }
    if (text.includes(sid)) dropLines(file, (line) => line.includes(sid))
  }
}

/** The log's lines about the session that say them are dropped. */
export async function purgeLog(withdrawal, sid, files) {
  for (const file of files) {
    let lines
    try {
      lines = fs.readFileSync(file, "utf8").split("\n").filter(Boolean)
    } catch {
      continue
    }
    const mine = lines.flatMap((line, i) => (line.includes(sid) ? [{ line, i }] : []))
    if (!mine.length) continue
    const screened = await withdrawal.screen(sid, mine.map((m) => m.line), "erase")
    const gone = new Set(mine.filter((m, k) => screened[k] !== m.line).map((m) => m.line))
    if (!gone.size) continue
    dropLines(file, (line) => gone.has(line))
  }
}
