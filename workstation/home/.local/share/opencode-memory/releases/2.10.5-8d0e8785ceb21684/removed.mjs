// Where Core's database stands in what was removed from it (Core: database/removal.ts): a new word with every deleted session and
// every erase carried out, written by the transaction that removes them. Memory's file is a copy of what sessions said, read by
// every OpenCode that has it open and by read-only MCP servers; none of them needs to be told of a deletion by another, and no
// order between them has to hold, because each compares with Core itself:
//
// - Who hands Memory's words over does so only while the word stands under which the file was brought up to date (ready.mjs, and
//   store.mjs readLease for who only reads).
// - Who writes into Memory what it read of sessions, after a wait (a model read them, a tool call is under way), writes it only
//   while the word stands under which it read them (`under`): otherwise something of it may have been removed since, and the
//   write would put it back into a file that was already cleared of it.
//
// A piece of work that carries what it read under another word is simply given up and done again later from what is there then:
// what it was told along the way (facts of other conversations) may be what was removed, not only its own source.
//
// The second holds between programs because the word is looked at while the write lock of Memory's file is held: a removal after that
// look is taken out by a catch-up that has to wait for this lock, and one before it is seen (12-14 review 23).
import { Database } from "bun:sqlite"
import { AsyncLocalStorage } from "node:async_hooks"
import { realpathSync, statSync } from "node:fs"

const KEY = "removals"

/**
 * Reads the word from Core's database, fresh each time; "" when nothing was removed yet. Throws when it cannot be read.
 *
 * `level`: for who answers also while no OpenCode runs (mcp.mjs). A database put back from a backup has the word it had then, and so
 * perhaps has Memory's file, while the record beside the database (Core: session/ledger.ts) knows of deletions since. Core takes
 * them over when it starts; until it has, its word says nothing, and this throws. Taken over means: the database's position names
 * this record, its last line, and that line's chain, and lists nothing still to do. A record shorter than the position, another
 * record in its place, or lines after it, are not.
 */
export function createRemoved(file, { level = false } = {}) {
  let db = null, query = null, of = null
  /** `known`: the database has a table in which it says how much of the record it has. */
  const caughtUp = (known) => {
    if (!level) return
    const real = realpathSync(file), at = `${real}.withdrawn.db`
    const behind = () => new Error("Core's database has not taken over yet what the record beside it knows of deletions")
    // an earlier candidate's record that Core has not taken over yet (Codex round 31)
    if (statSync(`${real}.withdrawn.jsonl`, { throwIfNoEntry: false })) throw behind()
    const row = known && db.query("SELECT value FROM kv WHERE key = 'withdrawal-ledger'").get()
    const has = row && JSON.parse(row.value)
    // a withdrawal whose change is not done (Core: ledger.ts, withdrawing): its words may be in the database still
    if (known && db.query("SELECT 1 FROM kv WHERE key >= 'withdrawal-pending/' AND key < 'withdrawal-pending0' LIMIT 1").get()) throw behind()
    if (!statSync(at, { throwIfNoEntry: false })?.size) {
      // none, and none ever: nothing is known beside what the database itself says; one it was in and is not there (being put
      // back, moved away): what it knew is not known (Codex round 31)
      if (has?.record) throw behind()
      return
    }
    if (!has || typeof has.record !== "string" || has.remove?.length || has.adopt?.length) throw behind()
    const record = new Database(at, { readonly: true })
    try {
      record.run("PRAGMA busy_timeout = 50")
      const id = record.query("SELECT value FROM meta WHERE key = 'id'").get()?.value
      const end = record.query("SELECT seq, chain FROM line ORDER BY seq DESC LIMIT 1").get() ?? { seq: 0, chain: "" }
      if (id !== has.record || end.seq !== has.seq || end.chain !== has.chain) throw behind()
    } catch (error) {
      throw /taken over/.test(String(error?.message)) ? error : behind()
    } finally {
      record.close()
    }
  }
  const close = () => {
    db?.close()
    db = query = null
  }
  const removed = () => {
    // a database put back from a copy is another file under the same name
    const at = statSync(file, { throwIfNoEntry: false })
    if (!at) return (close(), "") // no Core has been here: there is nothing it could have removed
    if (db && of !== at.ino) close()
    if (!db) {
      db = new Database(file, { readonly: true })
      db.run("PRAGMA busy_timeout = 50")
      of = at.ino
    }
    try {
      query ??= db.query("SELECT value FROM kv WHERE key = ?")
    } catch (error) {
      if (/no such table/.test(String(error?.message))) return (caughtUp(false), "") // no build that removes words has had this database
      throw error
    }
    const row = query.get(KEY)
    caughtUp(true)
    return row ? String(JSON.parse(row.value)) : ""
  }
  removed.close = close
  return removed
}

const flow = new AsyncLocalStorage()

/** Thrown into a flow of work whose source was removed, at its next write. What it wrote before is taken out like anything else. */
const gone = () => Object.assign(new Error("what this was read from was deleted or erased meanwhile: it is not written"), { code: "SOURCE_REMOVED" })
export const sourceRemoved = (error) => error?.code === "SOURCE_REMOVED"

