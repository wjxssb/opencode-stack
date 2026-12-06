import { afterAll, beforeAll, describe, expect, test } from "bun:test"
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { createServer } from "node:net"
import { again, agreed, Decoder, encodeAudio, encodeJson, fitVocabulary, gpuOf, Link, merge, readToken, Recognizer, transcribe, v100, v100Word,
  type Final, type Heard } from "./client"
import { fake, SCRIPT, type Fake } from "./testing/daemon"
import { tone } from "./testing/sound"

const dir = mkdtempSync(join(tmpdir(), "voice-client-"))
const fakes: Fake[] = []
const start = async (...args: Parameters<typeof fake>) => { const daemon = await fake(...args); fakes.push(daemon); return daemon }
afterAll(() => { for (const daemon of fakes) daemon.stop(); rmSync(dir, { recursive: true, force: true }) })

const until = async (probe: () => boolean, ms = 5000) => { const end = Date.now() + ms; while (!probe() && Date.now() < end) await Bun.sleep(10); return probe() }
/** `ms` of audio in 20 ms frames, all at once (the fake goes by the amount of audio, not by the clock). */
const feed = (to: { audio(frame: Uint8Array): void }, ms: number) => { const pcm = tone(ms, -20); for (let at = 0; at < pcm.length; at += 640) to.audio(pcm.subarray(at, at + 640)) }

describe("frames", () => {
  test("JSON and audio frames, read back from any chunking", () => {
    const bytes = Buffer.concat([encodeJson({ type: "welcome", text: "语音" }), encodeAudio(new Uint8Array(640)), encodeJson({ type: "pong", id: "1" })])
    for (const step of [1, 3, 64, 9999]) {
      const decoder = new Decoder(), out: any[] = []
      for (let at = 0; at < bytes.length; at += step) out.push(...decoder.push(bytes.subarray(at, at + step)))
      expect(out).toEqual([{ type: "welcome", text: "语音" }, { type: "pong", id: "1" }])
    }
    expect(encodeAudio(new Uint8Array(640)).subarray(0, 5)).toEqual(Buffer.from([0x41, 0, 0, 2, 0x80]))
    expect(() => encodeAudio(new Uint8Array(641))).toThrow()
    expect(() => new Decoder().push(Buffer.from("HTTP/1.1 400"))).toThrow("not a frame")
    expect(() => new Decoder().push(Buffer.from([0x4a, 0, 0, 0, 2, 0x5b, 0x5d]))).toThrow("not a message")
  })
  test("a vocabulary is cut to the daemon's limits", () => {
    expect(fitVocabulary(["OpenCode", "", "MCP", "tmux"], 2, 100)).toEqual(["OpenCode", "MCP"])
    expect(fitVocabulary(["OpenCode", "检查点", "MCP"], 10, 12)).toEqual(["OpenCode", "MCP"])
  })
})

describe("the token", () => {
  test("read from a file that is the user's alone; anything else is refused", () => {
    const file = join(dir, "token")
    writeFileSync(file, "s3cret-test\n", { mode: 0o600 })
    expect(readToken(file)).toBe("s3cret-test")
    chmodSync(file, 0o640)
    expect(() => readToken(file)).toThrow("0600")
    chmodSync(file, 0o604)
    expect(() => readToken(file)).toThrow("0600")
    expect(() => readToken(join(dir, "missing"))).toThrow("没有找到")
    writeFileSync(join(dir, "empty"), "", { mode: 0o600 })
    expect(() => readToken(join(dir, "empty"))).toThrow("空的")
  })
})

