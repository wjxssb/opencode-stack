// The speech recognition daemon's client: the wire protocol of asr-node (PROTOCOL.md: frames of JSON and of samples
// over a Unix socket, a bearer token in the first message), one streaming session or one whole-clip request per
// connection.
//
// Endpoints name their recognition tier. Do not submit audio to a different tier on failure.
import { connect, type Socket } from "node:net"
import { readFileSync, statSync } from "node:fs"

export const T_JSON = 0x4a
export const T_AUDIO = 0x41
export const MAX_FRAME = 65536
export const BYTES_PER_MS = 32

export type Message = { type: string; [key: string]: any }

export function encodeJson(message: Message): Buffer {
  const body = Buffer.from(JSON.stringify(message), "utf8")
  if (body.length > MAX_FRAME) throw new Error("message too large")
  const head = Buffer.alloc(5)
  head[0] = T_JSON
  head.writeUInt32BE(body.length, 1)
  return Buffer.concat([head, body])
}

export function encodeAudio(pcm: Uint8Array): Buffer {
  if (pcm.length % 2 || pcm.length > MAX_FRAME) throw new Error("audio frame must be even and at most 65536 bytes")
  const head = Buffer.alloc(5)
  head[0] = T_AUDIO
  head.writeUInt32BE(pcm.length, 1)
  return Buffer.concat([head, pcm])
}

/** Reads the daemon's frames out of the bytes as they arrive. Throws on anything that is not a frame. */
export class Decoder {
  private buffer = Buffer.alloc(0)
  push(chunk: Uint8Array): Message[] {
    this.buffer = this.buffer.length ? Buffer.concat([this.buffer, chunk]) : Buffer.from(chunk)
    const out: Message[] = []
    for (;;) {
      if (this.buffer.length < 5) return out
      const type = this.buffer[0], length = this.buffer.readUInt32BE(1)
      if ((type !== T_JSON && type !== T_AUDIO) || length > MAX_FRAME) throw new Error("not a frame of the protocol")
      if (this.buffer.length < 5 + length) return out
      const body = this.buffer.subarray(5, 5 + length)
      this.buffer = this.buffer.subarray(5 + length)
      if (type !== T_JSON) continue                    // the daemon sends no audio; ignored
      const message = JSON.parse(body.toString("utf8"))
      if (!message || typeof message !== "object" || typeof message.type !== "string") throw new Error("not a message of the protocol")
      out.push(message)
    }
  }
}

export type Endpoint = {
  tier?: "gpu" | "cpu"
  /** The daemon's Unix socket (for the remote one: the SSH forward's local end). */
  socket: string
  /** A file of mode 0600 holding the bearer token. */
  tokenFile: string
}

/** The bearer token from its file. The file must be the user's alone (0600): a token others can read is refused. */
export function readToken(file: string): string {
  let mode: number
  try { mode = statSync(file).mode } catch { throw new VoiceError("NO_TOKEN", "没有找到识别服务的令牌文件") }
  if (mode & 0o077) throw new VoiceError("TOKEN_MODE", "令牌文件别人也能读（应为 0600），不使用")
  const token = readFileSync(file, "utf8").trim()
  if (!token) throw new VoiceError("NO_TOKEN", "令牌文件是空的")
  return token
}

/** Something that ended a recognition, with a code programs switch on and a sentence for the bar. */
export class VoiceError extends Error {
  constructor(public code: string, message: string, public retryable = false) { super(message) }
}

const CLIENT = { name: "opencode-voice", version: "0.1.0" }

/** One connection to a daemon: hello, welcome, then messages both ways. */
export class Link {
  private socket?: Socket
  private decoder = new Decoder()
  private closed = false
  welcome?: Message
  onMessage: (message: Message) => void = () => {}
  onClose: (error?: VoiceError) => void = () => {}

  constructor(readonly endpoint: Endpoint, private timeout = 3000) {}

  get usable() { return Boolean(this.welcome) && !this.closed }

