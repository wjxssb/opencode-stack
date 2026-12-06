// Native OpenCode sidebar for the current Kernel ownership tree. Global discovery is explicit.
import { createEffect, createMemo, createSignal, For, onCleanup, Show, untrack } from "solid-js"
import { CliRenderEvents, type ScrollBoxRenderable } from "@opentui/core"
import { useRenderer, useTerminalDimensions } from "@opentui/solid"
import { KernelClient, paths } from "./kernel-client.js"
import { admitRoots, age, agentItem, backgroundDelegations, columns, createSidebarReader, duration, finishedAgent, FINISHED_SHOW_MS, fit, fitSegments, fitStatus, fitTitle, foldRows, listed, orderItems, outputLine, previewItems, rate, rowLayout, rowTitle, sameRow, screenText, scriptLines, sessionOf, sessionOptions, shellItem, shellLabel, sidebarModel, since, span, stateOf, statusMark, statusTone, waitDependencies, workOptions, workSummary, type AgentView, type LiveItem, type RootAdmission, type Segment, type ShellReadingView, type ShellRecord, type SidebarActor, type SidebarRead, type SidebarRow, type SidebarSync } from "./sidebar.ts"

// Theme token compatibility across OpenCode 2.0.22.
const themeToken = (group: any, name: "base" | "muted") => group?.[name] ?? group?.[name === "base" ? "default" : "subdued"]
// The sidebar's hover language, as the host's own sections speak it (packages/tui/src/ui/hover.ts): a row that answers
// a click gets a band one step lighter under it, and its quiet text reads in the base color.
const hoverBand = (theme: any, on: boolean) => on ? theme.background?.raised?.high : undefined
const hoverText = (theme: any, on: boolean) => themeToken(theme.text, on ? "base" : "muted")
type Ctx = any
const ROWS = 8
const HISTORY_ROWS = 5
const tone = (theme: any, a: SidebarActor) => {
  if (a.phase !== "ACTIVE" || a.health === "SUSPECTED_STALL" || (a.stopped && a.terminal?.outcome === "failed")) return themeToken(theme.text.feedback.error, "base")
  // Stopped by the user is what the user asked for, not something to notice.
  if (a.stopped && a.terminal?.outcome === "interrupted" && a.terminal.reason === "user") return themeToken(theme.text, "muted")
  if (a.stopped) return themeToken(theme.text.feedback.warning, "base")
  if (["waiting", "timer", "user wait"].includes(stateOf(a))) return themeToken(theme.text.feedback.warning, "base")
  if (a.observed === "busy") return themeToken(theme.text.feedback.info, "base")
  return themeToken(theme.text, "muted")
}

/** The native busy spinner: session tabs and the prompt draw these frames at 80 ms. */
const SPINNER = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
/** How often the sidebar reads the current session's live work, only while it has any. */
const LIVE_POLL_MS = 2_000
const TAIL_BYTES = 4_096
/** After a failed read, ask again this much later; what was last read stays on screen meanwhile. */
const LIVE_RETRY_MS = 5_000
/** A session that stopped earlier stops calling attention to itself after this long. */
const STOPPED_NOTICE_MS = 5 * 60_000
/** A pause shorter than this does not change the layout: the header would flip back and forth with every hiccup. */
const HOST_PAUSE_LAYOUT_MS = 10_000
/** `tool xxxxxx 12m`: below this a row's tool name gives way entirely. */
const MIN_TOOL_CELLS = 14

type Loc = { directory: string }
const unwrap = (response: any) => response?.data ?? response
const locationOf = (ctx: Ctx, sessionID: string): Loc | undefined => {
  const location = ctx.data?.session?.get?.(sessionID)?.location ?? ctx.location
  return typeof location?.directory === "string" ? { directory: location.directory } : undefined
}
/** The host's running shells in a Location (its store holds only running ones). */
const hostShells = (ctx: Ctx, location: Loc | undefined): any[] => {
  try {
    const list = ctx.data?.shell?.list?.(location)
    return Array.isArray(list) ? list.filter((s: any) => typeof s?.id === "string" && s.status === "running") : []
  } catch {
    return []
  }
}
const shellRecord = (s: any): ShellRecord & { file?: string } => ({
  id: s.id, command: String(s.command ?? ""), started: Number(s.time?.started) || Date.now(),
  ...(typeof s.pid === "number" ? { pid: s.pid } : {}), ...(typeof s.status === "string" ? { status: s.status } : {}),
  ...(typeof s.exit === "number" ? { exit: s.exit } : {}), ...(typeof s.signal === "string" ? { signal: s.signal } : {}),
  ...(typeof s.time?.completed === "number" ? { completed: s.time.completed } : {}), ...(typeof s.file === "string" ? { file: s.file } : {}),
})

/** Readings from the host's Kernel driver (see OpenCodeDriver.liveWork); undefined when it has none to give. */
async function readLive(ctx: Ctx, location: Loc, sessionID: string, shells: readonly ShellRecord[]) {
  if (typeof ctx.client?.rpc?.call !== "function") return undefined
  const claims = shells.filter((s) => s.pid).map((s) => ({ id: s.id, pid: s.pid!, started: s.started }))
  const response = await ctx.client.rpc.call({ rpcID: "codewhale-kernel", method: "liveWork", input: { sessionID, shells: claims }, location },
    { signal: AbortSignal.timeout(5_000) })
  const output = response?.output ?? response
  return Array.isArray(output?.shells) && Array.isArray(output?.agents) ? output as { shells: ShellReadingView[]; agents: AgentView[] } : undefined
}

/** The newest `bytes` of a shell's output. `known` is the size seen last time: one read while it still reaches the end. */
async function readTail(ctx: Ctx, id: string, location: Loc, bytes: number, known?: number) {
  const api = ctx.client?.shell
  if (typeof api?.output !== "function") return undefined
  const size = known ?? Number(unwrap(await api.output({ id, location, cursor: Number.MAX_SAFE_INTEGER })).size)
  let from = Math.max(0, size - bytes)
  let page = unwrap(await api.output({ id, location, cursor: from, limit: bytes * 2 }))
  if (page.cursor < page.size) page = unwrap(await api.output({ id, location, cursor: from = Math.max(0, page.size - bytes), limit: bytes }))
  return { text: String(page.output ?? ""), size: Number(page.size), from }
}

interface LiveState {
  sessionID: string
  readings: Record<string, ShellReadingView>
  /** undefined until the host answers; then its delegated sessions. */
  agents?: AgentView[]
  tails: Record<string, { line: string; size: number }>
  /** When this sidebar first saw each shell: how long a never-active one has been quiet. */
  watched: Record<string, number>
  /** Shells seen running, to notice when the host stops listing one. */
  known: Record<string, ShellRecord>
  finishedShells: Record<string, ShellRecord>
  finishedAgents: Record<string, { item: LiveItem; endedAt: number }>
  /**
   * Shells the client still lists as running whose host record says they ended (asked every SETTLED_CHECK_MS): the
   * command is over though no "exited" reached the client, and its call may still be waiting.
   */
  settled: Record<string, ShellRecord>
  /** When each listed shell's host record was last asked for. */
  asked: Record<string, number>
}
const emptyLive = (sessionID: string): LiveState =>
  ({ sessionID, readings: {}, tails: {}, watched: {}, known: {}, finishedShells: {}, finishedAgents: {}, settled: {}, asked: {} })
/** How often a shell listed as running is checked against the host's own record of it. */
const SETTLED_CHECK_MS = 10_000

const clock = (ms: number) => new Date(ms).toLocaleTimeString("en-GB", { hour12: false })
const homeRelative = (path: string) => (process.env.HOME && path.startsWith(`${process.env.HOME}/`) ? `~${path.slice(process.env.HOME.length)}` : path)

function shellStatusText(shell: ShellRecord, now: number): { text: string; tone: "info" | "success" | "warning" | "error" } {
  if (!shell.status || shell.status === "running") return { text: `Running · ${duration(now - shell.started)}`, tone: "info" }
  const ran = shell.completed ? ` · ran ${duration(shell.completed - shell.started)}` : ""
  if (shell.status === "timeout") return { text: `Timed out${ran}`, tone: "warning" }
  if (shell.status === "killed" || shell.signal) return { text: `Stopped${shell.signal ? ` · ${shell.signal}` : ""}${ran}`, tone: "warning" }
  if (shell.exit === 0) return { text: `Completed${ran}`, tone: "success" }
  return { text: `${shell.exit === undefined ? "Ended" : `Exited · code ${shell.exit}`}${ran}`, tone: "error" }
}

/** Whether a session's own shell call for this command is still waiting: the turn has not been given its result. */
function callOpenFor(ctx: Ctx, sessionID: string, shell: { id: string; command: string }) {
  for (const message of ctx.data?.session?.message?.list?.(sessionID) ?? [])
    for (const part of (message as any)?.content ?? []) {
      if (part?.type !== "tool" || (part.state?.status !== "running" && part.state?.status !== "pending")) continue
      // A plugin tool's call names its shell as it runs; the shell tool's own call is known by the command it was given
      if (part.state?.metadata?.shellID === shell.id || (/^(shell|bash)$/.test(String(part.name)) && part.state?.input?.command === shell.command)) return true
    }
  return false
}