describe("the V100 daemon (the fake of asr-node without a CPU tier: the GPU's own partials)", () => {
  let daemon: Fake
  beforeAll(async () => { daemon = await start(["--no-cpu"]) })

  test("hello with the token gets a welcome with limits and the GPU tier", async () => {
    const link = new Link(daemon)
    const welcome = await link.open()
    expect(welcome.protocol.major).toBe(1)
    expect(welcome.limits.max_session_ms).toBe(300000)
    expect(gpuOf(welcome)).toBeUndefined()
    link.close()
    expect(link.usable).toBe(false)
  })
  test("a wrong token is refused, a missing daemon and a group-readable token too", async () => {
    const wrong = join(dir, "wrong")
    writeFileSync(wrong, "not-the-token", { mode: 0o600 })
    await expect(new Link({ socket: daemon.socket, tokenFile: wrong }).open()).rejects.toMatchObject({ code: "UNAUTHORIZED", message: "识别服务不认这个令牌" })
    await expect(new Link({ socket: join(dir, "nothing.sock"), tokenFile: wrong }).open()).rejects.toMatchObject({ code: "ENOENT", retryable: true })
    chmodSync(wrong, 0o644)
    await expect(new Link({ socket: daemon.socket, tokenFile: wrong }).open()).rejects.toMatchObject({ code: "TOKEN_MODE" })
  })
  test("a session: the GPU's partials for the open segment, finals in order, the whole text after stop", async () => {
    let changes = 0
    const recognizer = new Recognizer({ remote: daemon }, () => changes++)
    feed(recognizer, 3000)                              // before the welcome: waits, then goes
    expect(await until(() => recognizer.remote!.heard.finals.length === 1 && Boolean(recognizer.remote!.heard.partial?.text))).toBe(true)
    expect(recognizer.remote!.heard.finals[0]).toMatchObject({ segment: 0, text: SCRIPT[0], start: 0, end: 2400, tier: "gpu", failed: false })
    expect(recognizer.remote!.heard.partial).toMatchObject({ segment: 1, tier: "gpu" })
    const view = recognizer.view()
    expect(view.confirmed).toBe(SCRIPT[0])
    expect(view.tail.length).toBeGreaterThan(0)
    expect(view.tail.every((piece) => piece.kind !== "final")).toBe(true)
    feed(recognizer, 2200)
    expect(await recognizer.finish()).toEqual({ text: SCRIPT.slice(0, 3).join("") })
    expect(recognizer.alive).toBe(false)
    expect(changes).toBeGreaterThan(5)
  })
  test("a whole clip in one request, the GPU tier only", async () => {
    expect(await transcribe(daemon, tone(5000, -20))).toEqual({ text: SCRIPT.slice(0, 3).join("") })
    expect(await again({ remote: daemon }, tone(3000, -20))).toEqual({ text: SCRIPT.slice(0, 2).join("") })
    await expect(again({}, tone(100, -20))).rejects.toMatchObject({ code: "NOT_CONFIGURED" })
  })
  test("the V100's state, looked at without a session", async () => {
    expect(await v100(daemon)).toBeUndefined()
    expect(await v100({ socket: join(dir, "nothing.sock"), tokenFile: daemon.tokenFile })).toBe("UNREACHABLE")
  })
})

describe("text only from the V100", () => {
  test("the V100 taken during the recording: the session ends with the reason; what it settled stays; nothing of another tier", async () => {
    const evicted = await start(["--no-cpu", "--evict-at-ms", "2500", "--evict-for-ms", "600000"])
    const recognizer = new Recognizer({ remote: evicted })
    feed(recognizer, 2440)
    expect(await until(() => recognizer.view().confirmed === SCRIPT[0])).toBe(true)
    feed(recognizer, 2760)
    expect(await until(() => recognizer.gpu !== undefined)).toBe(true)
    expect(recognizer.gpu).toBe("GPU_EVICTED")
    expect(recognizer.view().tail).toEqual([])                       // no more live words at once
    expect(await until(() => !recognizer.alive)).toBe(true)          // the final decoded before it left still arrives
    expect(recognizer.view()).toMatchObject({ confirmed: SCRIPT[0], tail: [] })
    expect(await recognizer.finish()).toEqual({ text: SCRIPT[0] })   // the V100's text, nothing else
    expect(recognizer.gpu).toBe("GPU_EVICTED")
    expect(recognizer.failure).toMatchObject({ code: "GPU_EVICTED", message: "V100 被视觉任务占用" })
  })
  test("a daemon that still has a CPU tier: its partials are never shown, and a CPU final ends the session instead of being taken", async () => {
    const both = await start(["--evict-at-ms", "2500", "--evict-for-ms", "600000"])
    const recognizer = new Recognizer({ remote: both })
    feed(recognizer, 2000)
    await Bun.sleep(400)
    expect(recognizer.remote!.heard.partial).toBeUndefined()        // the fake's live words come from its CPU tier
    feed(recognizer, 3200)
    expect(await until(() => recognizer.gpu !== undefined)).toBe(true)
    expect(await until(() => !recognizer.alive)).toBe(true)
    expect(recognizer.view().confirmed).toBe(SCRIPT[0])
    expect(recognizer.remote!.heard.finals.every((final) => final.tier === "gpu")).toBe(true)
  })
  test("the session asks for the GPU tier without fallback", async () => {
    const seen: any[] = []
    const socket = join(dir, "spy.sock"), tokenFile = join(dir, "spy.token")
    writeFileSync(tokenFile, "t", { mode: 0o600 })
    const server = createServer((connection) => {
      const decoder = new Decoder()
      connection.on("data", (chunk) => {
        for (const message of decoder.push(chunk)) {
          seen.push(message)
          if (message.type === "hello") connection.write(encodeJson({ type: "welcome", protocol: { major: 1, minor: 2 }, limits: {}, tiers: [{ tier: "gpu", state: "READY" }] }))
        }
      })
      connection.on("error", () => {})
    })
    await new Promise<void>((resolve) => server.listen(socket, resolve))
    const recognizer = new Recognizer({ remote: { socket, tokenFile } })
    expect(await until(() => seen.some((message) => message.type === "start"))).toBe(true)
    expect(seen.find((message) => message.type === "start")).toMatchObject({ tier: "gpu", allow_fallback: false, partials: true })
    recognizer.close()
    server.close()
  })
  test("no daemon at all: not alive from the start, and finish says so", async () => {
    const none = new Recognizer({})
    expect(none.alive).toBe(false)
    await expect(none.finish()).rejects.toMatchObject({ code: "NOT_CONFIGURED" })
  })
})

