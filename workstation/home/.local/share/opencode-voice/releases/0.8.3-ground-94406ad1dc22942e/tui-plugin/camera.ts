// Preview is a private, volatile stream. There is no file path, frame history, network or automatic submission.
import { spawn } from "node:child_process"
import { readdirSync, readFileSync, statSync } from "node:fs"

const MAX = 2 * 1024 * 1024
const SOI = Buffer.from([255, 216])
const EOI = Buffer.from([255, 217])
export type View = { phase: "off" | "opening" | "preview" | "error"; capturedAt?: number; bytes?: Buffer; note?: string }
export type Feed = (frame: (bytes: Buffer, at?: number) => void, lost: () => void) => () => void

export function device() {
  // V4L2 exposes both the picture and metadata as separate nodes. Opening an arbitrary
  // video0 can select a metadata node, an encoder or an unrelated virtual camera.
  const paths = readdirSync("/sys/class/video4linux").filter(x => /^video\d+$/.test(x)).sort((a,b) => +a.slice(5) - +b.slice(5))
  for (const node of paths) {
    try {
      const path = "/dev/" + node
      if (readFileSync("/sys/class/video4linux/" + node + "/index", "utf8").trim() === "0" && statSync(path).isCharacterDevice()) return path
    } catch {}
  }
  throw new Error("no camera")
}

// ffmpeg's MJPEG encoder emits concatenated JPEGs. The parser must handle every split, including half of a marker.
export function decoder(emit: (bytes: Buffer) => void) {
  let data = Buffer.alloc(0)
  return (chunk: Buffer) => {
    if (chunk.length > MAX) throw new Error("oversize camera packet")
    data = Buffer.concat([data, chunk])
    for (;;) {
      const start = data.indexOf(SOI)
      if (start < 0) { data = data.subarray(-1); return }
      if (start) data = data.subarray(start)
      const end = data.indexOf(EOI, 2)
      if ((end < 0 ? data.length : end + 2) > MAX) throw new Error("oversize camera frame")
      if (end < 0) return
      emit(Buffer.from(data.subarray(0, end + 2)))
      data = data.subarray(end + 2)
    }
  }
}

// Read the packet timestamp from the same FFmpeg invocation as the JPEG.
// Node may deliver multiple packets in a single callback, or schedule either pipe first.
// Preserve real gaps. The select filter only drops frames, it never invents duplicates.
export function captureArgs(source: string[]) {
  return [
    "-nostdin", "-loglevel", "quiet", "-copyts", ...source, "-an",
    "-vf", "select='isnan(prev_selected_t)+gte(t-prev_selected_t,0.098)',scale=w='min(960,iw)':h=-2",
    "-fps_mode", "passthrough", "-enc_time_base", "1:1000", "-c:v", "mjpeg", "-threads", "1", "-q:v", "4",
    "-flush_packets", "1", "-stats_mux_pre", "pipe:2", "-stats_mux_pre_fmt", "{n} {pts} {tb} {size}", "-f", "image2pipe", "pipe:1",
  ]
}

export function packets(emit: (bytes: Buffer, at: number) => void) {
  const times: { at: number; size: number }[] = []
  let index = 0, last = 0, rest = ""
  let data = Buffer.alloc(0)
  function drain() {
    while (times.length && data.length >= times[0]!.size) {
      const { at, size } = times.shift()!
      const image = data.subarray(0, size)
      if (!image.subarray(0, 2).equals(SOI) || !image.subarray(-2).equals(EOI)) throw Error("camera packet mismatch")
      data = data.subarray(size)
      emit(Buffer.from(image), at)
    }
  }
  return {
    image(chunk: Buffer) {
      if (data.length + chunk.length > 8 * MAX) throw Error("camera metadata stalled")
      data = Buffer.concat([data, chunk])
      drain()
    },
    timing(chunk: Buffer) {
      const lines = (rest + chunk.toString("ascii")).split("\n")
      rest = lines.pop()!
      if (rest.length > 96) throw Error("camera clock malformed")
      for (const line of lines) {
        const match = /^(\d+) (\d+) 1\/1000 (\d+)$/.exec(line)
        if (!match || Number(match[1]) !== index++) throw Error("camera packet lost")
        const at = Number(match[2]) / 1000, size = Number(match[3])
        if (!(at > last && Number.isFinite(at) && size >= 4 && size <= MAX)) throw Error("camera timestamp invalid")
        last = at
        times.push({at, size})
        drain()
        if (times.length > 16) throw Error("camera stream stalled")
      }
    },
  }
}