/** An output file as a person reads it: its name whole, the folders before it shortened from the middle. */
function shortPath(path: string, room: number) {
  const shown = homeRelative(path)
  if (columns(shown) <= room) return shown
  const at = shown.lastIndexOf("/")
  const name = shown.slice(at + 1), folders = shown.slice(0, at).split("/")
  // Long folder names are ids: their first eight characters place them
  const brief = folders.map((part) => (part.length > 12 ? `${part.slice(0, 8)}…` : part)).join("/")
  if (columns(`${brief}/${name}`) <= room) return `${brief}/${name}`
  return columns(name) + 2 <= room ? `…/${name}` : fit(name, room)
}

const bytesText = (n: number) => n >= 1 << 20 ? `${(n / (1 << 20)).toFixed(1)} MB` : n >= 1 << 10 ? `${Math.round(n / (1 << 10))} KB` : `${n} bytes`

/**
 * A shell up close: what it is, how it stands, its newest output, and a way to stop it.
 *
 * 2026-11-10 (the user: "右边这个ui点开很丑，然后也不能手动关闭运行的"): a 44-line script was titled by its second line with its
 * first three repeated below; the dialog said "Timed out" while the sidebar said "running 2h" for a call that never
 * returned; the output path was cut in the middle; the output box kept its full height over three lines; and nothing
 * here could stop anything. Stopping asks first, every time, and never happens by itself.
 */