describe("the V100's words", () => {
  const final = (segment: number, text: string, start: number, end: number, more: Partial<Final> = {}): Final =>
    ({ segment, text, start, end, tier: "gpu", failed: false, ...more })
  const heard = (finals: Final[], more: Partial<Heard> = {}): Heard => ({ finals, usable: true, complete: false, ...more })
  const partial = (text: string, stable: number) => ({ segment: 9, rev: 1, text, stable, start: 0, tier: "gpu" })

  test("finals are the confirmed text; the open segment's words are the tail, their stable start apart from the rest", () => {
    const remote = heard([final(0, "把模型换到 V100，", 0, 2400)], { partial: partial("然后加上语音", 4) })
    expect(merge(remote)).toEqual({ confirmed: "把模型换到 V100，", confirmedEnd: 2400,
      tail: [{ text: "然后加上", kind: "draft" }, { text: "语音", kind: "partial" }],
      pieces: [{ text: "把模型换到 V100，", kind: "final" }, { text: "然后加上", kind: "draft" }, { text: "语音", kind: "partial" }] })
    expect(merge(heard([], { partial: partial("hello", 0) })).tail).toEqual([{ text: "hello", kind: "partial" }])
    expect(merge(heard([final(0, "run", 0, 1000)], { partial: partial("checkpoint", 5) })).tail).toEqual([{ text: " check", kind: "draft" }, { text: "point", kind: "partial" }])
  })
  test("failed segments and finals of another tier are no text; nothing heard is no text", () => {
    expect(merge(heard([final(0, "甲。", 0, 1000), final(1, "", 1000, 2000, { failed: true }), final(2, "乙", 2000, 3000, { tier: "cpu" })])).confirmed).toBe("甲。")
    expect(merge(undefined)).toEqual({ pieces: [], confirmed: "", confirmedEnd: 0, tail: [] })
    expect(merge(heard([], { usable: false, partial: partial("半句", 1) })).tail).toEqual([])         // an ended session shows no words
  })
  test("the daemon's own stable prefix (protocol 1.2) is taken as it is", async () => {
    const daemon = await start(["--gpu-only"])
    const recognizer = new Recognizer({ remote: daemon })
    feed(recognizer, 1800)
    expect(await until(() => (recognizer.remote!.heard.partial?.rev ?? 0) >= 3)).toBe(true)
    const partial = recognizer.remote!.heard.partial!
    expect(partial.tier).toBe("gpu")
    expect(partial.stable).toBeLessThanOrEqual(partial.text.length)
    recognizer.close()
  })
  test("what two revisions of a partial agree on is stable; never half a Latin word", () => {
    expect(agreed("把模型换", "把模型换到")).toBe(4)
    expect(agreed("把模型换到 V1", "把模型换掉")).toBe(4)
    expect(agreed("check poi", "check point")).toBe(6)             // "poi" is still being written
    expect(agreed("check", "checkpoint")).toBe(0)
    expect(agreed("", "甲")).toBe(0)
  })
  test("the V100's state in words", () => {
    expect([v100Word("GPU_LOADING"), v100Word("GPU_HOT"), v100Word("GPU_LOST"), v100Word("GPU_EVICTED"), v100Word("UNREACHABLE"), v100Word("GPU_ERROR")])
      .toEqual(["V100 加载中", "V100 过热，正在降温", "V100 没有响应", "V100 被视觉任务占用", "连不上识别服务", "V100 不可用"])
  })
  test("a welcome says whether the V100 can serve", () => {
    expect(gpuOf({ type: "welcome", tiers: [{ tier: "gpu", state: "READY" }, { tier: "cpu", state: "READY" }] })).toBeUndefined()
    expect(gpuOf({ type: "welcome", tiers: [{ tier: "gpu", state: "LOADING", reason: "GPU_LOADING" }] })).toBe("GPU_LOADING")
    expect(gpuOf({ type: "welcome", tiers: [{ tier: "gpu", state: "UNLOADED", reason: "GPU_HOT" }] })).toBe("GPU_HOT")
    expect(gpuOf({ type: "welcome", tiers: [{ tier: "cpu", state: "READY" }] })).toBe("GPU_UNAVAILABLE")
  })
})
