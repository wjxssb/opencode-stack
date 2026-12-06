// The agent screen (:418) inside the OpenCode terminal: a small live picture of the whole screen in the sidebar, the
// full screen on a click, back with Esc (2026-11-10, the user: "把这个画面整个缩小添加到侧栏，然后点击就放大，esc 就缩小
// 回去，这样就能同一个窗口", and it must work the same through an SSH login to this machine).
//
// The pictures come from agent-screens' screen feed (screen_feed.py) over a socket in this user's runtime directory,
// and the terminal draws them itself where it can (kitty graphics or sixel). In the full view the mouse and the
// keyboard go to the agent screen exactly as from the Agent 屏幕 window: a window the agent holds stays shielded,
// 「我来操作」 and the side panel there take the clicks. On a machine without the feed nothing is shown.
//
// In a terminal that draws no pictures (GNOME Terminal, most plain ones) the sidebar has one line, and opening it
// opens the Agent 屏幕 window itself (2026-11-10, the user: "普通终端那里点开就切换成弹窗，然后确保 ssh 远程连接的也能
// 用"): on this machine's desktop, or through an SSH login with X forwarding (ssh -X) on the desktop the login came
// from. Without any desktop to open a window on, the full view is drawn in coarse blocks and says how to get more.
import { createEffect, createMemo, createSignal, on, onCleanup, Show } from "solid-js"
import { connect, type Socket } from "node:net"
import { appendFileSync } from "node:fs"
import { spawn } from "node:child_process"
import { fileURLToPath } from "node:url"
import { resolveImageRenderProtocol } from "@opentui/core"
import { useTerminalDimensions } from "@opentui/solid"
import { cellsFor, fillFor, keyFor, screenPoint } from "./logic"

type Ctx = any
type Frame = { bytes: Uint8Array; width: number; height: number; screen: [number, number] }

const PAGE = "screen"
/** Seconds a picture request waits at the feed for the screen to change: an idle screen costs nothing. */
const WAIT = 20
/** Milliseconds between two pictures: in the sidebar, in the full view, and in the full view through SSH. */
const GAP = { mini: 1000, full: 20, remote: 500 }
/** Through SSH every picture travels inside the terminal's output: smaller ones, compressed harder. */
const REMOTE = { scale: 0.75, quality: 55 }
/** When a terminal does not say how large its cells are. */
const CELL = { width: 10, height: 20 }
// Theme token compatibility across OpenCode 2.0.22 (as the Kernel sidebar does).
const token = (group: any, name: "base" | "muted") => group?.[name] ?? group?.[name === "base" ? "default" : "subdued"]
// The sidebar's hover language, as the host's own sections speak it (packages/tui/src/ui/hover.ts) and the Kernel
// sidebar repeats: a row that answers a click gets a band one step lighter under it, and its quiet text reads in the
// base color. The picture cannot carry a band (the terminal draws it over its cells), so the pointer anywhere on this
// part lights its heading row (2026-11-10, the user: "侧栏的agent 屏幕鼠标移动上去不高亮").
const hoverBand = (theme: any, on: boolean) => (on ? theme.background?.raised?.high : undefined)
const hoverText = (theme: any, on: boolean) => token(theme.text, on ? "base" : "muted")

/** With the option `log` (a file): one line per picture and what the terminal's picture transport is, for measuring. */
const note = (ctx: Ctx, record: Record<string, unknown>) => {
  if (!ctx.options?.log) return
  try { appendFileSync(ctx.options.log, JSON.stringify(record) + "\n") } catch {}
}

export const socketPath = (options: any) =>
  options?.socket ?? `${process.env.XDG_RUNTIME_DIR ?? `/run/user/${process.getuid?.() ?? 0}`}/opencode-agent-screens/feed.sock`

/** One connection to the screen feed: a request line, an answer line, and the picture's bytes when it has one. */
export class Feed {
  private socket?: Socket
  private buffer = Buffer.alloc(0)
  private waiting: { resolve: (value: { answer: any; payload: Uint8Array }) => void; reject: (error: Error) => void }[] = []
  private answer?: any
  constructor(private path: string) {}