  /** Connects and says hello; resolves with the daemon's welcome. */
  open(): Promise<Message> {
    return new Promise((resolve, reject) => {
      let settled = false
      const fail = (error: VoiceError) => {
        this.close()
        if (!settled) { settled = true; reject(error) } else this.onClose(error)
      }
      let token: string
      try { token = readToken(this.endpoint.tokenFile) } catch (error) { this.closed = true; reject(error); return }
      const timer = setTimeout(() => fail(new VoiceError("TIMEOUT", "识别服务没有回答", true)), this.timeout)
      const socket = connect(this.endpoint.socket)
      this.socket = socket
      socket.once("connect", () => socket.write(encodeJson({ type: "hello", protocol: [1], token, role: "client", client: CLIENT })))
      socket.on("data", (chunk: Buffer) => {
        let messages: Message[]
        try { messages = this.decoder.push(chunk) } catch { fail(new VoiceError("BAD_FRAME", "识别服务的回答看不懂")); return }
        for (const message of messages) {
          if (this.closed) return
          if (!settled) {
            if (message.type === "error") { clearTimeout(timer); fail(new VoiceError(String(message.code), hello(String(message.code)), Boolean(message.retryable))); return }
            if (message.type !== "welcome") continue
            clearTimeout(timer)
            settled = true
            this.welcome = message
            resolve(message)
            continue
          }
          this.onMessage(message)
        }
      })
      socket.once("error", (error: NodeJS.ErrnoException) => { clearTimeout(timer); fail(new VoiceError(error.code ?? "SOCKET", "连不上识别服务", true)) })
      socket.once("close", () => { clearTimeout(timer); if (!this.closed) fail(new VoiceError("CLOSED", "识别服务断开了", true)) })
    })
  }

  send(message: Message) { if (!this.closed) this.socket?.write(encodeJson(message)) }
  audio(pcm: Uint8Array) { if (!this.closed) this.socket?.write(encodeAudio(pcm)) }
  /** Bytes written but not yet taken by the socket. */
  get pending() { return this.socket?.writableLength ?? 0 }
  close() {
    this.closed = true
    this.socket?.destroy()
    this.socket = undefined
  }
}

export const hello = (code: string) => code === "UNAUTHORIZED" ? "识别服务不认这个令牌" : code === "PROTOCOL_UNSUPPORTED" ? "识别服务的协议版本不合" : "识别服务拒绝了连接"

export type Final = { segment: number; text: string; start: number; end: number; tier: string; failed: boolean }
/** The open segment's words. `stable`: how many characters of the start no longer change. */
export type Partial = { segment: number; rev: number; text: string; stable: number; start: number; tier: string }

/** What the daemon has said about one recording so far. */
export type Heard = {
  finals: Final[]
  partial?: Partial
  /** Whether more can still come (connected, the session not failed). */
  usable: boolean
  /** The session ended in order: every segment has its final. */
  complete: boolean
  /** The V100 cannot serve this session: why (GPU_LOADING, GPU_HOT, GPU_LOST, GPU_EVICTED, GPU_UNAVAILABLE …). */
  gpu?: string
  speech?: boolean
}

const ENDED_WHOLE = new Set(["stopped", "max_length", "idle_timeout", "shutdown"])
/** Error codes that say the V100 cannot serve, and the reason they stand for. */
const GPU_ERRORS: Record<string, string> = { GPU_EVICTED: "GPU_EVICTED", ASR_ENGINE_UNAVAILABLE: "GPU_UNAVAILABLE", ENGINE_OOM: "GPU_UNAVAILABLE",
  GPU_LOADING: "GPU_LOADING", GPU_HOT: "GPU_HOT", GPU_LOST: "GPU_LOST" }

/** The characters two revisions of a partial agree on from the start: what is no longer likely to change. */
export function agreed(before: string, now: string): number {
  let at = 0
  while (at < before.length && at < now.length && before[at] === now[at]) at++
  // Not in the middle of a Latin word: a word that is still being written is not stable yet
  while (at > 0 && at < now.length && /[A-Za-z0-9]/.test(now[at - 1]) && /[A-Za-z0-9]/.test(now[at])) at--
  return at
}