export function JobDialog(props: { ctx: Ctx; sessionID: string; location: Loc; shell: ShellRecord & { file?: string } }) {
  const surface = props.ctx.theme?.surface?.("dialog") ?? props.ctx.theme
  const dimensions = useTerminalDimensions()
  const [info, setInfo] = createSignal(props.shell)
  const [reading, setReading] = createSignal<ShellReadingView>()
  const [output, setOutput] = createSignal<string>()
  const [bytes, setBytes] = createSignal<number>()
  const [now, setNow] = createSignal(Date.now())
  const [whole, setWhole] = createSignal(false)
  // Stopping: asked for, confirmed, done. `gone` is set once the host no longer holds the command.
  const [asking, setAsking] = createSignal<"stop" | "interrupt">()
  const [stopping, setStopping] = createSignal(false)
  const [stopped, setStopped] = createSignal<{ at: number; how: "stop" | "interrupt"; ended?: boolean }>()
  const [failure, setFailure] = createSignal<string>()
  const [gone, setGone] = createSignal(false)
  const opened = Date.now()
  let scroll: ScrollBoxRenderable | undefined
  props.ctx.ui.dialog.set?.({ size: "large", centered: true })
  createEffect(() => {
    let disposed = false
    let timer: ReturnType<typeof setTimeout> | undefined
    let size: number | undefined
    const load = async () => {
      if (untrack(gone)) return
      const before = untrack(info)
      if (!before.status || before.status === "running") {
        const fresh = await Promise.resolve(props.ctx.client?.shell?.get?.({ id: props.shell.id, location: props.location })).then(unwrap).catch(() => undefined)
        if (!disposed && fresh?.id) setInfo((current) => ({ ...current, ...shellRecord(fresh) }))
      }
      const current = untrack(info)
      if (!current.status || current.status === "running") {
        const live = await readLive(props.ctx, props.location, props.sessionID, [current]).catch(() => undefined)
        const mine = live?.shells.find((s) => s.id === props.shell.id)
        if (!disposed && mine) setReading(mine)
      }
      const tail = await readTail(props.ctx, props.shell.id, props.location, 16_384, size).catch(() => undefined)
      if (disposed || !tail) return
      size = tail.size
      setBytes(tail.size)
      const text = screenText(tail.text)
      // A read that starts mid-file starts mid-line: drop the partial first line.
      setOutput(tail.from > 0 ? text.slice(text.indexOf("\n") + 1) : text)
    }
    const loop = () => void load().finally(() => {
      if (disposed) return
      setNow(Date.now())
      timer = setTimeout(loop, 1_000)
    })
    loop()
    onCleanup(() => { disposed = true; if (timer) clearTimeout(timer) })
  })
  const running = () => !gone() && (!info().status || info().status === "running")
  // Whether this Core can stop a command and keep it (POST /api/shell/:id/stop, Core 5.53)
  const keeps = () => typeof props.ctx.client?.shell?.stop === "function"
  // The session's call for this command, still waiting for it
  const callOpen = () => callOpenFor(props.ctx, props.sessionID, info())
  // Ended, and the call that started it was never given its result: the session waits for nothing
  const orphaned = () => !running() && callOpen()
  const stoppable = () => !stopping() && (running() || orphaned())
  const stop = async () => {
    const how = asking()
    setAsking(undefined)
    if (!how || stopping()) return
    setStopping(true)
    setFailure(undefined)
    const ended = !running()
    try {
      if (how === "stop" && keeps() && !ended) {
        // Core 5.53 and later: stopped on the user's behalf, its record and output kept, and the waiting call told the
        // user stopped it
        const stopped = unwrap(await props.ctx.client.shell.stop({ id: props.shell.id, location: props.location }))
        if (stopped?.id) setInfo((current) => ({ ...current, ...shellRecord(stopped) }))
      } else if (how === "stop") {
        // An older Core, or a command that already ended under a call that still waits: the host's "terminate and
        // remove" kills it and what it started, ends the waiting call, and deletes the record and its output file
        await props.ctx.client.shell.remove({ id: props.shell.id, location: props.location })
        setGone(true)
      } else await props.ctx.client.session.interrupt({ sessionID: props.sessionID })
      setStopped({ at: Date.now(), how, ended })
    } catch (error) {
      setFailure(`Could not ${how === "stop" ? "stop it" : "interrupt the turn"}: ${String((error as any)?.message ?? error).slice(0, 120)}`)
    } finally {
      setStopping(false)
    }
  }
  props.ctx.keymap?.layer?.(() => ({
    mode: "modal",
    commands: [
      { bind: "up", title: "Scroll output up", group: "Kernel", run: () => scroll?.scrollBy(-1) },
      { bind: "down", title: "Scroll output down", group: "Kernel", run: () => scroll?.scrollBy(1) },
      { bind: "end", title: "Follow output", group: "Kernel", run: () => scroll?.scrollTo(Infinity) },
      { bind: "c", title: "Show the whole command", group: "Kernel", run: () => setWhole((value) => !value) },
      // Asking is one key and stopping another: s never stops anything by itself.
      { bind: "s", title: "Stop this command", group: "Kernel", enabled: () => stoppable() && !asking(), run: () => setAsking(orphaned() && gone() ? "interrupt" : "stop") },
      { bind: "i", title: "Interrupt the session's turn", group: "Kernel", enabled: () => !stopping() && !asking() && gone() && callOpen(), run: () => setAsking("interrupt") },
      { bind: "return", title: "Confirm", group: "Kernel", enabled: () => asking() !== undefined, run: () => void stop() },
      { bind: "escape", title: "Back to session", group: "Kernel", run: () => (asking() ? setAsking(undefined) : props.ctx.ui.dialog.clear()) },
    ],
  }))
  const toneOf = (tone: string) => tone === "muted" ? themeToken(surface.text, "muted")
    : themeToken(surface.text.feedback?.[tone] ?? surface.text, "base")
  const status = () => {
    const done = stopped()
    if (done?.how === "stop") return { text: `${done.ended ? "Released" : "Stopped"} by you · ${clock(done.at)}`, tone: "warning" as const }
    return shellStatusText(info(), now())
  }
  const activity = (): Segment[] => {
    const r = reading()
    if (!running()) return []
    if (!r || r.state === "unverified") return [{ text: "no process reading on this host", tone: "muted" }]
    if (now() - r.sampledAt > 10_000) return [{ text: "activity unavailable", tone: "muted" }]
    if (r.state === "gone") return [{ text: "process has exited", tone: "muted" }]
    if (r.cpu === undefined) return [{ text: "measuring…", tone: "muted" }]
    const quietFor = now() - (r.activeAt ?? opened)
    return [
      { text: `cpu ${r.cpu}%`, tone: "muted" },
      ...(r.io ? [{ text: `io ${rate(r.io)}`, tone: "muted" as const }] : []),
      { text: `${r.processes ?? 1} process${r.processes === 1 ? "" : "es"}`, tone: "muted" },
      quietFor < 8_000 ? { text: "active now", tone: "info" } : { text: `quiet ${duration(quietFor)}`, tone: "warning" },
    ]
  }
  // How long it has run is in the status above; this says when.
  const started = () => {
    const s = info()
    return s.completed ? `${clock(s.started)} → ${clock(s.completed)}` : clock(s.started)
  }
  const inner = () => Math.max(20, Math.min(dimensions().width, 116) - 12)
  const steps = () => scriptLines(info().command)
  // The title names the command; what the title left out is one line away (c), not printed under it again
  const title = () => shellLabel(info().command)
  const more = () => {
    // Counted as the conversation counts them ("set -u … 44 lines"), blank lines included
    const lines = info().command.replace(/\n+$/, "").split("\n").length
    if (lines > 1) return `script · ${lines} lines`
    return info().command.trim() === title() ? undefined : fit(info().command.trim(), inner() - 14)
  }
  // The command's end and the session's wait are two facts; when they disagree both are said, with what to do
  const notice = (): { text: string; tone: "warning" | "error" | "muted" } | undefined => {
    if (failure()) return { text: failure()!, tone: "error" }
    const done = stopped()
    if (done?.how === "interrupt") return { text: `The session's turn was interrupted at ${clock(done.at)}. Its call no longer waits.`, tone: "muted" }
    if (gone() && callOpen()) return { text: `The command is gone, but the session's call is still waiting. i interrupts the session's turn (what Esc does there).`, tone: "warning" }
    if (done?.how === "stop") return { text: done.ended
      ? `The call was released: it was told the command was cancelled, and the session's turn goes on.`
      : gone()
        ? `The command and what it started were killed. The session's call was told it was cancelled, and its turn goes on.`
        : `The command and what it started were killed. The session was told you stopped it, and its turn goes on.`, tone: "muted" }
    if (orphaned()) {
      const since = info().completed ? ` ${duration(now() - info().completed!)} ago` : ""
      return { text: `The command ended${since}, but the session is still waiting for this call: its result never reached the turn. Stop releases the call.`, tone: "warning" }
    }
    return undefined
  }
  // Without the newline a command's last line ends in: it is not a row of its own
  const text = () => output() === undefined ? "Loading output…" : output()!.replace(/\n+$/, "") || "No output yet. Output a command redirects to files is not shown here."
  // The output box is as tall as what it holds, up to the room the screen leaves: three lines are not shown in fourteen
  const outputRows = () => {
    const most = Math.max(4, Math.floor(dimensions().height * 0.5) - (whole() ? Math.min(12, steps().length) : 0) - 6)
    const needed = text().split("\n").reduce((rows, line) => rows + Math.max(1, Math.ceil(columns(line) / inner())), 0)
    return Math.max(3, Math.min(most, needed))
  }
  const Fact = (fact: { label: string; children: any }) => (
    <box flexDirection="row" minWidth={0}>
      <text fg={themeToken(surface.text, "muted")} width={10} flexShrink={0}>{fact.label}</text>
      <text fg={themeToken(surface.text, "base")} wrapMode="none" truncate flexGrow={1} minWidth={0}>{fact.children}</text>
    </box>
  )
  const Key = (hint: { name: string; keys: string; run?: () => void; tone?: string }) => (
    <text fg={hint.tone ? toneOf(hint.tone) : themeToken(surface.text, "base")} flexShrink={0} onMouseUp={() => hint.run?.()}>
      {hint.name}<span style={{ fg: themeToken(surface.text, "muted") }}>{` ${hint.keys}`}</span>
    </text>
  )
  return (
    <box paddingLeft={3} paddingRight={3} paddingBottom={1} gap={1}>
      <box>
        <box flexDirection="row" gap={2}>
          <text fg={themeToken(surface.text, "base")} wrapMode="none" truncate flexGrow={1} minWidth={0}><b>{title()}</b></text>
          <text fg={toneOf(status().tone)} flexShrink={0}>{status().text}</text>
        </box>
        <Show when={more()}>
          {(line) => <text fg={themeToken(surface.text, "muted")} wrapMode="none" truncate onMouseUp={() => setWhole((value) => !value)}>{`${line()}${steps().length > 1 ? whole() ? " · c hides it" : " · c shows it" : ""}`}</text>}
        </Show>
      </box>
      <Show when={whole() && steps().length > 1}>
        <scrollbox height={Math.min(12, info().command.split("\n").length)} scrollbarOptions={{ visible: false }}>
          <text fg={themeToken(surface.text, "muted")} wrapMode="none">{info().command.replace(/\n+$/, "")}</text>
        </scrollbox>
      </Show>
      <Show when={notice()}>
        {(line) => <text fg={toneOf(line().tone)} wrapMode="word">{line().text}</text>}
      </Show>
      <box>
        <Fact label="started">{started()}</Fact>
        <Show when={activity().length > 0}>
          <Fact label="activity">
            <For each={activity()}>{(segment, index) => <>{index() ? <span style={{ fg: themeToken(surface.text, "muted") }}> · </span> : null}<span style={{ fg: toneOf(segment.tone) }}>{segment.text}</span></>}</For>
          </Fact>
        </Show>
        <Show when={running() ? reading()?.busiest : undefined}>
          {(busiest) => <Fact label="busiest">{`${busiest().command} · pid ${busiest().pid} · ${busiest().cpu}%`}</Fact>}
        </Show>
        <Show when={info().file}>
          {(file) => {
            // What follows the path on its row: its size, and that it went with the command
            const after = () => bytes() === undefined ? "" : ` · ${bytesText(bytes()!)}${gone() ? " · removed with the command" : ""}`
            return <Fact label="output">
              {shortPath(file(), inner() - 10 - columns(after()))}
              <span style={{ fg: themeToken(surface.text, "muted") }}>{after()}</span>
            </Fact>
          }}
        </Show>
      </box>
      <scrollbox ref={(value: ScrollBoxRenderable) => { scroll = value }} height={outputRows()}
        stickyScroll stickyStart="bottom" scrollbarOptions={{ visible: false }}>
        <text fg={themeToken(surface.text, output() ? "base" : "muted")} wrapMode="word">{text()}</text>
      </scrollbox>
      <Show when={asking()} fallback={
        <box flexDirection="row" gap={3}>
          <Key name="scroll" keys="↑/↓" />
          <Key name="follow" keys="end" run={() => scroll?.scrollTo(Infinity)} />
          <Show when={stoppable() && !(gone() && callOpen())}><Key name="stop" keys="s" tone="warning" run={() => setAsking("stop")} /></Show>
          <Show when={!stopping() && gone() && callOpen()}><Key name="interrupt turn" keys="i" tone="warning" run={() => setAsking("interrupt")} /></Show>
          <Show when={stopping()}><text fg={themeToken(surface.text, "muted")}>stopping…</text></Show>
          <box flexGrow={1} />
          <Key name="back" keys="esc" run={() => props.ctx.ui.dialog.clear()} />
        </box>
      }>
        {(what) => (
          <box>
            <text fg={toneOf("warning")} wrapMode="word">
              {what() === "interrupt"
                ? "Interrupt the session's turn? It ends where it is, as with Esc in that session; nothing else is undone."
                : running()
                  ? keeps()
                    ? "Stop this command? It and everything it started are killed now. Its output is kept, and the session is told you stopped it."
                    : "Stop this command? It and everything it started are killed now. Its output file is removed with it; what is shown here stays until you close this."
                  : "Release this call? The command has already ended; its record and output file are removed, and the session's call is told it was cancelled."}
            </text>
            <box flexDirection="row" gap={3}>
              <Key name={what() === "interrupt" ? "interrupt" : running() ? "stop it" : "release it"} keys="enter" tone="warning" run={() => void stop()} />
              <Key name="keep it" keys="esc" run={() => setAsking(undefined)} />
            </box>
          </box>
        )}
      </Show>
    </box>
  )
}

function goto(ctx: Ctx, a: SidebarActor) {
  const sid = sessionOf(a)
  if (!sid) return
  // OpenCode's route effect owns tab membership; tabs.open alone does not change the route.
  ctx.ui.router.navigate({ type: "session", sessionID: sid })
}

/** Use OpenCode's own picker with a stable snapshot while the dialog is open. */
async function search(ctx: Ctx, kernel: KernelState, sessionID?: string) {
  const model = sidebarModel(kernel.status(), sessionID)
  const tree = ctx.ui.dialog.supportsTree === true
  const selected = await ctx.ui.dialog.select({ title: "Kernel sessions", tree, options: sessionOptions(model, tree), current: model.self })
  const actor = selected ? model.byID.get(selected) : undefined
  if (actor && selected !== model.self) goto(ctx, actor)
}