  private open(): Promise<Socket> {
    if (this.socket) return Promise.resolve(this.socket)
    return new Promise((resolve, reject) => {
      const socket = connect(this.path)
      socket.once("connect", () => { this.socket = socket; resolve(socket) })
      socket.on("data", (chunk: Buffer) => { this.buffer = Buffer.concat([this.buffer, chunk]); this.read() })
      const gone = (error?: Error) => {
        if (this.socket === socket) this.socket = undefined
        this.buffer = Buffer.alloc(0)
        this.answer = undefined
        for (const request of this.waiting.splice(0)) request.reject(error ?? new Error("the screen feed closed"))
        reject(error ?? new Error("the screen feed closed"))
      }
      socket.once("error", gone)
      socket.once("close", () => gone())
    })
  }

  private read() {
    for (;;) {
      if (!this.answer) {
        const end = this.buffer.indexOf(10)
        if (end < 0) return
        try { this.answer = JSON.parse(this.buffer.subarray(0, end).toString("utf8")) } catch { this.close(); return }
        this.buffer = this.buffer.subarray(end + 1)
      }
      const size = Number(this.answer.bytes ?? 0)
      if (this.buffer.length < size) return
      const payload = new Uint8Array(this.buffer.subarray(0, size))
      this.buffer = this.buffer.subarray(size)
      const answer = this.answer
      this.answer = undefined
      this.waiting.shift()?.resolve({ answer, payload })
    }
  }

  async request(request: Record<string, unknown>): Promise<{ answer: any; payload: Uint8Array }> {
    const socket = await this.open()
    return new Promise((resolve, reject) => {
      this.waiting.push({ resolve, reject })
      socket.write(JSON.stringify(request) + "\n")
    })
  }

  close() {
    this.socket?.destroy()
    this.socket = undefined
  }
}

/** The screen's pictures at the size asked, each when the screen changed; undefined while there is no feed. */
function usePictures(ctx: Ctx, size: () => [number, number], gap: () => number, quality: () => number, view?: () => [number, number]) {
  const [frame, setFrame] = createSignal<Frame>()
  const feed = new Feed(socketPath(ctx.options))
  let stopped = false
  let stamp: number | undefined
  let asked = ""
  const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))
  const loop = async () => {
    while (!stopped) {
      const max = size()
      if (asked !== max.join("x")) { asked = max.join("x"); stamp = undefined }      // another size: a new picture
      try {
        const asked_at = Date.now()
        // view: how large the whole screen is shown here. A screen set to follow takes that size (1:1, sharp).
        const { answer, payload } = await feed.request({ op: "frame", max, since: stamp, wait: view ? Math.min(WAIT, 1) : WAIT,
          quality: quality(), ...(view ? { view: view() } : {}) })
        if (stopped) return
        if (!answer.ok) {               // the screen was changing its size: the picture stays, ask again shortly
          stamp = undefined
          await sleep(300)
          continue
        }
        stamp = answer.stamp
        if (answer.changed) {
          setFrame({ bytes: payload, width: answer.width, height: answer.height, screen: answer.screen })
          note(ctx, { frame: true, ms: Date.now() - asked_at, bytes: payload.length, size: [answer.width, answer.height],
            transport: ctx.renderer?.kittyImageTransportStatus ?? null })
        }
        await sleep(gap())
      } catch {
        if (stopped) return
        setFrame(undefined)             // no agent screen on this machine, or its service is restarting
        stamp = undefined
        await sleep(5000)
      }
    }
  }
  void loop()
  onCleanup(() => { stopped = true; feed.close() })
  return frame
}

function useCell(ctx: Ctx) {
  const dimensions = useTerminalDimensions()
  return createMemo(() => {
    const resolution = ctx.renderer?.resolution
    const { width, height } = dimensions()
    if (!resolution?.width || !resolution?.height || !width || !height) return CELL
    return { width: resolution.width / width, height: resolution.height / height }
  })
}

const drawsPictures = (ctx: Ctx) => {
  try { return resolveImageRenderProtocol("auto", ctx.renderer?.capabilities ?? null, Boolean(ctx.renderer?.resolution)) !== "blocks" } catch { return false }
}

/** How long a picture is shown before the layer under it takes it too. */
const UNDER = 700

/** The screen's picture in two layers. Where pictures travel inside the terminal's output (through SSH), the terminal
 * drops the old picture when the new one starts to arrive and shows nothing until it has all of it: a black flash
 * with every picture (2026-11-10, the user: "频闪"). The layer under it holds a picture from a moment ago, which is
 * what shows through for that instant. It follows at most every UNDER milliseconds, behind the upper layer. */
