// 0.5.1: the recorder is one node of three channels, the checked microphone and the default sink's monitor, linked by
// the plugin and gone with the recorder; the plugin's own canceller (canceller.ts) subtracts the reference in this
// process. No sound device and no PipeWire here: the graph is a file (testing/fake_capture.py puts its node there,
// testing/fake_link.py its links). The real pw-record, pw-link and pw-dump are run against a private PipeWire by
// ops/voice_aec_private_graph.sh --plugin-e2e in the work package.
import { afterAll, describe, expect, test } from "bun:test"
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { liveHelpers, miswired, readGraph, REC_PORTS, wiring } from "./aec"
import { Canceller } from "./canceller"
import { Capture, gestureOf, Held, liveRecorders, recording, subtractCommand, type CaptureEnd } from "./capture"
import { Voice } from "./voice"
import { fake, SCRIPT, type Fake } from "./testing/daemon"
import { join as joined, tone, wav } from "./testing/sound"

const dir = mkdtempSync(join(tmpdir(), "voice-subtract-"))
const fakes: Fake[] = []
afterAll(() => { for (const daemon of fakes) daemon.stop(); rmSync(dir, { recursive: true, force: true }) })
const RECORDER = join(import.meta.dir, "testing/fake_capture.py"), LINK = join(import.meta.dir, "testing/fake_link.py")
const MIC = "alsa_input.usb-TestCam_2K-02.analog-stereo", SINK = "alsa_output.pci-0000_00_1f.3.analog-stereo"
const KEY = gestureOf({ name: "v", sequence: "\u001bv", meta: true })!
const alive = (pid: number) => { try { process.kill(pid, 0); return true } catch { return false } }
const until = async (probe: () => boolean, ms = 4000) => { const end = Date.now() + ms; while (!probe() && Date.now() < end) await Bun.sleep(10); return probe() }

// A second of playback (a tone over noise) and what the microphone hears: the playback 40 ms later at half the
// level, and a voice (another tone) from 0.3 s on
const SAMPLES = 16000
const played = new Int16Array(SAMPLES), heard = new Int16Array(SAMPLES)
{
  let state = 7
  for (let n = 0; n < SAMPLES; n++) {
    state = (Math.imul(state, 1103515245) + 12345) >>> 0
    played[n] = Math.round(2500 * Math.sin((2 * Math.PI * 700 * n) / 16000)) + (((state >>> 16) & 0x7ff) - 1024)
    const voice = n >= 4800 ? Math.round(3000 * Math.sin((2 * Math.PI * 220 * n) / 16000)) : 0
    heard[n] = (n >= 640 ? played[n - 640] >> 1 : 0) + voice
  }
}
const bytesOf = (x: Int16Array) => new Uint8Array(x.buffer, x.byteOffset, x.byteLength)
const micClip = join(dir, "mic.wav"), refClip = join(dir, "ref.wav")
writeFileSync(micClip, wav(bytesOf(heard)))
writeFileSync(refClip, wav(bytesOf(played)))
/** That second as the recorder's three channels: the microphone, the reference left and right. */
function stream(): Uint8Array {
  const three = new Uint8Array(SAMPLES * 6), view = new DataView(three.buffer)
  for (let n = 0; n < SAMPLES; n++) { view.setInt16(n * 6, heard[n], true); view.setInt16(n * 6 + 2, played[n], true); view.setInt16(n * 6 + 4, played[n], true) }
  return three
}
/** What the canceller makes of it. */
const expected = () => Buffer.from(new Canceller().push(stream()))

const node = (id: number, name: string, kind: string) => ({ id, type: "PipeWire:Interface:Node", info: { state: "running", props: { "node.name": name, "media.class": kind } } })
const port = (id: number, of: number, name: string, direction: "input" | "output", monitor = false) =>
  ({ id, type: "PipeWire:Interface:Port", info: { direction, props: { "node.id": of, "port.name": name, ...(monitor ? { "port.monitor": true } : {}) } } })
const link = (id: number, from: [number, number], to: [number, number]) =>
  ({ id, type: "PipeWire:Interface:Link", info: { "output-node-id": from[0], "output-port-id": from[1], "input-node-id": to[0], "input-port-id": to[1] } })
