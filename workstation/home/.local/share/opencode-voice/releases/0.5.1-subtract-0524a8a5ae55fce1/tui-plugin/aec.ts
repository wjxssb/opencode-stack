// The sound graph's side of one recording's echo canceller: what the machine itself is playing (a video, music) is
// taken out of the microphone (2026-12-03, the user: "语音识别 要降噪，消除电脑自身播放的声音").
//
// Since 0.5.1 the canceller is the plugin's own (canceller.ts) and this file only wires its recorder (the last part
// of the file: wiring(), miswired(), link()): one recording node of three channels, the checked microphone into the
// first, the default sink's monitor into the other two, linked by `pw-link` port by port and checked in the graph
// afterwards. The links belong to that node: they are gone when the recorder is. Nothing is loaded anywhere, no
// default device changes, no other process runs.
//
// The rest of the file is 0.5.0's canceller, kept as the option aec { engine: "webrtc" }.
// It is PipeWire's own echo-cancel module with the WebRTC canceller, run as a client process of its own
// (`pipewire -c <opencode-voice-aec.conf with its blanks filled in>`) that lives exactly as long as the recorder: it is
// started right before it and ended with it, so "the microphone is open" still means "a child of this plugin is
// alive", and nothing of it is left in the user's sound setup between two recordings. It is never loaded into the
// user's PipeWire daemon and changes no default device.
//
// The rules it keeps:
//   - it records the microphone the plugin checked (capture.ts refusal(): never a monitor, never a sink), by name;
//   - its reference is the monitor of the default sink. The reference stays inside that process: this plugin never
//     reads it, nothing writes it to a file, nothing sends it anywhere;
//   - the recorder is started on its source only after the graph shows that the source is there, that its
//     microphone side is linked to the checked microphone and that its reference is linked to an output. Anything
//     else (the module is missing, no output device, the links did not come): one line in voice.log and the recording
//     runs on the microphone as it is, as before this release;
//   - no helper is left behind: it is in a process group of its own that is killed as a whole, and it ends by itself
//     when this process dies in any way (its standard input is a pipe from here: the end of that pipe is its end).
import { spawn, type ChildProcess } from "node:child_process"
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { fileURLToPath } from "node:url"

/** The canceller's source: what the recorder records. */
export const AEC_SOURCE = "opencode-voice-aec"
/** Its recording stream on the microphone. */
export const AEC_CAPTURE = "opencode-voice-aec-capture"
/** Its recording stream on the default sink's monitor: the reference. */
export const AEC_REFERENCE = "opencode-voice-aec-ref"
/** The configuration shipped with the plugin, beside this file; @CAPTURE@ and @NOISE@ are filled in per recording.
 * (Found the way the agent-screen plugin finds its launcher in the same host; a host that cannot say where this file
 * is leaves it empty, and the recording then runs without the canceller, with its line in the log.) */
export const AEC_TEMPLATE = (() => {
  try { return fileURLToPath(new URL("./opencode-voice-aec.conf", import.meta.url)) } catch { return "" }
})()

export type AecOptions = {
  /** Which canceller. "subtract" (the default since 0.5.1): the plugin's own (canceller.ts): the played signal is
   * subtracted from the microphone, the voice is left alone. "webrtc": PipeWire's echo-cancel module with the WebRTC
   * canceller, as 0.5.0 had it (it turns steady noise down too, and the voice with the playback while both sound). */
  engine?: "subtract" | "webrtc"
  /** "subtract": false leaves what the subtraction leaves (no second stage). */
  residue?: boolean
  /** "webrtc": false cancels the echo but leaves the noise suppression off. */
  noise?: boolean
  /** Milliseconds the canceller gets to appear in the graph with its links (default 1500). */
  patience?: number
  /** For tests: the helper instead of `pipewire -c`; the configuration file's path is appended. */
  command?: string[]
  /** For tests: the command that prints the graph instead of `pw-dump`. */
  dump?: string[]
  /** For tests: the command that links two ports (their ids are appended) instead of `pw-link`, and the one that
   * prints the default sink instead of `wpctl inspect @DEFAULT_AUDIO_SINK@`. */
  link?: string[]
  sink?: string[]
  /** For tests: another template, and where the filled-in configuration goes. */
  template?: string
  dir?: string
}

