import { afterAll, beforeAll, describe, expect, test } from "bun:test"
import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs"
import { createServer, type Server } from "node:net"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { gestureOf, liveRecorders } from "./capture"
import { Decoder, encodeJson } from "./client"
import { Voice, type Snapshot, type VoiceOptions } from "./voice"
import { fake, SCRIPT, type Fake } from "./testing/daemon"
import { join as joined, tone, wav } from "./testing/sound"

const dir = mkdtempSync(join(tmpdir(), "voice-run-"))
const fakes: Fake[] = []
const startFake = async (...args: Parameters<typeof fake>) => { const daemon = await fake(...args); fakes.push(daemon); return daemon }
const servers: Server[] = []
afterAll(() => { for (const daemon of fakes) daemon.stop(); for (const server of servers) server.close(); rmSync(dir, { recursive: true, force: true }) })

const FAKE = join(import.meta.dir, "testing/fake_capture.py")
const KEY = gestureOf({ name: "v", sequence: "\u001bv", meta: true })!
const speech = join(dir, "speech.wav"), quiet = join(dir, "quiet.wav")
writeFileSync(speech, wav(joined(tone(300, undefined, -55), tone(5200, -22, -55, 3), tone(500, undefined, -55, 5))))
writeFileSync(quiet, wav(tone(4000, undefined, -55)))
const alive = (pid: number) => { try { process.kill(pid, 0); return true } catch { return false } }
const until = async (probe: () => boolean, ms = 4000) => { const end = Date.now() + ms; while (!probe() && Date.now() < end) await Bun.sleep(10); return probe() }

// The V100's daemon, as the new protocol has it: no CPU tier, the GPU's own partials
let remote: Fake, mute: Fake
beforeAll(async () => {
  remote = await startFake(["--no-cpu"])
  mute = await startFake(["--no-cpu"], [{ final: "" }])           // a daemon that hears nothing
})

function voice(options: VoiceOptions, composer: () => boolean = () => true) {
  const seen = { phases: [] as string[], inserted: [] as string[] }
  const instance = new Voice(options, {
    changed: () => { const phase = instance.snapshot().phase; if (seen.phases[seen.phases.length - 1] !== phase) seen.phases.push(phase) },
    insert: (text) => { if (!composer()) return false; seen.inserted.push(text); return true },
    log: (record) => { if (process.env.VOICE_DEBUG) console.log("LOG", JSON.stringify(record)) },
  })
  return { voice: instance, seen, snap: () => instance.snapshot() as Snapshot, text: () => seen.inserted.join("") }
}
const recorder = (file: string, ...more: string[]) => ({ command: [FAKE, file, "--speed", "20", ...more] })
const said = (count: number) => SCRIPT.slice(0, count).join("")

describe("a voice input from the key to the text", () => {
  test("only a key or a click starts; stop before the first sample is nothing", async () => {
    const pidFile = join(dir, "start.pid")
    const { voice: v, snap, seen } = voice({ remote, capture: { command: [FAKE, speech, "--delay-ms", "600", "--pid-file", pidFile] } })
    expect(snap()).toMatchObject({ phase: "idle", live: false })
    v.start(undefined as any)                              // a dispatch without an event
    v.start(gestureOf({ command: "voice.toggle" }) as any)
    await Bun.sleep(150)
    expect(snap().phase).toBe("idle")
    expect(existsSync(pidFile)).toBe(false)
    expect(liveRecorders()).toBe(0)
    v.start(KEY)
    expect(snap()).toMatchObject({ phase: "arming", live: true, open: false })
    v.stop()
    expect(snap()).toMatchObject({ phase: "idle", live: false, message: undefined })
    expect(liveRecorders()).toBe(0)
    expect(seen.inserted).toEqual([])
    expect(seen.phases).toEqual(["arming", "idle"])
  })
  test("each settled stretch goes into the composer while the recording runs; the tail stays out; stop settles the rest", async () => {
    const pidFile = join(dir, "run.pid")
    const { voice: v, snap, seen, text } = voice({ remote, capture: recorder(speech, "--pid-file", pidFile) })
    v.start(KEY)
    expect(await until(() => seen.inserted.length >= 2 && snap().tail.length > 0)).toBe(true)
    const during = snap()
    expect(during).toMatchObject({ phase: "recording", live: true, open: true, v100: undefined, message: undefined })
    expect(seen.inserted.slice(0, 2)).toEqual([SCRIPT[0], SCRIPT[1]])              // one stretch at a time, in order
    expect(during.tail.every((piece) => piece.kind !== "final")).toBe(true)
    expect(during.tail.map((piece) => piece.text).join("").length).toBeGreaterThan(0)
    expect(during.levels.length).toBeGreaterThanOrEqual(80)
    expect(Math.max(...during.levels)).toBeGreaterThan(0.9)
    // the audio of settled text is gone from memory already
    expect((v as any).audio.length).toBeLessThan((v as any).frames - 200)
    v.stop()
    expect(snap()).toMatchObject({ phase: "finalising", live: false })
    expect(await until(() => snap().phase === "idle")).toBe(true)
    expect(text().startsWith(said(3))).toBe(true)
    expect(SCRIPT.some((line) => text().endsWith(line))).toBe(true)                // whole sentences, nothing of the tail's draft
    expect(text()).not.toContain("check point")
    expect((v as any).audio.length).toBe(0)
    expect(snap()).toMatchObject({ levels: [], tail: [], message: undefined, v100: undefined })
    expect(await until(() => !alive(Number(readFileSync(pidFile, "utf8"))))).toBe(true)
    expect(liveRecorders()).toBe(0)
    expect(seen.phases).toEqual(["arming", "recording", "finalising", "idle"])
  })
})

