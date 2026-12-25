// Pure parts of the Live bridge: what the agent is told each request, which picture goes with the person's words,
// and how a streamed answer is cut into sentences to speak. No I/O here but the ledger's own file (index.mjs wires it), so it is tested alone.
import { Database } from "bun:sqlite"
import { createHash } from "node:crypto"
import fs from "node:fs"

/** Visual sources in the order a spoken question most likely refers to: what the person holds up first. */
export const VISUAL_ORDER = ["camera", "screen", "tab", "window", "video", "remote", "desktop", "preview"]

export const SOURCE = "opencode-live"

/** The agent's answer to words that were not meant for it: shown in the conversation, never spoken. */
export const SILENT = "⟂"

export const RULES = [
  "Live is on in this session: the person shares a live picture and/or sound through the OpenCode Live panel.",
  "- A message whose metadata says opencode.live speech is the person's own spoken words, transcribed by speech recognition (it can mishear names and numbers); the picture attached to it is the kept live frame of the moment they finished speaking, and its description says when it was captured relative to that moment. Captured then, it IS the scene for this question: answer from it (call look only for a newer picture, e.g. after you guided a step). Described as captured after they finished speaking, it is a later observation: the scene they asked about may have changed, so say so.",
  "- A host message marked [Live] is an observation the gateway measured for what you asked it to watch (live tool, action watch). It is not the person speaking.",
  "- The runtime frame opencode-live carries the current Live state on every request: sources and how fresh they are, whether the person is speaking, what the computer's sound said, and measured changes since your last request. Use it while you work; it changes during your turn.",
  "- To see the picture now, call the live tool with action look (it refuses a frame older than it should be). Never describe the scene from an older picture as if it were now: say when you saw it.",
  "- Guiding: give one step at a time. After a step, call live with action watch for the change that step should cause (goal, kinds, region; remind_after_s if nothing happens). When the change arrives, look, verify it against the step's goal, then give the next step or correct it.",
  "- When the person talks with you by voice, your reply text is read aloud as it streams: answer in short spoken sentences, put the key point first, no tables, lists of more than three items or code unless asked. Say your answer before you call tools (watch, look): the person hears your words while the tools run.",
  "- The microphone hears everything in the room: the person talking to someone else, a call, the TV. If the words are clearly not meant for you, answer with exactly ⟂ (nothing else): that is not spoken and does not interrupt them. Words addressed to someone by name or role (小王, 妈, a caller) are not for you. When unsure and they seem to be asking you something, answer briefly.",
  "- Speak the person's language: the language of their last words. Tool results and observations in English do not change it.",
  "- Ask by voice: never call the question tool in a voice conversation (there is no card to click; the person answers by speaking).",
  "- A voice turn ends with your spoken reply: do not call next_step (the person hears you; there is no card), and do not repeat what you already said.",
  "- Every word you write is spoken aloud. Never write stage directions or status notes (such as （盯着呢） or (waiting)); if a [Live] observation or a reminder needs no words now, answer with exactly ⟂.",
  "- Hearing, speaking and your turns run side by side at application level (separate recognizer, voice and model). You are not a native full-duplex speech model; do not claim to be.",
].join("\n")

const clip = (s, n) => (typeof s === "string" && s.length > n ? s.slice(0, n - 1) + "…" : s)
const r3 = (x) => (typeof x === "number" ? Math.round(x * 1000) / 1000 : x)

/** One measured event, compact, with its age at `now` (seconds). */
export function compactEvent(e, now) {
  const when = typeof e.captured_at === "number" ? e.captured_at : typeof e.to === "number" ? e.to : e.t
  const base = { seq: e.seq, kind: e.kind, age_s: typeof when === "number" ? Math.round((now - when) * 10) / 10 : undefined }
  switch (e.kind) {
    case "episode":
      return { ...base, type: e.type, source: e.source, from: r3(e.from), to: r3(e.to), region: e.region, measured: true }
    case "object":
      return { ...base, type: e.type, source: e.source, track: e.track, at: e.at ?? e.to, measured: true }
    case "change":
      return { ...base, source: e.source, area: e.area ?? e.fraction, region: e.region, measured: true }
    case "analysis":
      return {
        ...base,
        by: "v100",
        about: e.about,
        state: e.state,
        text: clip(e.text ?? (e.moments ?? []).map((m) => m.interpretation).filter(Boolean).join("; "), 600),
        note: "the video model's answer about a past span: history, not the picture now",
      }
    default:
      return { ...base, ...Object.fromEntries(Object.entries(e).filter(([k]) => !["seq", "t", "kind", "attended"].includes(k)).slice(0, 8)) }
  }
}