const devices = () => [
  node(30, MIC, "Audio/Source"), port(300, 30, "capture_FL", "output"), port(301, 30, "capture_FR", "output"),
  node(31, SINK, "Audio/Sink"), port(310, 31, "monitor_FL", "output", true), port(311, 31, "monitor_FR", "output", true),
  port(312, 31, "playback_FL", "input"), port(313, 31, "playback_FR", "input"),
  node(33, "alsa_input.other", "Audio/Source"), port(330, 33, "capture_MONO", "output"),
]
const recorderNode = (name = "opencode-voice-rec-1-1") => [node(40, name, "Stream/Input/Audio"), port(400, 40, "input_AUX0", "input"), port(401, 40, "input_AUX1", "input"), port(402, 40, "input_AUX2", "input")]

function stage(name: string, { linker = [] as string[], aec = {} as object, recorder = [] as string[], sinkKind = "Audio/Sink", graph = devices() as object[], inGraph = true } = {}) {
  const at = join(dir, name)
  const files = { graph: `${at}.graph`, mic: `${at}.mic.wpctl`, sink: `${at}.sink.wpctl`, targets: `${at}.targets`, pid: `${at}.pid` }
  writeFileSync(files.graph, JSON.stringify(graph))
  writeFileSync(files.mic, `  * media.class = "Audio/Source"\n  * node.name = "${MIC}"\n`)
  writeFileSync(files.sink, `  * media.class = "${sinkKind}"\n  * node.name = "${SINK}"\n`)
  const capture = new Capture({
    probe: ["cat", files.mic],
    aec: { dump: ["cat", files.graph], link: [LINK, files.graph, ...linker], sink: ["cat", files.sink], patience: 600, ...aec },
    recorder: [RECORDER, micClip, "--speed", "20", "--pid-file", files.pid, "--target", "{target}", "--target-file", files.targets, "--three", refClip,
      ...(inGraph ? ["--graph", files.graph] : []), ...recorder],
  })
  // linksAtFirstFrame: what the graph showed when the first frame was passed on; framesAtNote: how many had been when the log line came
  const got = { frames: [] as Uint8Array[], opened: 0, end: undefined as CaptureEnd | undefined, notes: [] as Record<string, unknown>[], linksAtFirstFrame: undefined as string[] | undefined, framesAtNote: undefined as number | undefined }
  const links = () => (JSON.parse(readFileSync(files.graph, "utf8")) as any[]).filter((o) => o.type === "PipeWire:Interface:Link").map((o) => `${o.info["output-port-id"]}>${o.info["input-port-id"]}`).sort()
  const start = () => capture.start(KEY, {
    open: () => got.opened++,
    frame: (frame) => { got.linksAtFirstFrame ??= links(); got.frames.push(frame) },
    end: (end) => { got.end = end },
    note: (record) => { got.framesAtNote ??= got.frames.length; got.notes.push(record) },
  })
  const targets = () => (existsSync(files.targets) ? readFileSync(files.targets, "utf8").trim().split("\n") : [])
  return { capture, got, start, files, targets, links, pid: () => (existsSync(files.pid) ? Number(readFileSync(files.pid, "utf8")) : 0) }
}

describe("the wiring's deadline, not the recorder's watchdog, decides (Codex on #77, round 3)", () => {
  test("a recorder that gives sound while its node never shows in the graph: after the wiring's deadline (5 s, longer than the 3 s watchdog) the plain microphone, not an end as silent", async () => {
    const s = stage("late-node", { aec: { patience: 5000 }, inGraph: false })
    s.start()
    expect(await until(() => s.got.notes.length > 0 || s.got.end !== undefined, 9000)).toBe(true)
    expect(s.got.end).toBeUndefined()
    expect(s.got.notes[0]).toMatchObject({ event: "aec-unavailable" })
    expect(s.got.framesAtNote).toBe(0)                                   // nothing of the unverified recorder was passed on
    expect(await until(() => s.got.frames.length >= 10, 4000)).toBe(true)        // the plain microphone's
    s.capture.stop()
    expect(s.got.end).toEqual({ why: "stopped" })
  }, 15000)
})

