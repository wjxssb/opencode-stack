// 0.5.0's canceller, kept as the option aec { engine: "webrtc" }: the recorder hears the microphone through PipeWire's
// echo-cancel module in a helper process that lives exactly as long as the recording (2026-12-03, the user: "语音识别
// 要降噪，消除电脑自身播放的声音"). No sound device and no PipeWire here: the canceller is testing/fake_aec.py, the
// graph is the file it writes, the recorder is testing/fake_capture.py. What the real module does with real streams
// is measured in a private PipeWire by ops/voice_aec_private_graph.sh. (0.5.1's own canceller: subtract.test.ts.)
import { afterAll, describe, expect, test } from "bun:test"
import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { AEC_CAPTURE, AEC_REFERENCE, AEC_SOURCE, AEC_TEMPLATE, aecConfig, aecOptions, flowing, hopeless, liveHelpers, notReady, readGraph, type AecOptions } from "./aec"
import { CANCELLED, Capture, gestureOf, liveRecorders, recordCommand, recording, refusal, SILENT_FRAMES, type CaptureEnd } from "./capture"
import { Voice } from "./voice"
import { fake, SCRIPT, type Fake } from "./testing/daemon"
import { join as joined, tone, wav } from "./testing/sound"

const dir = mkdtempSync(join(tmpdir(), "voice-aec-"))
const fakes: Fake[] = []
afterAll(() => { for (const daemon of fakes) daemon.stop(); rmSync(dir, { recursive: true, force: true }) })
const RECORDER = join(import.meta.dir, "testing/fake_capture.py"), CANCELLER = join(import.meta.dir, "testing/fake_aec.py")
const MIC = "alsa_input.usb-TestCam_2K-02.analog-stereo"
const KEY = gestureOf({ name: "v", sequence: "\u001bv", meta: true })!
const clip = join(dir, "clip.wav")
const pcm = tone(3000, -20)
writeFileSync(clip, wav(pcm))
const alive = (pid: number) => { try { process.kill(pid, 0); return true } catch { return false } }
const until = async (probe: () => boolean, ms = 4000) => { const end = Date.now() + ms; while (!probe() && Date.now() < end) await Bun.sleep(10); return probe() }
const template = readFileSync(AEC_TEMPLATE, "utf8")

/** One recording's fakes: the default source's answer, the canceller's graph file and what the fakes leave behind. */
function stage(name: string, canceller: string[] = [], options: Partial<AecOptions> = {}, recorder: string[] = [], microphone = MIC, kind = "Audio/Source") {
  const at = join(dir, name)
  const probe = join(dir, `${name}.wpctl`), files = { graph: `${at}.graph`, seen: `${at}.seen`, helper: `${at}.helper.pid`, recorder: `${at}.recorder.pid`, targets: `${at}.targets`, conf: `${at}.conf.d` }
  writeFileSync(probe, `id 33, type PipeWire:Interface:Node\n  * media.class = "${kind}"\n  * node.description = "Test camera"\n  * node.name = "${microphone}"\n`)
  const capture = new Capture({
    probe: ["cat", probe],
    aec: { engine: "webrtc", command: [CANCELLER, "--graph", files.graph, "--seen", files.seen, "--pid-file", files.helper, ...canceller], dump: ["cat", files.graph], dir: files.conf, ...options },
    recorder: [RECORDER, clip, "--speed", "20", "--loop", "--pid-file", files.recorder, "--target", "{target}", "--target-file", files.targets, ...recorder],
  })
  const got = { frames: [] as Uint8Array[], opened: 0, end: undefined as CaptureEnd | undefined, notes: [] as Record<string, unknown>[] }
  const start = () => capture.start(KEY, { open: () => got.opened++, frame: (frame) => got.frames.push(frame), end: (end) => { got.end = end }, note: (record) => got.notes.push(record) })
  const pid = (file: string) => (existsSync(file) ? Number(readFileSync(file, "utf8")) : 0)
  return { capture, got, start, files, targets: () => (existsSync(files.targets) ? readFileSync(files.targets, "utf8").trim().split("\n") : []),
    seen: () => JSON.parse(readFileSync(files.seen, "utf8")), helperPid: () => pid(files.helper), recorderPid: () => pid(files.recorder) }
}

