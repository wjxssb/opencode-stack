// The microphone: one child process (pw-record on PipeWire's default source) whose output is the recording, cut into
// 20 ms frames of 16-bit, 16 kHz, one channel. Nothing else in the plugin can hear anything.
//
// Three rules of the user's (2026-11-12, the voice design's privacy part):
//   - The microphone opens only from a key press or a click this plugin handled itself. start() wants that event; a
//     command dispatched by a program (the server can dispatch command ids) carries none and cannot open it.
//   - Only the default source, and never a monitor: a monitor is what the speakers play (the agent screen's sound,
//     a video), not a microphone.
//   - The child is killed on stop, cancel, leaving the page, a plugin reload and exit, and "recording" on the screen
//     means exactly that this child is alive.
//
// Since 0.5.0 what the machine itself plays is taken out of the recording. Since 0.5.1 by subtraction (canceller.ts):
// the recorder is one node with three channels, the checked microphone and the default sink's monitor left and
// right, linked by this plugin (aec.ts) and gone with the recorder; the monitor is the canceller's REFERENCE and
// nothing else: its samples are used for the subtraction in this file and go nowhere from here (not to the
// recognition, not to a kept recording, not to a file). The option aec { engine: "webrtc" } keeps 0.5.0's way
// (PipeWire's echo-cancel module as a helper process). When a canceller cannot be used the recorder records the
// microphone as it is, and the log says so in one line.
//
// Nothing of the hand-wired recorder is passed on before the graph has shown that it is wired as checked (its first
// channel fed by the checked microphone and by nothing else): what it records until then is held here, in memory,
// and then either released whole (the start of a dictation is not lost) or thrown away with the recorder.
import { spawn, type ChildProcess } from "node:child_process"
import { existsSync } from "node:fs"
import { AEC_SOURCE, aecOptions, fed, flowing, graphNow, Helper, link, miswired, wiring, type AecOptions } from "./aec"
import { Canceller } from "./canceller"

export const FRAME_BYTES = 640           // 20 ms
export const FRAME_MS = 20

/** A key press or a click the plugin handled: the only thing that may open the microphone. */
export type Gesture = { readonly by: "key" | "pointer" }

/** The gesture in an event a handler was called with; undefined for a call that carried no real event. */
export function gestureOf(event: unknown): Gesture | undefined {
  if (!event || typeof event !== "object") return undefined
  const e = event as Record<string, unknown>
  if (typeof e.name === "string" && (typeof e.sequence === "string" || typeof e.raw === "string")) return { by: "key" }
  if (typeof e.x === "number" && typeof e.y === "number" && typeof e.type === "string") return { by: "pointer" }
  return undefined
}

export type Source = { name: string; kind: string; label: string }

/** PipeWire's default source out of `wpctl inspect @DEFAULT_AUDIO_SOURCE@`. */
export function parseSource(text: string): Source | undefined {
  const field = (key: string) => text.match(new RegExp(`^[ *]*${key.replace(/\./g, "\\.")} = "(.*)"\\s*$`, "m"))?.[1]
  const name = field("node.name")
  if (!name) return undefined
  return { name, kind: field("media.class") ?? "", label: field("node.description") ?? field("node.nick") ?? name }
}

/** What kept the microphone from opening, as a class: the bar shows the class's few words (problemText), and the
 * recorder's or PipeWire's own words go to the log only (2026-11-12, after the live check: one short sentence, in
 * Chinese, never the raw error on the screen). */
export type Problem =
  | "pipewire-missing" | "pipewire-unreachable" | "no-source" | "monitor" | "not-a-source" | "bad-name"
  | "recorder-missing" | "recorder-failed" | "no-device" | "busy" | "denied" | "silent" | "format"

const PROBLEMS: Record<Problem, string> = {
  "pipewire-missing": "这台机器没有 PipeWire",
  "pipewire-unreachable": "连不上 PipeWire",
  "no-source": "找不到输入设备",
  "monitor": "默认输入是扬声器回放",
  "not-a-source": "默认输入不是麦克风",
  "bad-name": "默认输入的名字无法识别",
  "recorder-missing": "找不到录音程序",
  "recorder-failed": "打不开输入设备",
  "no-device": "找不到输入设备",
  "busy": "输入设备正被占用",
  "denied": "没有使用输入设备的权限",
  "silent": "输入设备没有声音数据",
  "format": "录音格式不对",
}
/** The few words for a problem: Chinese, short, no colon (the bar puts 「麦克风不可用：」 in front). */
export const problemText = (problem: Problem) => PROBLEMS[problem]
export const PROBLEM_LIST = Object.keys(PROBLEMS) as Problem[]