describe("the recorder's three channels: which ports are linked, and what is checked afterwards", () => {
  const graph = (objects: object[]) => readGraph(JSON.stringify(objects))!
  test("the checked microphone's first channel, the output's monitor left and right", () => {
    expect(wiring(graph([...devices(), ...recorderNode()]), "opencode-voice-rec-1-1", MIC, SINK)).toEqual({ pairs: [[300, 400], [310, 401], [311, 402]] })
    expect(REC_PORTS).toEqual(["input_AUX0", "input_AUX1", "input_AUX2"])
    const command = subtractCommand("opencode-voice-rec-9-9", false)
    expect(command.slice(0, 3)).toEqual(["pw-record", "--target", "0"])              // the session manager links nothing by itself
    expect(command.join(" ")).toContain("--channels 3 --channel-map AUX0,AUX1,AUX2")
    expect(command.join(" ")).toContain("node.name = opencode-voice-rec-9-9")
    expect(command.join(" ")).not.toMatch(/echo-cancel|monitor/)
    expect(command[command.length - 1]).toBe("-")
  })
  test("a microphone and an output of one channel each: the one monitor on both reference channels", () => {
    const mono = [node(30, MIC, "Audio/Source"), port(300, 30, "capture_MONO", "output"), node(31, SINK, "Audio/Sink"), port(310, 31, "monitor_MONO", "output", true), ...recorderNode()]
    expect(wiring(graph(mono), "opencode-voice-rec-1-1", MIC, SINK)).toEqual({ pairs: [[300, 400], [310, 401], [310, 402]] })
  })
  test("a virtual source is a microphone like any other (its capture port carries port.monitor)", () => {
    const virtual = [node(30, MIC, "Audio/Source/Virtual"), port(300, 30, "capture_MONO", "output", true), port(302, 30, "input_MONO", "input"), ...devices().slice(3), ...recorderNode()]
    expect(wiring(graph(virtual), "opencode-voice-rec-1-1", MIC, SINK)).toEqual({ pairs: [[300, 400], [310, 401], [311, 402]] })
    const wired = [...virtual, link(500, [30, 300], [40, 400]), link(501, [31, 310], [40, 401]), link(502, [31, 311], [40, 402])]
    expect(miswired(graph(wired), "opencode-voice-rec-1-1", MIC, SINK)).toBeUndefined()
  })
  test("not there yet is waited for; a graph that cannot give it is not", () => {
    expect(wiring(graph(devices()), "opencode-voice-rec-1-1", MIC, SINK)).toEqual({ wait: "the recorder is not in the graph yet" })
    expect(wiring(graph([...devices(), node(40, "opencode-voice-rec-1-1", "Stream/Input/Audio")]), "opencode-voice-rec-1-1", MIC, SINK)).toHaveProperty("wait")
    expect(wiring(graph([...devices().slice(3), ...recorderNode()]), "opencode-voice-rec-1-1", MIC, SINK)).toEqual({ never: "the microphone is not in the graph" })
    expect(wiring(graph([...devices().slice(0, 3), ...recorderNode()]), "opencode-voice-rec-1-1", MIC, SINK)).toEqual({ never: "the output is not in the graph" })
    const deaf = [...devices().filter((o) => ![310, 311].includes(o.id)), ...recorderNode()]
    expect(wiring(graph(deaf), "opencode-voice-rec-1-1", MIC, SINK)).toEqual({ never: "the output has no monitor" })
    // a "microphone" that is a sink, or a monitor source: never
    expect(wiring(graph([node(30, MIC, "Audio/Sink"), ...devices().slice(1), ...recorderNode()]), "opencode-voice-rec-1-1", MIC, SINK)).toHaveProperty("never")
  })
  test("after linking: the first channel is the microphone alone, the others the monitor alone, nothing else", () => {
    const wired = [...devices(), ...recorderNode(), link(500, [30, 300], [40, 400]), link(501, [31, 310], [40, 401]), link(502, [31, 311], [40, 402])]
    expect(miswired(graph(wired), "opencode-voice-rec-1-1", MIC, SINK)).toBeUndefined()
    expect(miswired(graph(wired.slice(0, -1)), "opencode-voice-rec-1-1", MIC, SINK)).toContain("reference")
    expect(miswired(graph(wired.filter((o) => o.id !== 500)), "opencode-voice-rec-1-1", MIC, SINK)).toContain("first channel")
    expect(miswired(graph([...wired.filter((o) => o.id !== 500), link(500, [31, 310], [40, 400])]), "opencode-voice-rec-1-1", MIC, SINK)).toContain("first channel")       // a monitor as the microphone
    expect(miswired(graph([...wired, link(503, [33, 330], [40, 400])]), "opencode-voice-rec-1-1", MIC, SINK)).toContain("first channel")                                    // another source as well
    expect(miswired(graph([...wired.filter((o) => o.id !== 501), link(501, [33, 330], [40, 401])]), "opencode-voice-rec-1-1", MIC, SINK)).toContain("reference")
  })
})