/** Exported for the real OpenTUI renderer fixture; production uses the same component. */
export function View(props: { ctx: Ctx; sessionID: string; kernel: KernelState }) {
  const theme = props.ctx.theme
  type ViewState = { open: boolean; version?: number; branches: Record<string, boolean>; otherSessions?: boolean }
  const initial: ViewState = { open: true, version: 2, branches: {} }
  const saved = props.ctx.storage?.store?.("sidebar-view", { initial })
  const [local, setLocal] = createSignal<ViewState>(initial)
  const view = (): ViewState => saved ? saved[0] : local()
  const update = (mutation: (draft: ViewState) => void) => {
    if (saved) void saved[1](mutation).catch((error: unknown) => console.error("Failed to persist Kernel sidebar state", error))
    else setLocal((before) => { const next = { ...before, branches: { ...before.branches } }; mutation(next); return next })
  }
  const open = () => view().open
  const expanded = createMemo(() => new Map(Object.entries(view().version === 2 ? view().branches ?? {} : {}).filter(([key]) => key.startsWith(`${props.sessionID}/`)).map(([key, value]) => [key.slice(props.sessionID.length + 1), value])))
  const [width, setWidth] = createSignal(37)
  const [now, setNow] = createSignal(Date.now())
  const tick = setInterval(() => setNow(Date.now()), 1_000)
  createEffect(() => {
    if (props.kernel.status()) setNow(Date.now())
  })
  onCleanup(() => clearInterval(tick))
  // The model is the snapshot's: rows read the clock themselves, so the second tick does not rebuild it.
  const model = createMemo(() => sidebarModel(props.kernel.status(), props.sessionID))
  // When the snapshot arrived: a host's silence keeps growing between refreshes.
  const received = createMemo(() => (props.kernel.status(), Date.now()))
  const joined = createMemo(() => model().joined)
  const dependencies = createMemo(() => waitDependencies(props.kernel.status(), model().self, now()))
  const warned = new Set<string>()
  createEffect(() => {
    if (sync() !== "ready" || !props.kernel.online()) return
    for (const dependency of dependencies()) {
      if (!dependency.problem) continue
      const key = `${props.sessionID}:${dependency.wait}:${dependency.key}`
      if (warned.has(key)) continue
      warned.add(key)
      props.ctx.ui.toast?.show({ title: "Kernel wait", message: `${dependency.label}: ${dependency.state}${dependency.title ? ` · ${dependency.title}` : ""}`, variant: "warning", duration: 8000 })
    }
  })
  // A session with no lead has nobody the kernel can tell about its stall, and a foreground subagent call
  // cannot read a notice anyway: say it once per busy period to whoever looks at the session.
  const stallWarned = new Set<string>()
  createEffect(() => {
    if (sync() !== "ready" || !props.kernel.online()) return
    const self = model().byID.get(model().self)
    if (self?.health !== "SUSPECTED_STALL") return
    const key = `${props.sessionID}:${self.observedSince}`
    if (stallWarned.has(key)) return
    stallWarned.add(key)
    const past = (self.executions ?? []).map((wait) => wait.name)
    props.ctx.ui.toast?.show({ title: "Kernel", message: `${past.length ? `${past.join(", ")} is past its limit` : "No open tool, no model request"}${self.delegates?.length ? " in its subagent" : ""} and no progress for several minutes; it may be stuck. Interrupt it if it does not resume.`, variant: "warning", duration: 10000 })
  })
  const sync = () => props.kernel.sync?.() ?? (props.kernel.status() ? "ready" : "loading")
  const [joinState, setJoinState] = createSignal("idle")
  const [retry, setRetry] = createSignal(0)
  createEffect(() => {
    const sessionID = props.sessionID
    const online = props.kernel.online()
    const currentJoined = joined()
    const location = props.ctx.location
    retry()
    if (!online || currentJoined) { setJoinState("idle"); return }
    if (typeof props.ctx.client?.rpc?.call !== "function") return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | undefined
    let controller: AbortController | undefined
    let attempts = 0
    const join = async () => {
      attempts++
      setJoinState("pending")
      controller = new AbortController()
      const timeout = setTimeout(() => controller?.abort(), 5_000)
      let state = "failed"
      try {
        const response = await props.ctx.client.rpc.call({ rpcID: "codewhale-kernel", method: "joinSession", input: { sessionID }, location }, { signal: controller.signal })
        state = (response?.output ?? response)?.status ?? "failed"
      } catch {} finally { clearTimeout(timeout) }
      if (cancelled) return
      if (state === "joined") {
        await props.kernel.refresh?.()
        if (cancelled) return
        // The host's local identity is not proof that the daemon still lists it.
        // A lost lease or an older in-flight snapshot must remain recoverable.
        if (model().joined) { setJoinState("idle"); return }
      }
      if (state === "excluded" || state === "missing") setJoinState(state)
      else if (attempts < 3) timer = setTimeout(() => void join(), attempts * 1_000)
      else setJoinState("failed")
    }
    void join()
    onCleanup(() => { cancelled = true; if (timer) clearTimeout(timer); controller?.abort() })
  })
  const reconnect = () => { setRetry((value) => value + 1); void props.kernel.refresh?.() }
  const notice = () => {
    if (sync() === "error") return props.kernel.status() ? "Updates paused · retry" : width() < 32 ? "Unavailable · retry" : "Session list unavailable · retry"
    // A refresh keeps the list where it is; only a sidebar with nothing to show yet says it is loading.
    if (sync() === "loading" && !props.kernel.status()) return "Loading sessions…"
    if (model().joined) return model().ownershipCycle ? "Ownership cycle" : ""
    if (joinState() === "pending") return "Connecting this session…"
    if (joinState() === "excluded") return "Session not tracked"
    if (joinState() === "missing") return width() < 28 ? "Session unavailable" : "Session no longer available"
    return width() < 30 ? "Not connected · retry" : "Session not connected · retry"
  }
  const currentRows = createMemo(() => foldRows(model().shown, expanded()))
  // The Other-sessions fold is a habit about the sidebar, not about this session's tree: it is kept across
  // sessions (a restart opens a new one). The per-session branch below seeds it the first time after the change.
  const otherOpen = () => view().otherSessions ?? expanded().get("@other-sessions") ?? false
  // This session's own tree is always live. The other trees are listed as the roster settles: while a host
  // restates its sessions one by one, the list and its count stay as they were and then change once.
  const admitted = createMemo<RootAdmission | undefined>((previous) => admitRoots(previous, model().roots, props.kernel.settling?.() === true, now()))
  const otherRoots = createMemo(() => model().otherRoots.filter((id) => admitted()!.shown.has(id)), undefined,
    { equals: (a, b) => a.length === b.length && a.every((id, index) => id === b[index]) })
  const otherRows = createMemo(() => {
    if (!otherOpen()) return []
    const shown = new Set(otherRoots())
    return foldRows(model().allRows.filter((row) => shown.has(model().graph.rootOf(row.id))), expanded())
  })
  const toggle = (row: { id: string; expanded: boolean }) => update((draft) => {
    // The previous sidebar's expanded roots excluded history; reset that old meaning once.
    if (draft.version !== 2) { draft.branches = {}; draft.version = 2 }
    // Other sessions folds by habit, so the next session's sidebar opens as this one was left.
    if (row.id === "@other-sessions") {
      draft.otherSessions = !row.expanded
      return
    }
    (draft.branches ??= {})[`${props.sessionID}/${row.id}`] = !row.expanded
  })
  const approvals = createMemo(() => (props.kernel.status()?.approvals ?? []).filter((a: any) => a.deciders?.includes(model().self)))
  const accent = () => theme.text.formfield?.selected ?? themeToken(theme.text, "base")
  // The one row under the pointer, by key. A row leaving after its neighbour entered does not clear the neighbour.
  const [hover, setHover] = createSignal<string>()
  const pointer = (key: string) => ({
    onMouseOver: () => setHover(key),
    onMouseOut: () => setHover((current) => current === key ? undefined : current),
  })

  // ---------------------------------------------------------------------------
  // Live work: what runs for the current session outside its own turn — background shells (read from
  // their processes on the host) and delegated sessions (subagents, research, reviews) with what each
  // is doing. Read only while there is any; nothing here stops or retries work.
  // ---------------------------------------------------------------------------
  const liveLocation = createMemo(() => locationOf(props.ctx, props.sessionID))
  const shellsHere = createMemo(() => hostShells(props.ctx, liveLocation()))
  // The tool call that started each shell (its progress names the shell). While that call runs, the shell is a step of
  // the turn the conversation already shows: a foreground command, or a plugin's own process (visual_inspect runs one
  // per call; 2026-10-26 they filled Live work with `'/home/…/node' '…'` rows and result JSON).
  const shellCalls = createMemo(() => {
    const calls = new Map<string, { tool: string; running: boolean }>()
    for (const message of props.ctx.data?.session?.message?.list?.(props.sessionID) ?? [])
      for (const part of (message as any)?.content ?? [])
        if (part?.type === "tool" && typeof part.state?.metadata?.shellID === "string")
          calls.set(part.state.metadata.shellID, { tool: String(part.name ?? ""), running: part.state.status === "running" })
    return calls
  })
  const ownShells = createMemo(() => shellsHere().flatMap((s) => {
    const call = shellCalls().get(s.id)
    if (s.metadata?.sessionID !== props.sessionID || call?.running) return []
    // Started by another tool than the shell, it is named by that tool, not by its command line.
    return [{ ...shellRecord(s), ...(call && !/^(shell|bash)$/.test(call.tool) ? { tool: call.tool } : {}) }]
  }))
  const selfActor = createMemo(() => model().byID.get(model().self))
  const listedDelegations = createMemo(() => backgroundDelegations(selfActor()?.runtimeRef?.backgroundDelegations))
  const [liveState, setLiveState] = createSignal<LiveState>(emptyLive(props.sessionID))
  const liveCache = new Map<string, LiveState>()
  let liveRetryAt = 0
  createEffect(() => {
    const sessionID = props.sessionID
    const before = untrack(liveState)
    if (before.sessionID === sessionID) return
    liveRetryAt = 0
    liveCache.set(before.sessionID, before)
    if (liveCache.size > 32) liveCache.delete(liveCache.keys().next().value!)
    setLiveState(liveCache.get(sessionID) ?? emptyLive(sessionID))
  })
  const agentTitle = (a: AgentView) => a.title || props.ctx.data?.session?.get?.(a.session)?.title || ""
  const liveItems = createMemo((): LiveItem[] => {
    const state = liveState()
    if (state.sessionID !== props.sessionID) return []
    const t = now()
    const running = ownShells()
    const ids = new Set(running.map((s) => s.id))
    const shells = running.filter((s) => state.readings[s.id]?.state !== "gone").map((s) => {
      const ended = state.settled[s.id]
      if (!ended) return shellItem(s, state.readings[s.id], state.tails[s.id], t, state.watched[s.id])
      // The host says it ended; the list did not hear. It reads as it ended, and a call still waiting for it is said:
      // the dialog and this row tell the same story (2026-11-10: "Timed out" there, "running 2h" here).
      const item = shellItem({ ...s, ...ended }, undefined, state.tails[s.id], t)
      return callOpenFor(props.ctx, props.sessionID, s)
        ? { ...item, detail: [...item.detail.slice(0, 1), { text: "call still waiting", tone: "warning" as const }, ...item.detail.slice(1)] }
        : item
    })
    // Listed a moment ago, not yet read back as finished: it is exiting.
    const exiting = Object.values(state.known).filter((s) => !ids.has(s.id) && !state.finishedShells[s.id])
      .map((s) => shellItem(s, { id: s.id, state: "gone", sampledAt: t }, state.tails[s.id], t))
    const finished = Object.values(state.finishedShells).filter((s) => !ids.has(s.id) && t - (s.completed ?? t) < FINISHED_SHOW_MS)
      .map((s) => shellItem(s, undefined, state.tails[s.id], t))
    // Before the host answers, the Kernel snapshot still names the background delegations, and the client knows the
    // children running in the foreground.
    const listed = listedDelegations()
    const foreground = (props.ctx.data?.session?.list?.() ?? [])
      .filter((child: any) => child.parentID === props.sessionID && props.ctx.data?.session?.status?.(child.id) === "running"
        && !listed.some((d) => d.session === child.id))
      .map((child: any): AgentView => ({
        session: child.id, mode: "foreground", kind: /research/i.test(child.agent ?? "") ? "research" : "subagent",
        title: child.title ?? "", ...(child.agent ? { agent: child.agent } : {}), startedAt: child.time?.created ?? t, phase: "unknown", tools: 0,
      }))
    const agents: AgentView[] = state.agents ?? [...foreground, ...listed.map((d) => ({
      session: d.session, mode: "background", kind: d.agent === "reviewer" ? "review" : /research/i.test(d.agent ?? "") ? "research" : "subagent",
      title: d.title, ...(d.agent ? { agent: d.agent } : {}), startedAt: d.startedAt, ...(d.stalledSince ? { stalledSince: d.stalledSince } : {}),
      phase: "unknown", tools: 0,
    }))]
    const agentItems = agents.map((a) => agentItem(a, agentTitle(a), t))
    const present = new Set(agents.map((a) => a.session))
    const ended = Object.entries(state.finishedAgents).filter(([session, f]) => !present.has(session) && t - f.endedAt < FINISHED_SHOW_MS)
      .map(([, f]) => finishedAgent(f.item, f.endedAt))
    // Live work contains only current execution; outcomes remain in the conversation and job details.
    return orderItems([...shells, ...agentItems]).filter((item) => item.endedAt === undefined)
  })
  // Off unless `liveWork: true` (2026-11-19): Core's own "Running" section is the one list of running work (with
  // stop, and one row per subagent saying what it does), so this block is not drawn or polled. The server plugin's
  // options never reached this TUI half, so the configured `liveWork: false` had drawn both lists side by side.
  const liveWorkOn = props.ctx.options?.liveWork === true
  const liveWanted = createMemo(() => liveWorkOn && props.kernel.online() && open() &&
    (ownShells().length > 0 || listedDelegations().length > 0 || selfActor()?.observed === "busy" ||
      props.ctx.data?.session?.status?.(props.sessionID) === "running" || liveItems().length > 0))
  const pollLive = async (sessionID: string) => {
    const location = untrack(liveLocation)
    const before = untrack(liveState)
    if (!location || before.sessionID !== sessionID) return
    const shells = untrack(ownShells)
    const at = Date.now()
    const ended = await Promise.all(Object.values(before.known).filter((s) => !shells.some((x) => x.id === s.id)).map(async (s) => {
      const info = await Promise.resolve(props.ctx.client?.shell?.get?.({ id: s.id, location })).then(unwrap).catch(() => undefined)
      const tail = await readTail(props.ctx, s.id, location, TAIL_BYTES, before.tails[s.id]?.size).catch(() => undefined)
      return { record: info?.id ? { ...s, ...shellRecord(info) } : { ...s, status: "exited", completed: at }, tail }
    }))
    let live: Awaited<ReturnType<typeof readLive>>
    if (at >= liveRetryAt) {
      live = await readLive(props.ctx, location, sessionID, shells).catch(() => undefined)
      if (!live) liveRetryAt = at + LIVE_RETRY_MS
    }
    const tails = await Promise.all(shells.map(async (s) =>
      [s.id, await readTail(props.ctx, s.id, location, TAIL_BYTES, before.tails[s.id]?.size).catch(() => undefined)] as const))
    // The host's own record of each shell the client lists as running, asked now and then
    const due = shells.filter((s) => !before.settled[s.id] && at - (before.asked[s.id] ?? 0) >= SETTLED_CHECK_MS)
    const records = await Promise.all(due.map(async (s) =>
      [s.id, await Promise.resolve(props.ctx.client?.shell?.get?.({ id: s.id, location })).then(unwrap).catch(() => undefined)] as const))
    setLiveState((state) => {
      if (state.sessionID !== sessionID) return state
      const next: LiveState = { ...state, readings: live ? Object.fromEntries(live.shells.map((r) => [r.id, r])) : state.readings,
        tails: { ...state.tails }, watched: {}, known: {}, finishedShells: {}, finishedAgents: {}, settled: {}, asked: {} }
      for (const s of shells) {
        if (state.settled[s.id]) next.settled[s.id] = state.settled[s.id]!
        if (state.asked[s.id]) next.asked[s.id] = state.asked[s.id]!
      }
      for (const [id, info] of records) {
        next.asked[id] = at
        if (info?.id && typeof info.status === "string" && info.status !== "running") next.settled[id] = shellRecord(info)
      }
      const keep = (endedAt: number | undefined) => endedAt !== undefined && at - endedAt < FINISHED_SHOW_MS
      for (const [id, s] of Object.entries(state.finishedShells)) if (keep(s.completed)) next.finishedShells[id] = s
      for (const [id, f] of Object.entries(state.finishedAgents)) if (keep(f.endedAt)) next.finishedAgents[id] = f
      for (const s of shells) {
        next.known[s.id] = s
        next.watched[s.id] = state.watched[s.id] ?? at
      }
      for (const { record, tail } of ended) {
        next.finishedShells[record.id] = { ...record, completed: record.completed ?? at }
        if (tail) next.tails[record.id] = { line: outputLine(tail.text) || state.tails[record.id]?.line || "", size: tail.size }
      }
      for (const [id, tail] of tails) if (tail) next.tails[id] = { line: outputLine(tail.text) || state.tails[id]?.line || "", size: tail.size }
      for (const id of Object.keys(next.tails)) if (!next.known[id] && !next.finishedShells[id]) delete next.tails[id]
      if (live) {
        // A delegated session that left the host's list has ended: keep it briefly, as it was last seen.
        const present = new Set(live.agents.map((a) => a.session))
        for (const a of state.agents ?? []) if (!present.has(a.session) && !a.terminal) next.finishedAgents[a.session] = { item: agentItem(a, agentTitle(a), at), endedAt: at }
        next.agents = live.agents
      }
      return next
    })
  }
  createEffect(() => {
    const sessionID = props.sessionID
    // A shell appearing or ending is read at once, not at the next beat.
    ownShells().map((s) => s.id).join()
    if (!liveWanted()) return
    let stopped = false
    let timer: ReturnType<typeof setTimeout> | undefined
    const loop = () => void pollLive(sessionID).catch(() => {}).finally(() => {
      if (!stopped) timer = setTimeout(loop, LIVE_POLL_MS)
    })
    loop()
    onCleanup(() => { stopped = true; if (timer) clearTimeout(timer) })
  })
  const [frame, setFrame] = createSignal(0)
  createEffect(() => {
    if (!liveItems().some((item) => item.state === "active")) return
    const spin = setInterval(() => setFrame((value) => (value + 1) % SPINNER.length), 80)
    onCleanup(() => clearInterval(spin))
  })
  // A delegated session that is itself a row of the tree shows its live line there, not twice.
  const treeSessions = createMemo(() => new Set(currentRows().flatMap((row) => !row.current && row.actor && sessionOf(row.actor) ? [sessionOf(row.actor)!] : [])))
  const blockItems = createMemo(() => liveWorkOn ? liveItems().filter((item) => !item.session || !treeSessions().has(item.session)) : [])
  const blockShown = createMemo(() => previewItems(blockItems()))
  const blockKeys = createMemo(() => blockShown().map((item) => item.key), undefined, { equals: (a, b) => a.join("\n") === b.join("\n") })
  const liveByKey = createMemo(() => new Map(liveItems().map((item) => [item.key, item])))
  /** The header's count within the room "Live work" leaves: the least telling parts go first. */
  const summary = (indent: number) => {
    const parts = workSummary(blockItems())
    const room = width() - indent - (width() < 32 ? 4 : 9) - 1 - (scrollingOf() ? 1 : 0)
    while (parts.length > 1 && columns(parts.map((part) => part.text).join(" · ")) > room) parts.pop()
    return parts
  }
  /** More ongoing work or failures than the preview holds: a "View all" row. Plain endings are the header's count. */
  const blockMore = createMemo(() => blockItems().filter(listed).length > blockShown().length)
  const blockLines = createMemo(() => blockShown().reduce((n, item) => n + (item.detail.length ? 2 : 1), 0) + (blockMore() ? 1 : 0) + (blockItems().length ? 2 : 0))
  const liveOfRow = (row: SidebarRow) => {
    const session = row.actor && !row.current ? sessionOf(row.actor) : undefined
    return session ? liveItems().find((item) => item.session === session) : undefined
  }
  const segmentTone = (tone: string) => tone === "muted" ? themeToken(theme.text, "muted") : themeToken(theme.text.feedback?.[tone] ?? theme.text, "base")
  const liveGlyph = (item: LiveItem) => item.state === "active" ? SPINNER[frame() % SPINNER.length]! : statusMark(item)
  const liveTone = (item: LiveItem) => segmentTone(statusTone(item))
  const openLive = (item: LiveItem) => {
    if (item.session) {
      props.ctx.ui.router.navigate({ type: "session", sessionID: item.session })
      return
    }
    const state = untrack(liveState)
    const shell = item.shellID ? (ownShells().find((s) => s.id === item.shellID) ?? state.finishedShells[item.shellID] ?? state.known[item.shellID]) : undefined
    const location = liveLocation()
    if (!shell || !location || typeof props.ctx.ui.dialog?.show !== "function") return
    const sessionID = props.sessionID
    props.ctx.ui.dialog.show(() => <JobDialog ctx={props.ctx} sessionID={sessionID} location={location} shell={shell} />)
  }
  const openAllLive = async () => {
    const items = untrack(liveItems)
    const picked = await props.ctx.ui.dialog?.select?.({
      title: `Live work · ${items.length}`,
      placeholder: "Filter tasks, commands or output",
      options: workOptions(items, Date.now()),
    })
    const item = picked ? untrack(liveItems).find((i) => i.key === picked) : undefined
    if (item) openLive(item)
  }
  function WorkHeader(line: { indent: number; first?: boolean }) {
    return (
      <box marginTop={line.first ? 0 : 1} paddingLeft={line.indent} flexDirection="row" gap={1} minWidth={0} flexShrink={0}
        backgroundColor={hoverBand(theme, hover() === "work")} {...pointer("work")}
        onMouseUp={(event: any) => { event?.stopPropagation?.(); void openAllLive() }}>
        <text fg={hoverText(theme, hover() === "work")} wrapMode="none" truncate flexGrow={1} minWidth={0}>{width() < 32 ? "Work" : "Live work"}</text>
        <text fg={themeToken(theme.text, "muted")} flexShrink={0} wrapMode="none">
          <For each={summary(line.indent)}>{(part, index) => <>{index() ? " · " : ""}<span style={{ fg: segmentTone(part.tone) }}>{part.text}</span></>}</For>
        </text>
      </box>
    )
  }
  function LiveDetail(line: { item: LiveItem; indent: number }) {
    const segments = () => fitSegments(line.item.detail, width() - line.indent - (scrollingOf() ? 1 : 0))
    return (
      <box paddingLeft={line.indent} minWidth={0} flexShrink={0}>
        <text wrapMode="none" truncate fg={themeToken(theme.text, "muted")}>
          <For each={segments()}>{(segment, index) => <>{index() ? " · " : ""}<span style={{ fg: segmentTone(segment.tone === "success" ? "muted" : segment.tone) }}>{segment.text}</span></>}</For>
        </text>
      </box>
    )
  }
  // The current list's scroll state, for the detail lines' width (set by SessionRows).
  const [scrollingOf, setScrollingOf] = createSignal(false)
  createEffect(() => { if (lone()) setScrollingOf(false) })
  function LiveRow(line: { id: string; indent: number }) {
    const item = createMemo<LiveItem>((before) => liveByKey().get(line.id) ?? before!, liveByKey().get(line.id)!)
    const right = () => item().endedAt !== undefined ? span(item().endedAt! - item().startedAt) : span(now() - item().startedAt)
    return (
      <box minWidth={0} flexShrink={0} backgroundColor={hoverBand(theme, hover() === `live:${line.id}`)} {...pointer(`live:${line.id}`)}
        onMouseUp={(event: any) => { event?.stopPropagation?.(); openLive(item()) }}>
        <box flexDirection="row" minWidth={0}>
          <box width={line.indent} flexShrink={0} />
          <box width={2} flexShrink={0}><text fg={liveTone(item())}>{liveGlyph(item())}</text></box>
          <box flexDirection="row" gap={1} flexGrow={1} minWidth={0}>
            <text fg={themeToken(theme.text, item().endedAt === undefined || item().state === "failed" || hover() === `live:${line.id}` ? "base" : "muted")} wrapMode="none" truncate flexGrow={1} flexShrink={1} minWidth={0}>
              {fitTitle(item().title, Math.max(1, width() - line.indent - 3 - columns(right()) - (scrollingOf() ? 1 : 0)))}
            </text>
            <text fg={themeToken(theme.text, "muted")} wrapMode="none" flexShrink={0}>{right()}</text>
          </box>
        </box>
        <Show when={item().detail.length > 0}>
          <LiveDetail item={item()} indent={line.indent + 2} />
        </Show>
      </box>
    )
  }

  /** Background work of a session that is not open here: from the host's shell store and the Kernel snapshot. */
  const jobsOf = (a: SidebarActor) => {
    const session = sessionOf(a)
    if (!session) return undefined
    const shells = shellsHere().filter((s) => s.metadata?.sessionID === session)
    const delegations = backgroundDelegations(a.runtimeRef?.backgroundDelegations)
    const count = shells.length + delegations.length
    if (!count) return undefined
    const oldest = Math.min(...shells.map((s) => Number(s.time?.started) || Infinity), ...delegations.map((d) => d.startedAt))
    const agent = delegations[0]?.agent ?? ""
    const label = count > 1 ? `${count} jobs` : shells.length ? "shell" : agent === "reviewer" ? "review" : /research/i.test(agent) ? "research" : "subagent"
    return { label, since: Number.isFinite(oldest) ? oldest : now() }
  }
  /** An idle session still running background work says so instead of its idle age. */
  const rowJobs = (row: SidebarRow) => row.actor && !row.current && stateOf(row.actor) === "idle" ? jobsOf(row.actor) : undefined
  // Another session's stop is history: a word and an age, and no colour once it has been seen for a while.
  const faded = (row: SidebarRow) => Boolean(row.actor && !row.current && row.actor.stopped && row.actor.terminal?.outcome === "interrupted"
    && now() - since(row.actor) > STOPPED_NOTICE_MS)
  const rowState = (row: SidebarRow) => {
    const state = stateOf(row.actor!)
    return state === "interrupted" && !row.current ? "stopped" : state
  }
  const rowTone = (row: SidebarRow) => rowJobs(row) ? themeToken(theme.text.feedback.info, "base") : faded(row) ? themeToken(theme.text, "muted") : row.actor ? tone(theme, row.actor) : themeToken(theme.text, "muted")
  const rowStatus = (row: SidebarRow, room = Infinity) => {
    if (!row.actor) return ""
    const jobs = rowJobs(row)
    if (jobs) return `${jobs.label} ${age(now() - jobs.since)}`
    const state = rowState(row)
    const elapsed = age(now() - since(row.actor))
    return state === "idle" && !row.current ? elapsed : fitStatus(state, width() >= 28 || row.current ? elapsed : "", room)
  }
  const statusCells = (row: SidebarRow) => {
    if (!row.actor) return 0
    if (rowJobs(row)) return columns(rowStatus(row))
    const state = rowState(row)
    const elapsed = Math.max(4, columns(age(now() - since(row.actor))))
    // A running tool's name gives way (fitStatus) before the row's title does.
    const cells = columns(state) + (width() >= 28 || row.current ? 1 + elapsed : 0)
    return state === "idle" && !row.current ? elapsed : state.startsWith("tool ") && !row.current ? Math.min(cells, Math.max(MIN_TOOL_CELLS, Math.floor(width() / 2))) : cells
  }
  // The current session names what it is parked on, and for how long, in its own status line
  // — so delegated work never reads as plain idle and healthy progress is visible at a glance.
  const waitLine = createMemo(() => {
    // A background delegation listed as live work below is not repeated here.
    const deps = dependencies().filter((d) => !d.background || !liveItems().some((item) => item.session === d.background))
    if (deps.length === 0) return undefined
    const oldest = deps.reduce((a, b) => ((a.since ?? Infinity) <= (b.since ?? Infinity) ? a : b))
    const elapsed = oldest.since ? ` · ${age(now() - oldest.since)}` : ""
    const problem = deps.some((d) => d.problem)
    if (deps.length > 1) {
      const blocked = deps.filter((d) => d.problem).length
      return { text: `waiting on ${deps.length} tasks${blocked ? ` · ${blocked} blocked` : ""}${elapsed}`, problem }
    }
    const name = fit(oldest.title || oldest.label, Math.max(8, width() - 20))
    return { text: oldest.problem ? `${name} · ${oldest.problem}${elapsed}` : `waiting on ${name}${elapsed}`, problem }
  })
  // The current session alone in its tree: its row would repeat the sidebar's own title, so its state goes in the
  // header and its live work follows directly. A paused host or a wait keeps the row (each has one more thing to say),
  // as does a column too narrow for the whole state beside "Kernel" and "search".
  const lone = createMemo(() => {
    const rows = currentRows()
    if (rows.length !== 1 || !rows[0]!.current || rows[0]!.hasChildren || model().hostPausedMs > HOST_PAUSE_LAYOUT_MS || waitLine()) return undefined
    return columns(rowStatus(rows[0]!, width() - 18)) <= width() - 18 ? rows[0] : undefined
  })
  // A prompt typed again starts a session with the same title: "interrupted" beside it read as this session's state.
  const earlier = (row: SidebarRow) => {
    const title = props.ctx.data?.session?.get?.(props.sessionID)?.title
    return !row.current && Boolean(title) && rowTitle(row) === title
  }
  // Keep discovery independently scrollable so opening a large history never buries this task.
  function SessionRows(list: { rows: SidebarRow[]; limit: number; live?: boolean }) {
    const renderer = useRenderer()
    let scroll: ScrollBoxRenderable | undefined
    const byID = createMemo(() => new Map(list.rows.map((row) => [row.id, row])))
    // Keyed by id: a snapshot that leaves a row as it was neither moves nor redraws it.
    const rowIDs = createMemo(() => list.rows.map((row) => row.id), undefined, { equals: (a, b) => a.length === b.length && a.every((id, index) => id === b[index]) })
    const selected = createMemo(() => list.rows.find((row) => row.current)?.id)
    const height = createMemo(() => list.rows.reduce((n, row) => n + (row.current ? 2 + (list.live ? blockLines() : 0) : 1 + (list.live && liveOfRow(row)?.detail.length ? 1 : 0)), 0))
    const scrolling = createMemo(() => height() > list.limit)
    if (list.live) createEffect(() => setScrollingOf(scrolling()))
    createEffect(() => {
      const sessionID = props.sessionID
      const current = selected()
      // Reveal once after a route/selection change and layout, never on status ticks or manual scroll.
      const reveal = () => {
        if (!scroll || scroll.isDestroyed || sessionID !== props.sessionID) return
        if (current) scroll.scrollChildIntoView(`kernel-row:${current}`)
        else scroll.scrollTo(0)
      }
      renderer.once(CliRenderEvents.FRAME, reveal)
      renderer.requestRender()
      onCleanup(() => renderer.off(CliRenderEvents.FRAME, reveal))
    })
    return (
      <scrollbox
        ref={(value) => { scroll = value }}
        height={Math.min(height(), list.limit)}
        flexShrink={0}
        onMouseScroll={function (this: { scrollTop: number; scrollHeight: number; viewport: { height: number } }, event: any) {
          let direction = event.scroll?.direction
          if (event.modifiers.shift) direction = ({ up: "left", down: "right", right: "down", left: "up" } as Record<string, string>)[direction]
          const end = Math.max(0, this.scrollHeight - this.viewport.height)
          // Consume only while this list can move; at its edges the surrounding sidebar takes over.
          if (direction === "up" && this.scrollTop > 0 || direction === "down" && this.scrollTop < end) event.stopPropagation()
        }}
        horizontalScrollbarOptions={{ visible: false }}
        verticalScrollbarOptions={{ visible: scrolling(), trackOptions: { foregroundColor: themeToken(theme.scrollbar, "base") } }}
      >
        <For each={rowIDs()}>{(id: string) => {
          // An unchanged row (the same actor, see shareActors) is not laid out or fitted again by a new snapshot.
          const row = createMemo<SidebarRow>((before) => byID().get(id) ?? before!, byID().get(id)!, { equals: sameRow })
          const layout = createMemo(() => {
            const available = width() - (scrolling() ? 1 : 0)
            const base = rowLayout(row(), available, row().current || !row().actor ? 0
              : Math.max(stateOf(row().actor!) === "idle" ? 4 : 8, statusCells(row())))
            if (!row().current) return base
            // Deep selected rows must still show the state, even when the label no longer fits.
            const indent = Math.min(base.indent, Math.max(0, available - 2 - Math.max(12, statusCells(row()))))
            return { ...base, indent, titleWidth: Math.max(1, available - indent - 2) }
          }, undefined, { equals: (a, b) => a.indent === b.indent && a.statusWidth === b.statusWidth && a.titleWidth === b.titleWidth })
          const currentLabel = () => layout().titleWidth >= 10 + statusCells(row()) ? "Current · " : ""
          const navigate = () => { if (row().actor && !row().current) goto(props.ctx, row().actor!) }
          const live = () => list.live ? liveOfRow(row()) : undefined
          // A row answers the pointer when a click on it does something: it opens that session, or folds its children
          const lit = () => hover() === `row:${id}` && (row().hasChildren || Boolean(row().actor && !row().current))
          return (
            <box id={`kernel-row:${id}`} minWidth={0} flexShrink={0}>
              <box flexDirection="row" minWidth={0} backgroundColor={hoverBand(theme, lit())} {...pointer(`row:${id}`)}>
                <box width={layout().indent} flexShrink={0} />
                <box width={2} flexShrink={0} onMouseUp={(event: any) => {
                  event.stopPropagation()
                  if (row().hasChildren) toggle(row())
                  else navigate()
                }}>
                  <text fg={row().current ? accent() : row().hasChildren ? hoverText(theme, lit()) : live() ? liveTone(live()!) : row().actor ? rowTone(row()) : themeToken(theme.text, "muted")}>
                    {row().hasChildren ? row().expanded ? "▾" : "▸" : row().current ? "›" : live() ? liveGlyph(live()!) : row().actor && (stateOf(row().actor!) !== "idle" || rowJobs(row())) ? "•" : "·"}
                  </text>
                </box>
                <box flexDirection="row" gap={1} flexGrow={1} minWidth={0} onMouseUp={navigate}>
                  <text fg={row().current ? accent() : themeToken(theme.text, "base")} wrapMode="none" truncate flexGrow={1} flexShrink={1} minWidth={0}>
                    {fitTitle(`${rowTitle(row())}${earlier(row()) ? " · earlier" : ""}`, layout().titleWidth)}
                  </text>
                  <Show when={layout().statusWidth > 0}>
                    <text wrapMode="none" flexShrink={0} width={layout().statusWidth} fg={row().actor ? rowTone(row()) : themeToken(theme.text, "muted")}>
                      {fit(rowStatus(row(), layout().statusWidth), layout().statusWidth).padStart(layout().statusWidth)}
                    </text>
                  </Show>
                </box>
              </box>
              <Show when={row().current}>
                <box paddingLeft={layout().indent + 2} minWidth={0}>
                  <text fg={themeToken(theme.text, "muted")} wrapMode="none" truncate>
                    <Show when={waitLine()} fallback={<>{currentLabel()}<span style={{ fg: row().actor ? tone(theme, row().actor!) : themeToken(theme.text, "muted") }}>{rowStatus(row(), Math.max(0, layout().titleWidth - columns(currentLabel())))}</span></>}>
                      {(line) => <span style={{ fg: themeToken(theme.text.feedback.warning, "base") }}>{line().text}</span>}
                    </Show>
                  </text>
                </box>
                <Show when={list.live && blockItems().length > 0}>
                  <box minWidth={0} flexShrink={0}>
                    <WorkHeader indent={layout().indent + 2} />
                    <For each={blockKeys()}>{(id: string) => <LiveRow id={id} indent={layout().indent + 2} />}</For>
                    <Show when={blockMore()}>
                      <box paddingLeft={layout().indent + 4} minWidth={0} flexShrink={0} backgroundColor={hoverBand(theme, hover() === "more")} {...pointer("more")}
                        onMouseUp={(event: any) => { event?.stopPropagation?.(); void openAllLive() }}>
                        <text fg={hoverText(theme, hover() === "more")} wrapMode="none" truncate>{`View all ${blockItems().length} →`}</text>
                      </box>
                    </Show>
                  </box>
                </Show>
              </Show>
              <Show when={live()?.detail.length ? live() : undefined}>
                {(item) => <LiveDetail item={item()} indent={layout().indent + 2} />}
              </Show>
            </box>
          )
        }}</For>
      </scrollbox>
    )
  }

  return (
    <box minWidth={0} onSizeChange={function (this: { width: number }) { setWidth(this.width) }}>
      <box flexDirection="row" gap={1} backgroundColor={hoverBand(theme, hover() === "kernel")}>
        <box flexDirection="row" gap={1} flexGrow={1} minWidth={0} {...pointer("kernel")} onMouseUp={() => update((draft) => { draft.open = !draft.open })}>
          {/* Fold marks read quieter than the titles they belong to, as in the sidebar's other sections. */}
          <text fg={hoverText(theme, hover() === "kernel")} flexShrink={0}>{open() ? "▾" : "▸"}</text>
          <text fg={themeToken(theme.text, "base")} wrapMode="none" truncate flexGrow={1} minWidth={0}>
            <b>Kernel</b>
            <Show when={props.kernel.online()} fallback={<span style={{ fg: themeToken(theme.text.feedback.error, "base") }}> offline</span>}>
              <Show when={model().joined}>
                {/* A paused host is one fact about the process running this tree, said once. */}
                <Show when={model().hostPausedMs > 0} fallback={
                  <Show when={lone()} fallback={
                    <Show when={model().busy > 0 && width() >= 28}>
                      <span style={{ fg: themeToken(theme.text.feedback.info, "base") }}>{` · ${model().busy} busy`}</span>
                    </Show>
                  }>
                    {(row) => <span style={{ fg: row().actor ? tone(theme, row().actor!) : themeToken(theme.text, "muted") }}>{` · ${rowStatus(row(), width() - 18)}`}</span>}
                  </Show>
                }>
                  <span style={{ fg: themeToken(theme.text.feedback.warning, "base") }}>{` · ${width() >= 28 ? "host paused" : "paused"} ${age(model().hostPausedMs + Math.max(0, now() - received()))}`}</span>
                </Show>
              </Show>
            </Show>
          </text>
        </box>
        <Show when={props.kernel.online() && props.kernel.status()}>
          <box flexShrink={0} {...pointer("search")} onMouseUp={() => void search(props.ctx, props.kernel, props.sessionID)}>
            <text fg={hoverText(theme, hover() === "search")}>search</text>
          </box>
        </Show>
      </box>
      <Show when={open() && props.kernel.online() && (approvals().length > 0 || notice() || (currentRows().length > 0 && !lone()) ||
        blockItems().length > 0 || otherRoots().length > 0)}>
        <box marginTop={1} minWidth={0}>
        <Show when={approvals().length > 0}>
          <text fg={themeToken(theme.text.feedback.warning, "base")} wrapMode="none" truncate>
            <b>{`! ${approvals().length} approval${approvals().length === 1 ? "" : "s"} for you`}</b>
          </text>
          <For each={approvals()}>{(a: any) => (
            <text fg={themeToken(theme.text, "base")} wrapMode="none" truncate>{`  ${a.id} ${fit(a.summary, Math.max(1, width() - a.id.length - 3))}`}</text>
          )}</For>
        </Show>
        <Show when={notice()}>
          <box onMouseUp={() => { if (notice().includes("retry")) reconnect() }}>
            <text fg={themeToken(sync() === "error" || joinState() === "failed" ? theme.text.feedback.warning : theme.text, sync() === "error" || joinState() === "failed" ? "base" : "muted")} wrapMode="none" truncate>
              {notice()}
            </text>
          </box>
        </Show>
        <Show when={currentRows().length > 0 && !lone()}>
          <SessionRows rows={currentRows()} limit={ROWS + blockLines()} live />
        </Show>
        {/* A lone session, or one outside the Kernel tree (not tracked, not joined yet), still shows its live work. */}
        <Show when={(currentRows().length === 0 || lone()) && blockItems().length > 0}>
          <box minWidth={0} flexShrink={0}>
            <WorkHeader indent={0} first={approvals().length === 0 && !notice()} />
            <For each={blockKeys()}>{(id: string) => <LiveRow id={id} indent={0} />}</For>
            <Show when={blockMore()}>
              <box paddingLeft={2} minWidth={0} flexShrink={0} backgroundColor={hoverBand(theme, hover() === "more")} {...pointer("more")}
                onMouseUp={(event: any) => { event?.stopPropagation?.(); void openAllLive() }}>
                <text fg={hoverText(theme, hover() === "more")} wrapMode="none" truncate>{`View all ${blockItems().length} →`}</text>
              </box>
            </Show>
          </box>
        </Show>
        <Show when={otherRoots().length > 0}>
          <box marginTop={(currentRows().length > 0 && !lone()) || blockItems().length > 0 ? 1 : 0} minWidth={0}>
            <box flexDirection="row" gap={1} minWidth={0} backgroundColor={hoverBand(theme, hover() === "other")} {...pointer("other")}
              onMouseUp={() => toggle({ id: "@other-sessions", expanded: otherOpen() })}>
              <text fg={hoverText(theme, hover() === "other")} flexShrink={0}>{otherOpen() ? "▾" : "▸"}</text>
              <text fg={themeToken(theme.text, "base")} flexGrow={1} minWidth={0} wrapMode="none" truncate><b>Other sessions</b></text>
              <text fg={hoverText(theme, hover() === "other")} flexShrink={0}>{otherRoots().length}</text>
            </box>
            <Show when={otherOpen()}>
              <SessionRows rows={otherRows()} limit={HISTORY_ROWS} />
            </Show>
          </box>
        </Show>
        </box>
      </Show>
    </box>
  )
}