/**
 * The runtime frame value for one request. `pending` holds what arrived since the last request and is emptied by the
 * caller once the frame is built (the runtime-context ledger keeps earlier frames at their anchors).
 */
export function frameValue(view, s, now) {
  const sources = (view?.sources ?? []).map((src) => ({
    id: src.id,
    kind: src.kind,
    label: src.label,
    fps: src.fps,
    age_ms: src.last?.age_ms,
    muted: src.muted || undefined,
  }))
  const voice = view?.voice
  return {
    schema: "opencode.live.v1",
    live: view?.state ?? "off",
    mode: view?.mode,
    sources,
    person: { speaking: !!s.personSpeaking, draft: s.personSpeaking ? clip(s.draft, 200) : undefined },
    voice: voice
      ? {
          agent_speaking: !!voice.speaking,
          hearing: sources.some((x) => x.kind === "microphone"),
          asr_final_by: voice.asr?.final_by,
          asr_note: voice.asr?.gpu_ready ? undefined : voice.asr?.gpu_reason ? `V100 ${voice.asr.gpu_reason}: the CPU recognizer gives the text` : undefined,
          duplex: "application-level",
        }
      : undefined,
    computer_sound_said: s.pending.heard.length ? [...s.pending.heard] : undefined,
    seen_since_last_request: s.pending.seen.length ? [...s.pending.seen] : undefined,
    v100: s.pending.analyses.length ? [...s.pending.analyses] : undefined,
    earlier_not_shown: s.pending.dropped ? s.pending.dropped() : undefined,
    not_attended: view?.attention ? undefined : "no watch set: ordinary changes are only counted (live tool, action watch)",
    watching: view?.attention ? { goal: view.attention.goal, kinds: view.attention.kinds, region: view.attention.region } : undefined,
    as_of: Math.round(now * 1000) / 1000,
  }
}

/** What arrived since the last request, the newest of each kind only: a long time without a request (the person listens to a
 * film, the agent is idle) keeps no more than the next request shows, and that request is told how much went before. */
