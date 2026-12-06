// The three findings of the live check of 0.4.0 (2026-11-12), as tests that fail on 0.4.0 and pass from 0.4.1 on:
//   1. a daemon session is opened only with the microphone's first sample, never before it is confirmed;
//   2. a microphone that does not open is said in a few accurate Chinese words; what the recorder said goes to the
//      log only, never to the screen;
//   3. one colon style: 「麦克风不可用：<reason>」, one full-width colon, no raw English.
import { afterAll, describe, expect, test } from "bun:test"
import { createServer, type Server } from "node:net"
import { mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import * as capture from "./capture"
import * as client from "./client"
import { Voice, type VoiceOptions } from "./voice"
import { tone, wav } from "./testing/sound"

const dir = mkdtempSync(join(tmpdir(), "voice-fixes-"))
const servers: Server[] = []
afterAll(() => { for (const server of servers) server.close(); rmSync(dir, { recursive: true, force: true }) })
const FAKE = join(import.meta.dir, "testing/fake_capture.py")
const clip = join(dir, "clip.wav")
writeFileSync(clip, wav(tone(3000, -20)))
const KEY = capture.gestureOf({ name: "v", sequence: "\u001bv", meta: true })!
const until = async (probe: () => boolean, ms = 4000) => { const end = Date.now() + ms; while (!probe() && Date.now() < end) await Bun.sleep(10); return probe() }

/** A socket that only counts who connects to it: a daemon that hears of every session the plugin would open. */
async function counter(name: string) {
  const socket = join(dir, `${name}.sock`), tokenFile = join(dir, `${name}.token`)
  writeFileSync(tokenFile, "test-token", { mode: 0o600 })
  const seen = { connections: 0 }
  const server = createServer((connection) => { seen.connections++; connection.on("error", () => {}) })
  servers.push(server)
  await new Promise<void>((resolve) => server.listen(socket, resolve))
  return { endpoint: { socket, tokenFile }, seen }
}

function voice(options: VoiceOptions) {
  const logged: Record<string, unknown>[] = []
  const instance = new Voice(options, { changed() {}, insert: () => true, log: (record) => { logged.push(record) } })
  return { voice: instance, logged, message: () => instance.snapshot().message }
}

describe("1. the daemon hears of a recording only with its first sample", () => {
  test("a microphone that does not open: no connection to the daemon at all", async () => {
    const daemon = await counter("no-mic")
    const v = voice({ remote: daemon.endpoint, capture: { command: [FAKE, clip, "--fail", "stream node 77 error: no such device"] } })
    v.voice.start(KEY)
    expect(await until(() => Boolean(v.message()))).toBe(true)
    await Bun.sleep(200)
    expect(daemon.seen.connections).toBe(0)
  })
  test("PipeWire not reachable: no connection either", async () => {
    const daemon = await counter("no-pipewire")
    const v = voice({ remote: daemon.endpoint, capture: { probe: ["false"] } })
    v.voice.start(KEY)
    expect(await until(() => Boolean(v.message()))).toBe(true)
    await Bun.sleep(200)
    expect(daemon.seen.connections).toBe(0)
  })
  test("a microphone that is slow to open: nothing until its first sample, then one connection", async () => {
    const daemon = await counter("slow-mic")
    const v = voice({ remote: daemon.endpoint, capture: { command: [FAKE, clip, "--delay-ms", "700"] } })
    v.voice.start(KEY)
    await Bun.sleep(450)
    expect(v.voice.snapshot().phase).toBe("arming")
    expect(daemon.seen.connections).toBe(0)
    expect(await until(() => daemon.seen.connections === 1)).toBe(true)
    expect(v.voice.snapshot().phase).toBe("recording")
    v.voice.dispose()
  })
})

describe("2. a few accurate Chinese words on the screen, the recorder's own words in the log", () => {
  const cases: [string, VoiceOptions["capture"], string, RegExp | undefined][] = [
    ["PipeWire not reachable", { probe: ["false"] }, "麦克风不可用：连不上 PipeWire", undefined],
    ["no wpctl at all", { probe: [join(dir, "no-such-wpctl")] }, "麦克风不可用：这台机器没有 PipeWire", /not found/],
    ["the source does not exist", { command: [FAKE, clip, "--fail", "stream node 77 error: no such device"] }, "麦克风不可用：找不到输入设备", /no such device/],
    ["the source is busy", { command: [FAKE, clip, "--fail", "pw_stream_connect: Device or resource busy"] }, "麦克风不可用：输入设备正被占用", /resource busy/],
    ["no permission", { command: [FAKE, clip, "--fail", "error: Permission denied"] }, "麦克风不可用：没有使用输入设备的权限", /Permission denied/],
    ["it fails for another reason", { command: [FAKE, clip, "--fail", "pw_context_connect failed: Broken pipe"] }, "麦克风不可用：打不开输入设备", /Broken pipe/],
    ["no recorder program", { command: [join(dir, "no-such-pw-record")] }, "麦克风不可用：找不到录音程序", /no-such-pw-record/],
  ]
  for (const [name, options, words, detail] of cases) {
    test(name, async () => {
      const v = voice({ remote: { socket: join(dir, "unused.sock"), tokenFile: join(dir, "unused.token") }, capture: options })
      v.voice.start(KEY)
      expect(await until(() => Boolean(v.message()))).toBe(true)
      expect(v.message()).toBe(words)
      const logged = v.logged.find((record) => record.event === "microphone-unavailable")
      expect(logged).toBeDefined()
      if (detail) expect(String(logged!.detail)).toMatch(detail)
      if (detail) expect(v.message()).not.toMatch(detail)
    })
  }
  test("the default source is a monitor", async () => {
    const probe = join(dir, "monitor.txt")
    writeFileSync(probe, '  * media.class = "Audio/Source"\n  * node.name = "alsa_output.speakers.monitor"\n')
    const v = voice({ remote: { socket: join(dir, "unused.sock"), tokenFile: join(dir, "unused.token") }, capture: { probe: ["cat", probe] } })
    v.voice.start(KEY)
    expect(await until(() => Boolean(v.message()))).toBe(true)
    expect(v.message()).toBe("麦克风不可用：默认输入是扬声器回放")
  })
})

describe("3. one colon style, Chinese only", () => {
  /** Latin letters allowed on the screen: names that have no Chinese (PipeWire, Debian, V100) and the key. */
  const latin = (text: string) => text.replace(/PipeWire|Debian|V100|alt\+v|0600/g, "").match(/[A-Za-z]+/g) ?? []
  test("every microphone message: one prefix, one full-width colon, no ASCII colon, no English", () => {
    expect(capture.PROBLEM_LIST.length).toBeGreaterThan(10)
    for (const problem of capture.PROBLEM_LIST) {
      const words = `麦克风不可用：${capture.problemText(problem)}`
      expect(words.split("：").length).toBe(2)
      expect(words).not.toContain(":")
      expect(latin(words)).toEqual([])
      expect(words.length).toBeLessThanOrEqual(24)
    }
  })
  test("the recognition service's messages carry no error codes", () => {
    for (const code of ["UNAUTHORIZED", "PROTOCOL_UNSUPPORTED", "SOMETHING_NEW"]) expect(latin(client.hello(code))).toEqual([])
    for (const code of ["ASR_ENGINE_UNAVAILABLE", "SERVER_BUSY", "SOMETHING_NEW", ""]) expect(latin(client.service(code))).toEqual([])
  })
})
