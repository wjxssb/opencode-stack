// Only the V100 makes text, and its state is the symbol's colour (red while it cannot be used; the user: "这个变红就行，
// 不需要那么多文字") (2026-11-12, the user: "语音识别刚开始识别的不准，
// 审计优化，然后不要回退保底了，就留V100的那一个。这样我也能间接知道V100情况"). These fail on 0.4.2 and pass from 0.4.3 on.
import { afterAll, describe, expect, test } from "bun:test"
import { createServer, type Server } from "node:net"
import { mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { gestureOf, liveRecorders } from "./capture"
import { Decoder, encodeJson, merge, Recognizer, type Heard } from "./client"
import { words } from "./row"
import { redOf, symbolState, tintOf } from "./tints"
import { Voice } from "./voice"
import { fake, SCRIPT, type Fake } from "./testing/daemon"
import { tone, wav } from "./testing/sound"

const dir = mkdtempSync(join(tmpdir(), "voice-v100-"))
const fakes: Fake[] = [], servers: Server[] = []
afterAll(() => { for (const daemon of fakes) daemon.stop(); for (const server of servers) server.close(); rmSync(dir, { recursive: true, force: true }) })
const FAKE = join(import.meta.dir, "testing/fake_capture.py")
const clip = join(dir, "clip.wav")
writeFileSync(clip, wav(tone(6000, -20)))
const KEY = gestureOf({ name: "v", sequence: "\u001bv", meta: true })!
const until = async (probe: () => boolean, ms = 6000) => { const end = Date.now() + ms; while (!probe() && Date.now() < end) await Bun.sleep(10); return probe() }
const said = (list: { text: string }[]) => list.map((word) => word.text).join("")
const idle = (more: object) => ({ phase: "idle" as const, live: false, open: false, levels: [], tail: [], ...more })

describe("1. only the V100", () => {
  test("a session asks for the GPU tier without fallback", async () => {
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
    servers.push(server)
    await new Promise<void>((resolve) => server.listen(socket, resolve))
    const recognizer = new Recognizer({ remote: { socket, tokenFile } })
    expect(await until(() => seen.some((message) => message.type === "start"))).toBe(true)
    expect(seen.find((message) => message.type === "start")).toMatchObject({ tier: "gpu", allow_fallback: false })
    recognizer.close()
  })
  test("a daemon that still has a CPU tier: its words are never shown nor typed; when the V100 is taken, the recording stops", async () => {
    const daemon = await fake(["--evict-at-ms", "2500", "--evict-for-ms", "600000"])
    fakes.push(daemon)
    const typed: string[] = []
    let sawCpuWords = false
    const v = new Voice({ remote: daemon, capture: { command: [FAKE, clip, "--speed", "4"] } }, {
      changed: () => { if (v.snapshot().tail.length) sawCpuWords = true }, insert: (text) => { typed.push(text); return true } })
    v.start(KEY)
    expect(await until(() => v.snapshot().phase === "idle" && (v as any).frames > 0)).toBe(true)
    expect(sawCpuWords).toBe(false)                         // the fake's live words come from its CPU tier
    expect(typed.join("")).toBe(SCRIPT[0])                  // the V100's final; nothing of the CPU tier after it
    expect(v.snapshot()).toMatchObject({ v100: "GPU_EVICTED", message: undefined })
    expect(liveRecorders()).toBe(0)
  })
  test("no 快速 any more", () => {
    const snap = { phase: "recording" as const, live: true, open: true, levels: [], tail: [], degraded: "GPU_LOADING" } as any
    expect(said(words(snap, 60))).not.toContain("快速")
  })
})

describe("2. the V100's state is the symbol's colour", () => {
  test("while it cannot be used, no words: the symbol is red, one red for every state, the theme's error colour", () => {
    for (const reason of ["GPU_LOADING", "GPU_HOT", "GPU_LOST", "GPU_EVICTED", "UNREACHABLE"]) expect(words(idle({ v100: reason }) as any, 40)).toEqual([])
    expect(words(idle({}) as any, 40)).toEqual([])           // ready: as before, nothing
    const theme = { text: { feedback: { error: { base: "#e06c75" } } } }
    expect(redOf(theme)).toBe("#e06c75")
    for (const reason of ["GPU_LOADING", "GPU_HOT", "GPU_LOST", "GPU_EVICTED", "UNREACHABLE"]) {
      expect(symbolState({ phase: "idle", v100: reason })).toBe("red")
      expect(tintOf(symbolState({ phase: "idle", v100: reason }), false)).toBe("red")
    }
    expect(tintOf("red", true)).toBe("redOver")
    expect(tintOf(symbolState({ phase: "idle", v100: "GPU_HOT" }, true), false)).toBe("redFlash")
    expect(tintOf(symbolState({ phase: "idle" }), false)).toBe("muted")          // back: quiet again
    expect(tintOf(symbolState({ phase: "recording" }), false)).toBe("lit")
  })
  test("while it cannot serve, the voice key does not open the microphone", async () => {
    let flashes = 0
    const v = new Voice({ remote: { socket: join(dir, "x.sock"), tokenFile: join(dir, "x.token") }, capture: { command: [FAKE, clip] } },
      { changed() {}, insert: () => true, refused: () => { flashes++ } })
    v.setV100("GPU_HOT")
    v.start(KEY)
    await Bun.sleep(150)
    expect(v.snapshot()).toMatchObject({ phase: "idle", live: false, v100: "GPU_HOT", message: undefined })
    expect(flashes).toBe(1)                                  // the symbol flashes once, nothing more
    expect(liveRecorders()).toBe(0)
  })
  test("a welcome that says the V100 is loading: no session is started", async () => {
    const seen: any[] = []
    const socket = join(dir, "loading.sock"), tokenFile = join(dir, "loading.token")
    writeFileSync(tokenFile, "t", { mode: 0o600 })
    const server = createServer((connection) => {
      const decoder = new Decoder()
      connection.on("data", (chunk) => {
        for (const message of decoder.push(chunk)) {
          seen.push(message.type)
          if (message.type === "hello") connection.write(encodeJson({ type: "welcome", protocol: { major: 1, minor: 2 }, limits: {}, tiers: [{ tier: "gpu", state: "LOADING", reason: "GPU_LOADING" }] }))
        }
      })
      connection.on("error", () => {})
    })
    servers.push(server)
    await new Promise<void>((resolve) => server.listen(socket, resolve))
    const recognizer = new Recognizer({ remote: { socket, tokenFile } })
    expect(await until(() => recognizer.gpu !== undefined)).toBe(true)
    expect(recognizer.gpu).toBe("GPU_LOADING")
    await Bun.sleep(100)
    expect(seen).not.toContain("start")
  })
})

describe("3. the V100's live words", () => {
  test("their stable start and the rest are told apart; neither is confirmed text", () => {
    const remote: Heard = { finals: [], usable: true, complete: false, partial: { segment: 0, rev: 3, text: "把模型换到", stable: 3, start: 0, tier: "gpu" } }
    const view = merge(remote) as any
    expect(view.tail).toEqual([{ text: "把模型", kind: "draft" }, { text: "换到", kind: "partial" }])
    expect(view.confirmed).toBe("")
  })
})