/** The class of a recorder that ended before its first sample, from what it said on its error output. */
export function classify(said: string): Problem {
  if (/no such (device|node|target|file)|not found|unknown (target|node)|no node|can't find|cannot find|target .*(missing|not)/i.test(said)) return "no-device"
  if (/busy|in use|resource temporarily unavailable/i.test(said)) return "busy"
  if (/permission|denied|not allowed|not permitted/i.test(said)) return "denied"
  return "recorder-failed"
}

/** Why a source is not recorded from, or undefined for a microphone. */
export function refusal(source: Source | undefined): Problem | undefined {
  if (!source) return "no-source"
  if (/\.monitor$/i.test(source.name) || /monitor/i.test(source.kind)) return "monitor"
  if (!/^Audio\/(Source|Duplex)(\/|$)/.test(source.kind)) return "not-a-source"
  if (!/^[\w.:+-]+$/.test(source.name)) return "bad-name"
  return undefined
}

/** The recording command for a source: its samples on standard output, nothing in a file. `pinned`: the recorder
 * may not be moved to another source when this one goes away (the canceller's source: were it to end, the session
 * manager would otherwise link the recorder to whatever the default source then is); it ends instead. */
export function recordCommand(source: Pick<Source, "name">, unbuffer = existsSync("/usr/bin/stdbuf"), pinned = false): string[] {
  // pw-record writes "-" as bare samples through stdio; without stdbuf they would arrive in blocks of 128 ms
  return [...(unbuffer ? ["/usr/bin/stdbuf", "-o0"] : []), "pw-record", "--target", source.name, "--rate", "16000",
    "--channels", "1", "--format", "s16", "--latency", "20ms", "--media-role", "Communication",
    ...(pinned ? ["-P", "{ node.dont-reconnect = true }"] : []), "-"]
}

/** The recording command of the subtracting canceller: one node of three channels (the microphone, the reference
 * left and right) that the session manager links to nothing by itself (target 0); this plugin links it (aec.ts). */
export function subtractCommand(node: string, unbuffer = existsSync("/usr/bin/stdbuf")): string[] {
  return [...(unbuffer ? ["/usr/bin/stdbuf", "-o0"] : []), "pw-record", "--target", "0", "-P", `{ node.name = ${node} node.description = "OpenCode voice" }`,
    "--rate", "16000", "--channels", "3", "--channel-map", "AUX0,AUX1,AUX2", "--format", "s16", "--latency", "20ms", "--media-role", "Communication", "-"]
}

let recorders = 0

/** The most of an unverified recorder's sound that is held (3 s of three channels); the oldest goes first. */
const HELD_MOST = 3 * 16000 * 6

/** Bytes of one sample of the hand-wired recorder's stream: three channels of 16 bits. */
const SAMPLE = 6

/** The hand-wired recorder's stream while its wiring is not verified: held, the oldest thrown away beyond `most`,
 * all of it thrown away when the plugin's own links are asked for. A pipe cuts the stream where it likes, so what is
 * thrown away need not end at a sample's end: whatever is kept, and whatever is passed on afterwards, begins at a
 * sample's first byte (the bytes up to there are thrown away too). Else the canceller would read every sample of
 * the recording two or four bytes off, a monitor channel as the microphone. */
export class Held {
  private pieces: Uint8Array[] = []
  private from = 0                 // the stream's offset of the first held byte
  private seen = 0                 // bytes of the stream so far
  private skip = 0                 // bytes still to throw away before a sample begins
  private released = false
  /** Bytes held now, and bytes thrown away so far (whole samples). */
  bytes = 0
  dropped = 0

  constructor(private readonly most = HELD_MOST) {}

  /** The stream's next bytes. Held (nothing is returned) until release(); after it, the bytes to pass on. */
  push(chunk: Uint8Array): Uint8Array | undefined {
    let at = this.seen
    this.seen += chunk.length
    if (this.skip) {
      const cut = Math.min(this.skip, chunk.length)
      chunk = chunk.subarray(cut); at += cut; this.skip -= cut; this.dropped += cut
    }
    if (this.released) return chunk
    if (!chunk.length) return undefined
    if (!this.pieces.length) this.from = at
    this.pieces.push(chunk.slice())
    this.bytes += chunk.length
    if (this.bytes > this.most && this.pieces.length > 1) {
      while (this.bytes > this.most && this.pieces.length > 1) this.forget(this.pieces[0].length)
      this.align()
    }
    return undefined
  }

  /** Everything held is thrown away (it came through none of the plugin's links). */
  linking() {
    if (this.released) return
    this.dropped += this.bytes
    this.pieces = []; this.bytes = 0; this.from = this.seen
    this.align()
  }

  /** What is held, from a sample's first byte on; from now on push() passes the stream on. */
  release(): Uint8Array[] {
    const pieces = this.pieces
    this.pieces = []; this.bytes = 0; this.released = true
    return pieces
  }

  /** The first `count` held bytes are thrown away. */
  private forget(count: number) {
    while (count > 0 && this.pieces.length) {
      const first = this.pieces[0], cut = Math.min(count, first.length)
      if (cut === first.length) this.pieces.shift()
      else this.pieces[0] = first.subarray(cut)
      this.bytes -= cut; this.dropped += cut; this.from += cut; count -= cut
    }
  }

  /** After something was thrown away: up to the next sample's first byte goes too (out of what is held, and, when
   * nothing is held, out of what comes next). */
  private align() {
    const odd = (SAMPLE - (this.from % SAMPLE)) % SAMPLE
    const have = Math.min(odd, this.bytes)
    this.forget(have)
    this.skip = odd - have
  }
}

/** What the hand-wired recorder gave before its wiring was verified, and what became of it. */
export type Wiring = {
  /** Milliseconds from the recorder's first samples to the verified wiring. */
  checkedAfterMs: number
  /** Milliseconds of sound that were held meanwhile and released then. */
  releasedMs: number
  /** Milliseconds of sound thrown away: what arrived before this plugin's own links were asked for, and what was
   * held beyond HELD_MOST. */
  droppedMs: number
  /** The same in bytes of the three-channel stream: always whole samples. */
  droppedBytes: number
}

/** The canceller's source as something to record: checked like any source (refusal()). */
export const CANCELLED: Source = { name: AEC_SOURCE, kind: "Audio/Source", label: "OpenCode voice (echo cancelled)" }
/** Frames (20 ms each) after which a canceller that has given nothing but zeros is given up: one second. */
export const SILENT_FRAMES = 50

/** Takes a recorder's output and gives 16-bit little-endian samples: bare samples pass, and a WAV or AU header (what
 * other recorders, or another pw-record, put in front) is read and removed. Throws on a sound that is not 16 kHz,
 * one channel, 16 bits. */
export class Samples {
  private pending: Buffer | undefined = Buffer.alloc(0)
  private swap = false
  private carry: number | undefined

  push(chunk: Uint8Array): Uint8Array {
    if (this.pending) {
      this.pending = Buffer.concat([this.pending, chunk])
      const body = this.header(this.pending)
      if (body === undefined) return new Uint8Array(0)
      this.pending = undefined
      chunk = body
    }
    if (!this.swap) return chunk
    // AU samples are big-endian
    const bytes = this.carry === undefined ? chunk : Buffer.concat([Buffer.from([this.carry]), chunk])
    const even = bytes.length & ~1
    this.carry = even < bytes.length ? bytes[even] : undefined
    const out = new Uint8Array(even)
    for (let at = 0; at < even; at += 2) { out[at] = bytes[at + 1]; out[at + 1] = bytes[at] }
    return out
  }

  /** What follows the header, or undefined while the header is not complete. */
  private header(data: Buffer): Uint8Array | undefined {
    if (data.length < 4) return undefined
    const magic = data.toString("latin1", 0, 4)
    if (magic === ".snd") {
      if (data.length < 24) return undefined
      const offset = data.readUInt32BE(4), encoding = data.readUInt32BE(12), rate = data.readUInt32BE(16), channels = data.readUInt32BE(20)
      if (encoding !== 3 || rate !== 16000 || channels !== 1) throw new Error(`recorder format ${encoding}/${rate}/${channels}`)
      if (data.length < offset) return undefined
      this.swap = true
      return data.subarray(offset)
    }
    if (magic === "RIFF") {
      for (let at = 12; ; ) {
        if (data.length < at + 8) return undefined
        const id = data.toString("latin1", at, at + 4), size = data.readUInt32LE(at + 4)
        if (id === "data") return data.subarray(at + 8)
        if (id === "fmt ") {
          if (data.length < at + 24) return undefined
          const format = data.readUInt16LE(at + 8), channels = data.readUInt16LE(at + 10), rate = data.readUInt32LE(at + 12), bits = data.readUInt16LE(at + 22)
          if ((format !== 1 && format !== 0xfffe) || rate !== 16000 || channels !== 1 || bits !== 16) throw new Error(`recorder format ${format}/${rate}/${channels}/${bits}`)
        }
        at += 8 + size + (size & 1)
      }
    }
    return data
  }
}

/** Cuts a stream of bytes into frames of 20 ms. */
export class Frames {
  private rest = Buffer.alloc(0)
  push(chunk: Uint8Array): Uint8Array[] {
    const data = this.rest.length ? Buffer.concat([this.rest, chunk]) : Buffer.from(chunk)
    const out: Uint8Array[] = []
    let at = 0
    for (; at + FRAME_BYTES <= data.length; at += FRAME_BYTES) out.push(new Uint8Array(data.subarray(at, at + FRAME_BYTES)))
    this.rest = Buffer.from(data.subarray(at))
    return out
  }
}

export type CaptureOptions = {
  /** The recorder, for tests: a command that writes the samples to its standard output. No source is asked for. */
  command?: string[]
  /** The command that prints the default source (default: wpctl inspect @DEFAULT_AUDIO_SOURCE@). */
  probe?: string[]
  /** Milliseconds a recorder may take to give its first samples. */
  patience?: number
  env?: Record<string, string | undefined>
  /** The echo canceller in front of the recorder (aec.ts); undefined or false: the microphone as it is. */
  aec?: AecOptions | false
  /** For tests: the recorder instead of pw-record, started after the source was asked for (and the canceller
   * started); "{target}" in it is replaced by the name of the node that is recorded. */
  recorder?: string[]
}

/** How the microphone is recorded, from the plugin's options (cli.json): a tests' recorder (`capture.command`) as it
 * is given; otherwise through the echo canceller unless the option `aec` is false. */
export function recording(options: any): CaptureOptions {
  const given = options?.capture && typeof options.capture === "object" ? options.capture : undefined
  if (given?.command) return given
  return { ...given, aec: given?.aec === false || options?.aec === false ? undefined : aecOptions(given?.aec ?? options?.aec) }
}

export type CaptureEnd = {
  /** stopped: the plugin ended it. gone: the recorder ended by itself. unavailable: it never gave a sample. */
  why: "stopped" | "gone" | "unavailable"
  /** For unavailable: what kept the microphone from opening. */
  problem?: Problem
  /** What the recorder or PipeWire said, for the log only: never shown. */
  detail?: string
}

export type CaptureHandlers = {
  /** The first samples arrived: the microphone is open. */
  open?(source: Source | undefined): void
  frame(frame: Uint8Array, capturedAt: number): void
  end(end: CaptureEnd): void
  /** Something for the log (never for the screen): the canceller could not be used, and why. */
  note?(record: Record<string, unknown>): void
}

const live = new Set<ChildProcess>()
let exitHook = false
const killAll = () => { for (const child of live) { try { child.kill("SIGKILL") } catch {} } }

/** Every recorder this process started that is still alive. The bar's dot may be lit only while this is not 0. */
export const liveRecorders = () => live.size

const firstLine = (text: string) => text.split("\n").map((line) => line.trim()).find(Boolean)?.slice(0, 120)

/** One recording. */
/** The two moments of a hand-wired recorder's wiring that its held sound waits for. */
type Trust = { linking: () => void; verified: () => void }

export class Capture {
  private child?: ChildProcess
  private helper?: Helper
  private ended = false
  private started = false
  private opened = false
  private timer?: ReturnType<typeof setTimeout>
  private finish?: (end: CaptureEnd) => void
  source?: Source
  /** Whether what the machine plays is being taken out of the recording (either canceller). */
  cancelled = false
  /** The hand-wired recorder: how long its wiring took to verify, and how much sound was held for it. */
  wiring?: Wiring

  constructor(private options: CaptureOptions = {}) {}

  /** Whether the recorder (or, right before it, its echo canceller) is running: the microphone is, or is about to
   * be, open. */
  get alive() { return (Boolean(this.child) || Boolean(this.helper?.alive)) && !this.ended }
  /** Whether samples have arrived. */
  get open() { return this.opened && this.alive }

  /** Starts the recorder. Without a gesture it throws: nothing but a key or a click opens the microphone. */
  start(gesture: Gesture, handlers: CaptureHandlers): void {
    if (gesture?.by !== "key" && gesture?.by !== "pointer") throw new Error("the microphone opens only from a key press or a click")
    if (this.started) throw new Error("a recording starts once")
    this.started = true
    const end = (result: CaptureEnd) => {
      if (this.ended) return
      this.ended = true
      if (this.timer) clearTimeout(this.timer)
      const child = this.child
      if (child) { live.delete(child); kill(child) }
      this.helper?.stop()
      handlers.end(result)
    }
    this.finish = end
    if (this.ended) { this.ended = false; end({ why: "stopped" }); return }
    const run = (command: string[], subtract?: { make: () => Canceller; connected: () => void }): Trust | undefined => {
      let child: ChildProcess
      try {
        child = spawn(command[0], command.slice(1), { stdio: ["ignore", "pipe", "pipe"], env: { ...process.env, ...this.options.env } as NodeJS.ProcessEnv })
      } catch (error) {
        end({ why: "unavailable", problem: "recorder-failed", detail: (error as Error).message })
        return undefined
      }
      this.child = child
      live.add(child)
      if (!exitHook) { exitHook = true; process.on("exit", killAll) }
      const samples = new Samples(), frames = new Frames()
      // Through the canceller: its first second is watched. Nothing but zeros while its nodes are not all running means
      // it gives silence, not the microphone (its reference does not flow): the recording goes on without it.
      let watched = this.cancelled && !subtract ? 0 : SILENT_FRAMES, sound = false
      let said = "", asked = 0
      // The hand-wired recorder: held until its wiring is verified (trust.verified()), then through a fresh canceller
      let canceller: Canceller | undefined
      const held = subtract ? new Held() : undefined
      let holding = Boolean(subtract), firstAt: number | undefined
      const take = (given: Uint8Array, endMs = Date.now()) => {
        let pcm = given
        // Three channels from the hand-wired recorder: the reference is subtracted here and ends here
        if (canceller) {
          pcm = canceller.push(pcm)
          // The hand-wired recorder does not end when its microphone is unplugged: its channel just gives zeros. A
          // second of nothing but zeros (and every further second of it): is the microphone still linked?
          const silent = canceller.micSilentMs
          if (silent < asked) asked = 0
          if (silent >= asked + 1000) { asked = silent; subtract?.connected() }
        }
        const batch = frames.push(pcm)
        let at = endMs - batch.length * 20
        for (const frame of batch) {
          if (this.ended || child !== this.child) return
          if (this.timer) { clearTimeout(this.timer); this.timer = undefined }
          if (!this.opened) { this.opened = true; handlers.open?.(this.source) }
          handlers.frame(frame, at / 1000)
          at += 20
          if (watched < SILENT_FRAMES) {
            sound ||= frame.some((byte) => byte !== 0)
            if (++watched === SILENT_FRAMES && !sound) {
              // A quiet room behind the noise suppression can be all zeros too: the graph says which it is
              const aec = this.options.aec || undefined
              void graphNow(aec?.dump, this.options.env).then((graph) => {
                if (this.ended || child !== this.child || (graph && flowing(graph))) return
                without("the canceller gave only silence for a second and is not running", "aec-silent")
              })
            }
          }
        }
      }
      child.stderr?.on("data", (chunk: Buffer) => { if (said.length < 2000) said += chunk.toString("utf8") })
      child.stdout?.on("data", (chunk: Buffer) => {
        if (this.ended || child !== this.child) return
        let pcm: Uint8Array
        try { pcm = samples.push(chunk) } catch (error) { end({ why: "unavailable", problem: "format", detail: (error as Error).message }); return }
        if (held) {
          // not verified yet: nothing of it goes anywhere (and whatever is kept begins at a sample's first byte). The
          // recorder gives sound, so it is no silent device: its watchdog ends, and the wiring's own deadline decides
          // (Codex on #77, round 3: with a wiring deadline longer than the watchdog the whole dictation ended as
          // "silent" instead of going on with the plain microphone).
          if (pcm.length) {
            firstAt ??= Date.now()
            if (this.timer) { clearTimeout(this.timer); this.timer = undefined }
          }
          const pass = held.push(pcm)
          if (!pass) return
          pcm = pass
        }
        take(pcm)
      })
      const trust: Trust = {
        // This plugin's own links are about to be asked for: what the recorder gave before that came through none of
        // them (a node without links gives nothing, or silence), and is not kept
        linking: () => held?.linking(),
        // The graph shows the recorder wired as checked: a fresh canceller, and what was held goes through it first
        verified: () => {
          if (!held || !holding || !subtract || this.ended || child !== this.child) return
          holding = false
          const releasedMs = Math.round(held.bytes / 96)
          const pieces = held.release()
          canceller = subtract.make()
          this.wiring = { checkedAfterMs: firstAt === undefined ? 0 : Date.now() - firstAt, releasedMs, droppedMs: Math.round(held.dropped / 96), droppedBytes: held.dropped }
          // Restamp the held burst along the sample clock instead of dating every frame at verification.
          let endMs = Date.now() - releasedMs
          for (const piece of pieces) {
            if (this.ended || child !== this.child) return
            endMs += piece.byteLength / 96
            take(piece, endMs)
          }
        },
      }
      child.once("error", (error: NodeJS.ErrnoException) => { if (child === this.child) end({ why: "unavailable",
        problem: error.code === "ENOENT" ? "recorder-missing" : "recorder-failed", detail: `${command[0]}: ${error.message}` }) })
      child.once("close", (code, signal) => {
        live.delete(child)
        if (child !== this.child) return                       // a recorder this recording has already replaced
        if (this.opened) end({ why: "gone", detail: firstLine(said) ?? `exit ${signal ?? code}` })
        else end({ why: "unavailable", problem: classify(said), detail: firstLine(said) ?? `exit ${signal ?? code}` })
      })
      if (this.timer) clearTimeout(this.timer)
      this.timer = setTimeout(() => end({ why: "unavailable", problem: "silent", detail: `no sample in ${this.options.patience ?? 3000} ms` }), this.options.patience ?? 3000)
      return trust
    }
    const record = (target: Pick<Source, "name">, pinned = false) =>
      this.options.recorder ? this.options.recorder.map((part) => part.replaceAll("{target}", target.name)) : recordCommand(target, undefined, pinned)
    /** The recording goes on (or starts) on the microphone as it is: the canceller is ended, the log gets a line. */
    const without = (detail: string, event = "aec-unavailable") => {
      handlers.note?.({ event, detail })
      const helper = this.helper, child = this.child
      this.helper = undefined
      this.cancelled = false
      if (helper) { helper.onExit = undefined; helper.stop() }
      if (child) { this.child = undefined; live.delete(child); kill(child) }
      if (!this.ended && this.source) run(record(this.source))
    }
    if (this.options.command) { run(this.options.command); return }
    // Which source the default is, asked without blocking the screen; asking does not open the microphone
    void defaultSource(this.options).then((found) => {
      if (this.ended) return
      const refused = "problem" in found ? found.problem : refusal(found.source)
      if (refused) { end({ why: "unavailable", problem: refused, detail: "problem" in found ? found.detail : found.source ? `${found.source.name} (${found.source.kind})` : undefined }); return }
      const source = this.source = (found as { source: Source }).source
      const aec = this.options.aec
      if (!aec) { run(record(source)); return }
      if (aec.engine !== "webrtc") {
        // The subtracting canceller: which output plays (its monitor is the reference), then the recorder, then its links
        void defaultSource({ ...this.options, probe: aec.sink ?? ["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"] }).then((out) => {
          if (this.ended) return
          const sink = "source" in out ? out.source : undefined
          if (!sink || !/^Audio\/(Sink|Duplex)(\/|$)/.test(sink.kind) || !/^[\w.:+-]+$/.test(sink.name)) { without("no output to take the reference from"); return }
          const node = `opencode-voice-rec-${process.pid}-${++recorders}`
          this.cancelled = true
          let wired = false
          const trust = run(this.options.recorder ? record({ name: node }) : subtractCommand(node), {
            make: () => new Canceller({ residue: aec.residue }),
            connected: () => {
              if (!wired || !mine()) return
              void graphNow(aec.dump, this.options.env).then((graph) => {
                // as a recorder that ended under the recording: the microphone is gone
                if (mine() && graph && !fed(graph, node, source.name)) end({ why: "gone", detail: "the microphone is no longer connected to the recorder" })
              })
            },
          })
          const child = this.child, until = Date.now() + (aec.patience ?? 1500)
          const mine = () => !this.ended && child !== undefined && child === this.child
          // However the graph answers (or does not), the wiring is decided by its deadline and a little more: then the
          // plain microphone, never a recording held for ever
          const late = setTimeout(() => { if (mine() && !wired) without("the recorder's wiring was not verified in time") }, (aec.patience ?? 1500) + 2500)
          late.unref?.()
          const wire = () => {
            if (!mine()) return
            void graphNow(aec.dump, this.options.env).then((graph) => {
              if (!mine()) return
              const plan = graph ? wiring(graph, node, source.name, sink.name) : { wait: "the graph could not be read" }
              if ("pairs" in plan) {
                trust?.linking()
                void link(plan.pairs, aec.link, this.options.env).then((failed) => {
                  if (!mine()) return
                  if (failed) { without(`the recorder could not be linked: ${failed}`); return }
                  // What is recorded is what was checked: the microphone on the first channel, the monitor on the others
                  void graphNow(aec.dump, this.options.env).then((after) => {
                    if (!mine()) return
                    const wrong = after ? miswired(after, node, source.name, sink.name) : "the graph could not be read"
                    if (wrong) without(wrong)
                    else { wired = true; trust?.verified() }
                  })
                })
                return
              }
              if ("never" in plan || Date.now() >= until) { without("never" in plan ? plan.never : plan.wait); return }
              setTimeout(wire, 30)
            })
          }
          setTimeout(wire, 20)
        })
        return
      }
      // The canceller first; the recorder on its source once the graph shows it in place
      const helper = this.helper = new Helper(aec, source.name, this.options.env)
      void helper.start().then((state) => {
        if (this.ended || this.helper !== helper) { helper.stop(); return }
        if (!state.ready) { without(state.detail); return }
        if (refusal(CANCELLED)) { without("the canceller's source is not a source"); return }
        this.cancelled = true
        // The canceller gone under the recording: the microphone is gone
        helper.onExit = (detail) => end(this.opened ? { why: "gone", detail: `canceller: ${detail}` } : { why: "unavailable", problem: "recorder-failed", detail: `canceller: ${detail}` })
        run(record(CANCELLED, true))
      })
    })
  }

  /** Ends the recording and kills the recorder (and its echo canceller). */
  stop(): void {
    if (this.finish) this.finish({ why: "stopped" })
    else this.ended = true
  }
}

function kill(child: ChildProcess) {
  if (child.exitCode !== null || child.signalCode !== null) return
  try { child.kill("SIGTERM") } catch {}
  const hard = setTimeout(() => { try { child.kill("SIGKILL") } catch {} }, 400)
  hard.unref?.()
  child.once("close", () => clearTimeout(hard))
}

/** PipeWire's default source, or why there is none. Asking does not open the microphone. */
export function defaultSource(options: CaptureOptions = {}): Promise<{ source: Source | undefined } | { problem: Problem; detail?: string }> {
  const probe = options.probe ?? ["wpctl", "inspect", "@DEFAULT_AUDIO_SOURCE@"]
  return new Promise((resolve) => {
    let child: ChildProcess
    try {
      child = spawn(probe[0], probe.slice(1), { stdio: ["ignore", "pipe", "pipe"], env: { ...process.env, ...options.env } as NodeJS.ProcessEnv })
    } catch (error) {
      resolve({ problem: "pipewire-unreachable", detail: (error as Error).message })
      return
    }
    let out = "", said = ""
    const timer = setTimeout(() => { try { child.kill("SIGKILL") } catch {}; resolve({ problem: "pipewire-unreachable", detail: `${probe[0]}: no answer in 2 s` }) }, 2000)
    child.stdout?.on("data", (chunk: Buffer) => { if (out.length < 65536) out += chunk.toString("utf8") })
    child.stderr?.on("data", (chunk: Buffer) => { if (said.length < 2000) said += chunk.toString("utf8") })
    child.once("error", (error: NodeJS.ErrnoException) => {
      clearTimeout(timer)
      resolve(error.code === "ENOENT" ? { problem: "pipewire-missing", detail: `${probe[0]}: not found` } : { problem: "pipewire-unreachable", detail: error.message })
    })
    child.once("close", (code) => {
      clearTimeout(timer)
      resolve(code === 0 ? { source: parseSource(out) } : { problem: "pipewire-unreachable", detail: firstLine(said) ?? `${probe[0]} exit ${code}` })
    })
  })
}
