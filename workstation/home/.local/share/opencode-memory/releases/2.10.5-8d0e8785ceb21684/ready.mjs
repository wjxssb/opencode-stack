import { awaited, freely, sourceRemoved, under } from "./removed.mjs"

// Whether Memory may be read yet. What was deleted or taken back while it was off, or since the copy its file was put back from,
// is still in the file when it starts: until that is out, nothing of Memory's goes into a request, an answer of its tools, a note or a model's work of its own (2026-12-13 review: the
// first request was held back and memory_query was not). One gate for all of them: every tool and tool hook is registered
// through `behind`, the rest asks `ready` itself. Nobody waits for it longer than `waitMs`, and only once for one try: a Core
// that does not answer costs the user's turns Memory, never the turns.
export const WAIT_MS = 3000
export const RETRY_MS = 15_000
/** A try that has not ended by then is taken for lost, and another begins. */
export const GIVE_UP_MS = 120_000

/** Another program had Memory's file (or it was being written anew): what failed is tried again when it is free. */
export const fileBusy = (error) => /SQLITE_BUSY|database is locked/i.test(`${error?.code ?? ""} ${error?.message ?? error}`)

/**
 * For work that reads the file in long runs: to be awaited between its pieces, it lets timers and requests in once it has had the
 * process for `ms`. Without that nobody's bounded wait ends before the work does (12-13 review).
 */
export function breather(ms = 20) {
  let last = performance.now()
  return async () => {
    if (performance.now() - last < ms) return
    await new Promise((done) => setTimeout(done, 0))
    last = performance.now()
  }
}

const vain = new WeakSet()
/** What `p` gives, or `late` after `ms`; whoever comes after one who waited for this very promise in vain does not wait again. */
export async function within(p, ms, late = undefined) {
  if (vain.has(p)) return late
  let timer
  const none = Symbol()
  const got = await Promise.race([p, new Promise((done) => { timer = setTimeout(() => done(none), ms) })])
  clearTimeout(timer)
  if (got !== none) return got
  vain.add(p)
  return late
}

/**
 * `run`: takes out what was deleted, true when it is out. It is set by whoever has the host at hand; the last one set is used.
 *
 * What the gate lets out, it lets out on a lease (`enter`): whoever reads Memory for someone asks at the moment it hands the words
 * over whether the lease still holds (`live`), and hands nothing over when it does not. JavaScript runs one thing at a time, so a
 * `shut` is either before that moment or after it; a request let in before a shut cannot hand over what it reads after it
 * (12-14 review 21).
 *
 * `removed`: the word at which Core's database stands in what was removed from it (removed.mjs), read anew each time it is asked.
 * The removal itself changes it, whoever makes it and whoever is told. A gate that finds it changed shuts, and opens when its own
 * catch-up has ended well under one unchanged word; when it cannot be read, nobody is let in. `turned(open, word)`: told of every
 * change.
 *
 * `standing`: which writing of Memory's file is read (store.mjs): null while that is to be written anew, by whichever program. The
 * gate is shut as long, and what was read of an earlier writing is not handed over.
 */