/** `fn` and everything it waits for may write to Memory's file only while Core's word is `word`: the one it read its sessions under. */
export const under = (removed, word, fn, { until = null } = {}) =>
  flow.run({ ask: () => { if (removed() !== word) throw gone() }, until }, fn)
/**
 * `fn` and what it starts writes whatever the word is: what takes things out, and work that many wait for and one of them began.
 * `until` (here and in `under`): when whoever waits for the flow stops waiting. No write of it waits for another program longer.
 */
export const freely = (fn, { until = null } = {}) => flow.run(until == null ? null : { ask: null, until }, fn)
/** `fn` goes on after whoever waits has stopped: asked as the flow it is begun in, with no end to its patience. */
export const unhurried = (fn) => {
  const of = flow.getStore()
  return of?.until == null ? fn() : flow.run(of.ask ? { ask: of.ask, until: null } : null, fn)
}

/**
 * Waiting for another program's lock holds this whole process: everyone's request waits with it, whoever's work it is. So such a
 * wait ends by the time the first of those who wait for an answer stops waiting, not only by the writer's own (12-14 review 24: a
 * request came to a piece of work begun before it, with no end to its patience, and was held past its three seconds).
 */
const waiters = new Set()
/** `fn`, waited for by someone until `until`. */
export async function awaited(until, fn) {
  const one = { until }
  waiters.add(one)
  // at its end, and not before this process has come round to it: while it is held they are held still, and nothing waits at all
  const timer = setTimeout(() => waiters.delete(one), Math.max(0, until - Date.now()))
  try {
    return await fn()
  } finally {
    clearTimeout(timer)
    waiters.delete(one)
  }
}
/** When the first of them stops waiting. */
const soonest = () => Math.min(Infinity, ...[...waiters].map((w) => w.until))

/** What waits for the file's lock without writing a row. */
const WAITS = /^\s*(?:VACUUM\b|PRAGMA\s+wal_checkpoint\b|BEGIN\s+(?:IMMEDIATE|EXCLUSIVE)\b)/i
const WRITES = /^\s*(?:INSERT|UPDATE|DELETE|REPLACE)\b|^\s*WITH\b[\s\S]*\b(?:INSERT|UPDATE|DELETE|REPLACE)\b/i

/**
 * Memory's own connection, every write of which asks the flow it is made in (`under`). Here, so that no writer can be left out: a
 * new one is asked too.
 */
export class GuardedDatabase extends Database {
  #own = new WeakSet()
  /** How long a write waits for another program's (store.mjs patience). */
  patient = 0
  /** `run` takes the lock: it waits for that no longer than its flow has time, nor than anyone who waits for this process. */
  #hurried(run) {
    const until = flow.getStore()?.until ?? Infinity
    const left = Math.max(0, Math.min(this.patient, until - Date.now(), soonest() - Date.now()))
    if (left === this.patient || this.inTransaction) return run()
    super.run(`PRAGMA busy_timeout = ${Math.floor(left)}`)
    try {
      return run()
    } finally {
      super.run(`PRAGMA busy_timeout = ${this.patient}`)
    }
  }
  #write(run) {
    const ask = flow.getStore()?.ask
    if (!ask) return this.#hurried(run)
    // in a transaction the lock is held once the write is made
    if (this.inTransaction) {
      const out = run()
      ask()
      return out
    }
    return this.#hurried(() => super.transaction(() => (ask(), run())).immediate())
  }
  prepare(sql, ...rest) {
    return this.#asked(sql, super.prepare(sql, ...rest))
  }
  query(sql) {
    return this.#asked(sql, super.query(sql))
  }
  #asked(sql, statement) {
    const waits = WAITS.test(sql)
    if ((!waits && !WRITES.test(sql)) || this.#own.has(statement)) return statement
    const write = waits ? (fn) => this.#hurried(fn) : (fn) => this.#write(fn)
    for (const name of ["run", "get", "all", "values"]) {
      const made = statement[name].bind(statement)
      Object.defineProperty(statement, name, { configurable: true, value: (...args) => write(() => made(...args)) })
    }
    this.#own.add(statement)
    return statement
  }
  run(sql, ...rest) {
    if (WAITS.test(sql)) return this.#hurried(() => super.run(sql, ...rest))
    return WRITES.test(sql) ? this.#write(() => super.run(sql, ...rest)) : super.run(sql, ...rest)
  }
  exec(sql, ...rest) {
    return this.run(sql, ...rest)
  }
  transaction(fn) {
    const made = super.transaction(fn)
    const asked = super.transaction((...args) => {
      flow.getStore().ask()
      return fn(...args)
    })
    const db = this, hurried = (run) => this.#hurried(run)
    // the lock before the look; inside another transaction it is held, or the look was made when that one began
    const through = (kind) => function (...args) {
      const guarded = flow.getStore()?.ask && !db.inTransaction
      return hurried(() => (guarded ? asked.immediate : kind).apply(this, args))
    }
    return Object.assign(through(made), { deferred: through(made.deferred), immediate: through(made.immediate), exclusive: through(made.exclusive) })
  }
}