function Picture(props: { bytes: Uint8Array }) {
  const [under, setUnder] = createSignal(props.bytes)
  let latest = props.bytes
  let timer: ReturnType<typeof setTimeout> | undefined
  createEffect(on(() => props.bytes, (bytes) => {
    latest = bytes
    if (!timer) timer = setTimeout(() => { timer = undefined; setUnder(() => latest) }, UNDER)
  }, { defer: true }))
  onCleanup(() => { if (timer) clearTimeout(timer) })
  return (
    <box width="100%" height="100%">
      <box position="absolute" left={0} top={0} width="100%" height="100%" zIndex={0}>
        <image source={under()} width="100%" height="100%" fit="fill" protocol="auto" />
      </box>
      <box position="absolute" left={0} top={0} width="100%" height="100%" zIndex={1}>
        <image source={props.bytes} width="100%" height="100%" fit="fill" protocol="auto" />
      </box>
    </box>
  )
}

/** The Agent 屏幕 window's launcher of the release this plugin is part of. */
const LAUNCHER = fileURLToPath(new URL("../opencode-agent-view", import.meta.url))

/** Open the Agent 屏幕 window on the desktop this terminal is on (this machine's, or an SSH login's forwarded one). The
 * launcher brings a window that is open already to the front. False without a desktop. */
function popup(ctx: Ctx): boolean {
  if (!process.env.DISPLAY) return false
  try {
    const child = spawn(ctx.options?.launcher ?? LAUNCHER, [], { detached: true, stdio: "ignore", env: process.env })
    child.on("error", () => {})
    child.unref()
  } catch {
    return false
  }
  ctx.ui.toast?.show?.({ title: "Agent 屏幕", message: "已在窗口里打开", duration: 3000 })
  return true
}

let before: any
function open(ctx: Ctx) {
  if (!drawsPictures(ctx) && popup(ctx)) return
  const current = ctx.ui.router.current()
  if (current?.type === "plugin" && current.name === PAGE) return
  before = JSON.parse(JSON.stringify(current))        // a copy: the host's route object changes with the route
  ctx.ui.router.navigate({ type: "plugin", name: PAGE })
}

/** Whether this machine has an agent screen to show (asked of the feed now and then, without pictures). */
function useFeed(ctx: Ctx) {
  const [there, setThere] = createSignal(false)
  const feed = new Feed(socketPath(ctx.options))
  let stopped = false
  const ask = () => feed.request({ op: "hello" }).then(({ answer }) => setThere(Boolean(answer.ok)), () => setThere(false))
    .finally(() => { if (!stopped) timer = setTimeout(ask, 30_000) })
  let timer: ReturnType<typeof setTimeout> | undefined
  void ask()
  onCleanup(() => { stopped = true; if (timer) clearTimeout(timer); feed.close() })
  return there
}

/** The sidebar's part in a terminal that cannot draw pictures: one line that opens the full view (coarse there). */
function Line(props: { ctx: Ctx }) {
  const there = useFeed(props.ctx)
  const [hovered, setHovered] = createSignal(false)
  // A line that went away under the pointer hears no "out": it comes back unlit.
  createEffect(on(there, (shown) => { if (!shown) setHovered(false) }))
  const theme = () => props.ctx.theme
  return (
    <Show when={there()}>
      <box width="100%" flexShrink={0} flexDirection="row" gap={1} backgroundColor={hoverBand(theme(), hovered())}
        onMouseOver={() => setHovered(true)} onMouseOut={() => setHovered(false)}
        onMouseUp={(event: any) => { event?.stopPropagation?.(); open(props.ctx) }}>
        <text fg={token(theme().text, "base")} flexShrink={0}><b>Agent 屏幕</b></text>
        <text fg={hoverText(theme(), hovered())} wrapMode="none" truncate flexGrow={1} minWidth={0}>{process.env.DISPLAY ? "点击打开窗口" : "点击打开（这个终端只能显示色块）"}</text>
      </box>
    </Show>
  )
}