export const PENDING_LIMITS = { heard: 6, seen: 12, analyses: 3 }
export class Pending {
  heard = []
  seen = []
  analyses = []
  #dropped = {}
  note(kind, item) {
    const list = this[kind]
    list.push(item)
    const over = list.length - PENDING_LIMITS[kind]
    if (over <= 0) return
    list.splice(0, over)
    this.#dropped[kind] = (this.#dropped[kind] ?? 0) + over
  }
  dropped() {
    return Object.keys(this.#dropped).length ? { ...this.#dropped, note: "older ones went unshown; live tool, action recent, has the measured events" } : undefined
  }
}

/** The visual source a spoken question goes with. */
export function pickVisual(sources) {
  const live = (sources ?? []).filter((s) => VISUAL_ORDER.includes(s.kind) && s.last && !s.muted)
  live.sort((a, b) => VISUAL_ORDER.indexOf(a.kind) - VISUAL_ORDER.indexOf(b.kind) || (a.last.age_ms ?? 1e9) - (b.last.age_ms ?? 1e9))
  return live[0]
}

/**
 * Streamed answer text → whole sentences to speak. Code fences are not read out (one short note instead), and a
 * sentence is released as soon as its end mark arrives, so speaking starts while the model is still writing.
 */
/** Seconds a turn may show nothing (no text, no tool call) before the person's next words stop it and start a new one. */
export const QUIET_S = 25

/** Tools that wait for the person's click: by voice, the person's next words are the answer. */
export const WAITS_FOR_PERSON = new Set(["question"])

/** Should the person's new words stop the running turn? When it waits on a question card (they answer by voice), or
 * when no tool runs and it has shown nothing for QUIET_S. */
export const stalled = ({ busy, toolRunning, toolName, toolNames, startedAt, activeAt, now, quietS = QUIET_S }) => {
  if (!busy) return false
  // every running call must be one that waits for the person: stopping the turn cancels all of them
  const names = toolNames ?? (toolName === undefined ? [] : [toolName])
  if (toolRunning) return names.length > 0 && names.every((n) => WAITS_FOR_PERSON.has(n))
  return typeof startedAt === "number" && now - (activeAt ?? startedAt) >= quietS
}

/** Does the person's barge-in stop the running turn? Only a turn that is only talking: no tool call of it still active. */
export const bargeStopsTurn = ({ busy, speakingTurn, tools }) => !!busy && !!speakingTurn && !tools.running

/** The tool calls of the running turn, by call id. Core runs calls in parallel: one call settling says nothing about the
 * others, and an interrupt cancels them all. */
export class ToolCalls {
  constructor() {
    this.names = new Map() // call id -> tool name, from input.started
    this.active = new Map() // call id -> tool name, called and not yet settled
  }
  input(id, name) {
    if (id !== undefined) this.names.set(String(id), String(name ?? ""))
  }
  called(id) {
    const k = String(id)
    this.active.set(k, this.names.get(k) ?? "")
  }
  settled(id) {
    const k = String(id)
    this.active.delete(k)
    this.names.delete(k)
  }
  clear() {
    this.names.clear()
    this.active.clear()
  }
  get running() {
    return this.active.size > 0
  }
  get runningNames() {
    return [...this.active.values()]
  }
}

/** Sentences said in the last `seconds`: the voice does not say the same sentence twice in that time (a model that
 * repeats itself in a loop is heard once). Compared without punctuation or spaces. */
export class Recent {
  constructor(seconds) {
    this.seconds = seconds
    this.items = []
  }
  fresh(text, t) {
    const key = String(text).replace(/[\s\p{P}]/gu, "").toLowerCase()
    this.items = this.items.filter((x) => t - x.t < this.seconds)
    if (!key || this.items.some((x) => x.key === key)) return false
    this.items.push({ key, t })
    return true
  }
}

/** A sentence the voice reads: not a stage direction or status note in parentheses (（盯着呢。 / (waiting)). */
export const speakable = (s) => !/^\s*[（(]/.test(s)

export class Speaker {
  constructor() {
    this.buf = ""
    this.fence = false
    this.noted = false
    this.silent = undefined // decided by the first visible character of the answer
  }
  push(delta) {
    this.buf += delta
    const out = []
    if (this.silent === undefined) {
      const lead = this.buf.trimStart()
      if (!lead) return out
      this.silent = lead.startsWith(SILENT)
    }
    if (this.silent) {
      this.buf = ""
      return out
    }
    for (;;) {
      if (this.fence) {
        const end = this.buf.indexOf("```")
        if (end < 0) {
          this.buf = this.buf.slice(-2)
          return out
        }
        this.buf = this.buf.slice(end + 3).replace(/^[^\n]*\n?/, "")
        this.fence = false
        continue
      }
      const open = this.buf.indexOf("```")
      const head = open < 0 ? this.buf : this.buf.slice(0, open)
      const m = head.match(/^[\s\S]*?(?:[。！？!?；;]|[.](?=\s)|\n\n|\n(?=[-*#\d]))/)
      if (m && m[0].trim()) {
        if (speakable(m[0])) out.push(m[0].trim())
        this.buf = this.buf.slice(m[0].length)
        continue
      }
      if (open >= 0) {
        if (head.trim()) out.push(head.trim())
        if (!this.noted) {
          out.push("代码在屏幕上。")
          this.noted = true
        }
        this.buf = this.buf.slice(open + 3)
        this.fence = true
        continue
      }
      // a long run without an end mark: release at a comma so the voice does not wait for a whole paragraph
      if (this.buf.length > 80) {
        const cut = Math.max(this.buf.lastIndexOf("，", 80), this.buf.lastIndexOf(", ", 80))
        if (cut > 20) {
          out.push(this.buf.slice(0, cut + 1).trim())
          this.buf = this.buf.slice(cut + 1)
          continue
        }
      }
      return out
    }
  }
  end() {
    const rest = this.fence || this.silent || !speakable(this.buf) ? "" : this.buf.trim()
    this.buf = ""
    this.fence = false
    this.noted = false
    this.silent = undefined // each text block of the answer decides again
    return rest ? [rest] : []
  }
}

/** An observation the agent asked to watch for, as the text of a host message that wakes it. */
/** The language of the person's recent words: "en" when they are mostly Latin letters, else "zh" (also with none). */
export function spokenLanguage(texts) {
  let han = 0
  let latin = 0
  for (const t of texts ?? []) {
    han += (String(t).match(/[\u3400-\u9fff]/g) ?? []).length
    latin += (String(t).match(/[A-Za-z]/g) ?? []).length
  }
  return latin > 2 * han ? "en" : "zh"
}

/** The language line every [Live] observation carries: the model otherwise drifts into the language of the tool results. */
export const LANGUAGE_LINE = {
  zh: "用中文回答：用户最近说的是中文（工具结果和观察是英文也一样）。不需要说话时只回答 ⟂。",
  en: "Answer in English: the person has been speaking English (even when tool results are in Chinese). If nothing needs saying, answer exactly ⟂.",
}

export function observationText(events, now, lang = "zh") {
  const lines = events.slice(-5).map((e) => {
    const c = compactEvent(e, now)
    if (e.kind === "analysis") return `V100 关于 ${c.about?.map((x) => new Date(x * 1000).toLocaleTimeString("zh-CN", { hour12: false })).join("–")} 的分析（历史，不是现在）：${c.text ?? ""}`
    if (e.kind === "episode") return `测量到 ${c.type}（${c.source}，${((c.to ?? 0) - (c.from ?? 0)).toFixed(1)} s，${c.age_s} s 前）${c.region ? " 区域 " + JSON.stringify(c.region) : ""}`
    if (e.kind === "object") return `测量到物体 ${c.track} ${c.type}（${c.source}，${c.age_s} s 前）`
    if (e.kind === "reminder") return `你设的提醒：${e.remind_after_s} s 内没有出现你在等的变化（${clip(e.goal, 120)}）`
    return `${e.kind}（${c.age_s} s 前）`
  })
  return [
    "[Live] 你让我留意的变化出现了（这不是用户在说话）：",
    ...lines.map((l) => "- " + l),
    "用 live 工具 look 看现在的画面，核对它是否达到了上一步指导的目标，然后简短地说下一步，或者指出哪里不对。",
    LANGUAGE_LINE[lang] ?? LANGUAGE_LINE.zh,
  ].join("\n")
}

/** A plain JSON value (undefined fields dropped, numbers finite): what Core's runtime-context schema accepts. */
export function jsonValue(v) {
  return JSON.parse(JSON.stringify(v, (_, x) => (typeof x === "number" && !Number.isFinite(x) ? null : x)) ?? "null")
}

const ID_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
/** The Core message id of one utterance, in the shape Core makes itself ("msg_" + the time in hex + 14 letters). It is made
 * from the utterance and nothing else: whoever delivers it, however often, after whatever was lost, delivers the same
 * message, and Core's database holds it once. */
export function speechID(sid, key, at = 0) {
  const h = createHash("sha256").update(`${sid}\n${key}`).digest()
  const time = (BigInt(Math.round(at * 1000)) * 0x1000n + BigInt(h.readUInt16BE(0) & 0xfff)) & 0xffffffffffffn
  return "msg_" + time.toString(16).padStart(12, "0") + Array.from(h.subarray(2, 16), (b) => ID_CHARS[b % 62]).join("")
}

/** Seconds between delivery attempts of one utterance; the last is repeated until Core takes it or Live is no longer on. */
export const SPEECH_RETRY_S = [1, 3, 8, 20]

/** Utterances of one session that may wait for Core at once. One more is refused, and the person is told; none that waits
 * is given up for it. */
export const SPEECH_WAITING_MAX = 200

/**
 * What the person said, from the moment it is taken from the gateway until Core has it. A file every OpenCode process on this
 * computer shares (one transaction per change), so a reload, a crash or a second process goes on from what is true:
 *   waiting  taken (`own`): the words, when and in which run of Live they were said. The gateway is asked for what came after
 *            it from here on, never before it is here.
 *   done     Core admitted it.
 *   over     it goes nowhere any more: the person turned Live off, or too many waited (and they were told).
 * Two processes may both deliver one: it has one id (speechID), and Core takes it once. The words are gone from the file once
 * they are no longer waiting. That something they said did not come through (isUnheard) is taken in the same way, for the
 * person to be told once.
 *
 * Nothing here waits: while another process writes, an operation throws (busyLedger), and who asked tries again.
 */
export class SpeechLedger {
  constructor(file, { waiting = SPEECH_WAITING_MAX, keepS = 7 * 86400 } = {}) {
    this.file = file
    this.limit = waiting
    this.keepS = keepS
    this.inflight = new Set()
    this.attempts = new Map()
  }
  /** Opened when needed: a disk that fails now may work at the next attempt, and what could not be taken is asked for again.
   * Another process may have put the file aside (putAside) and begun a new one: what is written goes to the one at the path,
   * never to the one put aside, whatever this process had open (Codex round 28). */
  #open() {
    if (this.db) {
      if (fs.statSync(this.file, { throwIfNoEntry: false })?.ino === this.ino) return this.db
      this.close()
      this.inflight.clear()
    }
    const db = new Database(this.file, { create: true })
    this.ino = fs.statSync(this.file).ino
    try {
      db.run("PRAGMA busy_timeout = 0")
      db.run("PRAGMA synchronous = FULL")
      db.run("PRAGMA secure_delete = ON")
      db.run(`CREATE TABLE IF NOT EXISTS speech(sid TEXT NOT NULL, key TEXT NOT NULL, live TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN ('waiting', 'done', 'over')),
        ev TEXT, at REAL NOT NULL, PRIMARY KEY (sid, key))`)
      db.run("CREATE TABLE IF NOT EXISTS heard(sid TEXT PRIMARY KEY, live TEXT NOT NULL, run TEXT NOT NULL, seq INTEGER NOT NULL)")
    } catch (error) {
      db.close()
      throw error
    }
    return (this.db = db)
  }
  /** One operation at a time of every process, and the file put aside only between them: what is written goes to the file
   * at the path, never to one put aside (Codex rounds 28 and 29). The lock is a file of its own, never put aside; another
   * process holding it throws busyLedger, as the ledger does. */
  #locked(fn) {
    const at = `${this.file}.lock`
    for (let tries = 0; ; tries++) {
      try {
        if (!this.lock) {
          const lock = new Database(at, { create: true })
          lock.run("PRAGMA busy_timeout = 0")
          this.lock = lock
        }
        this.lock.run("BEGIN IMMEDIATE")
        break
      } catch (error) {
        if (busyLedger(error)) throw error
        this.lock?.close()
        this.lock = undefined
        // It holds nothing, and nothing is ever written to it: one that is damaged is emptied where it is, the same file, so that
        // every process still locks that one (Codex round 30: it was taken for the ledger, which was put aside for it)
        if (damagedLedger(error) && tries === 0) {
          try {
            fs.truncateSync(at, 0)
            continue
          } catch {}
        }
        throw Object.assign(new Error(`the lock of the speech ledger cannot be had (${at}): ${error?.message ?? error}`), { code: "LEDGER_LOCK", cause: error })
      }
    }
    try {
      return fn()
    } finally {
      this.lock.run("COMMIT")
    }
  }
  putAside() {
    try {
      return this.#locked(() => this.#putAsideIn())
    } catch (error) {
      if (busyLedger(error)) return false // another process is at the file: whatever it does, the next attempt sees it
      throw error
    }
  }
  own(sid, ev) {
    return this.#locked(() => this.#ownIn(sid, ev))
  }
  begin(sid, key) {
    return this.#locked(() => this.#beginIn(sid, key))
  }
  owed(sid) {
    return this.#locked(() => this.#owedIn(sid))
  }
  cancel(sid, live) {
    return this.#locked(() => this.#cancelIn(sid, live))
  }
  sessions() {
    return this.#locked(() => this.#sessionsIn())
  }
  seen(sid, at) {
    return this.#locked(() => this.#seenIn(sid, at))
  }
  done(sid, key, state = "done") {
    return this.#locked(() => this.#doneIn(sid, key, state))
  }
  waiting(sid, key) {
    return this.#locked(() => this.#waitingIn(sid, key))
  }
  close() {
    this.db?.close()
    this.db = undefined
  }
  /** The file is damaged: it is put aside and a new one begun. Whether this did it (another process may have, or the next one has). */
  #putAsideIn() {
    this.close()
    try {
      if (fs.statSync(this.file).ino !== this.ino) return false
      const aside = `${this.file}.damaged`
      for (const end of ["", "-wal", "-shm", "-journal"]) {
        fs.rmSync(aside + end, { force: true })
        if (fs.existsSync(this.file + end)) fs.renameSync(this.file + end, aside + end)
      }
      return true
    } catch {
      return false
    }
  }
  /** Take `ev` (an utterance) for `sid`. How it stands: "new", "full" (refused: too many wait), "waiting", "done", "over". */
  #ownIn(sid, ev) {
    const db = this.#open()
    const key = utteranceKey(ev)
    return db.transaction(() => {
      const had = db.query("SELECT state FROM speech WHERE sid = ? AND key = ?").get(sid, key)
      const full = !had && db.query("SELECT COUNT(*) AS n FROM speech WHERE sid = ? AND state = 'waiting'").get(sid).n >= this.limit
      if (!had)
        db.query("INSERT INTO speech(sid, key, live, state, ev, at) VALUES (?, ?, ?, ?, ?, ?)").run(
          sid, key, liveOf(ev.run), full ? "over" : "waiting", full ? null : JSON.stringify(ev), Date.now() / 1000)
      if (ev.run && ev.seq) this.#heard(sid, ev.run, ev.seq)
      return had?.state ?? (full ? "full" : "new")
    }).immediate()
  }
  /** Start delivering it: { id } to deliver it with, or { skip } why not. */
  #beginIn(sid, key) {
    const k = sid + " " + key
    if (this.inflight.has(k)) return { skip: "inflight" }
    const row = this.#open().query("SELECT state, ev FROM speech WHERE sid = ? AND key = ?").get(sid, key)
    if (row?.state !== "waiting") return { skip: row?.state ?? "unknown" }
    this.inflight.add(k)
    const ev = JSON.parse(row.ev)
    return { id: speechID(sid, key, ev.final_at ?? ev.t ?? 0) }
  }
  /** The utterances of `sid` that wait, as they were said. */
  #owedIn(sid) {
    return this.#open().query("SELECT ev FROM speech WHERE sid = ? AND state = 'waiting' ORDER BY at, rowid").all(sid).map((row) => JSON.parse(row.ev))
  }
  /** The person turned Live off (`live`: which one; without it, any of `sid`): what was said in it and not admitted goes
   * nowhere any more. How many that were. */
  #cancelIn(sid, live) {
    const db = this.#open()
    return db.transaction(() => {
      const of = live ? " AND live = ?" : ""
      const args = live ? [sid, live] : [sid]
      db.query(`DELETE FROM heard WHERE sid = ?${of}`).run(...args)
      return db.query(`UPDATE speech SET state = 'over', ev = NULL WHERE sid = ? AND state = 'waiting'${of}`).run(...args).changes
    }).immediate()
  }
  #sessionsIn() {
    return this.#open().query("SELECT sid FROM speech WHERE state = 'waiting' UNION SELECT sid FROM heard").all().map((row) => row.sid)
  }
  /** Where the gateway's events were read up to ("<run>:<seq>"), every word of the person's before it taken: what came while
   * nobody listened is asked for from there. */
  #seenIn(sid, at) {
    const db = this.#open()
    const got = at && /^(.+):(\d+)$/.exec(at)
    if (got) db.transaction(() => this.#heard(sid, got[1], Number(got[2]))).immediate()
    const row = db.query("SELECT run, seq FROM heard WHERE sid = ?").get(sid)
    return row ? `${row.run}:${row.seq}` : undefined
  }
  #heard(sid, run, seq) {
    this.db.query(`INSERT INTO heard(sid, live, run, seq) VALUES (?, ?, ?, ?) ON CONFLICT(sid) DO UPDATE
      SET live = excluded.live, run = excluded.run, seq = excluded.seq WHERE excluded.live <> live OR excluded.seq > seq`).run(sid, liveOf(run), run, seq)
  }
  /** Core admitted it ("done"), or it goes nowhere any more ("over"). */
  #doneIn(sid, key, state = "done") {
    const db = this.#open()
    db.query("UPDATE speech SET state = ?, ev = NULL WHERE sid = ? AND key = ? AND state = 'waiting'").run(state, sid, key)
    db.query("DELETE FROM speech WHERE state <> 'waiting' AND at < ?").run(Date.now() / 1000 - this.keepS)
    this.inflight.delete(sid + " " + key)
    this.attempts.delete(sid + " " + key)
  }
  #waitingIn(sid, key) {
    return this.#open().query("SELECT 1 FROM speech WHERE sid = ? AND key = ? AND state = 'waiting'").get(sid, key) !== null
  }
  /** Delivery failed: seconds until the next attempt. There is always a next one: the person said it once, and only their
   * turning Live off ends it (Codex round 24: after five failures it was given up, and nothing replays it on a steady
   * connection). */
  failed(sid, key) {
    const k = sid + " " + key
    this.inflight.delete(k)
    const n = this.attempts.get(k) ?? 0
    this.attempts.set(k, n + 1)
    return SPEECH_RETRY_S[Math.min(n, SPEECH_RETRY_S.length - 1)]
  }
  tried(sid, key) {
    return this.attempts.get(sid + " " + key) ?? 0
  }
}

