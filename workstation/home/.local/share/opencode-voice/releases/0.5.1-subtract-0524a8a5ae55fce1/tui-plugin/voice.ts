// One voice input from the key press to the text: the microphone (capture.ts), the recognition (client.ts), the
// levels for the ripple (wave.ts), and what the one symbol shows. No terminal in here: bar.tsx draws snapshot(),
// tui.tsx gives it the key and the click and puts the text into the composer (voice.test.ts runs it with a fake
// recorder and fake daemons).
//
//   idle ──start(key or click)──▶ arming ──first samples──▶ recording ──stop()──▶ finalising ──▶ idle
//
// Voice input only makes text (2026-11-12, the user: "本来就是一个语音转文字，文字确定后由用户决定"): every stretch the
// recognition has settled goes into the composer at once, in order; what may still change is the tail the symbol's
// row shows, and never becomes text by itself. Nothing is sent and nothing is asked: a recording that cannot be
// recognised live is tried once more from the audio in memory, and what then fails is said in a few words.
//
// The rules it keeps (the voice design's privacy part): the microphone opens only in start(), which wants the key
// press or click it comes from; the recorder is killed on stop and dispose; the audio lives in this object's memory
// only until its text is settled; after 15 s without speech the recording stops by itself, and after 5 minutes in
// any case. "Speech" is what the level meter and the daemon's detector both take for it (0.5.0): sound the daemon
// does not hear as speech (a video, music, a fan) no longer keeps the recording open.
import { chmodSync, mkdirSync, writeFileSync } from "node:fs"
import { join } from "node:path"
import { Capture, FRAME_BYTES, FRAME_MS, problemText, type CaptureEnd, type CaptureOptions, type Gesture } from "./capture"
import { again, Recognizer, VoiceError, type Endpoint, type Piece } from "./client"
import { Meter } from "./wave"

export type Phase = "idle" | "arming" | "recording" | "finalising"

export type VoiceOptions = {
  remote?: Endpoint
  language?: string
  vocabulary?: string[]
  capture?: CaptureOptions
  /** Milliseconds without speech after which a recording stops by itself. */
  silence?: number
  /** Milliseconds a recording may last. */
  limit?: number
  /** A directory to keep each recording and its text in (files of mode 0600), for a private test set. Off unless set. */
  keep?: string
  patience?: number
  timeout?: number
  /** Milliseconds a settled text waits for a composer to take it before it is given up. */
  hold?: number
}

export type Snapshot = {
  phase: Phase
  /** The recorder is alive: the microphone is, or is about to be, open. */
  live: boolean
  /** Samples are arriving. */
  open: boolean
  /** One level per 50 ms of the recording, the newest last (0 the room, 1 the voice at its loudest). */
  levels: number[]
  /** The words that may still change: shown quietly, never put into the composer as they are. */
  tail: Piece[]
  /** The V100 cannot serve (GPU_LOADING, GPU_HOT, GPU_LOST, GPU_EVICTED, UNREACHABLE …): the symbol is red. */
  v100?: string
  /** A few words about what just happened (no microphone, no recognition, stopped by itself), until the next start. */
  message?: string
  /** Whether those words are about something that went wrong. */
  trouble?: boolean
}

export type Hooks = {
  /** Something in snapshot() changed. */
  changed(): void
  /** Put settled text into the composer at the cursor. False when there is no composer to take it now. */
  insert(text: string): boolean
  /** A start was refused because the V100 cannot serve: the symbol may flash once. */
  refused?(): void
  /** What went wrong in detail (the recorder's or PipeWire's words, error codes): for the log, never for the screen. */
  log?(record: Record<string, unknown>): void
}

/** The words for a microphone that could not be opened: one prefix, one short reason, one colon. */
export const unavailable = (reason: string) => `麦克风不可用：${reason}`

const HISTORY = 1200            // levels kept: a minute, more than any ripple is wide
const latin = /[A-Za-z0-9]/

export class Voice {
  private phase: Phase = "idle"
  private capture?: Capture
  private recognizer?: Recognizer
  private meter = new Meter()
  private levels: number[] = []
  private audio: Uint8Array[] = []
  private dropped = 0             // frames of the recording no longer in memory (their text is settled)
  private settled = 0             // frames of the recording whose text is settled
  private frames = 0
  private quietSince = 0          // the recording's clock (ms) when speech was last heard
  private heardText = ""
  private committed = ""          // the settled text handed over so far
  private waiting = ""            // settled text no composer has taken yet
  private waitingSince = 0
  private timer?: ReturnType<typeof setInterval>
  private message?: string
  private trouble = false
  private v100?: string         // the V100's state when it cannot serve, from the last look or the last session
  private run = 0                 // which recording callbacks belong to
  private disposed = false