/** The plugin option `aec` (cli.json): on unless it is false; an object sets the details. */
export function aecOptions(given: unknown): AecOptions | undefined {
  if (given === false) return undefined
  if (!given || typeof given !== "object") return {}
  const from = given as Record<string, unknown>
  const list = (value: unknown) => (Array.isArray(value) && value.length && value.every((part) => typeof part === "string") ? (value as string[]) : undefined)
  return {
    engine: from.engine === "webrtc" ? "webrtc" : undefined,
    residue: from.residue === false ? false : undefined,
    link: list(from.link), sink: list(from.sink),
    noise: from.noise === false ? false : undefined,
    patience: typeof from.patience === "number" && from.patience > 0 ? from.patience : undefined,
    command: list(from.command), dump: list(from.dump),
    template: typeof from.template === "string" ? from.template : undefined,
    dir: typeof from.dir === "string" ? from.dir : undefined,
  }
}

/** The shipped configuration with its blanks filled in. The microphone's name goes into a quoted string of the
 * file: only names of the plain alphabet a PipeWire node has are taken (the same rule as capture.ts refusal()). */
export function aecConfig(template: string, microphone: string, noise = true): string {
  if (!/^[\w.:+-]+$/.test(microphone)) throw new Error("microphone name not usable in a configuration")
  if (/\.monitor$/i.test(microphone)) throw new Error("a monitor is not a microphone")
  if (!template.includes("@CAPTURE@") || !template.includes("@NOISE@")) throw new Error("configuration template without its blanks")
  return template.replaceAll("@CAPTURE@", microphone).replaceAll("@NOISE@", noise ? "true" : "false")
}

export type GraphNode = { id: number; name: string; kind: string; state: string }
export type GraphPort = { id: number; node: number; name: string; output: boolean; monitor: boolean }
export type Graph = { nodes: GraphNode[]; links: { from: number; to: number; fromPort?: number; toPort?: number }[]; ports: GraphPort[] }

/** PipeWire's graph out of `pw-dump`: the nodes with their names and classes, and which node feeds which. */
export function readGraph(text: string): Graph | undefined {
  let objects: unknown
  try { objects = JSON.parse(text) } catch { return undefined }
  if (!Array.isArray(objects)) return undefined
  const graph: Graph = { nodes: [], links: [], ports: [] }
  for (const object of objects) {
    const info = object?.info
    if (object?.type === "PipeWire:Interface:Node" && typeof object.id === "number") {
      graph.nodes.push({ id: object.id, name: String(info?.props?.["node.name"] ?? ""), kind: String(info?.props?.["media.class"] ?? ""), state: String(info?.state ?? "") })
    } else if (object?.type === "PipeWire:Interface:Link" && typeof info?.["output-node-id"] === "number" && typeof info?.["input-node-id"] === "number") {
      graph.links.push({ from: info["output-node-id"], to: info["input-node-id"], fromPort: info["output-port-id"], toPort: info["input-port-id"] })
    } else if (object?.type === "PipeWire:Interface:Port" && typeof object.id === "number" && typeof info?.props?.["node.id"] === "number") {
      const name = String(info.props["port.name"] ?? "")
      // A sink's monitor ports are named monitor_<channel>. (Not by the property port.monitor: a virtual source, which
      // is a microphone like any other, carries it on its capture ports; seen in the private graph.)
      graph.ports.push({ id: object.id, node: info.props["node.id"], name, output: info.direction === "output", monitor: /^monitor_/.test(name) })
    }
  }
  return graph
}