describe("what is held of an unverified recorder, and where it begins after something was thrown away", () => {
  // a stream whose every byte says where it is: byte n of sample s of channel c is recognisable
  const bytes = (count: number, from = 0) => Uint8Array.from({ length: count }, (_, n) => (from + n) % 251)
  const joined = (pieces: Uint8Array[]) => Buffer.concat(pieces)
  test("nothing thrown away: all of it, in order", () => {
    const held = new Held()
    expect(held.push(bytes(8))).toBeUndefined()
    expect(held.push(bytes(1000, 8))).toBeUndefined()
    expect(joined(held.release()).equals(Buffer.from(bytes(1008)))).toBe(true)
    expect(held.dropped).toBe(0)
    expect(Buffer.from(held.push(bytes(7, 1008))!).equals(Buffer.from(bytes(7, 1008)))).toBe(true)      // afterwards: passed on as it comes
  })
  test("8 bytes, then the links are asked for: the 8 go, and the 4 that finish their sample; the rest begins at byte 12", () => {
    const held = new Held()
    held.push(bytes(8))
    held.linking()
    held.push(bytes(3, 8))                                               // (not even the rest of that sample in one piece)
    held.push(bytes(600, 11))
    expect(held.dropped).toBe(12)
    expect(joined(held.release()).equals(Buffer.from(bytes(599, 12)))).toBe(true)
  })
  test("the links asked for at a sample's end: nothing more goes", () => {
    const held = new Held()
    held.push(bytes(12))
    held.linking()
    held.push(bytes(600, 12))
    expect(held.dropped).toBe(12)
    expect(joined(held.release()).equals(Buffer.from(bytes(600, 12)))).toBe(true)
  })
  test("verified before the sample is finished: its last bytes are cut out of what is passed on", () => {
    const held = new Held()
    held.push(bytes(8))
    held.linking()
    expect(held.release()).toEqual([])
    expect(Buffer.from(held.push(bytes(100, 8))!).equals(Buffer.from(bytes(96, 12)))).toBe(true)
    expect(held.dropped).toBe(12)
  })
  test("more than is kept, in pieces of 1000 bytes: the oldest pieces go, and up to the next sample's first byte", () => {
    const held = new Held(3000)
    for (let n = 0; n < 7; n++) held.push(bytes(1000, n * 1000))        // 7000 bytes; 3000 are kept at most
    const kept = joined(held.release())
    expect(held.dropped % 6).toBe(0)
    expect(held.dropped).toBe(4002)                                      // four pieces, and the two bytes up to sample 667
    expect(kept.equals(Buffer.from(bytes(7000 - 4002, 4002)))).toBe(true)
    expect(kept.length).toBeLessThanOrEqual(3000)
  })
  test("thrown away twice (beyond the most, then for the links): still whole samples", () => {
    const held = new Held(3000)
    for (let n = 0; n < 5; n++) held.push(bytes(1000, n * 1000))
    held.linking()
    held.push(bytes(1000, 5000))
    expect(held.dropped).toBe(5004)
    expect(joined(held.release()).equals(Buffer.from(bytes(996, 5004)))).toBe(true)
  })
})