/** Another process writes: over in a moment. */
export const busyLedger = (error) => /^SQLITE_(BUSY|LOCKED)/.test(error?.code ?? "")
export const damagedLedger = (error) => /^SQLITE_(CORRUPT|NOTADB)/.test(error?.code ?? "")

/** Whether an event says that something of the person's did not come through: an utterance with sound missing, or words nobody
 * has any more (the gateway keeps so many). They are to be told, once. */
export const isUnheard = (ev) =>
  ev.source_kind === "microphone" &&
  ((ev.kind === "transcript" && !!ev.final && !ev.echo && !!ev.incomplete) || (ev.kind === "voice" && ev.state === "missed" && !ev.utterance))

/** Whether an event is something the person said, whole, for the agent. */
export const isSpeech = (ev) =>
  ev.kind === "transcript" && !!ev.final && ev.source_kind === "microphone" && !ev.echo && !ev.incomplete && !!ev.text

/** How much sooner a permit ends here than at the gateway, ms: a commit that began within it is done by then. */
const LEASE_MARGIN_MS = 300
/** `signal`, ended also at `until` (performance.now()). Asked, it looks at the clock: after a process was held up, the timer
 * that should have ended it may still be waiting its turn. */
export function leased(signal, until) {
  const out = AbortSignal.any([signal, AbortSignal.timeout(Math.max(0, Math.round(until - LEASE_MARGIN_MS - performance.now())))])
  Object.defineProperty(out, "aborted", { get: () => signal.aborted || performance.now() >= until - LEASE_MARGIN_MS })
  return out
}
/** The gateway's answers that say a run of Live is over: nothing of it is brought in any more. */
export const ENDED = ["NOT_ON", "OVER", "CLEARED", "NOT_LIVE", "RUN_REQUIRED"]