/** Why the canceller in this graph is not (yet) to be recorded from, or undefined when everything is in place: its
 * source is there and is a source, its microphone side is fed by the checked microphone and by nothing else, and its
 * reference is fed by an output. */
export function notReady(graph: Graph, microphone: string): string | undefined {
  const named = (name: string) => graph.nodes.find((node) => node.name === name)
  const feeding = (node: GraphNode) => graph.links.filter((link) => link.to === node.id).map((link) => graph.nodes.find((other) => other.id === link.from))
  const source = named(AEC_SOURCE), capture = named(AEC_CAPTURE), reference = named(AEC_REFERENCE)
  if (!source) return "no canceller source in the graph"
  if (!/^Audio\/Source(\/|$)/.test(source.kind) || /monitor/i.test(source.kind)) return `the canceller's source is ${source.kind || "of no class"}`
  if (!capture) return "no canceller stream on the microphone"
  const heard = feeding(capture)
  if (!heard.length) return "the canceller is not linked to the microphone"
  const other = heard.find((node) => !node || node.name !== microphone || /monitor/i.test(node.kind) || !/^Audio\/(Source|Duplex)(\/|$)/.test(node.kind))
  if (other !== undefined || heard.some((node) => !node)) return `the canceller records ${other?.name || "an unknown node"}, not the microphone`
  if (!reference) return "no canceller reference stream"
  const played = feeding(reference)
  if (!played.length) return NO_OUTPUT
  if (played.some((node) => !node || !/^Audio\/(Sink|Duplex)(\/|$)/.test(node.kind))) return "the canceller's reference is not an output's monitor"
  return undefined
}

// ---- the subtracting canceller's recorder: ONE recording node with three channels, linked by hand --------------
//
// The microphone and the default sink's monitor arrive in the same node, in the same graph cycle: sample-aligned,
// which is what subtracting needs. The node is the recorder itself (pw-record, started without a target so that the
// session manager links nothing by itself); it is gone with the recorder, and so are its links. Nothing else is
// made in the graph: no source, no sink, no module, no default changes.

/** The recorder's three channels, by their ports' names: the microphone, the reference left and right. */
export const REC_PORTS = ["input_AUX0", "input_AUX1", "input_AUX2"]

export type Wiring = { pairs: [number, number][] } | { wait: string } | { never: string }

/** Which ports to link for the recorder node `recorder`: the checked microphone's first channel into the first
 * channel, the sink's monitor (left and right, or its one channel twice) into the other two. `wait`: not all there
 * yet. `never`: this graph cannot give it (the microphone has no port, the sink no monitor). */
export function wiring(graph: Graph, recorder: string, microphone: string, sink: string): Wiring {
  const node = (name: string) => graph.nodes.find((entry) => entry.name === name)
  const rec = node(recorder), mic = node(microphone), out = node(sink)
  if (!rec) return { wait: "the recorder is not in the graph yet" }
  const inputs = REC_PORTS.map((name) => graph.ports.find((port) => port.node === rec.id && !port.output && port.name === name))
  if (inputs.some((port) => !port)) return { wait: "the recorder's channels are not in the graph yet" }
  if (graph.links.some((entry) => entry.to === rec.id)) return { never: "something is already linked to the recorder" }
  if (!mic || !/^Audio\/(Source|Duplex)(\/|$)/.test(mic.kind) || /monitor/i.test(mic.kind)) return { never: "the microphone is not in the graph" }
  if (!out || !/^Audio\/(Sink|Duplex)(\/|$)/.test(out.kind)) return { never: "the output is not in the graph" }
  const heard = graph.ports.filter((port) => port.node === mic.id && port.output && !port.monitor)
  const voice = heard.find((port) => /_(FL|MONO)$/.test(port.name)) ?? heard[0]
  if (!voice) return { never: "the microphone has no channel to record" }
  const played = graph.ports.filter((port) => port.node === out.id && port.output && port.monitor)
  const left = played.find((port) => /_(FL|MONO)$/.test(port.name)) ?? played[0]
  const right = played.find((port) => /_FR$/.test(port.name)) ?? played.find((port) => port !== left) ?? left
  if (!left || !right) return { never: "the output has no monitor" }
  return { pairs: [[voice.id, inputs[0]!.id], [left.id, inputs[1]!.id], [right.id, inputs[2]!.id]] }
}