/** The V100's state from a welcome: undefined when it can serve, else why not. */
export function gpuOf(welcome: Message, requested: "gpu" | "cpu" = "gpu"): string | undefined {
  const tier = Array.isArray(welcome.tiers) ? welcome.tiers.find((entry: any) => entry?.tier === requested) : undefined
  if (requested === "cpu") return tier?.state === "READY" || tier?.state === "BUSY" ? undefined : tier?.state === "LOADING" ? "CPU_LOADING" : "CPU_UNAVAILABLE"
  if (!tier) return "GPU_UNAVAILABLE"
  if (tier.state === "READY" || tier.state === "BUSY") return undefined
  if (tier.state === "LOADING") return "GPU_LOADING"
  return String(tier.reason ?? "GPU_UNAVAILABLE")
}

/** One streaming session on the selected tier. Audio given before the daemon is connected waits and is sent then. */
export class Stream {
  readonly heard: Heard = { finals: [], usable: true, complete: false }
  private link: Link
  private waiting: Uint8Array[] | undefined = []
  private stopped = false
  private done?: (value: void) => void
  /** Resolves when the session is over, in order or not. */
  readonly over: Promise<void>
  error?: VoiceError
  limits: Record<string, number> = {}
  /** Milliseconds of audio the daemon has not processed yet, by its last word. */
  backlog = 0

  constructor(readonly endpoint: Endpoint, private params: { language: string; vocabulary: string[] }, private changed: () => void, timeout?: number) {
    this.over = new Promise((resolve) => { this.done = resolve })
    this.link = new Link(endpoint, timeout)
    this.link.onMessage = (message) => this.message(message)
    this.link.onClose = (error) => this.fail(error ?? new VoiceError("CLOSED", "识别服务断开了", true))
    this.link.open().then((welcome) => {
      this.limits = welcome.limits ?? {}
      const gpu = gpuOf(welcome, endpoint.tier)
      if (gpu) { this.away(gpu); return }               // the V100 cannot serve: no session at all
      const terms = Number(this.limits.max_vocabulary_terms ?? 100), bytes = Number(this.limits.max_vocabulary_bytes ?? 2048)
      this.link.send({ type: "start", language: params.language, vocabulary: fitVocabulary(params.vocabulary, terms, bytes),
        partials: true, tier: endpoint.tier ?? "gpu", allow_fallback: false, audio: { format: "pcm_s16le", sample_rate: 16000, channels: 1 } })
      for (const frame of this.waiting ?? []) this.link.audio(frame)
      this.waiting = undefined
      if (this.stopped) this.link.send({ type: "stop" })
    }, (error) => this.fail(error))
  }

  audio(frame: Uint8Array) {
    if (!this.heard.usable || this.stopped) return
    // A daemon that stopped reading (a stuck forward) must not fill the memory: about a minute of audio, then it is given up
    if (this.link.pending > 2_000_000) { this.fail(new VoiceError("STALLED", "识别服务没有在接收", true)); return }
    if (this.waiting) this.waiting.push(frame)
    else this.link.audio(frame)
  }

  /** No more audio: the daemon closes the last segment and sends what is left. */
  stop() {
    if (this.stopped) return
    this.stopped = true
    if (!this.waiting) this.link.send({ type: "stop" })
  }

  /** Throw the session away. */
  cancel() {
    if (this.heard.usable && !this.heard.complete && !this.waiting) this.link.send({ type: "cancel" })
    this.heard.usable = false
    this.link.close()
    this.done?.()
  }

  /** The V100 cannot serve (any more): no more audio and no more live words. The session is stopped, not thrown
   * away: finals the V100 decoded before it left are still on their way and are taken; anything another tier
   * decodes is not. Before a session was started there is nothing to wait for. */
  private away(reason: string) {
    if (!this.heard.usable || this.heard.gpu) return
    this.heard.gpu = reason
    this.heard.partial = undefined
    this.error = new VoiceError(reason, v100Word(reason), true)
    if (this.waiting) this.cancel()
    else this.stop()
    this.changed()
  }