/** The sidebar's part: the whole agent screen, small and live. A click opens the full view. */
function Mini(props: { ctx: Ctx }) {
  const cell = useCell(props.ctx)
  // The width of the sidebar's content is the host's (37 cells today): this part's outer box is as wide, and says so
  // whenever it is laid out. (It was read only when a picture arrived, before the first layout: a guess of 38 stayed
  // until the screen next changed, the picture one cell wider than the lit row over it: 2026-11-12, the user:
  // "优化agent显示高亮和下面微缩屏幕对齐".)
  const [columns, setColumns] = createSignal(37)
  let box: any
  const measure = () => queueMicrotask(() => { const width = Number(box?.width); if (width > 4 && width !== columns()) setColumns(width) })
  const frame = usePictures(props.ctx, () => [Math.round(columns() * cell().width), Math.round(columns() * cell().width)],
    () => GAP.mini, () => 70)
  // Never higher than it is wide on the glass, as the pictures asked for are: a tall screen gives a narrow picture.
  const room = (): [number, number] => [columns(), Math.min(40, Math.max(1, Math.floor((columns() * cell().width) / cell().height)))]
  const cells = createMemo(() => { const f = frame(); return f ? fillFor([f.width, f.height], cell(), room()) : [columns(), 1] })
  // The heading, the picture and its layers are one column as wide as the picture, never wider than the content: the
  // lit row and the picture begin and end at the same cells. Their over/out reach the column in that order, so moving
  // from the heading onto the picture leaves it lit. A part that went away under the pointer hears no "out".
  const [hovered, setHovered] = createSignal(false)
  createEffect(on(() => Boolean(frame()), (shown) => { if (!shown) setHovered(false) }))
  const theme = () => props.ctx.theme
  return (
    <Show when={frame()}>
      {(shown) => (
        <box ref={box} width="100%" flexShrink={0} onSizeChange={measure}>
          <box width={cells()[0]} maxWidth="100%" flexShrink={0} onMouseOver={() => setHovered(true)} onMouseOut={() => setHovered(false)}
            onMouseUp={(event: any) => { event?.stopPropagation?.(); open(props.ctx) }}>
            <box width="100%" flexDirection="row" gap={1} backgroundColor={hoverBand(theme(), hovered())}>
              <text fg={token(theme().text, "base")} flexShrink={0}><b>Agent 屏幕</b></text>
              <text fg={hoverText(theme(), hovered())} wrapMode="none" truncate flexGrow={1} minWidth={0}>点击放大</text>
            </box>
            <box width="100%" height={cells()[1]} flexShrink={0}>
              <Picture bytes={shown().bytes} />
            </box>
          </box>
        </box>
      )}
    </Show>
  )
}