export function createReady({ waitMs = WAIT_MS, retryMs = RETRY_MS, giveUpMs = GIVE_UP_MS, removed = null, standing = null, turned = null } = {}) {
  let open = false, run = null, stopped = false, timer = null
  let pending = null // the try under way
  // every shut makes the tries from before count no more: what they took out is not what has to be out now
  let epoch = 0
  let word = null // Core's word under which this gate was opened

  const said = () => {
    try {
      return removed ? removed() : ""
    } catch {
      return null // it cannot be read just now: as if it had said something else
    }
  }
  const file = () => {
    try {
      return standing ? standing() : ""
    } catch {
      return null
    }
  }
  const again = (ms) => {
    clearTimeout(timer)
    timer = setTimeout(() => { if (!open && !stopped) attempt() }, ms)
    timer.unref?.()
  }
  const attempt = () => {
    const of = epoch, at = said()
    // whoever's flow of work found the gate to be shut, the catch-up is not part of it (removed.mjs `under`)
    const mine = freely(() => Promise.resolve().then(() => run())).then((ok) => ok === true, () => false).then((ok) => {
      // a try that was given up and ends well after all has taken them out: that counts. One that began before a shut, or under
      // another word than stands now, does not: another begins at once
      const holds = ok && of === epoch && at !== null && said() === at && file() !== null
      if (holds && !open) {
        open = true
        word = at
        turned?.(true, at)
      }
      if (pending === mine) {
        pending = null
        if (!open) again(ok && at !== null ? 0 : retryMs)
      }
      return holds
    })
    pending = mine
    again(giveUpMs)
    return mine
  }
  const shut = () => {
    if (!run || stopped) return
    epoch++
    if (!open) return // the try under way counts no more, and another follows it
    open = false
    turned?.(false)
    attempt()
  }
  /** Shut when something was removed from Core's database since it opened, or Memory's file is to be written anew. */
  const heard = () => {
    if (open && ((removed && said() !== word) || file() === null)) shut()
    return open
  }

  // one wait, whatever it is waiting for: the start, or what `shut` began
  const ready = async () => {
    if (heard()) return true
    if (!run || stopped) return false
    await awaited(Date.now() + waitMs, () => within(pending ?? attempt(), waitMs))
    return heard()
  }

  return {
    ready,
    /** As `ready`, giving the lease to hand Memory's words over under, or null. */
    async enter() {
      if (!(await ready())) return null
      const mine = epoch, at = word, of = file()
      return {
        get live() { return heard() && epoch === mine && of !== null && file() === of && !stopped },
        /** `fn`, writing to Memory's file only while nothing was removed from Core's database since the lease was given. */
        within: (fn, how) => (removed ? under(removed, at, fn, how) : fn()),
      }
    },
    /** Whether it is open now, without waiting. */
    get open() { return heard() },
    /** Core's word it is open under, or null. */
    get word() { return heard() ? word : null },
    /** Begin, with this host's way to take them out; a gate that is open stays open. */
    begin(fn) {
      run = fn
      return open ? Promise.resolve(true) : (pending ?? attempt())
    },
    /**
     * Shut, until `run` has ended well once more from here on: this program can write nothing to Memory's file while that is
     * written anew on another thread, or something that was to be taken out of it could not be. Nothing let in before hands
     * anything over after; nobody waits for it longer than for a start.
     */
    shut,
    stop() { stopped = true; clearTimeout(timer) },
  }
}

const receipts = new WeakMap()
const onHandover = new WeakMap()
export const beforeHandover = (answer, fn) => onHandover.set(answer, fn)
const narrowedReceipt = (out) => {
  const safe = receiptOf(out)
  if (!safe || safe.output?.review_not_handed || !Array.isArray(safe.output?.forgotten)) return safe
  const output = { forgotten_count: safe.output.forgotten.length, access_changed: true,
    note: "Read access changed. Only the number of completed withdrawals is available. Do not retry the write." }
  return { title: safe.title, metadata: safe.metadata, output, content: JSON.stringify(output) }
}
/**
 * `out`, what a tool that changes Memory answers, with what it may say of the change in any case: what was done, without a word out
 * of Memory. The change stands whether or not the file is written anew for it or something is removed elsewhere meanwhile; who
 * asked for it is not told that nothing happened.
 */
export const receipt = (out, told) => (receipts.set(out, told), out)
/** What `out` says if the lease is gone (receipt), or undefined. */
export const receiptOf = (out) => (out && typeof out === "object" ? receipts.get(out) : undefined)
/**
 * An error that is told whether or not the lease is still live: it says, without a word of Memory, what may have been written
 * (server.mjs memory_forget: erase_outcome_unknown; 264a 2). Not replaced by "Memory is not ready".
 */
export const told = (error) => Object.assign(error, { toldAnyway: true })

const closed = () =>
  Object.assign(new Error("Memory is not ready: it is still taking what was deleted or taken back out of its file, and gives nothing until then. Go on without it; try again later if it matters."), {
    metadata: { failure: { kind: "unavailable", code: "memory_not_ready" } },
  })