  private fail(error: VoiceError) {
    if (!this.heard.usable) return
    this.heard.usable = false
    if (!this.heard.complete) this.error = error
    this.link.close()
    this.done?.()
    this.changed()
  }

  private message(message: Message) {
    const heard = this.heard
    switch (message.type) {
      case "state":
        if (message.degraded || (message.tier && message.tier !== (this.endpoint.tier ?? "gpu"))) { this.away(String(message.reason ?? "GPU_UNAVAILABLE")); return }
        // (a daemon that does not say leaves it unknown: the level meter alone then decides what speech is)
        heard.speech = typeof message.speech === "boolean" ? message.speech : undefined
        this.backlog = Number(message.backlog_ms ?? 0)
        break
      case "partial": {
        if (heard.gpu || (message.tier && message.tier !== (this.endpoint.tier ?? "gpu"))) break                 // only the selected tier is shown
        if (heard.finals.some((final) => final.segment === message.segment)) break       // late: its final is here
        const before = heard.partial && heard.partial.segment === message.segment ? heard.partial : undefined
        if (before && Number(message.rev) < before.rev) break
        const text = String(message.text ?? "")
        // How much of it no longer changes: the daemon's word when it gives one, else what two revisions agree on
        // (PROTOCOL 1.2: `stable` is that prefix itself)
        const stable = typeof message.stable === "string" && text.startsWith(message.stable) ? message.stable.length
          : typeof message.stable === "number" ? Math.max(0, Math.min(text.length, message.stable))
          : before ? agreed(before.text, text) : 0
        heard.partial = { segment: Number(message.segment), rev: Number(message.rev ?? 0), text, stable, start: Number(message.start_ms ?? 0), tier: String(message.tier ?? "") }
        break
      }
      case "final":
        if ((message.tier && message.tier !== (this.endpoint.tier ?? "gpu")) || message.fallback) { this.away(String(message.fallback_reason ?? message.reason ?? "GPU_UNAVAILABLE")); break }
        // A segment that got no text because the V100 could not serve (1.2: `tier` null, `FAILED`, `reason`)
        if (message.tier === null && message.reason && !heard.gpu) this.away(String(message.reason))
        heard.finals.push({ segment: Number(message.segment), text: String(message.text ?? ""), start: Number(message.start_ms ?? 0),
          end: Number(message.end_ms ?? 0), tier: String(message.tier ?? this.endpoint.tier ?? "gpu"),
          failed: Array.isArray(message.flags) && message.flags.includes("FAILED") })
        if (heard.partial && heard.partial.segment <= Number(message.segment)) heard.partial = undefined
        break
      case "error": {
        const code = String(message.code)
        // The V100 cannot serve; 1.2 says why in `reason`
        if (GPU_ERRORS[code]) { this.away(String(message.reason ?? GPU_ERRORS[code])); return }
        // A failed segment is told by its final; other errors end the session (its end follows) or the connection
        if (code !== "ENGINE_FAILED") this.error = new VoiceError(code, service(code), Boolean(message.retryable))
        if (message.fatal) { this.fail(this.error ?? new VoiceError(code, service(code))); return }
        break
      }
      case "end":
        heard.partial = undefined
        heard.complete = ENDED_WHOLE.has(String(message.reason))
        if (heard.complete && !heard.gpu) this.error = undefined
        else this.error ??= new VoiceError(String(message.error ?? "ENDED"), service(String(message.error ?? "")), true)
        heard.usable = false
        this.link.close()
        this.done?.()
        break
      default:
        return                              // identity, pong and whatever a later version adds
    }
    this.changed()
  }
}

/** A vocabulary within the daemon's limits: the first terms that fit. */
export function fitVocabulary(terms: string[], maxTerms: number, maxBytes: number): string[] {
  const out: string[] = []
  let bytes = 0
  for (const term of terms) {
    const size = Buffer.byteLength(term, "utf8")
    if (!term || out.length >= maxTerms || bytes + size > maxBytes) continue
    out.push(term)
    bytes += size
  }
  return out
}