describe("the canceller's configuration", () => {
  test("the shipped file with its blanks filled in: the checked microphone by name, the default sink's monitor as reference, names of its own", () => {
    const text = aecConfig(template, MIC)
    expect(text).toContain(`target.object = "${MIC}"`)
    expect(text).toContain("webrtc.noise_suppression = true")
    expect(text).not.toContain("@")
    expect(text).toContain("monitor.mode = true")
    expect(text).toContain("libpipewire-module-echo-cancel")
    expect(text).toContain("library.name = aec/libspa-aec-webrtc")
    for (const name of [AEC_SOURCE, AEC_CAPTURE, AEC_REFERENCE]) expect(text).toContain(`node.name = "${name}"`)
    // never the names WirePlumber makes the system's defaults, and no sink of any kind
    expect(text).not.toMatch(/node\.name\s*=\s*"?echo-cancel/)
    expect(text).not.toMatch(/playback\.props/)
    expect(text).not.toMatch(/media\.class/)
    // the recorder's microphone is pinned and both streams keep their devices running while a recording runs
    expect(text.match(/node\.passive = false/g)?.length).toBe(2)
    expect(text).toContain("node.dont-reconnect = true")
    // the gain is left alone: the recognition has its own levels
    expect(text).toContain("webrtc.gain_control = false")
    expect(aecConfig(template, MIC, false)).toContain("webrtc.noise_suppression = false")
    // the reference has no target of its own: it follows the default sink
    const reference = text.slice(text.indexOf("sink.props"))
    expect(reference).not.toContain("target.object")
  })
  test("a name that is not a plain node name, or a monitor, never gets into a configuration", () => {
    for (const bad of ['mic" } context.exec = [ { path = "/bin/sh', "mic name", "", "alsa_output.speakers.monitor", "mic\nx"]) expect(() => aecConfig(template, bad)).toThrow()
    expect(() => aecConfig("no blanks here", MIC)).toThrow("blanks")
  })
  test("the option: on by default, off with false, details in an object", () => {
    expect(aecOptions(undefined)).toEqual({})
    expect(aecOptions(true)).toEqual({})
    expect(aecOptions(false)).toBeUndefined()
    expect(aecOptions({ noise: false })?.noise).toBe(false)
    expect(aecOptions({ noise: "no", patience: -1, command: "pipewire" })).toEqual({ noise: undefined, patience: undefined, command: undefined, dump: undefined, template: undefined, dir: undefined })
    expect(aecOptions({ engine: "webrtc" })?.engine).toBe("webrtc")
    expect(aecOptions({ engine: "something" })?.engine).toBeUndefined()            // the plugin's own canceller is the default
    expect(aecOptions({ residue: false })?.residue).toBe(false)
    expect(recording({}).aec).toEqual({})
    expect(recording(undefined).aec).toEqual({})
    expect(recording({ aec: false }).aec).toBeUndefined()
    expect(recording({ aec: { noise: false } }).aec?.noise).toBe(false)
    expect(recording({ capture: { probe: ["x"] }, aec: false })).toEqual({ probe: ["x"], aec: undefined })
    // the tests' recorder is taken as given: no canceller in front of a file
    expect(recording({ capture: { command: ["x"] } })).toEqual({ command: ["x"] })
  })
  test("the recorder on the canceller's source may not be moved to another source", () => {
    expect(refusal(CANCELLED)).toBeUndefined()
    const command = recordCommand(CANCELLED, false, true)
    expect(command.slice(0, 3)).toEqual(["pw-record", "--target", AEC_SOURCE])
    expect(command.slice(-3)).toEqual(["-P", "{ node.dont-reconnect = true }", "-"])
    expect(recordCommand({ name: MIC }, false).join(" ")).not.toContain("dont-reconnect")       // the plain recorder is as it was
  })
})

describe("what the graph must show before the recorder starts", () => {
  const node = (id: number, name: string, kind: string) => ({ id, type: "PipeWire:Interface:Node", info: { state: "suspended", props: { "node.name": name, "media.class": kind } } })
  const link = (id: number, from: number, to: number) => ({ id, type: "PipeWire:Interface:Link", info: { "output-node-id": from, "input-node-id": to } })
  const whole = [node(30, MIC, "Audio/Source"), node(31, "speakers", "Audio/Sink"), node(40, AEC_CAPTURE, "Stream/Input/Audio"), node(41, AEC_SOURCE, "Audio/Source"),
    node(42, AEC_REFERENCE, "Stream/Input/Audio"), link(50, 30, 40), link(51, 31, 42), { id: 1, type: "PipeWire:Interface:Client", info: {} }]
  const graph = (objects: object[]) => readGraph(JSON.stringify(objects))!
  const without = (...ids: number[]) => whole.filter((object) => !ids.includes(object.id))
  test("everything in place", () => {
    expect(notReady(graph(whole), MIC)).toBeUndefined()
    expect(flowing(graph(whole))).toBe(false)                            // nothing records from it yet
    const run = (object: any) => (object.info?.props ? { ...object, info: { ...object.info, state: "running" } } : object)
    expect(flowing(graph(whole.map(run)))).toBe(true)
    expect(flowing(graph(whole.map((object) => (object.id === 42 ? object : run(object)))))).toBe(false)      // the reference does not run
    expect(readGraph("not json")).toBeUndefined()
    expect(readGraph("{}")).toBeUndefined()
  })
  test("no source, no links yet, no reference: not yet", () => {
    expect(notReady(graph([]), MIC)).toContain("no canceller source")
    expect(notReady(graph(without(41)), MIC)).toContain("no canceller source")
    expect(notReady(graph(without(50)), MIC)).toContain("not linked to the microphone")
    expect(notReady(graph(without(51)), MIC)).toContain("linked to no output")
    expect(notReady(graph(without(42, 51)), MIC)).toContain("no canceller reference")
    for (const reason of ["no canceller source in the graph", "the canceller is not linked to the microphone", "the canceller's reference is linked to no output"]) expect(hopeless(reason)).toBe(false)
  })
  test("recording anything but the checked microphone: never", () => {
    const other = [...without(50), node(33, "alsa_input.other", "Audio/Source"), link(50, 33, 40)]
    expect(notReady(graph(other), MIC)).toBe("the canceller records alsa_input.other, not the microphone")
    const monitor = [...without(30, 50), node(30, MIC, "Audio/Sink"), link(50, 30, 40)]
    expect(notReady(graph(monitor), MIC)).toContain("not the microphone")
    const both = [...whole, node(33, "speakers.monitor", "Audio/Source"), link(52, 33, 40)]
    expect(hopeless(notReady(graph(both), MIC))).toBe(true)
    const unknown = [...without(50), link(50, 99, 40)]
    expect(hopeless(notReady(graph(unknown), MIC))).toBe(true)
  })
  test("a source that is not a source, a reference that is not an output", () => {
    expect(notReady(graph([...without(41), node(41, AEC_SOURCE, "Audio/Sink")]), MIC)).toContain("canceller's source is Audio/Sink")
    expect(notReady(graph([...without(31), node(31, "a-microphone", "Audio/Source")]), MIC)).toContain("not an output's monitor")
  })
})

describe("a recording through the canceller (fakes; no sound device)", () => {
  test("the canceller first, with the checked microphone; the recorder on its source; both gone on stop", async () => {
    const s = stage("whole")
    s.start()
    expect(await until(() => s.got.frames.length >= 30)).toBe(true)
    expect(s.targets()).toEqual([AEC_SOURCE])
    expect(s.capture.cancelled).toBe(true)
    expect(s.capture.source?.name).toBe(MIC)                             // what the plugin tells of is the microphone
    const seen = s.seen()
    expect(seen).toMatchObject({ microphone: MIC, noise: "true", mode: "0o600", monitor_mode: true, stdin_is_null: true })
    expect(statSync(s.files.conf).mode & 0o777).toBe(0o700)
    expect(readdirSync(s.files.conf).length).toBe(1)
    expect(s.got.opened).toBe(1)
    expect(s.got.notes).toEqual([])
    expect(liveHelpers()).toBe(1)
    expect(liveRecorders()).toBe(1)
    const helper = s.helperPid(), recorder = s.recorderPid()
    expect(alive(helper) && alive(recorder)).toBe(true)
    s.capture.stop()
    expect(s.got.end).toEqual({ why: "stopped" })
    expect(s.capture.alive).toBe(false)
    expect(liveHelpers()).toBe(0)
    expect(liveRecorders()).toBe(0)
    expect(await until(() => !alive(helper) && !alive(recorder))).toBe(true)
    expect(readdirSync(s.files.conf)).toEqual([])                        // the filled-in configuration is gone too
    const count = s.got.frames.length
    await Bun.sleep(100)
    expect(s.got.frames.length).toBe(count)
  })
  test("noise suppression off by option", async () => {
    const s = stage("quiet", [], { noise: false })
    s.start()
    expect(await until(() => s.got.frames.length >= 5)).toBe(true)
    expect(s.seen().noise).toBe("false")
    s.capture.stop()
    expect(await until(() => !alive(s.helperPid()))).toBe(true)
  })
  test("a monitor as the default source: refused before any canceller starts", async () => {
    const s = stage("monitor", [], {}, [], "alsa_output.usb-speakers.analog-stereo.monitor")
    s.start()
    expect(await until(() => s.got.end !== undefined)).toBe(true)
    expect(s.got.end).toMatchObject({ why: "unavailable", problem: "monitor" })
    await Bun.sleep(100)
    expect(existsSync(s.files.seen) || existsSync(s.files.helper)).toBe(false)
    expect(s.targets()).toEqual([])
    expect(liveHelpers()).toBe(0)
  })
  for (const [name, args, word, patience] of [
    ["fails", ["--fail", "can't load module libpipewire-module-echo-cancel"], "libpipewire-module-echo-cancel", 1500],
    ["no-reference", ["--no-reference"], "linked to no output", 300],
    ["no-source", ["--no-source"], "no canceller source", 300],
    ["wrong-capture", ["--capture-on", "alsa_output.speakers.monitor", "--capture-class", "Audio/Sink"], "records alsa_output.speakers.monitor", 5000],
    ["slow", ["--delay-ms", "2000"], "could not be read", 300],
    ["no-output-early", ["--no-reference"], "linked to no output", 5000],
  ] as const) {
    test(`the canceller cannot be used (${name}): one line for the log, the recording runs on the microphone as it is, no helper stays`, async () => {
      const s = stage(`fallback-${name}`, [...args], { patience })
      const began = Date.now()
      s.start()
      expect(await until(() => s.got.frames.length >= 10)).toBe(true)
      if (name === "wrong-capture" || name === "no-output-early") expect(Date.now() - began).toBeLessThan(2500)      // not waited out: it will not mend
      expect(s.targets()).toEqual([MIC])
      expect(s.capture.cancelled).toBe(false)
      expect(s.got.notes.length).toBe(1)
      expect(s.got.notes[0].event).toBe("aec-unavailable")
      expect(String(s.got.notes[0].detail)).toContain(word)
      expect(s.got.opened).toBe(1)
      expect(liveHelpers()).toBe(0)
      expect(await until(() => !s.helperPid() || !alive(s.helperPid()))).toBe(true)
      expect(Buffer.concat(s.got.frames.slice(0, 10)).equals(Buffer.from(pcm.subarray(0, 6400)))).toBe(true)
      s.capture.stop()
      expect(await until(() => !alive(s.recorderPid()))).toBe(true)
    })
  }
  test("the canceller gone under the recording: the recording ends (the microphone is gone), nothing is moved to another source", async () => {
    const s = stage("dies", ["--exit-after-ms", "500"])
    s.start()
    expect(await until(() => s.got.end !== undefined)).toBe(true)
    expect(s.got.end?.why).toBe("gone")
    expect(String(s.got.end?.detail)).toContain("canceller")
    expect(s.targets()).toEqual([AEC_SOURCE])                             // never a second recorder
    expect(s.got.frames.length).toBeGreaterThan(5)
    expect(await until(() => !alive(s.recorderPid()))).toBe(true)
    expect(liveHelpers()).toBe(0)
    expect(liveRecorders()).toBe(0)
  })
  test("a canceller that does not end when told is killed", async () => {
    const s = stage("stubborn", ["--ignore-term"])
    s.start()
    expect(await until(() => s.got.frames.length >= 5)).toBe(true)
    const helper = s.helperPid()
    s.capture.stop()
    expect(alive(helper)).toBe(true)
    expect(await until(() => !alive(helper), 2500)).toBe(true)
  })
  test("stopped while the canceller is still starting: no recorder ever starts, the canceller is gone", async () => {
    const s = stage("early", ["--delay-ms", "600"])
    s.start()
    expect(await until(() => s.helperPid() > 0)).toBe(true)
    const helper = s.helperPid()
    expect(s.capture.alive).toBe(true)                                   // the canceller runs: the microphone is about to be open
    expect(s.capture.open).toBe(false)
    expect(liveHelpers()).toBe(1)
    s.capture.stop()
    expect(s.got.end).toEqual({ why: "stopped" })
    expect(await until(() => !alive(helper))).toBe(true)
    await Bun.sleep(900)
    expect(s.targets()).toEqual([])
    expect(liveHelpers()).toBe(0)
    expect(liveRecorders()).toBe(0)
  })
  test("a canceller that gives nothing but zeros for a second is given up: the recording goes on, on the microphone", async () => {
    const s = stage("zeros", [], {}, ["--zeros-for", AEC_SOURCE])
    s.start()
    expect(await until(() => s.targets().length === 2 && s.got.frames.length >= SILENT_FRAMES + 20)).toBe(true)
    expect(s.targets()).toEqual([AEC_SOURCE, MIC])
    expect(s.got.notes).toEqual([{ event: "aec-silent", detail: "the canceller gave only silence for a second and is not running" }])
    expect(s.got.opened).toBe(1)                                          // one recording for the plugin
    expect(s.got.end).toBeUndefined()
    expect(s.got.frames.slice(0, SILENT_FRAMES).every((frame) => frame.every((byte) => byte === 0))).toBe(true)
    expect(s.got.frames.slice(SILENT_FRAMES, SILENT_FRAMES + 10).some((frame) => frame.some((byte) => byte !== 0))).toBe(true)
    expect(s.capture.cancelled).toBe(false)
    expect(liveHelpers()).toBe(0)
    expect(liveRecorders()).toBe(1)
    expect(await until(() => !alive(s.helperPid()))).toBe(true)
    s.capture.stop()
    expect(await until(() => !alive(s.recorderPid()))).toBe(true)
  })
  test("nothing but zeros from a canceller that is running (a quiet room behind the noise suppression): it is kept", async () => {
    const s = stage("quiet-room", ["--running"], {}, ["--zeros-for", AEC_SOURCE])
    s.start()
    expect(await until(() => s.got.frames.length >= SILENT_FRAMES + 40)).toBe(true)
    expect(s.targets()).toEqual([AEC_SOURCE])
    expect(s.got.notes).toEqual([])
    expect(s.capture.cancelled).toBe(true)
    expect(liveHelpers()).toBe(1)
    s.capture.stop()
    expect(await until(() => !alive(s.helperPid()))).toBe(true)
  })
  test("sound within the first second: the canceller is kept", async () => {
    const s = stage("sound")
    s.start()
    expect(await until(() => s.got.frames.length >= SILENT_FRAMES + 20)).toBe(true)
    expect(s.targets()).toEqual([AEC_SOURCE])
    expect(s.got.notes).toEqual([])
    s.capture.stop()
    expect(await until(() => !alive(s.helperPid()))).toBe(true)
  })
  test("the plugin's process killed outright: the canceller ends by itself (no orphan holds the microphone)", async () => {
    const graph = join(dir, "orphan.graph"), pidFile = join(dir, "orphan.helper.pid"), script = join(dir, "orphan.ts")
    const probe = join(dir, "orphan.wpctl")
    writeFileSync(probe, `  * media.class = "Audio/Source"\n  * node.name = "${MIC}"\n`)
    writeFileSync(script, `
      import { Capture, gestureOf } from ${JSON.stringify(join(import.meta.dir, "capture.ts"))}
      const capture = new Capture({ probe: ["cat", ${JSON.stringify(probe)}],
        aec: { engine: "webrtc", command: [${JSON.stringify(CANCELLER)}, "--graph", ${JSON.stringify(graph)}, "--pid-file", ${JSON.stringify(pidFile)}], dump: ["cat", ${JSON.stringify(graph)}], dir: ${JSON.stringify(join(dir, "orphan.conf.d"))} },
        recorder: [${JSON.stringify(RECORDER)}, ${JSON.stringify(clip)}, "--speed", "20", "--loop", "--pid-file", ${JSON.stringify(join(dir, "orphan.recorder.pid"))}] })
      let frames = 0
      capture.start(gestureOf({ name: "v", sequence: "v" })!, { frame() { if (++frames === 10) console.log("recording") }, end() {} })
      setInterval(() => {}, 1000)
    `)
    const child = Bun.spawn([process.execPath, "--no-install", "run", script], { stdout: "pipe", stderr: "ignore" })
    const reader = child.stdout.getReader()
    let out = ""
    const end = Date.now() + 8000
    while (!out.includes("recording") && Date.now() < end) { const { value, done } = await reader.read(); if (done) break; out += new TextDecoder().decode(value) }
    expect(out).toContain("recording")
    const helper = Number(readFileSync(pidFile, "utf8")), recorder = Number(readFileSync(join(dir, "orphan.recorder.pid"), "utf8"))
    expect(alive(helper) && alive(recorder)).toBe(true)
    child.kill("SIGKILL")                                                 // no exit hook runs
    await child.exited
    expect(await until(() => !alive(helper) && !alive(recorder), 3000)).toBe(true)
  })
})

describe("in a voice input", () => {
  test("the canceller's trouble is a line in the log and nothing on the screen; the words still arrive", async () => {
    const daemon = await fake(["--no-cpu"])
    fakes.push(daemon)
    const speech = join(dir, "speech.wav")
    writeFileSync(speech, wav(joined(tone(300, undefined, -55), tone(5200, -22, -55, 3))))
    const probe = join(dir, "voice.wpctl"), graph = join(dir, "voice.graph"), targets = join(dir, "voice.targets")
    writeFileSync(probe, `  * media.class = "Audio/Source"\n  * node.name = "${MIC}"\n`)
    const logged: Record<string, unknown>[] = [], typed: string[] = []
    const v = new Voice({ remote: daemon, capture: { probe: ["cat", probe],
      aec: { engine: "webrtc", command: [CANCELLER, "--graph", graph, "--fail", "no such module"], dump: ["cat", graph], dir: join(dir, "voice.conf.d") },
      recorder: [RECORDER, speech, "--speed", "20", "--target", "{target}", "--target-file", targets] } },
      { changed() {}, insert: (text) => { typed.push(text); return true }, log: (record) => logged.push(record) })
    v.start(KEY)
    expect(v.snapshot()).toMatchObject({ phase: "arming", live: false })
    expect(await until(() => typed.length >= 1)).toBe(true)
    expect(v.snapshot()).toMatchObject({ phase: "recording", live: true, message: undefined })
    v.stop()
    expect(await until(() => v.snapshot().phase === "idle")).toBe(true)
    expect(typed.join("").startsWith(SCRIPT[0])).toBe(true)
    expect(logged).toEqual([{ event: "aec-unavailable", detail: "no such module" }])
    expect(v.snapshot().message).toBeUndefined()
    expect(readFileSync(targets, "utf8").trim()).toBe(MIC)
    expect(liveHelpers()).toBe(0)
    expect(liveRecorders()).toBe(0)
  })
})
