// Native OpenCode sidebar for the current Kernel ownership tree. Global discovery is explicit.
import { createEffect, createMemo, createSignal, For, onCleanup, Show } from "solid-js"
import { CliRenderEvents, type ScrollBoxRenderable } from "@opentui/core"
import { useRenderer } from "@opentui/solid"
import { KernelClient, paths } from "./kernel-client.js"
import { age, columns, createSidebarReader, fit, fitTitle, foldRows, rowLayout, rowTitle, sessionOf, sessionOptions, sidebarModel, since, stateOf, type SidebarActor, type SidebarRow, type SidebarSnapshot, type SidebarSync } from "./sidebar.ts"

// Theme token compatibility across OpenCode 2.0.22.
const themeToken = (group: any, name: "base" | "muted") => group?.[name] ?? group?.[name === "base" ? "default" : "subdued"]
type Ctx = any
const ROWS = 8
const HISTORY_ROWS = 5
const tone = (theme: any, a: SidebarActor) => {
  if (a.phase !== "ACTIVE" || a.health === "SUSPECTED_STALL" || (a.stopped && a.terminal?.outcome === "failed")) return themeToken(theme.text.feedback.error, "base")
  if (a.stopped) return themeToken(theme.text.feedback.warning, "base")
  if (["waiting", "timer", "tool wait", "user wait"].includes(stateOf(a))) return themeToken(theme.text.feedback.warning, "base")
  if (a.observed === "busy") return themeToken(theme.text.feedback.info, "base")
  return themeToken(theme.text, "muted")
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
  type ViewState = { open: boolean; version?: number; branches: Record<string, boolean> }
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
  const model = createMemo(() => sidebarModel(props.kernel.status(), props.sessionID, now()))
  const joined = createMemo(() => model().joined)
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
    if (sync() === "loading") return props.kernel.status() ? "Refreshing sessions…" : "Loading sessions…"
    if (model().joined) return model().ownershipCycle ? "Ownership cycle" : ""
    if (joinState() === "pending") return "Connecting this session…"
    if (joinState() === "excluded") return "Session not tracked"
    if (joinState() === "missing") return width() < 28 ? "Session unavailable" : "Session no longer available"
    return width() < 30 ? "Not connected · retry" : "Session not connected · retry"
  }
  const currentRows = createMemo(() => foldRows(model().shown, expanded()))
  const otherOpen = () => expanded().get("@other-sessions") ?? false
  const otherRows = createMemo(() => otherOpen()
    ? foldRows(model().allRows.filter((row) => model().graph.rootOf(row.id) !== model().root), expanded()) : [])
  const toggle = (row: { id: string; expanded: boolean }) => update((draft) => {
    // The previous sidebar's expanded roots excluded history; reset that old meaning once.
    if (draft.version !== 2) { draft.branches = {}; draft.version = 2 }
    (draft.branches ??= {})[`${props.sessionID}/${row.id}`] = !row.expanded
  })
  const approvals = createMemo(() => (props.kernel.status()?.approvals ?? []).filter((a: any) => a.deciders?.includes(model().self)))
  const accent = () => theme.text.formfield?.selected ?? themeToken(theme.text, "base")
  const rowStatus = (row: SidebarRow) => {
    if (!row.actor) return ""
    const state = stateOf(row.actor)
    const elapsed = age(now() - since(row.actor))
    return state === "idle" && !row.current ? elapsed : `${state}${width() >= 28 || row.current ? ` ${elapsed}` : ""}`
  }
  const statusCells = (row: SidebarRow) => {
    if (!row.actor) return 0
    const state = stateOf(row.actor)
    const elapsed = Math.max(4, columns(age(now() - since(row.actor))))
    return state === "idle" && !row.current ? elapsed : columns(state) + (width() >= 28 || row.current ? 1 + elapsed : 0)
  }
  // Keep discovery independently scrollable so opening a large history never buries this task.
  function SessionRows(list: { rows: SidebarRow[]; limit: number }) {
    const renderer = useRenderer()
    let scroll: ScrollBoxRenderable | undefined
    const byID = createMemo(() => new Map(list.rows.map((row) => [row.id, row])))
    const rowIDs = createMemo(() => list.rows.map((row) => row.id))
    const selected = createMemo(() => list.rows.find((row) => row.current)?.id)
    const height = () => list.rows.reduce((n, row) => n + (row.current ? 2 : 1), 0)
    const scrolling = () => height() > list.limit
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
          const row = createMemo<SidebarRow>((before) => byID().get(id) ?? before!, byID().get(id)!)
          const layout = () => {
            const available = width() - (scrolling() ? 1 : 0)
            const base = rowLayout(row(), available, row().current || !row().actor ? 0
              : Math.max(stateOf(row().actor!) === "idle" ? 4 : 8, statusCells(row())))
            if (!row().current) return base
            // Deep selected rows must still show the state, even when the label no longer fits.
            const indent = Math.min(base.indent, Math.max(0, available - 2 - Math.max(12, statusCells(row()))))
            return { ...base, indent, titleWidth: Math.max(1, available - indent - 2) }
          }
          const currentLabel = () => layout().titleWidth >= 10 + statusCells(row()) ? "Current · " : ""
          const navigate = () => { if (row().actor && !row().current) goto(props.ctx, row().actor!) }
          return (
            <box id={`kernel-row:${id}`} minWidth={0} flexShrink={0}>
              <box flexDirection="row" minWidth={0}>
                <box width={layout().indent} flexShrink={0} />
                <box width={2} flexShrink={0} onMouseUp={(event: any) => {
                  event.stopPropagation()
                  if (row().hasChildren) toggle(row())
                  else navigate()
                }}>
                  <text fg={row().current ? accent() : row().hasChildren ? themeToken(theme.text, "muted") : row().actor ? tone(theme, row().actor!) : themeToken(theme.text, "muted")}>
                    {row().hasChildren ? row().expanded ? "▾" : "▸" : row().current ? "›" : row().actor && stateOf(row().actor!) !== "idle" ? "•" : "·"}
                  </text>
                </box>
                <box flexDirection="row" gap={1} flexGrow={1} minWidth={0} onMouseUp={navigate}>
                  <text fg={row().current ? accent() : themeToken(theme.text, "base")} wrapMode="none" truncate flexGrow={1} flexShrink={1} minWidth={0}>
                    {fitTitle(rowTitle(row()), layout().titleWidth)}
                  </text>
                  <Show when={layout().statusWidth > 0}>
                    <text wrapMode="none" flexShrink={0} width={layout().statusWidth} fg={row().actor ? tone(theme, row().actor!) : themeToken(theme.text, "muted")}>
                      {fit(rowStatus(row()), layout().statusWidth).padStart(layout().statusWidth)}
                    </text>
                  </Show>
                </box>
              </box>
              <Show when={row().current}>
                <box paddingLeft={layout().indent + 2} minWidth={0}>
                  <text fg={themeToken(theme.text, "muted")} wrapMode="none" truncate>
                    {currentLabel()}<span style={{ fg: row().actor ? tone(theme, row().actor!) : themeToken(theme.text, "muted") }}>{rowStatus(row())}</span>
                  </text>
                </box>
              </Show>
            </box>
          )
        }}</For>
      </scrollbox>
    )
  }

  return (
    <box minWidth={0} onSizeChange={function (this: { width: number }) { setWidth(this.width) }}>
      <box flexDirection="row" gap={1}>
        <box flexDirection="row" gap={1} flexGrow={1} minWidth={0} onMouseUp={() => update((draft) => { draft.open = !draft.open })}>
          <text fg={themeToken(theme.text, "base")} flexShrink={0}>{open() ? "▾" : "▸"}</text>
          <text fg={themeToken(theme.text, "base")} wrapMode="none" truncate flexGrow={1} minWidth={0}>
            <b>Kernel</b>
            <Show when={props.kernel.online()} fallback={<span style={{ fg: themeToken(theme.text.feedback.error, "base") }}> offline</span>}>
              <Show when={model().joined}>
                <Show when={model().busy > 0 && width() >= 28}>
                  <span style={{ fg: themeToken(theme.text.feedback.info, "base") }}>{` · ${model().busy} busy`}</span>
                </Show>
              </Show>
            </Show>
          </text>
        </box>
        <Show when={props.kernel.online() && props.kernel.status()}>
          <box flexShrink={0} onMouseUp={() => void search(props.ctx, props.kernel, props.sessionID)}>
            <text fg={themeToken(theme.text, "muted")}>search</text>
          </box>
        </Show>
      </box>
      <Show when={open() && props.kernel.online()}>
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
        <Show when={currentRows().length > 0}>
          <SessionRows rows={currentRows()} limit={ROWS} />
        </Show>
        <Show when={model().otherRoots.length > 0}>
          <box marginTop={currentRows().length > 0 ? 1 : 0} minWidth={0}>
            <box flexDirection="row" gap={1} minWidth={0} onMouseUp={() => toggle({ id: "@other-sessions", expanded: otherOpen() })}>
              <text fg={themeToken(theme.text, "muted")} flexShrink={0}>{otherOpen() ? "▾" : "▸"}</text>
              <text fg={themeToken(theme.text, "muted")} flexGrow={1} minWidth={0} wrapMode="none" truncate>Other sessions</text>
              <text fg={themeToken(theme.text, "muted")} flexShrink={0}>{model().otherRoots.length}</text>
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
  refresh?: () => Promise<void>
}