export const service = (code: string) => ({
  SERVER_BUSY: "识别服务正忙", BACKPRESSURE_OVERFLOW: "识别服务跟不上了", FINALIZE_TIMEOUT: "识别超时了", SHUTTING_DOWN: "识别服务正在停止",
} as Record<string, string>)[code] ?? "识别出错了"           // the code itself is on the error, for the log

/** The V100's state in a few words, for the symbol's line. */
export const v100Word = (reason: string | undefined) => ({
  CPU_LOADING: "本机识别加载中", CPU_UNAVAILABLE: "本机识别不可用",
  GPU_LOADING: "V100 加载中", GPU_HOT: "V100 过热，正在降温", GPU_LOST: "V100 没有响应", GPU_EVICTED: "V100 被视觉任务占用",
  UNREACHABLE: "连不上识别服务",
} as Record<string, string>)[reason ?? ""] ?? "V100 不可用"

export type Piece = { text: string; kind: "final" | "draft" | "partial" }
export type Merged = {
  /** The whole text so far, in order. */
  pieces: Piece[]
  /** Its start that will not change any more: what may go into the composer. */
  confirmed: string
  /** Up to where in the recording (ms) the confirmed text reaches. */
  confirmedEnd: number
  /** What follows the confirmed text and may still change: the open segment's words, their stable start ("draft")
   * and the rest ("partial"). Never put into the composer. */
  tail: Piece[]
}

const latin = /[A-Za-z0-9]/

/** The pieces as one string. */
export const textOf = (pieces: Piece[]) => pieces.map((piece) => piece.text).join("")

/** The text of one recording from the selected recognizer: its finals are the confirmed text (they are never revised),
 * the open segment's partial is the tail. */
export function merge(remote: Heard | undefined, selected: "gpu" | "cpu" = "gpu"): Merged {
  const finals = (remote?.finals ?? []).filter((final) => !final.failed && final.tier === selected)
  const confirmed = finals.map((final) => final.text).join("")
  const tail: Piece[] = []
  const open = remote?.usable && !remote.complete ? remote.partial : undefined
  if (open?.text) {
    let text = open.text
    if (confirmed && latin.test(confirmed[confirmed.length - 1]) && latin.test(text[0])) text = " " + text
    const cut = open.stable + (text.length - open.text.length)
    if (cut > 0) tail.push({ text: text.slice(0, cut), kind: "draft" })
    if (cut < text.length) tail.push({ text: text.slice(cut), kind: "partial" })
  }
  const pieces: Piece[] = [...(confirmed ? [{ text: confirmed, kind: "final" as const }] : []), ...tail]
  return { pieces, confirmed, confirmedEnd: finals.reduce((end, final) => Math.max(end, final.end), 0), tail }
}

export type RecognizerOptions = {
  remote?: Endpoint
  language?: string
  vocabulary?: string[]
  /** Milliseconds a daemon gets to answer hello. */
  timeout?: number
}

export type Result = { text: string }

/** One recording's recognition. */
export class Recognizer {
  readonly remote?: Stream
  private finishing?: Promise<Result>

  constructor(private options: RecognizerOptions, private changed: () => void = () => {}) {
    if (options.remote) this.remote = new Stream(options.remote, { language: options.language ?? "zh", vocabulary: options.vocabulary ?? [] }, () => this.changed(), options.timeout)
  }

  /** Whether the daemon can still give text. False from the start when none is set up. */
  get alive() { return Boolean(this.remote?.heard.usable) }
  /** Why the V100 cannot serve, when it cannot. */
  get gpu() { return this.remote?.heard.gpu }
  /** Why the daemon is gone, when it is. */
  get failure(): VoiceError {
    return this.remote?.error ?? (this.remote ? new VoiceError("TIMEOUT", "识别超时了", true) : new VoiceError("NOT_CONFIGURED", "没有配置语音识别服务"))
  }

  audio(frame: Uint8Array) { this.remote?.audio(frame) }

  /** The live text. */
  view(): Merged { return merge(this.remote?.heard, this.remote?.endpoint.tier) }
  /** Whether the daemon hears speech right now; undefined when it does not say. */
  get speech(): boolean | undefined { return this.remote?.heard.usable ? this.remote.heard.speech : undefined }