describe("a recording through the plugin's own canceller (fakes; no sound device)", () => {
  test("the recorder is linked to the checked microphone and the output's monitor, and what the plugin gets is the microphone without the playback", async () => {
    const s = stage("whole")
    s.start()
    expect(await until(() => s.got.frames.length >= 45 && s.links().length >= 3)).toBe(true)      // (the fake recorder gives its samples whether linked or not)
    expect(s.targets().length).toBe(1)
    expect(s.targets()[0]).toMatch(/^opencode-voice-rec-\d+-\d+$/)
    expect(s.links()).toEqual(["300>400", "310>401", "311>402"])
    await Bun.sleep(150)                                                  // the check after linking has run: nothing to say
    expect(s.capture.cancelled).toBe(true)
    expect(s.capture.source?.name).toBe(MIC)
    expect(s.got.notes).toEqual([])
    expect(s.got.opened).toBe(1)
    expect(liveRecorders()).toBe(1)
    expect(liveHelpers()).toBe(0)                                         // no helper process: the recorder is the only child
    // nothing was passed on before the graph showed the recorder wired as checked; what was held meanwhile came then
    expect(s.got.linksAtFirstFrame).toEqual(["300>400", "310>401", "311>402"])
    expect(s.capture.wiring?.releasedMs).toBeGreaterThan(0)
    expect(s.capture.wiring?.droppedMs).toBe(0)
    // one channel, 20 ms frames, exactly what the canceller makes of the three
    const want = expected()
    expect(Buffer.concat(s.got.frames.slice(0, 45)).equals(want.subarray(0, 45 * 640))).toBe(true)
    // … in which the playback alone (the first 0.3 s) is all but gone
    const level = (bytes: Uint8Array) => { const x = new Int16Array(bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength)); let sum = 0; for (const v of x) sum += Math.abs(v); return sum / x.length }
    expect(level(Buffer.concat(s.got.frames.slice(2, 14)))).toBeLessThan(level(bytesOf(heard.subarray(640, 4480))) / 20)
    const pid = s.pid()
    s.capture.stop()
    expect(s.got.end).toEqual({ why: "stopped" })
    expect(await until(() => !alive(pid))).toBe(true)
    expect(liveRecorders()).toBe(0)
    expect(await until(() => s.links().length === 0)).toBe(true)        // its node and links are gone with it
  })
  for (const [name, options, word] of [
    ["no-output", { sinkKind: "Audio/Source" }, "no output to take the reference from"],
    ["link-fails", { linker: ["--fail", "failed to link ports: Operation not permitted"] }, "could not be linked: failed to link ports: Operation not permitted"],
    ["monitor-as-microphone", { linker: ["--instead", "310"] }, "first channel is not the microphone alone"],
    ["another-source-too", { linker: ["--extra", "330"] }, "first channel is not the microphone alone"],
    ["never-in-the-graph", { inGraph: false, aec: { patience: 250 } }, "not in the graph yet"],
    ["no-monitor", { graph: devices().filter((o) => ![310, 311].includes(o.id)) }, "the output has no monitor"],
  ] as const) {
    test(`it cannot be wired as checked (${name}): one line for the log, and the recording runs on the microphone as it is`, async () => {
      const s = stage(`fallback-${name}`, options as any)
      s.start()
      expect(await until(() => s.targets()[s.targets().length - 1] === MIC && s.got.frames.length >= 60)).toBe(true)
      expect(s.got.notes.length).toBe(1)
      expect(s.got.notes[0].event).toBe("aec-unavailable")
      expect(String(s.got.notes[0].detail)).toContain(word)
      // not one frame of the recorder that was not wired as checked reached the plugin: every frame is the plain recorder's
      expect(s.got.framesAtNote).toBe(0)
      expect(s.capture.wiring).toBeUndefined()
      expect(Buffer.concat(s.got.frames.slice(0, 50)).equals(Buffer.from(bytesOf(heard)))).toBe(true)
      expect(s.capture.cancelled).toBe(false)
      expect(s.got.end).toBeUndefined()
      expect(liveRecorders()).toBe(1)                                     // the three-channel recorder is gone
      // the last frames are the microphone itself, one channel
      const tail = Buffer.concat(s.got.frames.slice(-10))
      expect(bytesOf(heard).length).toBeGreaterThan(0)
      expect(tail.length).toBe(6400)
      s.capture.stop()
      expect(await until(() => !alive(s.pid()))).toBe(true)
      expect(liveRecorders()).toBe(0)
    })
  }
  test("what the recorder gave before this plugin's links were asked for came through none of them: it is thrown away, the rest is whole", async () => {
    const s = stage("before", { recorder: ["--before-ms", "60"] })
    s.start()
    expect(await until(() => s.got.frames.length >= 45)).toBe(true)
    expect(s.capture.wiring?.droppedMs).toBe(60)
    expect(Buffer.concat(s.got.frames.slice(0, 45)).equals(expected().subarray(0, 45 * 640))).toBe(true)
    s.capture.stop()
    expect(await until(() => !alive(s.pid()))).toBe(true)
  })
  test("the pipe cut a sample in two before the links were asked for (8 bytes, then the rest): what is thrown away ends at a sample's end, and the first channel is still the microphone", async () => {
    // Without that, the fresh canceller read the rest two bytes off: the left monitor as the microphone, for the whole recording
    const s = stage("split", { recorder: ["--split-bytes", "8"] })
    s.start()
    expect(await until(() => s.got.frames.length >= 40)).toBe(true)
    expect(s.capture.wiring?.droppedBytes).toBe(12)                       // the 8 bytes, and the 4 that finish the second sample
    const three = stream()
    const want = Buffer.from(new Canceller().push(three.subarray(12)))
    expect(Buffer.concat(s.got.frames.slice(0, 40)).equals(want.subarray(0, 40 * 640))).toBe(true)
    s.capture.stop()
    expect(await until(() => !alive(s.pid()))).toBe(true)
  })
  test("more was held than is kept, and the pipe's pieces do not end at samples' ends: the oldest goes, up to a sample's end, and the first channel is still the microphone", async () => {
    // the check after linking takes 0.7 s here; meanwhile the recorder gives 14 s of sound in pieces of 1000 bytes
    const s = stage("overflow", { recorder: ["--loop", "--chunk-bytes", "1000"] })
    const slow = ["sh", "-c", `if grep -q '"input-port-id": 402' "$0"; then sleep 0.7; fi; cat "$0"`, s.files.graph]
    const capture = new Capture({ probe: ["cat", s.files.mic], aec: { dump: slow, link: [LINK, s.files.graph], sink: ["cat", s.files.sink], patience: 3000 }, patience: 6000,
      recorder: [RECORDER, micClip, "--speed", "20", "--pid-file", s.files.pid, "--target", "{target}", "--three", refClip, "--graph", s.files.graph, "--loop", "--chunk-bytes", "1000"] })
    const frames: Uint8Array[] = []
    capture.start(KEY, { frame: (frame) => frames.push(frame), end() {} })
    expect(await until(() => frames.length >= 150, 8000)).toBe(true)
    const dropped = capture.wiring!.droppedBytes
    expect(dropped).toBeGreaterThan(0)                                    // more than three seconds came: the oldest went
    expect(dropped % 6).toBe(0)
    expect(capture.wiring!.releasedMs).toBeLessThanOrEqual(3000)
    const one = stream(), many = Buffer.concat(Array.from({ length: Math.ceil((dropped + 150 * 1920 + 6 * 512) / one.length) + 1 }, () => one))
    const want = Buffer.from(new Canceller().push(many.subarray(dropped)))
    expect(Buffer.concat(frames.slice(0, 150)).equals(want.subarray(0, 150 * 640))).toBe(true)
    capture.stop()
    expect(await until(() => !alive(s.pid()))).toBe(true)
  })
  test("a recorder that something is already linked to is not used", async () => {
    const s = stage("taken", { graph: [...devices(), ...recorderNode("someone-else"), link(600, [33, 330], [40, 400])], inGraph: false, aec: { patience: 300 } })
    // (the recorder's own node never comes; the graph holds another node under its id with a link: wiring() itself is asked)
    const graph = readGraph(readFileSync(s.files.graph, "utf8"))!
    expect(wiring(graph, "someone-else", MIC, SINK)).toEqual({ never: "something is already linked to the recorder" })
  })
  test("stopped while it is being wired: nothing more happens", async () => {
    const s = stage("early", { inGraph: false, aec: { patience: 2000 } })
    s.start()
    expect(await until(() => s.pid() > 0)).toBe(true)
    const pid = s.pid()
    s.capture.stop()
    expect(await until(() => !alive(pid))).toBe(true)
    await Bun.sleep(400)
    expect(s.targets().length).toBe(1)
    expect(s.got.notes).toEqual([])
    expect(liveRecorders()).toBe(0)
  })
  test("the microphone unplugged under the recording: its channel gives zeros, the graph says it is gone, the recording ends as with a recorder that ended", async () => {
    const s = stage("unplugged", { recorder: ["--speed", "2"] })           // (the later --speed counts: half a second of sound, then zeros)
    s.start()
    expect(await until(() => s.links().length >= 3)).toBe(true)
    await Bun.sleep(200)                                                  // the check after linking has seen it whole
    expect(s.got.end).toBeUndefined()
    const objects = JSON.parse(readFileSync(s.files.graph, "utf8")) as any[]
    writeFileSync(s.files.graph, JSON.stringify(objects.filter((o) => o.id !== 30 && o.info?.props?.["node.id"] !== 30 && o.info?.["output-node-id"] !== 30)))
    expect(await until(() => s.got.end !== undefined, 5000)).toBe(true)
    expect(s.got.end).toEqual({ why: "gone", detail: "the microphone is no longer connected to the recorder" })
    expect(s.got.notes).toEqual([])
    expect(await until(() => !alive(s.pid()))).toBe(true)
    expect(liveRecorders()).toBe(0)
  })
  test("a microphone that gives zeros and is still connected (muted): the recording goes on", async () => {
    const s = stage("muted", { recorder: ["--speed", "8"] })
    s.start()
    expect(await until(() => s.got.frames.length >= 250)).toBe(true)      // five seconds of it, four of them zeros
    expect(s.got.end).toBeUndefined()
    expect(s.got.notes).toEqual([])
    expect(s.capture.cancelled).toBe(true)
    s.capture.stop()
    expect(await until(() => !alive(s.pid()))).toBe(true)
  })
  test("aec false: the microphone as it is, as before 0.5.0", async () => {
    expect(recording({ aec: false }).aec).toBeUndefined()
    expect(recording({}).aec?.engine).toBeUndefined()                    // the default is the plugin's own canceller
    const s = stage("off", { aec: {} })
    const plain = new Capture({ probe: ["cat", s.files.mic], aec: false, recorder: [RECORDER, micClip, "--speed", "20", "--target", "{target}", "--target-file", s.files.targets] })
    const frames: Uint8Array[] = []
    plain.start(KEY, { frame: (frame) => frames.push(frame), end() {} })
    expect(await until(() => frames.length >= 50)).toBe(true)
    expect(s.targets()).toEqual([MIC])
    expect(Buffer.concat(frames.slice(0, 50)).equals(Buffer.from(bytesOf(heard)))).toBe(true)
    plain.stop()
  })
})