/** Palette entry and `/peers` slash command that open the session search from anywhere. */
function Commands(props: { ctx: Ctx; kernel: KernelState }) {
  props.ctx.keymap.layer(() => ({
    mode: "global",
    commands: [
      {
        id: "kernel.sessions",
        title: "Kernel: search sessions",
        group: "Kernel",
        palette: true,
        slash: { name: "peers" },
        run() {
          const route = props.ctx.ui.router.current()
          void search(props.ctx, props.kernel, route.type === "session" ? route.sessionID : undefined)
        },
      },
    ],
  }))
  return null
}

interface KernelState {
  online: () => boolean
  status: () => any
  sync?: () => SidebarSync
  /** The snapshot was read while the kernel was still reporting changes. */
  settling?: () => boolean
  refresh?: () => Promise<void>
}

function connect(ctx: Ctx): { state: KernelState; close: () => void } {
  const [online, setOnline] = createSignal(false)
  const [snapshot, setSnapshot] = createSignal<SidebarRead>({ status: null, sync: "loading" })

  // Each kernel commit is a push; a burst of them (a host restating its sessions) is read once it pauses.
  const reader = createSidebarReader(() => client.query({ what: "status" }), setSnapshot, { ready: () => client.connected })
  const refresh = () => client.connected ? reader.refresh() : Promise.resolve()
  const client = new KernelClient({
    socketPath: ctx.options?.socket ?? paths().socket,
    role: "operator",
    reconnect: true,
    requestTimeoutMs: 5_000,
    onState: (s: string) => { reader.invalidate(); setOnline(s === "connected") },
    onReady: async () => {
      await client.request("subscribe").catch(() => {})
      reader.changed()
    },
    onPush: () => reader.changed(),
  })
  void client.start().catch(() => {})
  const poll = setInterval(() => reader.poll(), 3_000)
  return {
    state: {
      online,
      status: () => snapshot().status,
      sync: () => snapshot().sync,
      settling: () => snapshot().settling === true,
      refresh,
    },
    close: () => {
      clearInterval(poll)
      reader.close()
      client.close()
    },
  }
}

export default {
  id: "codewhale-kernel",
  setup(ctx: Ctx) {
    const kernel = connect(ctx)
    const release = ctx.ui.slot({
      append: "sidebar.content",
      render: (input: { sessionID: string }) => <View ctx={ctx} sessionID={input.sessionID} kernel={kernel.state} />,
    })
    const releaseCommands = ctx.ui.slot({ append: "app", render: () => <Commands ctx={ctx} kernel={kernel.state} /> })
    return () => {
      release()
      releaseCommands()
      kernel.close()
    }
  },
}