function connect(ctx: Ctx): { state: KernelState; close: () => void } {
  const [online, setOnline] = createSignal(false)
  const [snapshot, setSnapshot] = createSignal<{ status: SidebarSnapshot | null; sync: SidebarSync }>({ status: null, sync: "loading" })
  let timer: ReturnType<typeof setTimeout> | null = null
  let closed = false

  const reader = createSidebarReader(() => client.query({ what: "status" }), setSnapshot)
  const refresh = () => client.connected ? reader.refresh() : Promise.resolve()
  const schedule = () => {
    if (timer || closed) return
    timer = setTimeout(() => {
      timer = null
      void refresh()
    }, 250)
  }
  const client = new KernelClient({
    socketPath: ctx.options?.socket ?? paths().socket,
    role: "operator",
    reconnect: true,
    requestTimeoutMs: 5_000,
    onState: (s: string) => { reader.invalidate(); setOnline(s === "connected") },
    onReady: async () => {
      await client.request("subscribe").catch(() => {})
      schedule()
    },
    onPush: () => schedule(),
  })
  void client.start().catch(() => {})
  const poll = setInterval(schedule, 3_000)
  return {
    state: {
      online,
      status: () => snapshot().status,
      sync: () => snapshot().sync,
      refresh,
    },
    close: () => {
      closed = true
      clearInterval(poll)
      if (timer) clearTimeout(timer)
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