  constructor(private options: VoiceOptions, private hooks: Hooks) {}

  snapshot(): Snapshot {
    const view = this.phase === "idle" ? undefined : this.recognizer?.view()
    return { phase: this.phase, live: Boolean(this.capture?.alive), open: Boolean(this.capture?.open), levels: this.levels,
      tail: view?.tail ?? [], v100: this.v100, message: this.message, trouble: this.message ? this.trouble : undefined }
  }

  /** What the plugin last learnt of the V100 without a recording (undefined: it can serve). */
  setV100(reason: string | undefined) {
    if (reason === this.v100) return
    this.v100 = reason
    this.hooks.changed()
  }

  /** A few words for the user that are not a state (how to start, what is missing). */
  say(message: string | undefined, trouble = false) {
    this.message = message
    this.trouble = trouble
    this.hooks.changed()
  }

  /** Open the microphone and start recognising. Only a key press or a click gets here (Capture.start checks again). */
  start(gesture: Gesture) {
    if (this.disposed || !gesture || this.phase !== "idle") return
    // The V100 cannot serve: nothing would be transcribed, so the microphone stays closed (the line says why)
    if (this.v100) { this.message = undefined; this.hooks.refused?.(); return }
    this.reset()
    const run = ++this.run
    if (!this.options.remote) {
      this.say("没有语音识别服务", true)
      return
    }
    this.capture = new Capture(this.options.capture)
    this.set("arming")
    this.capture.start(gesture, {
      // The daemons hear of this recording only with its first sample: a microphone that does not open costs them
      // nothing, not even a session
      open: () => {
        if (run !== this.run || this.phase !== "arming") return
        this.recognizer = new Recognizer(this.options, () => { if (run === this.run) this.heard() })
        this.set("recording")
      },
      frame: (frame) => { if (run === this.run) this.frame(frame) },
      end: (end) => { if (run === this.run) this.ended(end) },
      // The echo canceller could not be used and the recording runs on the microphone as it is: one line, log only
      note: (record) => this.hooks.log?.(record),
    })
  }

  /** End the recording: the microphone closes at once, the last words are settled and handed over. */
  stop() {
    if (this.phase === "arming") { this.end(); return }
    if (this.phase !== "recording") return
    this.capture?.stop()
    this.finalise()
  }

  /** The page changed under the recording: everything stops and is dropped, nothing more is handed over. */
  abort() {
    if (this.phase !== "idle") this.end()
  }

  /** The plugin goes away (reload, exit): the same, for good. */
  dispose() {
    this.disposed = true
    this.end()
  }

  /** Back to idle; the recorder is killed, the audio dropped. What was said in `message` stays until the next start. */
  private end(message?: string, trouble = false) {
    this.run++
    this.capture?.stop()
    this.recognizer?.close()
    if (this.timer) { clearInterval(this.timer); this.timer = undefined }
    this.capture = undefined
    this.recognizer = undefined
    this.levels = []
    this.audio = []
    this.waiting = ""
    if (message) { this.message = message; this.trouble = trouble }
    this.set("idle")
  }

  private set(phase: Phase) {
    this.phase = phase
    this.hooks.changed()
  }

  private reset() {
    this.meter = new Meter()
    this.levels = []
    this.audio = []
    this.dropped = 0
    this.settled = 0
    this.frames = 0
    this.quietSince = 0
    this.heardText = ""
    this.committed = ""
    this.waiting = ""
    this.message = undefined
    this.trouble = false
    this.goneFor = undefined
  }