/** May queued observations be delivered now? A cached "the voice is speaking" is re-read from the gateway first: the
 * cached state is from the last fetch, and playback ends without an event. Returns { go } or { waitS }. */
export async function proactiveReady({ busy, personSpeaking, view, refresh, sinceLastS, gapS, current }) {
  const wait = gapS - sinceLastS
  if (busy || personSpeaking || wait > 0) return { waitS: Math.max(1, wait) }
  // Otherwise ready: the voice's state is read now, whatever the cache says. A cache fetched before synthesis began says
  // "not speaking" while the answer plays, and voice events do not update it (Codex round 5 on #101). If the read fails
  // the cached state stands.
  view = (await refresh().catch(() => undefined)) ?? view
  // The person may have started speaking, or a turn started, while the state was read: the session as it is now decides,
  // not the snapshot taken before (Codex round 34 on #101: an observation turn started during the person's utterance).
  const after = current?.()
  if (after && (after.busy || after.personSpeaking)) return { waitS: 1 }
  // Live paused (or stopped) since this was queued: the person turned it off, nothing starts a turn (Codex round 9 on #101).
  if (view?.state && view.state !== "on") return { held: view.state }
  if (view?.voice?.speaking) return { waitS: 1 }
  return { go: true, view }
}

/**
 * The sentences of the agent's answer to speak for one Core event. After the person talks over the answer (barge-in) the
 * rest of that answer is not spoken: the gateway cancelled what was queued, and a later sentence of the same answer would
 * talk over the person again (Codex round 5 on #101); a running tool keeps running. The next turn speaks again.
 */
