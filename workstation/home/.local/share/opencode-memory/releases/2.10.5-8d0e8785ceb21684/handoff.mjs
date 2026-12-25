// Core's hand-off protocol, for a process that is not Core (the MCP reader): one table in Core's database (model_handoff, made by
// Core's migration 20261216020215; core/src/session/model-handoff.ts is the other side, and the two must stay the same). What
// this process hands out of conversations (an answer to its client, a request to its reranker) is admitted in one immediate
// transaction, only while no withdrawal is being recorded by anyone and the caller's own check passes, and its row stands until
// it has gone; a withdrawal (Core's, or one Memory queues through Core's withdrawal.withdrawing) writes its row first and waits
// for every send admitted before it. So a withdrawal is recorded either before the check (which then refuses) or after the words
// have gone (132a 2, 3).
import { Database } from "bun:sqlite"
import { randomUUID } from "node:crypto"
import { existsSync, mkdirSync, readdirSync, realpathSync, renameSync, rmSync } from "node:fs"
import { join } from "node:path"

/**
 * Who holds a row: "v3:<token>", a process instance that holds a lock of its own beside the database for as long as it lives
 * (`<database>-handoff/<token>.lock`, an exclusive SQLite lock the system lets go of when the process ends, however it ends):
 * its row stands while that lock is held. No pid, host name or clock is asked (137a 4). Rows of the forms written before (by
 * candidates only: the table ships with v3, and every process of a candidate is stopped before go-live) hold nothing (138a 4). Core's model-handoff.ts and holder/lock.bun.ts read the same way.
 */
const TOKEN = randomUUID()
export const HOLDER = `v3:${TOKEN}`
const held = new Map()
const lockFile = (dir, token) => join(dir, `${token}.lock`)
// A holder's lock is taken on a file of a name of its own and only then given its holder's name (rename keeps the lock: it is the
// file's): a path `<token>.lock` that is not locked is a holder's that has ended, never one starting. A probe that finds it free
// takes it out of the directory while it holds it, so nothing it took for ended is one that began meanwhile (138a 1). As Core's
// holder/lock.bun.ts.
const clear = (at) => {
  let d
  try {
    d = new Database(at, { create: true })
    d.run("PRAGMA busy_timeout = 0")
    d.run("PRAGMA journal_mode = MEMORY")
    d.run("BEGIN EXCLUSIVE")
  } catch {
    d?.close()
    return false
  }
  rmSync(at, { force: true })
  d.run("ROLLBACK")
  d.close()
  return true
}
export const probeHolder = (dir, token) => {
  const at = lockFile(dir, token)
  if (!existsSync(at)) return "gone"
  return clear(at) ? "gone" : "alive"
}
export const holdHolder = (dir, token = TOKEN) => {
  if (held.has(`${dir}\0${token}`)) return
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  for (let tries = 0; ; tries++) {
    const starting = join(dir, `${token}.${randomUUID()}.starting`)
    const d = new Database(starting, { create: true })
    try {
      d.run("PRAGMA journal_mode = MEMORY")
      d.run("PRAGMA locking_mode = EXCLUSIVE")
      d.run("BEGIN EXCLUSIVE")
      renameSync(starting, lockFile(dir, token))
      held.set(`${dir}\0${token}`, d)
      break
    } catch (error) {
      d.close()
      rmSync(starting, { force: true })
      if (tries > 20) throw error
    }
  }
  for (const name of readdirSync(dir))
    if (name.endsWith(".lock") && name !== `${token}.lock`) probeHolder(dir, name.slice(0, -5))
    else if (name.endsWith(".starting")) clear(join(dir, name))
}

// A row stands while its process does: expiry is no end of an operation (133a 3). One database is one host's (Core's, on its
// disk): a row of another host, whose process cannot be asked, is never taken for gone; it holds until its own host takes it
// away (134a 3). A send of this process ends itself in time (past SEND_LIMIT_MS the process stops, so what it had not handed
// over never goes and its row is cleared as a gone process's).
export const SEND_LIMIT_MS = 30_000