  private frame(frame: Uint8Array) {
    if (this.phase !== "recording" && this.phase !== "arming") return
    this.audio.push(frame)
    this.frames++
    this.recognizer?.audio(frame)
    const now = this.frames * FRAME_MS
    const levels = this.meter.push(frame)
    // A loud window keeps the recording open only while the daemon's own detector does not say "no speech": a video
    // or music is loud too, and would otherwise hold the microphone open to the limit. A daemon that does not say
    // (not connected yet, an older one) leaves it to the level alone, as before.
    const unheard = this.recognizer?.speech === false
    for (const level of levels) {
      this.levels.push(level.level)
      if (level.speech && !unheard) this.quietSince = now
    }
    if (this.levels.length > HISTORY) this.levels.splice(0, this.levels.length - HISTORY)
    const limit = this.options.limit ?? 300_000, silence = this.options.silence ?? 15_000
    if (now >= limit) { this.message = `到了 ${Math.round(limit / 60_000)} 分钟的上限，已停止`; this.stop(); return }
    if (now - this.quietSince >= silence) { this.message = `${Math.round(silence / 1000)} 秒没有声音，已停止`; this.stop(); return }
    if (levels.length) this.hooks.changed()
  }

  /** The daemons said something: settled text goes to the composer; new words count as speech (so a voice too quiet
   * for the level meter still keeps the recording open); no daemon left ends the live recognition. */
  private heard() {
    const recognizer = this.recognizer
    if (!recognizer || this.phase === "idle") return
    const view = recognizer.view()
    this.commit(view.confirmed, view.confirmedEnd)
    if (recognizer.gpu && this.phase !== "idle") { this.gpuGone(recognizer.gpu); return }
    if (this.phase === "recording" || this.phase === "arming") {
      const text = view.pieces.map((piece) => piece.text).join("")
      if (text !== this.heardText) { this.heardText = text; this.quietSince = this.frames * FRAME_MS }
      if (!recognizer.alive) {
        const error = recognizer.failure
        this.hooks.log?.({ event: "recognition-lost", code: error.code })
        this.capture?.stop()
        // The daemon did not answer, or went away: the V100's state is not known; the line says so until the next look
        const unreachable = /^(E[A-Z]+|TIMEOUT|CLOSED|SOCKET|STALLED|NO_TOKEN|TOKEN_MODE|UNAUTHORIZED)$/.test(error.code)
        if (unreachable) this.v100 = "UNREACHABLE"
        // Nothing worth recognising again was said yet
        if (this.frames * FRAME_MS < 1000 && !this.committed) { this.end(unreachable ? undefined : error.message, true); return }
        this.set("finalising")
        this.again(unreachable ? "" : error.message)
        return
      }
    }
    this.hooks.changed()
  }

  /** Hand over what the settled text has grown by. It only grows at its end; anything else is left to the end. */
  private commit(confirmed: string, end: number) {
    if (confirmed.length <= this.committed.length || !confirmed.startsWith(this.committed)) return
    this.give(confirmed.slice(this.committed.length))
    this.committed = confirmed
    // The audio of settled text is not needed again (unless the recording is to be kept)
    this.settled = Math.max(this.settled, Math.min(this.frames, Math.floor(end / FRAME_MS)))
    if (!this.options.keep && this.settled > this.dropped) { this.audio.splice(0, this.settled - this.dropped); this.dropped = this.settled }
  }

  /** Text for the composer, in order; when there is no composer right now it waits a little for one. */
  private give(text: string) {
    if (!text) return
    if (!this.waiting && this.hooks.insert(text)) return
    if (!this.waiting) this.waitingSince = Date.now()
    this.waiting += text
    this.timer ??= setInterval(() => this.flush(), 300)
  }

  private flush(): boolean {
    if (this.waiting && this.hooks.insert(this.waiting)) this.waiting = ""
    if (!this.waiting && this.timer) { clearInterval(this.timer); this.timer = undefined }
    if (this.waiting && Date.now() - this.waitingSince > (this.options.hold ?? 15_000)) {
      this.waiting = ""
      if (this.timer) { clearInterval(this.timer); this.timer = undefined }
      this.message = "没有输入框，最后的文字没有放进去"
      this.trouble = true
    }
    if (!this.waiting && this.phase === "finalising" && this.closing) this.closing()
    return !this.waiting
  }
  private closing?: () => void

  /** The V100 stopped serving (or never could): the microphone closes, the settled text stays, the open segment's
   * words are dropped (only the V100 makes text), and the line says why. */
  private gpuGone(reason: string) {
    if (this.goneFor) return
    this.goneFor = reason
    this.hooks.log?.({ event: "v100-not-serving", reason })
    this.v100 = reason
    this.message = undefined                  // the symbol turns red; no words (the user: "不需要那么多文字")
    this.capture?.stop()
    // What the V100 decoded before it left is still on its way: it is taken, then the recording ends
    if (this.phase === "recording" || this.phase === "arming") this.finalise()
    else this.hooks.changed()
  }
  private goneFor?: string