export function answerSentences(s, type, data) {
  if (s.hushed) return []
  if (type === "session.text.delta") {
    s.speakingTurn = data?.assistantMessageID
    return s.speaker.push(String(data?.delta ?? ""))
  }
  if (type === "session.text.ended") return s.speaker.end()
  return []
}

/**
 * Whether an event read from the event stream is taken. On (re)connect the gateway replays its last events: any event
 * stamped before the stream opened is that replay, whatever network chunk it arrives in (Codex on #101: the first chunk
 * alone was treated as replay, so a ten-minute-old transcript sent in a later chunk became a new prompt). From the replay,
 * a final transcript the agent never got (it landed while the plugin reloaded or the stream reconnected) is taken up to
 * 30 s back, anything else only when at most 3 s old, both as of the opening. Live events (stamped after) are all taken.
 * An utterance begun and never admitted (`waiting`) is taken whatever its age: its delivery was cut short, not missed.
 * Whether Live was off in between is not judged here but at delivery, by the gateway (a permit of the run it was said in).
 * Gateway and plugin share one clock (127.0.0.1).
 */
export function replayKept(ev, openedAt, waiting = false, since = undefined) {
  if (!ev?.t || ev.t >= openedAt) return true
  // the person's words that came after the last event read here, in the same Live: said while nobody listened, not heard before
  const at = since && /^(.+)\.\d+:(\d+)$/.exec(since)
  if (at && ev.kind === "transcript" && ev.final && String(ev.run ?? "").startsWith(at[1] + ".")) return ev.seq > Number(at[2])
  if (ev.kind === "transcript" && ev.final && waiting) return true
  return openedAt - ev.t <= (ev.kind === "transcript" && ev.final ? 30 : 3)
}