const alive = (holder, dir) => {
  // A row of a form written before v3 was written by a candidate (the table ships in the same release as v3, whose go-live
  // stops every process of a candidate first): no process of it is alive, and it holds nothing (138a 4).
  if (!holder.startsWith("v3:")) return false
  const token = holder.slice(3)
  if (token === TOKEN) return true
  // a lock that cannot be asked is taken to be held: nothing goes while it might be
  return probeHolder(dir, token) !== "gone"
}

/** Refused at the hand-off: nothing was handed out. */
export const refusedHere = (message, code = "WITHDRAWN") => Object.assign(new Error(message), { code, fenced: true })

/**
 * `coreFile`: Core's database. send(check, go, {deadline}): `check()` (synchronous; throw to refuse) is asked inside the
 * transaction that admits the send; `go()` (what hands the words out; its promise ends when they have gone) runs with the send's
 * row standing. Admission waits for Core's write lock only until `deadline` (never holding this process's other work: each try
 * waits a few milliseconds, the rest asynchronously; 133a 4), then refuses (BUSY). A Core database without the table (an older
 * Core) admits nothing: what this process would hand out it cannot order with Core's withdrawals, and it fails closed.
 */
export function createHandOff(coreFile, { onStuck = () => process.exit(75) } = {}) {
  // by the file's real path, as Core finds it (model-handoff.ts lockDir)
  const dir = `${(() => {
    try {
      return realpathSync(coreFile)
    } catch {
      return coreFile
    }
  })()}-handoff`
  let db = null
  const open = () => {
    if (db) return db
    db = new Database(coreFile)
    db.run("PRAGMA busy_timeout = 20")
    // this process's lock is held before any row of it is written
    holdHolder(dir)
    return db
  }
  async function send(check, go, { deadline = Date.now() + 6000 } = {}) {
    const c = open()
    let id = null
    const late = () => refusedHere("the call's time is up (Core's database was busy, or the answer took it all): nothing was handed out; ask again", "BUSY")
    const admit = c.transaction(() => {
      const now = Date.now()
      // the bound holds to the moment of admission, however the lock was had (134a 4)
      if (now >= deadline) throw late()
      let rows
      try {
        rows = c.query("SELECT id, kind, holder, time_created FROM model_handoff").all()
      } catch (error) {
        if (/no such table/i.test(String(error?.message))) throw refusedHere("Core keeps no record of hand-offs (an older Core): nothing is handed out")
        throw error
      }
      const dead = rows.filter((r) => !alive(r.holder, dir))
      for (const r of dead) c.query("DELETE FROM model_handoff WHERE id = ?").run(r.id)
      if (rows.some((r) => !dead.includes(r) && r.kind === "withdraw")) throw refusedHere("a withdrawal is being recorded: nothing is handed out now")
      check()
      id = randomUUID()
      c.query("INSERT INTO model_handoff (id, kind, holder, time_created, time_expires) VALUES (?, 'send', ?, ?, ?)").run(id, HOLDER, now, now + SEND_LIMIT_MS)
    })
    for (;;) {
      if (Date.now() >= deadline) throw late()
      try {
        admit.immediate()
        break
      } catch (error) {
        if (error?.code !== "SQLITE_BUSY" && !/database is locked|busy/i.test(String(error?.message))) throw error
        if (Date.now() >= deadline) throw refusedHere("Core's database is busy: nothing was handed out; ask again", "BUSY")
        await new Promise((r) => setTimeout(r, Math.max(0, Math.min(10, deadline - Date.now()))))
      }
    }
    // the hand-off ends in time, or this process does: its row stays until what it began has stopped (133a 3)
    const stuck = setTimeout(onStuck, SEND_LIMIT_MS)
    try {
      return await go()
    } finally {
      clearTimeout(stuck)
      // the row is taken away, waiting for the lock as long as it takes a little at a time; a process that cannot stops, which
      // takes it away too (a gone process's row holds nothing)
      for (let tries = 0; ; tries++)
        try {
          c.query("DELETE FROM model_handoff WHERE id = ?").run(id)
          break
        } catch (error) {
          if (tries > 1000) onStuck()
          await new Promise((r) => setTimeout(r, 10))
        }
    }
  }
  return { send, close: () => db?.close() }
}