describe("when something is missing", () => {
  test("no daemon set up: a few words, and the microphone is never opened", async () => {
    const pidFile = join(dir, "none.pid")
    const { voice: v, snap } = voice({ capture: recorder(speech, "--pid-file", pidFile) })
    v.start(KEY)
    expect(snap()).toMatchObject({ phase: "idle", message: "没有语音识别服务", trouble: true, live: false })
    await Bun.sleep(100)
    expect(existsSync(pidFile)).toBe(false)
  })
  test("no daemon reachable: the recorder is killed at once, nothing was sent, the symbol is red; a later look that finds it lets the next start through", async () => {
    const pidFile = join(dir, "down.pid")
    const options: VoiceOptions = { remote: { socket: join(dir, "b.sock"), tokenFile: remote.tokenFile }, capture: recorder(speech, "--pid-file", pidFile) }
    const { voice: v, snap, seen, text } = voice(options)
    v.start(KEY)
    expect(await until(() => snap().phase === "idle" && snap().v100 === "UNREACHABLE")).toBe(true)
    expect(snap()).toMatchObject({ v100: "UNREACHABLE", live: false })
    expect(await until(() => !existsSync(pidFile) || !alive(Number(readFileSync(pidFile, "utf8"))))).toBe(true)
    expect(liveRecorders()).toBe(0)
    expect(seen.inserted).toEqual([])
    options.remote = remote
    v.start(KEY)                                             // the last look said it cannot be reached: the microphone stays closed
    expect(snap().phase).toBe("idle")
    expect(liveRecorders()).toBe(0)
    v.setV100(undefined)                                     // a look (tui.tsx) found it again
    v.start(KEY)
    expect(await until(() => text().length > 0)).toBe(true)
    v.stop()
    expect(await until(() => snap().phase === "idle")).toBe(true)
    expect(text().startsWith(SCRIPT[0])).toBe(true)
  })
  test("the V100 taken in the middle: the microphone closes, the settled text stays, the live words go, the symbol is red (no words)", async () => {
    const pidFile = join(dir, "evicted.pid")
    const bare = await startFake(["--no-cpu", "--evict-at-ms", "3000", "--evict-for-ms", "600000"])
    const { voice: v, snap, seen, text } = voice({ remote: bare, capture: recorder(speech, "--pid-file", pidFile) })
    v.start(KEY)
    expect(await until(() => snap().phase === "idle")).toBe(true)
    expect(seen.phases).toEqual(["arming", "recording", "finalising", "idle"])
    expect(text()).toBe(SCRIPT[0])                            // what the V100 settled before it left
    expect(snap()).toMatchObject({ v100: "GPU_EVICTED", message: undefined, live: false, tail: [] })
    expect(await until(() => !alive(Number(readFileSync(pidFile, "utf8"))))).toBe(true)
    expect((v as any).audio.length).toBe(0)
    expect(liveRecorders()).toBe(0)
  })
  test("the daemon gone in the middle: the settled text stays, a second try finds nothing, the symbol is red", async () => {
    const lost = await startFake(["--no-cpu"])
    const options: VoiceOptions = { remote: lost, capture: recorder(speech) }
    const { voice: v, snap, seen } = voice(options)
    v.start(KEY)
    expect(await until(() => seen.inserted.length >= 1)).toBe(true)
    lost.kill()                                               // the daemon (or the link) is gone at once
    expect(await until(() => snap().phase === "idle")).toBe(true)
    expect(seen.inserted[0]).toBe(SCRIPT[0])
    expect(snap()).toMatchObject({ message: undefined, v100: "UNREACHABLE" })     // red, no words
    expect((v as any).audio.length).toBe(0)
  })
  test("no microphone: the words say why, and nothing was sent", async () => {
    const a = voice({ remote, capture: { command: [FAKE, speech, "--fail", "stream error: no such device"] } })
    a.voice.start(KEY)
    expect(await until(() => Boolean(a.snap().message))).toBe(true)
    expect(a.snap()).toMatchObject({ phase: "idle", message: "麦克风不可用：找不到输入设备", trouble: true, live: false })
    const probe = join(dir, "monitor.txt")
    writeFileSync(probe, '  * media.class = "Audio/Source"\n  * node.name = "alsa_output.speakers.monitor"\n')
    const b = voice({ remote, capture: { probe: ["cat", probe] } })
    b.voice.start(KEY)
    expect(await until(() => Boolean(b.snap().message))).toBe(true)
    expect(b.snap().message).toBe("麦克风不可用：默认输入是扬声器回放")
    expect(b.snap().phase).toBe("idle")
    expect(liveRecorders()).toBe(0)
  })
  test("no composer to take the text: it waits, in order, and goes in when there is one", async () => {
    let composer = false
    const { voice: v, snap, seen, text } = voice({ remote, capture: recorder(speech) }, () => composer)
    v.start(KEY)
    expect(await until(() => (v as any).frames >= 300)).toBe(true)
    v.stop()
    await Bun.sleep(700)
    expect(snap().phase).toBe("finalising")                 // still lit: the text has not been handed over
    expect(seen.inserted).toEqual([])
    composer = true
    expect(await until(() => snap().phase === "idle")).toBe(true)
    expect(seen.inserted.length).toBe(1)                     // everything that waited, as one piece
    expect(text().startsWith(said(2))).toBe(true)
    expect(snap().message).toBeUndefined()
  })
  test("… and is given up, with a few words, when none comes", async () => {
    const { voice: v, snap, seen } = voice({ remote, hold: 500, capture: recorder(speech) }, () => false)
    v.start(KEY)
    expect(await until(() => (v as any).frames >= 200)).toBe(true)
    v.stop()
    expect(await until(() => snap().phase === "idle")).toBe(true)
    expect(seen.inserted).toEqual([])
    expect(snap()).toMatchObject({ message: "没有输入框，最后的文字没有放进去", trouble: true })
  })
})