/** Why the recorder node is not wired as it must be, or undefined when it is: its first channel is fed by the
 * checked microphone and nothing else, its other two by the sink's monitor and nothing else. */
export function miswired(graph: Graph, recorder: string, microphone: string, sink: string): string | undefined {
  const node = (name: string) => graph.nodes.find((entry) => entry.name === name)
  const rec = node(recorder), mic = node(microphone), out = node(sink)
  if (!rec || !mic || !out) return "the recorder, the microphone or the output is not in the graph"
  const port = (id: number | undefined) => graph.ports.find((entry) => entry.id === id)
  const into = (name: string) => graph.links.filter((link) => link.to === rec.id && port(link.toPort)?.name === name)
  const voice = into(REC_PORTS[0])
  if (voice.length !== 1 || voice[0].from !== mic.id || port(voice[0].fromPort)?.monitor) return "the recorder's first channel is not the microphone alone"
  for (const name of REC_PORTS.slice(1)) {
    const reference = into(name)
    if (reference.length !== 1 || reference[0].from !== out.id || !port(reference[0].fromPort)?.monitor) return "the recorder's reference is not the output's monitor alone"
  }
  if (graph.links.some((link) => link.to === rec.id && link.from !== mic.id && link.from !== out.id)) return "something else is linked to the recorder"
  return undefined
}

/** Links pairs of ports (by id), one after the other. Resolves with what went wrong, or undefined. */
/** Whether the recorder's first channel is (still) fed by the microphone. */
export function fed(graph: Graph, recorder: string, microphone: string): boolean {
  const rec = graph.nodes.find((entry) => entry.name === recorder), mic = graph.nodes.find((entry) => entry.name === microphone)
  if (!rec || !mic) return false
  return graph.links.some((entry) => entry.to === rec.id && entry.from === mic.id && graph.ports.find((port) => port.id === entry.toPort)?.name === REC_PORTS[0])
}

export function link(pairs: [number, number][], command?: string[], env?: Record<string, string | undefined>): Promise<string | undefined> {
  const one = ([from, to]: [number, number]) => new Promise<string | undefined>((resolve) => {
    const whole = [...(command ?? ["pw-link"]), String(from), String(to)]
    let child: ChildProcess
    try {
      child = spawn(whole[0], whole.slice(1), { stdio: ["ignore", "ignore", "pipe"], env: { ...process.env, ...env } as NodeJS.ProcessEnv })
    } catch (error) { resolve(`${whole[0]}: ${(error as Error).message}`); return }
    let said = ""
    const timer = setTimeout(() => { try { child.kill("SIGKILL") } catch {}; resolve(`${whole[0]}: no answer`) }, 1500)
    child.stderr?.on("data", (chunk: Buffer) => { if (said.length < 500) said += chunk.toString("utf8") })
    child.once("error", (error) => { clearTimeout(timer); resolve(`${whole[0]}: ${error.message}`) })
    child.once("close", (code) => { clearTimeout(timer); resolve(code === 0 ? undefined : (said.trim().split("\n")[0] || `${whole[0]} exit ${code}`).slice(0, 160)) })
  })
  return pairs.reduce((before, pair) => before.then((failed) => failed ?? one(pair)), Promise.resolve<string | undefined>(undefined))
}

/** Whether the canceller's three nodes are all running: sound flows through it. A reference that does not run (its
 * output could not be started) leaves the canceller giving silence instead of the microphone. */
export function flowing(graph: Graph): boolean {
  return [AEC_SOURCE, AEC_CAPTURE, AEC_REFERENCE].every((name) => graph.nodes.some((node) => node.name === name && node.state === "running"))
}