// Ask V4L2 to convert the kernel frame clock to epoch time. Overwriting it
// with the time of a demux read would still bunch frames after a blocked pipe.
export function cameraArgs(path: string, preferred = true) {
  // V4L2's inherited raw mode can only deliver five pictures/sec on a USB2
  // 1080p camera. Ask for a compressed source before decoding and sampling.
  const mode = preferred ? ["-input_format", "mjpeg", "-video_size", "1280x720", "-framerate", "30"] : []
  return captureArgs(["-f", "v4l2", ...mode, "-thread_queue_size", preferred ? "12" : "3", "-timestamps", "abs", "-i", path])
}

export const captureCamera: Feed = (frame, lost) => {
  const path = device()
  const identity = statSync(path)
  let closed = false
  let release: (() => void) | undefined
  const stop = () => {
    if (closed) return
    closed = true
    release?.()
    process.off("exit", stop)
  }
  const fail = () => { if (!closed) { stop(); lost() } }
  const start = (preferred: boolean) => {
    const child = spawn("/usr/bin/ffmpeg", cameraArgs(path, preferred), {
      stdio: ["ignore", "pipe", "pipe"], env: { PATH: "/usr/bin:/bin", LANG: "C" },
    })
    let delivered = false
    const read = packets((bytes, at) => {
      if (closed) return
      delivered = true
      frame(bytes, at)
    })
    release = () => {
      child.stdout.destroy()
      child.stderr.destroy()
      if (child.exitCode == null && child.signalCode == null) child.kill("SIGKILL")
    }
    child.once("error", fail)
    // Wait for close so both pipes have drained. A raw-only camera may
    // reject MJPEG on open. Never reopen after a frame, stop or device swap.
    child.once("close", (code, signal) => {
      if (closed) return
      if (preferred && !delivered && code !== 0 && !signal) {
        try {
          const current = statSync(path)
          if (current.ino === identity.ino && current.rdev === identity.rdev) return start(false)
        } catch {}
      }
      fail()
    })
    child.stdout.once("error", fail)
    child.stderr.once("error", fail)
    child.stdout.on("data", (buf: Buffer) => { if (!closed) try { read.image(buf) } catch { fail() } })
    child.stderr.on("data", (buf: Buffer) => { if (!closed) try { read.timing(buf) } catch { fail() } })
  }
  start(true)
  process.once("exit", stop)
  return stop
}

export class Preview {
  private current?: { release?: () => void; bytes?: Buffer; at?: number; timeout?: ReturnType<typeof setTimeout>; lifetime?: ReturnType<typeof setTimeout> }
  constructor(private shown: () => boolean, private report: (v: View) => void, private open: Feed = captureCamera, private now = () => performance.now()) {}
  get active() { return !!this.current }
  stop(note?: string) {
    const previous = this.current
    this.current = undefined
    if (previous) {
      clearTimeout(previous.timeout)
      clearTimeout(previous.lifetime)
      previous.bytes = undefined
      previous.release?.()
    }
    this.report(note ? { phase: "error", note } : { phase: "off" })
  }
  // Idle previews expire. A visible, explicitly started Live conversation ends with its owner.
  conversation(on: boolean) {
    const run = this.current
    if (!run) return
    clearTimeout(run.lifetime)
    if (!on) run.lifetime = setTimeout(() => { if (this.current === run) this.stop() }, 60_000)
  }
  start() {
    if (this.current || !this.shown()) return
    const run: NonNullable<Preview["current"]> = {}
    this.current = run
    this.report({ phase: "opening" })
    const failed = () => { if (this.current === run) this.stop("相机不可用或已断开") }
    this.conversation(false)
    run.timeout = setTimeout(failed, 6000)
    try {
      const release = this.open((bytes, capturedAt = Date.now() / 1000) => {
        if (this.current !== run) return
        if (!this.shown()) return this.stop()
        clearTimeout(run.timeout)
        run.timeout = setTimeout(failed, 2000)
        const age = Date.now() - capturedAt * 1000
        if (!Number.isFinite(age) || age > 1500 || age < -100) return failed()
        run.bytes = bytes
        run.at = this.now() - Math.max(0, age)
        this.report({ phase: "preview", bytes, capturedAt })
      }, failed)
      if (this.current === run) run.release = release
      else release()
    } catch { failed() }
  }
  take(attach: (bytes: Buffer) => boolean) {
    const run = this.current
    if (!run || !this.shown()) { this.stop(); return false }
    if (!run.bytes || run.at === undefined || this.now() - run.at > 1500) { this.stop("画面已过期，请重新预览"); return false }
    const bytes = run.bytes
    this.stop()
    return attach(bytes)
  }
}
