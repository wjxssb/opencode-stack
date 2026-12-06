import { afterAll, describe, expect, test } from "bun:test"
import { mkdtempSync, readFileSync, rmSync, writeFileSync, existsSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { Capture, Frames, FRAME_BYTES, gestureOf, liveRecorders, parseSource, recordCommand, refusal, Samples, type CaptureEnd } from "./capture"
import { tone, wav } from "./testing/sound"

const dir = mkdtempSync(join(tmpdir(), "voice-capture-"))
afterAll(() => rmSync(dir, { recursive: true, force: true }))
const FAKE = join(import.meta.dir, "testing/fake_capture.py")
const clip = join(dir, "clip.wav")
const pcm = tone(1000, -20)
writeFileSync(clip, wav(pcm))
const KEY = gestureOf({ name: "v", sequence: "\u001bv", meta: true })!
const alive = (pid: number) => { try { process.kill(pid, 0); return true } catch { return false } }
const until = async (probe: () => boolean, ms = 3000) => { const end = Date.now() + ms; while (!probe() && Date.now() < end) await Bun.sleep(10); return probe() }

function record(options: ConstructorParameters<typeof Capture>[0], gesture = KEY) {
  const capture = new Capture(options)
  const got = { frames: [] as Uint8Array[], opened: 0, end: undefined as CaptureEnd | undefined }
  capture.start(gesture, { open: () => got.opened++, frame: (frame) => got.frames.push(frame), end: (end) => { got.end = end } })
  return { capture, got }
}

describe("what may open the microphone", () => {
  test("a key press or a click, and nothing a program can send", () => {
    expect(gestureOf({ name: "v", sequence: "v", meta: true })).toEqual({ by: "key" })
    expect(gestureOf({ type: "up", x: 3, y: 4, button: 0 })).toEqual({ by: "pointer" })
    expect(gestureOf(undefined)).toBeUndefined()
    expect(gestureOf("voice.toggle")).toBeUndefined()
    expect(gestureOf({})).toBeUndefined()
    expect(gestureOf({ command: "voice.toggle" })).toBeUndefined()
  })
  test("start without a gesture throws and starts nothing", () => {
    const pidFile = join(dir, "never.pid")
    const capture = new Capture({ command: [FAKE, clip, "--pid-file", pidFile] })
    expect(() => capture.start(undefined as any, { frame() {}, end() {} })).toThrow("only from a key press or a click")
    expect(() => capture.start({ by: "program" } as any, { frame() {}, end() {} })).toThrow()
    expect(capture.alive).toBe(false)
    expect(existsSync(pidFile)).toBe(false)
    expect(liveRecorders()).toBe(0)
  })
})

describe("the default source", () => {
  const inspect = (name: string, kind: string) => `id 33, type PipeWire:Interface:Node\n    alsa.card = "5"\n  * media.class = "${kind}"\n  * node.description = "UGREEN Camera 2K 模拟立体声"\n    node.driver = "true"\n  * node.name = "${name}"\n  * node.nick = "UGREEN Camera 2K"\n`
  test("a microphone is taken by its name", () => {
    const source = parseSource(inspect("alsa_input.usb-UGREEN_Camera_2K-02.analog-stereo", "Audio/Source"))!
    expect(source).toEqual({ name: "alsa_input.usb-UGREEN_Camera_2K-02.analog-stereo", kind: "Audio/Source", label: "UGREEN Camera 2K 模拟立体声" })
    expect(refusal(source)).toBeUndefined()
    const command = recordCommand(source, false)
    expect(command.slice(0, 3)).toEqual(["pw-record", "--target", source.name])
    expect(command.join(" ")).toContain("--rate 16000 --channels 1 --format s16")
    expect(command[command.length - 1]).toBe("-")
    expect(command.join(" ")).not.toContain("capture.sink")
    expect(recordCommand(source, true).slice(0, 3)).toEqual(["/usr/bin/stdbuf", "-o0", "pw-record"])
    expect(refusal(parseSource(inspect("effect_input.rnnoise", "Audio/Source/Virtual")))).toBeUndefined()
  })
  test("a monitor, a sink, an odd name and no source at all are refused, with the reason", () => {
    expect(refusal(parseSource(inspect("alsa_output.pci-0000_00_1f.3.analog-stereo.monitor", "Audio/Source")))).toBe("monitor")
    expect(refusal(parseSource(inspect("agent-screen-sink", "Audio/Sink")))).toBe("not-a-source")
    expect(refusal(parseSource(inspect("x", "Audio/Sink/Monitor")))).toBe("monitor")
    expect(refusal(parseSource(inspect("mic; rm -rf", "Audio/Source")))).toBe("bad-name")
    expect(refusal(parseSource(""))).toBe("no-source")
  })
  test("a monitor as the default source never starts a recorder", async () => {
    const probe = join(dir, "monitor.txt")
    writeFileSync(probe, inspect("alsa_output.usb-speakers.analog-stereo.monitor", "Audio/Source"))
    const { capture, got } = record({ probe: ["cat", probe] })
    expect(await until(() => got.end !== undefined)).toBe(true)
    expect(got.end).toMatchObject({ why: "unavailable", problem: "monitor" })
    expect(capture.alive).toBe(false)
    expect(got.frames.length).toBe(0)
    expect(liveRecorders()).toBe(0)
  })
  test("no PipeWire: the reason says so", async () => {
    const a = record({ probe: ["/nonexistent/wpctl"] })
    expect(await until(() => a.got.end !== undefined)).toBe(true)
    expect(a.got.end?.problem).toBe("pipewire-missing")
    const b = record({ probe: ["false"] })
    expect(await until(() => b.got.end !== undefined)).toBe(true)
    expect(b.got.end?.problem).toBe("pipewire-unreachable")
  })
})

describe("the recorder's output", () => {
  test("frames of 20 ms, whatever the chunks", () => {
    const frames = new Frames()
    const out = [...frames.push(pcm.subarray(0, 1000)), ...frames.push(pcm.subarray(1000, 1001)), ...frames.push(pcm.subarray(1001))]
    expect(out.length).toBe(50)
    expect(out.every((frame) => frame.length === FRAME_BYTES)).toBe(true)
    expect(Buffer.concat(out).equals(Buffer.from(pcm))).toBe(true)
  })
  test("bare samples pass; WAV and AU headers are read and removed", () => {
    expect(Buffer.from(new Samples().push(pcm)).equals(Buffer.from(pcm))).toBe(true)
    const riff = wav(pcm)
    for (const step of [1, 7, 44, 5000]) {
      const samples = new Samples(), parts: Uint8Array[] = []
      for (let at = 0; at < riff.length; at += step) parts.push(samples.push(riff.subarray(at, at + step)))
      expect(Buffer.concat(parts).equals(Buffer.from(pcm))).toBe(true)
    }
    const au = Buffer.concat([Buffer.from(".snd"), Buffer.from(new Uint32Array([28, 0xffffffff, 3, 16000, 1]).map((v) => ((v & 0xff) << 24) | ((v & 0xff00) << 8) | ((v >> 8) & 0xff00) | (v >>> 24)).buffer), Buffer.alloc(4),
      Buffer.from(pcm).swap16()])
    for (const step of [3, 29, 4096]) {
      const samples = new Samples(), parts: Uint8Array[] = []
      for (let at = 0; at < au.length; at += step) parts.push(samples.push(au.subarray(at, at + step)))
      expect(Buffer.concat(parts).equals(Buffer.from(pcm))).toBe(true)
    }
    const stereo = Buffer.from(wav(pcm)); stereo.writeUInt16LE(2, 22)
    expect(() => new Samples().push(stereo)).toThrow("recorder format")
  })
})

describe("a recording (a fake recorder playing a file; no sound device)", () => {
  test("gives the file's samples as frames, and is killed on stop", async () => {
    const pidFile = join(dir, "a.pid")
    const { capture, got } = record({ command: [FAKE, clip, "--speed", "20", "--pid-file", pidFile] })
    expect(capture.alive).toBe(true)
    expect(await until(() => got.frames.length >= 50)).toBe(true)
    expect(got.opened).toBe(1)
    expect(capture.open).toBe(true)
    expect(liveRecorders()).toBe(1)
    expect(Buffer.concat(got.frames.slice(0, 50)).equals(Buffer.from(pcm))).toBe(true)
    const pid = Number(readFileSync(pidFile, "utf8"))
    expect(alive(pid)).toBe(true)
    capture.stop()
    expect(capture.alive).toBe(false)
    expect(got.end).toEqual({ why: "stopped" })
    expect(liveRecorders()).toBe(0)
    expect(await until(() => !alive(pid))).toBe(true)
    const count = got.frames.length
    await Bun.sleep(100)
    expect(got.frames.length).toBe(count)            // nothing after stop
    capture.stop()                                    // twice is once
    expect(() => capture.start(KEY, { frame() {}, end() {} })).toThrow("starts once")
  })
  test("WAV and AU recorders give the same samples", async () => {
    for (const header of ["wav", "au"]) {
      const { capture, got } = record({ command: [FAKE, clip, "--speed", "0", "--header", header] })
      expect(await until(() => got.end !== undefined)).toBe(true)
      expect(Buffer.concat(got.frames).equals(Buffer.from(pcm))).toBe(true)
      expect(got.end?.why).toBe("gone")
      expect(capture.alive).toBe(false)
    }
  })
  test("a recorder that fails says why; a missing one and a silent one too", async () => {
    const a = record({ command: [FAKE, clip, "--fail", "stream node 77 error: no such device"] })
    expect(await until(() => a.got.end !== undefined)).toBe(true)
    expect(a.got.end).toEqual({ why: "unavailable", problem: "no-device", detail: "stream node 77 error: no such device" })
    const b = record({ command: ["/nonexistent/pw-record"] })
    expect(await until(() => b.got.end !== undefined)).toBe(true)
    expect(b.got.end?.why).toBe("unavailable")
    expect(b.got.end?.problem).toBe("recorder-missing")
    const pidFile = join(dir, "c.pid")
    const c = record({ command: [FAKE, clip, "--silent", "--pid-file", pidFile], patience: 300 })
    expect(await until(() => c.got.end !== undefined)).toBe(true)
    expect(c.got.end).toMatchObject({ why: "unavailable", problem: "silent" })
    expect(await until(() => !alive(Number(readFileSync(pidFile, "utf8"))))).toBe(true)
    expect(liveRecorders()).toBe(0)
  })
  test("a microphone that goes away ends the recording", async () => {
    const { capture, got } = record({ command: [FAKE, clip, "--speed", "20", "--exit-after-ms", "400"] })
    expect(await until(() => got.end !== undefined)).toBe(true)
    expect(got.end?.why).toBe("gone")
    expect(got.frames.length).toBe(20)
    expect(capture.alive).toBe(false)
  })
  test("stopped while the source is still being asked for: no recorder starts", async () => {
    const pidFile = join(dir, "d.pid")
    const probe = join(dir, "slow-probe.sh")
    writeFileSync(probe, `#!/bin/sh\nsleep 0.3\nprintf '  * media.class = "Audio/Source"\\n  * node.name = "mic"\\n'\n`, { mode: 0o755 })
    const { capture, got } = record({ probe: [probe] })
    capture.stop()
    expect(got.end).toEqual({ why: "stopped" })
    await Bun.sleep(500)
    expect(capture.alive).toBe(false)
    expect(liveRecorders()).toBe(0)
    expect(existsSync(pidFile)).toBe(false)
  })
})