const NO_OUTPUT = "the canceller's reference is linked to no output"
/** Milliseconds a reference may stay without an output once everything else is in place. */
const NO_OUTPUT_AFTER = 400

/** A failure no waiting will mend: the canceller records something that is not the checked microphone. */
export const hopeless = (reason: string | undefined) => Boolean(reason && /^the canceller records /.test(reason))

// The helper under a small shell: the helper itself gets no standard input; the shell's standard input is the pipe
// from this process, and when that pipe ends (stop, or this process gone in any way, even killed) the helper is
// ended. The helper's own end is the shell's end. Everything is in one process group.
// (A background command of a shell gets /dev/null as its standard input: the pipe is kept as descriptor 3 for the
// watcher, and closed for the helper.)
const UNDER = `exec 3<&0
"$@" </dev/null 3<&- &
child=$!
( read -r _ <&3; kill -TERM "$child" 2>/dev/null; sleep 0.4; kill -KILL "$child" 2>/dev/null ) >/dev/null 2>&1 &
watch=$!
trap 'kill -TERM "$child" 2>/dev/null' TERM INT HUP
wait "$child"; code=$?
if [ "$code" -gt 128 ] && kill -0 "$child" 2>/dev/null; then wait "$child"; code=$?; fi
kill "$watch" 2>/dev/null
exit "$code"`

const live = new Set<Helper>()
let exitHook = false
/** Every canceller this process started that is still alive. */
export const liveHelpers = () => live.size

let serial = 0
const firstLine = (text: string) => text.split("\n").map((line) => line.trim()).filter((line) => line && !/mod\.rt|rtkit|realtime/i.test(line))[0]?.slice(0, 160)

export type Ready = { ready: true } | { ready: false; detail: string }

/** One canceller: started, watched until its source can be recorded from, and ended. */
export class Helper {
  private child?: ChildProcess
  private file?: string
  private dir?: string
  private over = false
  private said = ""
  /** The helper ended by itself (not by stop()): what it said last. */
  onExit?: (detail: string) => void

  constructor(private options: AecOptions, private microphone: string, private env?: Record<string, string | undefined>) {}

  get alive() { return Boolean(this.child) && !this.over }
  /** The helper's process id (the shell above it), for tests. */
  get pid() { return this.child?.pid }

