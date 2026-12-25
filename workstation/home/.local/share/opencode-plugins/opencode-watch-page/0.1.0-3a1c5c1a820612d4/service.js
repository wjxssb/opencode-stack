// The one process that speaks with the watch (watch/main.py), shared by every project that is open in this server: there is one watch.
import { spawn } from "node:child_process"
import { existsSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"

const HERE = dirname(fileURLToPath(import.meta.url))
/** Nobody looked at it and nothing was asked of it for so long: it ends, and is started again when it is wanted. */
const IDLE_MS = 12 * 60_000
/** What it needs of this server's surroundings: no key and no password of anything else. */
const PASSED = /^(PATH|HOME|USER|LANG|LC_.*|TMPDIR|XDG_.*|ANDROID_.*|ADB_.*|OPENCODE_WATCH_.*)$/

export const EMPTY = {
  on: false,
  lit: false,
  locked: false,
  battery: null,
  charging: false,
  emulator: false,
  name: "",
  known: false,
  says: "手表",
  detail: "",
  code: "",
  busy: false,
  others: [],
}

/** Why the watch did not do something, as it says it itself. */
export class Trouble extends Error {
  constructor({ code, says, detail, tell }) {
    super(tell || says)
    this.code = code
    this.said = [says, detail].filter(Boolean).join(" · ")
  }
}

const make = () => {
  let child
  let count = 0
  let now = EMPTY
  let picture
  let idle
  const waiting = new Map()
  const hears = new Set()
  const films = new Set()
  let looks = 0

  const rest = () => {
    clearTimeout(idle)
    if (!child || looks || films.size || waiting.size) return
    idle = setTimeout(() => child?.stdin.end(), IDLE_MS)
    idle.unref?.()
  }
  const take = (kind, body) => {
    if (kind === 2) {
      picture = {
        mime: body[4] === 0x89 ? "image/png" : "image/jpeg",
        width: body.readUInt16BE(0),
        height: body.readUInt16BE(2),
        data: Uint8Array.from(body.subarray(4)),
      }
      films.forEach((show) => show(picture))
      return
    }
    const said = JSON.parse(body.toString())
    if (said.now) {
      now = said.now
      if (!now.lit) picture = undefined
      hears.forEach((hear) => hear(now))
      return
    }
    const wait = waiting.get(said.id)
    if (!wait) return
    waiting.delete(said.id)
    rest()
    if (said.problem) wait.reject(new Trouble(said.problem))
    else wait.resolve(said.ok)
  }
  const start = () => {
    if (child) return child
    const python = existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3"
    const mine = spawn(python, ["-B", "-E", "-s", join(HERE, "watch", "main.py")], {
      stdio: ["pipe", "pipe", "inherit"],
      env: Object.fromEntries(Object.entries(process.env).filter(([name]) => PASSED.test(name))),
    })
    child = mine
    let held = []
    let size = 0
    mine.stdout.on("data", (chunk) => {
      held.push(chunk)
      size += chunk.length
      while (size >= 5) {
        if (held[0].length < 5) held = [Buffer.concat(held)]
        const end = 5 + held[0].readUInt32BE(1)
        if (size < end) return
        if (held.length > 1) held = [Buffer.concat(held)]
        const one = held[0].subarray(0, end)
        held = [held[0].subarray(end)]
        size -= end
        take(one[0], one.subarray(5))
      }
    })
    const ended = (why) => {
      if (child !== mine) return
      child = undefined
      picture = undefined
      now = EMPTY
      hears.forEach((hear) => hear(now))
      const lost = new Trouble({
        code: "ended",
        says: "没有做成",
        detail: "再试一次",
        tell: `The watch's service ended: ${why}`,
      })
      waiting.forEach((wait) => wait.reject(lost))
      waiting.clear()
      if (looks || films.size) setTimeout(resume, 1_000)
    }
    mine.stdin.on("error", () => {})
    mine.on("error", (error) => ended(error.message))
    mine.on("exit", (code, signal) => ended(signal ?? `exit code ${code}`))
    return mine
  }
  const send = (asked) => start().stdin.write(`${JSON.stringify(asked)}\n`)
  /** Whoever still looks when it ended is shown the watch again. */
  const resume = () => {
    if (looks) send({ do: "follow", on: true })
    if (films.size) send({ do: "film", on: true })
  }

  return {
    now: () => now,
    hear: (hear) => {
      hears.add(hear)
      return () => hears.delete(hear)
    },
    ask: (what, given = {}, signal) => {
      signal?.throwIfAborted()
      const id = ++count
      return new Promise((resolve, reject) => {
        const stop = () => {
          if (waiting.delete(id)) reject(signal.reason)
          // A search goes on for a minute and a half, for nobody then.
          if (what === "connect" && child && !looks) send({ do: "stop_looking" })
        }
        signal?.addEventListener("abort", stop, { once: true })
        const over = (finish) => (value) => {
          signal?.removeEventListener("abort", stop)
          finish(value)
        }
        waiting.set(id, { resolve: over(resolve), reject: over(reject) })
        clearTimeout(idle)
        send({ ...given, id, do: what })
      })
    },
    /** How it is with it is asked for as long as somebody looks at it. */
    follow: (signal) =>
      new Promise((resolve) => {
        if (looks++ === 0) send({ do: "follow", on: true })
        signal.addEventListener("abort", () => {
          if (--looks === 0 && child) send({ do: "follow", on: false })
          rest()
          resolve()
        })
      }),
    film: (show, signal) =>
      new Promise((resolve) => {
        films.add(show)
        if (picture) show(picture)
        if (films.size === 1) send({ do: "film", on: true })
        signal.addEventListener("abort", () => {
          films.delete(show)
          if (!films.size && child) send({ do: "film", on: false })
          rest()
          resolve()
        })
      }),
    end: () => {
      clearTimeout(idle)
      child?.stdin.end()
    },
  }
}

const KEY = Symbol.for(`opencode.watch:${HERE}`)
/** The service, for one more who uses it; `leave` when they do not any more. */
export const share = () => {
  const held = (globalThis[KEY] ??= { users: 0, service: undefined })
  held.users += 1
  held.service ??= make()
  let here = true
  return {
    service: held.service,
    leave: () => {
      if (!here) return
      here = false
      if (--held.users > 0) return
      held.service.end()
      held.service = undefined
    },
  }
}