  private ended(end: CaptureEnd) {
    if (end.why === "stopped") return
    if (end.why === "unavailable") {
      const problem = end.problem ?? "recorder-failed"
      this.hooks.log?.({ event: "microphone-unavailable", problem, detail: end.detail })
      this.end(unavailable(problemText(problem)), true)
      return
    }
    // The microphone went away in the middle: what was said is kept
    this.hooks.log?.({ event: "microphone-gone", detail: end.detail })
    this.message = "麦克风断开了，已停止"
    this.finalise()
  }

  private finalise() {
    const run = this.run
    this.set("finalising")
    const recognizer = this.recognizer!
    recognizer.finish().then((result) => { if (run === this.run) this.done(result.text) },
      (error) => {
        if (run !== this.run) return
        if (recognizer.gpu) { this.gpuGone(recognizer.gpu); this.done(this.committed) }
        else this.again(sentence(error))
      })
  }

  /** The live recognition did not finish: what is not settled yet is recognised once more from the audio in memory. */
  private again(why: string) {
    const run = this.run
    const pcm = concat(this.audio.slice(this.settled - this.dropped))
    this.recognizer?.close()
    if (pcm.length < 300 * (FRAME_BYTES / FRAME_MS)) { this.done(this.committed, this.committed ? undefined : why); return }
    again(this.options, pcm).then((result) => {
      if (run !== this.run) return
      const seam = this.committed && result.text && latin.test(this.committed[this.committed.length - 1]) && latin.test(result.text[0]) ? " " : ""
      this.done(this.committed + seam + result.text)
    }, (error) => {
      if (run !== this.run) return
      const code = error instanceof VoiceError ? error.code : String(error)
      this.hooks.log?.({ event: "second-try-failed", code })
      if (code.startsWith("GPU_")) this.v100 = code
      if (this.v100) { this.done(this.committed); return }        // the red symbol says it
      this.done(this.committed, `这段没有转出来：${sentence(error)}`)
    })
  }

  /** The whole text is settled: the rest goes to the composer, everything else is dropped. */
  private done(text: string, failure?: string) {
    const whole = this.committed ? text : text.trimStart()
    if (whole.startsWith(this.committed)) this.give(whole.slice(this.committed.length).trimEnd())
    this.committed = whole
    if (failure) { this.message = failure; this.trouble = true }
    else if (!whole.trim() && !this.message && !this.v100) this.message = "没有听到说话"
    const close = () => {
      this.closing = undefined
      this.keep(whole.trim())
      this.end()
    }
    if (this.waiting) this.closing = close
    else close()
  }

  /** Opt-in: the recording and its text as files only the user can read. */
  private keep(text: string) {
    const dir = this.options.keep
    if (!dir || !this.audio.length || !text) return
    try {
      mkdirSync(dir, { recursive: true, mode: 0o700 })
      const name = new Date().toISOString().replace(/[:.]/g, "-")
      const pcm = concat(this.audio)
      writeFileSync(join(dir, `${name}.wav`), Buffer.concat([wavHeader(pcm.length), pcm]), { mode: 0o600 })
      writeFileSync(join(dir, `${name}.json`), JSON.stringify({ text, ms: this.frames * FRAME_MS,
        language: this.options.language ?? "zh" }) + "\n", { mode: 0o600 })
      chmodSync(join(dir, `${name}.wav`), 0o600)
      chmodSync(join(dir, `${name}.json`), 0o600)
    } catch {}
  }
}

const sentence = (error: unknown) => (error instanceof VoiceError || error instanceof Error ? error.message : "") || "识别出错了"

function concat(parts: Uint8Array[]): Uint8Array {
  const out = new Uint8Array(parts.reduce((size, part) => size + part.length, 0))
  let at = 0
  for (const part of parts) { out.set(part, at); at += part.length }
  return out
}

function wavHeader(bytes: number): Buffer {
  const header = Buffer.alloc(44)
  header.write("RIFF", 0); header.writeUInt32LE(36 + bytes, 4); header.write("WAVEfmt ", 8)
  header.writeUInt32LE(16, 16); header.writeUInt16LE(1, 20); header.writeUInt16LE(1, 22); header.writeUInt32LE(16000, 24)
  header.writeUInt32LE(32000, 28); header.writeUInt16LE(2, 32); header.writeUInt16LE(16, 34)
  header.write("data", 36); header.writeUInt32LE(bytes, 40)
  return header
}