  /** Starts the helper and resolves once the graph shows its source ready to record from, or says why it is not. */
  start(): Promise<Ready> {
    return new Promise((resolve) => {
      let settled = false
      const settle = (state: Ready) => { if (!settled) { settled = true; resolve(state) } }
      let config: string
      try {
        config = aecConfig(readFileSync(this.options.template ?? AEC_TEMPLATE, "utf8"), this.microphone, this.options.noise !== false)
        const base = this.options.dir ?? (process.env.XDG_RUNTIME_DIR ? join(process.env.XDG_RUNTIME_DIR, "opencode-voice") : undefined)
        if (base) { mkdirSync(base, { recursive: true, mode: 0o700 }); this.file = join(base, `aec-${process.pid}-${++serial}.conf`) }
        else { this.dir = mkdtempSync(join(tmpdir(), "opencode-voice-")); this.file = join(this.dir, "aec.conf") }
        writeFileSync(this.file, config, { mode: 0o600 })
      } catch (error) {
        this.clean()
        settle({ ready: false, detail: `configuration: ${(error as Error).message}` })
        return
      }
      const command = [...(this.options.command ?? ["pipewire", "-c"]), this.file!]
      let child: ChildProcess
      try {
        child = spawn("/bin/sh", ["-c", UNDER, "opencode-voice-aec", ...command], { stdio: ["pipe", "ignore", "pipe"], detached: true,
          env: { ...process.env, ...this.env } as NodeJS.ProcessEnv })
      } catch (error) {
        this.clean()
        settle({ ready: false, detail: `canceller not started: ${(error as Error).message}` })
        return
      }
      this.child = child
      live.add(this)
      if (!exitHook) { exitHook = true; process.on("exit", () => { for (const helper of live) helper.kill("SIGKILL") }) }
      child.stdin?.on("error", () => {})
      child.stderr?.on("data", (chunk: Buffer) => { if (this.said.length < 4000) this.said += chunk.toString("utf8") })
      const ended = (detail: string) => {
        const byItself = !this.over
        this.over = true
        live.delete(this)
        this.clean()
        settle({ ready: false, detail })
        if (byItself) this.onExit?.(detail)
      }
      child.once("error", (error: NodeJS.ErrnoException) => ended(`canceller not started: ${error.message}`))
      child.once("close", (code, signal) => ended(firstLine(this.said) ?? `canceller ended (${signal ?? code})`))
      // The graph is asked until the source is there with its links; asking opens nothing
      const until = Date.now() + (this.options.patience ?? 1500)
      let why = "the canceller did not appear in the graph"
      // The session manager links the microphone side and the reference in one go: a reference still without an
      // output a moment after the microphone side is linked means there is no output (not waited out in full)
      let lone = 0
      const look = () => {
        if (settled || this.over) return
        graphNow(this.options.dump, this.env).then((graph) => {
          if (settled || this.over) return
          const reason = graph ? notReady(graph, this.microphone) : "the graph could not be read"
          if (!reason) { settle({ ready: true }); return }
          why = reason
          if (reason === NO_OUTPUT) lone ||= Date.now()
          else lone = 0
          if (hopeless(reason) || Date.now() >= until || (lone && Date.now() - lone >= NO_OUTPUT_AFTER)) { settle({ ready: false, detail: reason }); return }
          setTimeout(look, 40)
        })
      }
      setTimeout(look, 30)
      const late = setTimeout(() => settle({ ready: false, detail: why }), (this.options.patience ?? 1500) + 2500)
      late.unref?.()
    })
  }

  /** Ends the helper: its pipe is closed, its group is told to end and, a moment later, killed. */
  stop(): void {
    if (this.over) return
    this.over = true
    live.delete(this)
    const child = this.child
    if (!child) { this.clean(); return }
    try { child.stdin?.end() } catch {}
    this.kill("SIGTERM")
    const hard = setTimeout(() => this.kill("SIGKILL"), 400)
    hard.unref?.()
    child.once("close", () => clearTimeout(hard))
    this.clean()
  }

  /** A signal to the helper's whole process group (the shell, the helper, the watcher), and to the shell itself. */
  kill(signal: NodeJS.Signals): void {
    const child = this.child
    if (!child?.pid) return
    try { process.kill(-child.pid, signal) } catch {}
    if (child.exitCode === null && child.signalCode === null) { try { child.kill(signal) } catch {} }
  }

  private clean() {
    try { if (this.file) rmSync(this.file, { force: true }) } catch {}
    try { if (this.dir) rmSync(this.dir, { recursive: true, force: true }) } catch {}
    this.file = this.dir = undefined
  }
}

/** The graph as it is now, or undefined when it cannot be read. */
export function graphNow(dump?: string[], env?: Record<string, string | undefined>): Promise<Graph | undefined> {
  const command = dump ?? ["pw-dump"]
  return new Promise((resolve) => {
    let child: ChildProcess
    try {
      child = spawn(command[0], command.slice(1), { stdio: ["ignore", "pipe", "ignore"], env: { ...process.env, ...env } as NodeJS.ProcessEnv })
    } catch { resolve(undefined); return }
    let out = ""
    const timer = setTimeout(() => { try { child.kill("SIGKILL") } catch {}; resolve(undefined) }, 1500)
    child.stdout?.on("data", (chunk: Buffer) => { if (out.length < 8_000_000) out += chunk.toString("utf8") })
    child.once("error", () => { clearTimeout(timer); resolve(undefined) })
    child.once("close", (code) => { clearTimeout(timer); resolve(code === 0 ? readGraph(out) : undefined) })
  })
}