/**
 * The host's tool domain, with every tool and hook registered through it behind the gate: let in on a lease, and what it would
 * hand over is handed over only while the lease holds. A tool hands over by what it returns or throws. A hook hands over by
 * putting something in the place of one of the event's own properties (never by changing what they hold), or by throwing: when
 * the lease is gone by its end, the event is as it was and nothing is thrown. A hook gets the lease as its second argument, for what it
 * keeps for a later one.
 */
/**
 * An argument a tool does not define is refused before anything is done, its own names said: one passed under another name is
 * not taken as left out (the 5.207 run: an erase's review token passed as "review_token", not "confirm", started a new erase
 * request in the turn where the user said again what stays, and that turn went with the erase). Every tool, by its schema.
 */
export function unknownArguments(def, input) {
  const schema = def?.input
  if (!schema || schema.additionalProperties !== false || !schema.properties || !input || typeof input !== "object") return null
  const names = Object.keys(schema.properties)
  const extra = Object.keys(input).filter((k) => !Object.hasOwn(schema.properties, k))
  if (!extra.length) return null
  return Object.assign(new Error(`Nothing was done: ${def.name} has no argument ${extra.map((k) => JSON.stringify(k)).join(", ")}. Its arguments are ${names.join(", ")}.`), {
    metadata: { failure: { kind: "invalid_arguments", code: "invalid_arguments" } },
  })
}

export function behind(tool, gate, isolated = null, scope = (_id, run) => run()) {
  return {
    transform: (fn) => tool.transform((editor) => fn(Object.assign(Object.create(editor), {
      add: (def) => editor.add({ ...def, execute: async (...args) => {
        const wrong = unknownArguments(def, args[0])
        if (wrong) throw wrong
        const lease = await gate.enter()
        if (!lease) throw closed()
        // A read may have waited on the ranker while Core narrowed this session.
        // Suppress its return *or error*, without retrying a side effect or altering a receipt.
        const id = args[1]?.sessionID
        const limited = isolated && await isolated(id, args[1])
        const forgetting = def.name === "memory_forget"
        const recheck = isolated && (def.options?.readOnly || forgetting) && !limited
        const changed = () => Object.assign(new Error("Read access changed during the request. No memory result was returned."), {
          metadata: { failure: { kind: "refused_policy", code: "memory_access_changed" } },
        })
        try {
          const out = await lease.within(() => scope(limited ? id : null, () => def.execute(...args)))
          if (recheck && await isolated(id, args[1])) {
            if (receipts.has(out)) return narrowedReceipt(out)
            throw changed()
          }
          if (!limited && lease.live) onHandover.get(out)?.()
          if (lease.live) return out
          if (receipts.has(out)) return receipts.get(out)
        } catch (error) {
          // another program has the file for longer than a request may wait: said as what it is, to be tried again
          if (recheck && await isolated(id, args[1])) throw changed()
          if (error?.toldAnyway === true) throw error
          if (lease.live && !fileBusy(error) && !sourceRemoved(error)) throw error
        }
        throw closed()
      } }),
    }))),
    hook: (name, fn) => tool.hook(name, async (event) => {
      const lease = await gate.enter()
      if (!lease) return
      const was = event && typeof event === "object" ? { ...event } : null
      try {
        const out = await lease.within(() => fn(event, lease))
        if (lease.live) return out
      } catch (error) {
        if (lease.live && !fileBusy(error) && !sourceRemoved(error)) throw error
      }
      if (was) {
        for (const key of Object.keys(event)) if (!(key in was)) delete event[key]
        Object.assign(event, was)
      }
    }),
  }
}

/**
 * For a hook that hands Memory's words over by adding to lists of its input: `undo()` makes the lists what they were. `lists`:
 * for each, how to get it and how to put one in its place.
 */
export function kept(lists) {
  const was = lists.map(([get]) => { const list = get(); return Array.isArray(list) ? [list, [...list]] : null })
  return () => lists.forEach(([get, set], i) => {
    if (!was[i]) return
    const [list, items] = was[i]
    list.splice(0, list.length, ...items)
    if (get() !== list) set(list)
  })
}