describe("in a voice input", () => {
  test("the words arrive, nothing is said or logged about the canceller", async () => {
    const daemon = await fake(["--no-cpu"])
    fakes.push(daemon)
    const speech = join(dir, "speech.wav")
    writeFileSync(speech, wav(joined(tone(300, undefined, -55), tone(5200, -22, -55, 3))))
    const s = stage("voice")
    const logged: Record<string, unknown>[] = [], typed: string[] = []
    const v = new Voice({ remote: daemon, capture: { probe: ["cat", s.files.mic], aec: { dump: ["cat", s.files.graph], link: [LINK, s.files.graph], sink: ["cat", s.files.sink] },
      recorder: [RECORDER, speech, "--speed", "20", "--target", "{target}", "--target-file", s.files.targets, "--three", refClip, "--graph", s.files.graph] } },
      { changed() {}, insert: (text) => { typed.push(text); return true }, log: (record) => logged.push(record) })
    v.start(KEY)
    expect(await until(() => typed.length >= 1)).toBe(true)
    expect(v.snapshot()).toMatchObject({ phase: "recording", live: true, message: undefined })
    v.stop()
    expect(await until(() => v.snapshot().phase === "idle")).toBe(true)
    expect(typed.join("").startsWith(SCRIPT[0])).toBe(true)
    expect(logged).toEqual([])
    expect(s.targets()[0]).toMatch(/^opencode-voice-rec-/)
    expect(liveRecorders()).toBe(0)
  })
})