/**
 * How a spoken question's picture relates to the moment the person finished speaking (Codex round 6 on #101): the frame the
 * gateway kept for that moment, or (an older gateway, or a ring that moved on) a later one, which is then said to be later.
 * A frame older than `maxAgeS` before the moment is not the scene then: no picture. Times in epoch seconds.
 */
export function speechFrame(shot, speechTo, maxAgeS = 3) {
  if (!shot || !Number.isFinite(shot.capturedAt)) return null
  if (!Number.isFinite(speechTo)) return { when: "now", description: "" }
  const d = shot.capturedAt - speechTo
  if (d <= 0) {
    if (-d > maxAgeS) return null
    return { when: "asked", description: `captured ${(-d).toFixed(1)} s before the person finished speaking: the scene of the question` }
  }
  return { when: "later", description: `captured ${d.toFixed(1)} s AFTER the person finished speaking: a later observation, not the scene of the question` }
}

/**
 * Whether Core took in new words of the person's, so a barged-in answer's hush ends: a new execution, or input Core
 * delivered into the running one (a steer is promoted at a step boundary without a new execution: Codex round 7 on #101).
 */
export const takesNewWords = (type) => type === "session.execution.started" || type === "session.inbox.delivered"

/** End a barge-in's hush when Core took in new words; what follows answers them and is spoken. Whether it ended. */
export function endHush(s, type) {
  if (!s.hushed || !takesNewWords(type)) return false
  s.hushed = false
  s.speaker = new Speaker()
  return true
}

