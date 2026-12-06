// Native OpenCode sidebar for the current Kernel ownership tree. Global discovery is explicit.
import { createMemo, createSignal, For, onCleanup, Show } from "solid-js"
import { KernelClient, paths } from "./kernel-client.js"
import { age, columns, fit, foldRows, rowLayout, rowTitle, sessionOf, sessionOptions, sidebarModel, since, stateOf, type SidebarActor, type SidebarRow } from "./sidebar.ts"

// Theme token compatibility across OpenCode 2.0.22.
const themeToken = (group: any, name: "base" | "muted") => group?.[name] ?? group?.[name === "base" ? "default" : "subdued"]
type Ctx = any
const ROWS = 8
const tone = (theme: any, a: SidebarActor) => {
  if (a.phase !== "ACTIVE" || a.health === "SUSPECTED_STALL" || (a.stopped && a.terminal?.outcome === "failed")) return themeToken(theme.text.feedback.error, "base")
  if (a.stopped) return themeToken(theme.text.feedback.warning, "base")
  if (["waiting", "timer", "tool wait", "user wait"].includes(stateOf(a))) return themeToken(theme.text.feedback.warning, "base")
  if (a.observed === "busy") return themeToken(theme.text.feedback.info, "base")
  return themeToken(theme.text.feedback.success, "base")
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
  const tick = setInterval(() => setNow(Date.now()), 15_000)
  onCleanup(() => clearInterval(tick))
  const model = createMemo(() => sidebarModel(props.kernel.status(), props.sessionID, now()))
  type DisplayRow = SidebarRow & { group?: boolean; root?: boolean }
  const shown = createMemo<DisplayRow[]>(() => {
    const current = foldRows(model().shown, expanded())
    if (!model().otherRoots.length) return current
    const group: DisplayRow = { id: "@other-sessions", group: true, depth: 0, current: false, hasChildren: true, expanded: expanded().get("@other-sessions") ?? false }
    const others = group.expanded ? foldRows(model().allRows.filter((row) => model().graph.rootOf(row.id) !== model().root), expanded()).map((row) => ({ ...row, root: row.depth === 0, depth: row.depth + 1 })) : []
    return [...current, group, ...others]
  })
  const byID = createMemo(() => new Map(shown().map((row) => [row.id, row])))
  const rowIDs = createMemo(() => shown().map((row) => row.id))
  const toggle = (row: SidebarRow) => update((draft) => {
    // The previous sidebar's expanded roots excluded history; reset that old meaning once.
    if (draft.version !== 2) { draft.branches = {}; draft.version = 2 }
    (draft.branches ??= {})[`${props.sessionID}/${row.id}`] = !row.expanded
  })
  const approvals = createMemo(() => (props.kernel.status()?.approvals ?? []).filter((a: any) => a.deciders.includes(model().self)))
  const rowStatus = (row: SidebarRow) => row.actor ? `${stateOf(row.actor)}${width() >= 28 ? ` ${age(now() - since(row.actor))}` : ""}` : ""
  const statusWidth = createMemo(() => Math.max(0, ...shown().map((row) => columns(rowStatus(row)))))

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
        <Show when={props.kernel.online()}>
          <box flexShrink={0} onMouseUp={() => void search(props.ctx, props.kernel, props.sessionID)}>
            <text fg={themeToken(theme.text, "muted")}>search</text>
          </box>
        </Show>
      </box>
      <Show when={open() && props.kernel.online()}>
        <Show when={approvals().length > 0}>
          <text fg={themeToken(theme.text.feedback.warning, "base")} wrapMode="none" truncate>
            <b>{`! ${approvals().length} approval${approvals().length === 1 ? "" : "s"} for you`}</b>
          </text>
          <For each={approvals()}>{(a: any) => (
            <text fg={themeToken(theme.text, "base")} wrapMode="none" truncate>{`  ${a.id} ${fit(a.summary, Math.max(1, width() - a.id.length - 3))}`}</text>
          )}</For>
        </Show>
        <Show when={!model().joined || model().ownershipCycle}>
          <text fg={themeToken(theme.text, "muted")} wrapMode="none" truncate>
            {model().joined ? "Ownership cycle" : "This session has not joined"}
          </text>
        </Show>
        <Show when={shown().length > 0}>
          <scrollbox
            height={Math.min(shown().length, ROWS)}
            flexShrink={0}
            horizontalScrollbarOptions={{ visible: false }}
            verticalScrollbarOptions={{
              visible: shown().length > ROWS,
              trackOptions: { backgroundColor: themeToken(theme.background, "base"), foregroundColor: themeToken(theme.scrollbar, "base") },
            }}
          >
            <For each={rowIDs()}>{(id: string) => {
              const row = createMemo<DisplayRow>((before) => byID().get(id) ?? before!, byID().get(id)!)
              const layout = () => rowLayout(row(), width() - (shown().length > ROWS ? 1 : 0), row().group ? 0 : statusWidth())
              const title = () => fit(row().group ? `Other sessions · ${model().otherRoots.length}` : rowTitle(row()), layout().titleWidth)
              return (
                <box flexDirection="row" minWidth={0}>
                  <box width={layout().indent} flexShrink={0} />
                  <box width={2} flexShrink={0} onMouseUp={(event: any) => {
                    event.stopPropagation()
                    if (row().hasChildren) toggle(row())
                    else if (row().actor && !row().current) goto(props.ctx, row().actor!)
                  }}>
                    <text fg={row().hasChildren ? theme.text.action?.primary?.base ?? themeToken(theme.text, "base") : row().actor ? tone(theme, row().actor!) : themeToken(theme.text, "muted")}>{row().hasChildren ? row().expanded ? "▾" : "▸" : row().current ? "›" : "•"}</text>
                  </box>
                  <box flexDirection="row" gap={1} flexGrow={1} minWidth={0} onMouseUp={() => row().group ? toggle(row()) : row().actor && !row().current && goto(props.ctx, row().actor!)}>
                    <text fg={row().group ? themeToken(theme.text, "muted") : row().current ? theme.text.formfield?.selected ?? themeToken(theme.text, "base") : themeToken(theme.text, "base")} wrapMode="none" truncate flexGrow={1} flexShrink={1} minWidth={0}>
                      {row().current || row().root || row().depth === 0 && !row().group ? <b>{title()}</b> : title()}
                    </text>
                    <Show when={layout().statusWidth > 0}>
                      <text wrapMode="none" flexShrink={0} width={layout().statusWidth} fg={row().actor && (row().actor!.phase !== "ACTIVE" || row().actor!.health === "SUSPECTED_STALL" || row().actor!.stopped) ? tone(theme, row().actor!) : themeToken(theme.text, "muted")}>
                        {fit(rowStatus(row()), layout().statusWidth).padStart(layout().statusWidth)}
                      </text>
                    </Show>
                  </box>
                </box>
              )
            }}</For>
          </scrollbox>
        </Show>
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
}

function connect(ctx: Ctx): { state: KernelState; close: () => void } {
  const [online, setOnline] = createSignal(false)
  const [status, setStatus] = createSignal<any>(null)
  let timer: ReturnType<typeof setTimeout> | null = null
  let closed = false

  const refresh = async () => {
    if (!client.connected) return
    try {
      setStatus(await client.query({ what: "status" }))
    } catch {}
  }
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
    onState: (s: string) => setOnline(s === "connected"),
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
      status,
    },
    close: () => {
      closed = true
      clearInterval(poll)
      if (timer) clearTimeout(timer)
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