describe("stopping by itself", () => {
  test("silence: after the set time without speech the recording stops, with a few words", async () => {
    const pidFile = join(dir, "silence.pid")
    const { voice: v, snap, seen } = voice({ remote: mute, silence: 1500, capture: recorder(quiet, "--pid-file", pidFile) })
    v.start(KEY)
    expect(await until(() => snap().phase === "idle" && Boolean(snap().message))).toBe(true)
    expect(snap()).toMatchObject({ message: "2 秒没有声音，已停止", trouble: false })
    expect(seen.inserted).toEqual([])
    expect(await until(() => !alive(Number(readFileSync(pidFile, "utf8"))))).toBe(true)
    expect(seen.phases).toEqual(["arming", "recording", "finalising", "idle"])
  })
  test("speech keeps it open; the silence after it closes it", async () => {
    const { voice: v, snap } = voice({ remote: mute, silence: 1000, capture: recorder(speech) })
    v.start(KEY)
    expect(await until(() => (v as any).frames * 20 >= 5000)).toBe(true)
    expect(snap().phase).toBe("recording")                      // 5 s in: the speech ended only now
    expect(await until(() => snap().phase === "idle")).toBe(true)
    expect(snap().message).toBe("1 秒没有声音，已停止")
  })
  test("0.5.0: a loud sound the daemon does not take for speech (a video, music) no longer keeps the recording open", async () => {
    const deaf = await startFake(["--no-cpu", "--speech", "never"], [{ final: "" }])
    const { voice: v, snap, seen } = voice({ remote: deaf, silence: 1500, capture: recorder(speech) })
    v.start(KEY)
    expect(await until(() => snap().phase === "idle" && Boolean(snap().message))).toBe(true)
    expect(snap()).toMatchObject({ message: "2 秒没有声音，已停止", trouble: false })
    expect((v as any).frames * 20).toBeLessThan(3500)            // the tone lasts 5.2 s: it was still sounding (0.4.8 stayed open to its end)
    expect((v as any).frames * 20).toBeGreaterThanOrEqual(1500)
    expect(seen.inserted).toEqual([])
    expect(liveRecorders()).toBe(0)
  })
  test("… words the daemon writes still count as speech, whatever its detector says", async () => {
    const deaf = await startFake(["--no-cpu", "--speech", "never"])
    const { voice: v, snap, text } = voice({ remote: deaf, silence: 1500, capture: recorder(speech) })
    v.start(KEY)
    expect(await until(() => (v as any).frames * 20 >= 4000)).toBe(true)
    expect(snap().phase).toBe("recording")                      // the fake's live words kept arriving
    v.stop()
    expect(await until(() => snap().phase === "idle")).toBe(true)
    expect(text().startsWith(SCRIPT[0])).toBe(true)
  })
  test("… and a daemon that does not say what it hears leaves it to the level alone, as before", async () => {
    const socket = join(dir, "silent.sock"), tokenFile = join(dir, "silent.token")
    writeFileSync(tokenFile, "t", { mode: 0o600 })
    const server = createServer((connection) => {
      const decoder = new Decoder()
      connection.on("data", (chunk) => {
        for (const message of decoder.push(chunk)) {
          if (message.type === "hello") connection.write(encodeJson({ type: "welcome", protocol: { major: 1, minor: 0 }, limits: {}, tiers: [{ tier: "gpu", state: "READY" }] }))
          if (message.type === "start") connection.write(encodeJson({ type: "state", phase: "LISTENING", tier: "gpu", degraded: false }))     // no `speech`
        }
      })
      connection.on("error", () => {})
    })
    servers.push(server)
    await new Promise<void>((resolve) => server.listen(socket, resolve))
    const { voice: v, snap } = voice({ remote: { socket, tokenFile }, silence: 1000, capture: recorder(speech) })
    v.start(KEY)
    expect(await until(() => (v as any).frames * 20 >= 4000)).toBe(true)
    expect(snap().phase).toBe("recording")                      // 4 s of tone: the level alone kept it open
    expect((v as any).recognizer.speech).toBeUndefined()
    v.abort()
  })
  test("the cap: a recording ends at the limit, its text in the composer", async () => {
    const { voice: v, snap, text } = voice({ remote, limit: 2600, capture: recorder(speech) })
    v.start(KEY)
    expect(await until(() => snap().phase === "idle")).toBe(true)
    expect(text()).toBe(said(2))
    expect(snap().message).toContain("上限")
  })
  test("a microphone unplugged in the middle: what was said is in the composer", async () => {
    const { voice: v, snap, text } = voice({ remote, capture: recorder(speech, "--exit-after-ms", "3000") })
    v.start(KEY)
    expect(await until(() => snap().phase === "idle")).toBe(true)
    expect(text()).toBe(said(2))
    expect(snap().message).toBe("麦克风断开了，已停止")
  })
})