/** The full view: the agent screen as large as the terminal, taking the mouse and the keyboard. Esc goes back. */
function Full(props: { ctx: Ctx }) {
  const ctx = props.ctx
  const cell = useCell(ctx)
  const dimensions = useTerminalDimensions()
  const remote = () => Boolean(ctx.renderer?.capabilities?.remote)
  const [room, setRoom] = createSignal<[number, number]>([Math.max(20, dimensions().width), Math.max(5, dimensions().height - 3)])
  let area: any, picture: any
  const limit = (): [number, number] => {
    const scale = remote() ? Number(ctx.options?.remoteScale ?? REMOTE.scale) : 1
    return [Math.round(room()[0] * cell().width * scale), Math.round(room()[1] * cell().height * scale)]
  }
  const frame = usePictures(ctx, limit, () => (remote() ? GAP.remote : GAP.full), () => (remote() ? REMOTE.quality : 80),
    () => [Math.round(room()[0] * cell().width), Math.round(room()[1] * cell().height)])
  const cells = createMemo(() => {
    const f = frame()
    // Shown as large as the room allows (a picture sent smaller through SSH is drawn larger by the terminal)
    return f ? cellsFor([f.screen[0], f.screen[1]], cell(), room()) : room()
  })
  createEffect(on([frame, dimensions], () => {
    const width = Number(area?.width), height = Number(area?.height)
    if (width > 4 && height > 2 && (width !== room()[0] || height !== room()[1])) setRoom([width, height])
  }))
  const input = new Feed(socketPath(ctx.options))
  const [note, setNote] = createSignal("")
  const send = (request: Record<string, unknown>) => {
    input.request(request).then(({ answer }) => setNote(answer.ok ? "" : `没有送达：${answer.error}`)).catch(() => setNote("Agent 屏幕没有连上"))
  }
  const point = (event: any): [number, number] | undefined => {
    const f = frame()
    if (!f || !picture) return undefined
    return screenPoint([event.x, event.y], [picture.screenX, picture.screenY], cells() as [number, number], f.screen)
  }
  const mouse = (action: string) => (event: any) => {
    event?.stopPropagation?.()
    const at = point(event)
    if (!at) return
    if (action === "scroll") {
      const down = event.scroll?.direction === "down"
      if (down || event.scroll?.direction === "up") send({ op: "pointer", x: at[0], y: at[1], action, amount: down ? 1 : -1 })
      return
    }
    send({ op: "pointer", x: at[0], y: at[1], action, button: event.button === 2 ? 3 : event.button === 1 ? 2 : 1 })
  }
  const back = () => ctx.ui.router.navigate(before ?? { type: "home" })
  const onKey = (key: any) => {
    if (key.eventType === "release") return
    const what = keyFor(key)
    if (what) send("key" in what ? { op: "key", key: what.key } : { op: "text", text: what.text })
  }
  const onPaste = (event: any) => { const text = String(event?.text ?? ""); if (text) send({ op: "text", text }) }
  ctx.renderer.keyInput.on("keypress", onKey)
  ctx.renderer.keyInput.on("paste", onPaste)
  // The host's modal mode: its own shortcuts rest while the keys belong to the agent screen, and Esc is asked of
  // this layer (a layer in a mode the host does not know is never asked, and Esc does not reach the key listener).
  const release = ctx.keymap.mode.push("modal")
  ctx.keymap.layer(() => ({
    mode: "modal",
    commands: [{ bind: "escape", title: "Back to OpenCode", group: "Agent 屏幕", run: back }],
  }))
  onCleanup(() => { ctx.renderer.keyInput.off("keypress", onKey); ctx.renderer.keyInput.off("paste", onPaste); release(); input.close() })
  const theme = () => ctx.theme
  const muted = () => token(theme().text, "muted")
  return (
    <box width="100%" height="100%">
      <box flexDirection="row" gap={2} flexShrink={0} paddingLeft={1} paddingRight={1}>
        <text fg={token(theme().text, "base")} flexShrink={0}><b>Agent 屏幕</b></text>
        <text fg={muted()} flexShrink={0} onMouseUp={back}>Esc 返回</text>
        <text fg={token(theme().text.feedback?.warning ?? theme().text, "base")} wrapMode="none" truncate flexGrow={1} minWidth={0}>
          {note() || (frame() ? (drawsPictures(ctx) ? "" : "这个终端不能显示图片，画面是色块。用 kitty、Ghostty 或 WezTerm 连接可以看清；用 ssh -X 登录则点开会弹出窗口") : "正在连接 Agent 屏幕…")}
        </text>
        <Show when={frame()}>{(shown) => <text fg={muted()} flexShrink={0}>{shown().screen[0]}×{shown().screen[1]}{remote() ? " · SSH" : ""}</text>}</Show>
      </box>
      <box ref={area} flexGrow={1} width="100%" alignItems="center">
        <Show when={frame()}>
          {(shown) => (
            <box ref={picture} width={cells()[0]} height={cells()[1]} flexShrink={0}
              onMouseDown={mouse("down")} onMouseUp={mouse("up")} onMouseDrag={mouse("move")} onMouseScroll={mouse("scroll")}>
              <Picture bytes={shown().bytes} />
            </box>
          )}
        </Show>
      </box>
    </box>
  )
}

function Commands(props: { ctx: Ctx }) {
  props.ctx.keymap.layer(() => ({
    mode: "global",
    commands: [{
      id: "agent-screen.open", title: "Agent 屏幕", description: "Show the agent screen in this terminal", group: "Agent 屏幕",
      palette: true, slash: { name: "screen" }, run: () => open(props.ctx),
    }],
  }))
  return null
}

export default {
  id: "agent-screen",
  setup(ctx: Ctx) {
    // On this machine the terminal reads each picture from a file instead of through its own input: megabytes less
    // to parse per picture. (Through SSH there is no shared file; the renderer then falls back by itself.)
    // Through SSH there is no shared file: the pictures go compressed inside the terminal's output.
    try { if (ctx.options?.transport !== "raw") ctx.renderer.kittyImageTransport = ctx.renderer?.capabilities?.remote ? "zlib" : "file" } catch {}
    const releases = [
      ctx.ui.router.register({ name: PAGE, render: () => <Full ctx={ctx} /> }),
      ctx.ui.slot({ append: "sidebar.content", render: () => (drawsPictures(ctx) ? <Mini ctx={ctx} /> : <Line ctx={ctx} />) }),
      ctx.ui.slot({ append: "app", render: () => <Commands ctx={ctx} /> }),
    ]
    return () => { for (const release of releases) release() }
  },
}