  /** No more audio. Resolves with the whole text; rejects when the daemon does not finish it. */
  finish(): Promise<Result> {
    return (this.finishing ??= (async () => {
      const remote = this.remote
      if (!remote) throw this.failure
      remote.stop()
      if (remote.heard.usable) {
        await Promise.race([remote.over, sleep(Number(remote.limits.finalize_timeout_ms ?? 20000) + 1000)])
        if (remote.heard.usable) remote.cancel()            // too slow: what it has sent stays
      }
      if (!remote.heard.complete) throw new VoiceError(this.failure.code, this.failure.message, true)
      const text = this.view().confirmed
      this.close()
      return { text }
    })())
  }

  /** Throw everything away and hang up. */
  close() { this.remote?.cancel() }
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/** The V100's state, asked of the daemon without a session (its welcome says it): undefined when it can serve,
 * else why not; "UNREACHABLE" when the daemon does not answer. */
export async function v100(endpoint: Endpoint, timeout = 3000): Promise<string | undefined> {
  const link = new Link(endpoint, timeout)
  try {
    return gpuOf(await link.open(), endpoint.tier)
  } catch (error) {
    return error instanceof VoiceError && GPU_ERRORS[error.code] ? GPU_ERRORS[error.code] : "UNREACHABLE"
  } finally {
    link.close()
  }
}

/** A whole recording to the V100 in one request: the way a recording that could not be finished live is tried again
 * from the audio kept in memory. Only the selected tier may answer. */
export function transcribe(endpoint: Endpoint, pcm: Uint8Array, options: { language?: string; vocabulary?: string[]; timeout?: number } = {}): Promise<Result> {
  const link = new Link(endpoint, options.timeout)
  return new Promise<Result>((resolve, reject) => {
    const fail = (error: VoiceError) => { link.close(); reject(error) }
    link.onClose = (error) => reject(error ?? new VoiceError("CLOSED", "识别服务断开了", true))
    link.onMessage = (message) => {
      if (message.type === "error") {
        const code = String(message.code)
        fail(GPU_ERRORS[code] ? new VoiceError(GPU_ERRORS[code], v100Word(GPU_ERRORS[code]), true) : new VoiceError(code, service(code), Boolean(message.retryable)))
        return
      }
      if (message.type !== "result") return
      const segments: any[] = Array.isArray(message.segments) ? message.segments : []
      link.close()
      // Only the V100's segments, whatever the daemon did
      resolve({ text: segments.length ? segments.filter((segment) => segment.tier === (endpoint.tier ?? "gpu") && !segment.fallback).map((segment) => String(segment.text ?? "")).join("") : String(message.text ?? "") })
    }
    link.open().then((welcome) => {
      const gpu = gpuOf(welcome, endpoint.tier)
      if (gpu) { fail(new VoiceError(gpu, v100Word(gpu), true)); return }
      const limits = welcome.limits ?? {}
      if (pcm.length > Number(limits.max_clip_ms ?? 300000) * BYTES_PER_MS) { fail(new VoiceError("CLIP_TOO_LONG", "录音太长了")); return }
      link.send({ type: "transcribe", language: options.language ?? "zh", tier: endpoint.tier ?? "gpu", allow_fallback: false, segmentation: "vad",
        vocabulary: fitVocabulary(options.vocabulary ?? [], Number(limits.max_vocabulary_terms ?? 100), Number(limits.max_vocabulary_bytes ?? 2048)),
        audio: { format: "pcm_s16le", sample_rate: 16000, channels: 1, bytes: pcm.length } })
      for (let at = 0; at < pcm.length; at += 32000) link.audio(pcm.subarray(at, Math.min(pcm.length, at + 32000)))
    }, reject)
  })
}

/** A kept recording tried again on the V100. */
export async function again(options: RecognizerOptions, pcm: Uint8Array): Promise<Result> {
  if (!options.remote) throw new VoiceError("NOT_CONFIGURED", "没有配置语音识别服务")
  return transcribe(options.remote, pcm, { language: options.language, vocabulary: options.vocabulary, timeout: options.timeout })
}