/**
 * Live is paused or stopped: what was waiting to wake the agent (queued observations, a watch reminder) is dropped, and the
 * person is no longer speaking: the gateway stops the ear without an end event, so an utterance cut by the pause would
 * otherwise hold every later change and reminder until the next one ended (Codex round 22 on #101).
 */
export function holdProactive(s) {
  s.personSpeaking = false
  s.draft = undefined
  clearTimeout(s.proactiveTimer)
  s.proactiveTimer = undefined
  if (s.reminder) clearTimeout(s.reminder.timer)
  s.reminder = undefined
  s.proactiveQueue = []
}

/**
 * Whether Live is on for what the person said to reach the agent. A final transcript can arrive after a pause (recognition
 * was finishing) or come back as a delivery retry: read the current state, and while Live is paused or stopped it starts
 * nothing (Codex round 11 on #101). The state unknown: the gateway decides when it is asked for the permit.
 */
export const liveOn = (view) => !view?.state || view.state === "on"

/** Whether `run` is a later one than `than` of the same Live ("<live>.<n>": the gateway counts up at every pause and stop). */
export const laterRun = (run, than) => {
  const [a, b] = [run, than].map((x) => /^(.+)\.(\d+)$/.exec(x ?? ""))
  return !!a && !!b && a[1] === b[1] && Number(a[2]) > Number(b[2])
}

/** Which Live a run is of. */
export const liveOf = (run) => String(run ?? "").split(".")[0]

/** One utterance: the gateway's ids restart with a new Live, so it is named by its Live, and by when it was heard. */
export const utteranceKey = (ev) => ev.kind === "voice" ? `${liveOf(ev.run)}/missed@${ev.seq}` : `${liveOf(ev.run)}/${ev.utterance}@${Math.round(ev.speech_from ?? ev.speech_to ?? 0)}`

/**
 * Which state of the session something was started in. Whatever waits (a frame, a read, a retry, a timer, a queue) takes a
 * token when it starts and checks it right before it commits (a prompt, an interrupt, a spoken sentence, an answer); what
 * the person does advances the lanes it ends, at the moment it is known, not when its turn in a queue comes. One rule in
 * place of a look at the state after every wait (21 findings on #101 were a wait without one). Lanes:
 *   live   on/off: the person's words, observations, looks
 *   voice  what is being said: a barge-in, an interrupted answer, no microphone any more
 *   watch  what is waited for: set, cleared, or it happened
 */
export class Generations {
  #now = { live: new AbortController(), voice: new AbortController(), watch: new AbortController() }
  advance(...lanes) {
    for (const lane of lanes) {
      this.#now[lane].abort()
      this.#now[lane] = new AbortController()
    }
  }
  /** `signal` is aborted the moment it no longer holds: whoever commits for us (Core admitting a message) looks at that. */
  token(...lanes) {
    const signal = AbortSignal.any(lanes.map((lane) => this.#now[lane].signal))
    return { signal, holds: () => !signal.aborted }
  }
}
/** The token of something that was over before it was known. */
export const OVER = { signal: AbortSignal.abort(), holds: () => false }

/** What a newly read state ends. `before` is the state held until now (none: the first read ends nothing). */
export function endedBy(before, after) {
  if (!before || !after) return []
  const lanes = new Set()
  if (liveOn(before) && !liveOn(after)) for (const lane of ["live", "voice", "watch"]) lanes.add(lane)
  const ear = (view) => (view.sources ?? []).some((x) => x.kind === "microphone" && !x.muted)
  if (ear(before) && !ear(after)) lanes.add("voice")
  return [...lanes]
}