describe("what stays behind", () => {
  test("nothing by default; with keep set, the whole recording and its text in files only the user can read", async () => {
    const keep = join(dir, "kept")
    const { voice: v, snap, text } = voice({ remote, keep, capture: recorder(speech) })
    v.start(KEY)
    expect(await until(() => text().length > SCRIPT[0].length)).toBe(true)
    v.stop()
    expect(await until(() => snap().phase === "idle")).toBe(true)
    const files = readdirSync(keep).sort()
    expect(files.map((name) => name.split(".").pop())).toEqual(["json", "wav"])
    for (const name of files) expect(statSync(join(keep, name)).mode & 0o777).toBe(0o600)
    expect(statSync(keep).mode & 0o777).toBe(0o700)
    const record = JSON.parse(readFileSync(join(keep, files[0]), "utf8"))
    expect(record.text).toBe(text())
    const sound = readFileSync(join(keep, files[1]))
    expect(sound.toString("latin1", 0, 4)).toBe("RIFF")
    expect(sound.length - 44).toBe((record.ms / 20) * 640)       // all of it, though its text was settled piece by piece
    expect(readdirSync(dir).filter((name) => name.endsWith(".wav")).sort()).toEqual(["quiet.wav", "speech.wav"])     // the other tests kept nothing
  })
  test("dispose kills the recorder and ends everything; nothing starts after it", async () => {
    const pidFile = join(dir, "dispose.pid")
    const { voice: v, snap } = voice({ remote, capture: recorder(speech, "--pid-file", pidFile) })
    v.start(KEY)
    expect(await until(() => snap().phase === "recording")).toBe(true)
    v.dispose()
    expect(snap()).toMatchObject({ phase: "idle", live: false })
    expect(await until(() => !alive(Number(readFileSync(pidFile, "utf8"))))).toBe(true)
    v.start(KEY)
    expect(snap().phase).toBe("idle")
    expect(liveRecorders()).toBe(0)
  })
})
