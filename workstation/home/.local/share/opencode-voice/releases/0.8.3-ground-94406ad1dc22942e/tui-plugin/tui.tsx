// Voice input for the OpenCode terminal: alt+v, speak, and the words are in the composer (2026-11-12, the user:
// "opencode添加语音输入，要高级审美 ui好看设计"; on the first bar: "本来就是一个语音转文字，文字确定后由用户决定…整体就一个
// 麦克风和波纹显示"; on the row under the box: "这个应该出现在对话框里，而不是单独分出来").
//
// One symbol stands inside the prompt box, at the right end of its bottom line (bar.tsx). The voice key or a click on
// it starts and stops; while it is lit a ripple breathes beside it, and every stretch of speech the recognition has
// settled goes into the composer at the cursor. That is all the plugin does with the text: it never sends, Enter and
// every other key keep their meaning, and a wrong word is corrected in the composer like any other text. Esc also
// stops.
//
// The host of Core 5.53/5.54 has no place inside the prompt box for a plugin, so the symbol's line is laid over the
// box's bottom line from the box's own geometry, read again at every frame: it follows the box when it grows, moves or
// the terminal changes size, takes its surface colour from the box, and covers nothing but the right end of that one
// line (never the composer's text or caret). With Core 5.55's prompt.input place it is put there instead.
//
// The microphone opens from a press of the voice key itself or a click on the symbol and from nothing else
// (capture.ts; /voice and the palette entry only say how to start), records PipeWire's default source through one
// child process, and is closed again on stop, another page, the composer losing the keyboard, a plugin reload and
// exit. The audio goes to the speech recognition daemon of asr-node over a Unix socket (client.ts), and only the
// strong model on the V100 makes text; it stays in memory only until its text is settled (voice.ts). While the V100
// cannot be used, the symbol is red (looked at every 5 s).
//
// Options (cli.json, all optional):
//   remote  { socket, tokenFile }   the daemon with the strong model (default: $XDG_RUNTIME_DIR/opencode-asr/asr.sock,
//                                   ~/.local/state/opencode-voice/asr.token; used when the socket exists)
//   language "zh" | "en" | "auto"   vocabulary [terms]      key "alt+v"
//   silence 15000   limit 300000    ms without speech / in all, after which a recording stops by itself
//   keep DIR                        keep each recording and its text there (0600), for a private test set; off
//   voiceLog FILE                   where the details of what went wrong go (default: <state>/opencode-voice/voice.log)
//   ripple "bars" | "dots" | "scroll"   the ripple: round bars like the symbol's where pictures are drawn (default
//                                       there), braille dots from its middle to both sides (default elsewhere), or
//                                       dots scrolling away from the symbol
//   pictures false                  never draw pictures: the symbol and the ripple in braille dots everywhere
//   glyphs "braille" | "blocks" | "ascii"
//   aec false                       record the microphone as it is. By default what this machine itself plays is
//                                   taken out of the recording, by a canceller that lives only while a recording
//                                   runs. Since 0.5.1 the plugin's own (canceller.ts): the recorder gets the default
//                                   output's monitor beside the microphone, and the played signal is SUBTRACTED; the
//                                   voice is left alone, noise is not touched. When it cannot be used, voiceLog gets
//                                   one line (aec-unavailable) and the recording runs on the microphone as it is
//   aec { residue: false }          the subtraction alone, without the stage that turns down what is left of the echo
//   aec { engine: "webrtc" }        0.5.0's canceller: PipeWire's echo-cancel module in a helper process (aec.ts,
//                                   opencode-voice-aec.conf). Turns steady noise down too, and the voice with the
//                                   playback while both sound; aec { engine: "webrtc", noise: false } leaves its
//                                   noise suppression off
//   capture { command, probe }, log FILE     for tests: another recorder, and a line per step with its time
import { createEffect, createMemo, createSignal, on, onCleanup, Show } from "solid-js"
import { useTerminalDimensions } from "@opentui/solid"
import { appendFileSync, chmodSync, existsSync, mkdirSync, statSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"
import { InputRenderable, KeyEvent, MouseEvent, resolveImageRenderProtocol, TextareaRenderable, type RGBA } from "@opentui/core"
import { Inbox } from "./bar"
import { Preview, type View } from "./camera"
import { Capture, gestureOf, recording, type Gesture } from "./capture"
import { v100, type Endpoint } from "./client"
import { pressed } from "./keys"
import { cover, PICTURE_CELLS, plan, symbolOf } from "./row"
import { cellWidth } from "./text"
import { MIDDLE } from "./pixels"
import { Voice, type Snapshot, type VoiceOptions } from "./voice"
import { glyphsFor } from "./wave"

type Ctx = any

const VOCABULARY = ["OpenCode", "MCP", "Blender", "tmux", "Debian", "V100", "checkpoint", "trace", "reviewer", "ComfyUI", "Qwen", "GPU", "SSH", "kitty"]
/** Milliseconds a few words about what happened stay beside the symbol. */
const SAID = 6000
/** Milliseconds between two pictures of the ripple at most: 20 a second. */
const FRAME = 50
/** Milliseconds between two looks at the V100's state, dictating or not: the symbol is red while it cannot be used. */
const LOOK = 5000
/** Over the home page's prompt (1000), under its forms (2000) and every dialog (3000). */
const LAYER = 1500
/** How long kitty is given to tell its size in pixels before the characters are drawn instead of the pictures. */
const WAIT_FOR_PICTURES = 3000

/** With the option `log` (a file): one line per step with its time, for measuring. Never any text or sound. */
const note = (ctx: Ctx, record: Record<string, unknown>) => {
  if (!ctx.options?.log) return
  try { appendFileSync(ctx.options.log, JSON.stringify({ t: Math.round(performance.now() * 10) / 10, ...record }) + "\n") } catch {}
}

/** The voice log: what went wrong in detail (the recorder's and PipeWire's own words, error codes), one line each, in
 * a file only the user can read; never audio, never text that was said. The screen gets a few Chinese words only. */
export function voiceLog(env = process.env): string {
  return join(env.XDG_STATE_HOME ?? join(env.HOME ?? homedir(), ".local/state"), "opencode-voice", "voice.log")
}
const LOG_LIMIT = 256 * 1024
export function writeLog(file: string, record: Record<string, unknown>) {
  try {
    mkdirSync(join(file, ".."), { recursive: true, mode: 0o700 })
    let size = 0
    try { size = statSync(file).size } catch {}
    const line = JSON.stringify({ ts: new Date().toISOString(), ...record }) + "\n"
    if (size + line.length > LOG_LIMIT) writeFileSync(file, line, { mode: 0o600 })     // a full log starts over
    else appendFileSync(file, line, { mode: 0o600 })
    chmodSync(file, 0o600)
  } catch {}
}

/** The daemons to use: the ones named in the options, else the usual places when a socket is there. */
export function endpoints(options: any, env = process.env): { remote?: Endpoint } {
  const run = join(env.XDG_RUNTIME_DIR ?? `/run/user/${process.getuid?.() ?? 0}`, "opencode-asr")
  const state = join(env.XDG_STATE_HOME ?? join(env.HOME ?? homedir(), ".local/state"), "opencode-voice")
  const pick = (given: any, socket: string, tokenFile: string): Endpoint | undefined => {
    if (given === false) return undefined
    if (given?.socket) return { ...(given.tier === "cpu" ? { tier: "cpu" as const } : {}), socket: String(given.socket), tokenFile: String(given.tokenFile ?? tokenFile) }
    return existsSync(socket) ? { socket, tokenFile } : undefined
  }
  return { remote: pick(options?.remote, join(run, "asr.sock"), join(state, "asr.token")) }
}

/** The key press or click in an event the host handed to a handler; nothing else counts. A key press counts only when
 * it is a press of one of `keys`: a command run by Enter on /voice or in the palette carries Enter's event. */
const real = (event: unknown, keys: readonly string[]): Gesture | undefined => {
  if (event instanceof MouseEvent) return gestureOf(event)
  return event instanceof KeyEvent && pressed(event, keys) ? gestureOf(event) : undefined
}

const same = (a: RGBA | undefined, b: RGBA | undefined) => a === b || (Boolean(a) && Boolean(b) && a!.r === b!.r && a!.g === b!.g && a!.b === b!.b && a!.a === b!.a)
const pageOf = (route: any) => (route?.type === "session" ? `session:${route.sessionID}` : String(route?.type ?? ""))
const latin = /[A-Za-z0-9]/

export default {
  id: "voice",
  setup(ctx: Ctx) {
    const options = ctx.options ?? {}
    const glyphs = glyphsFor(process.env, options.glyphs)
    // The daemons are looked for at each start: a forward that came up later is found
    const settings: VoiceOptions = { language: options.language ?? "zh", vocabulary: options.vocabulary ?? VOCABULARY, capture: recording(options),
      silence: options.silence, limit: options.limit, keep: options.keep, patience: options.patience, timeout: options.timeout }
    const symbol = symbolOf(glyphs)
    /** Whether the terminal draws pictures (kitty, sixel) and the plugin may use them. A dialog changes nothing: the
     * host shows the pictures behind it as dark as the cells around them (never the characters in kitty for a passing state;
     * 2026-11-12, the user's kitty showed the old braille diamond: "怎么变成这样了，要之前的"). */
    const pictures = () => {
      if (options.pictures === false || glyphs === "ascii") return false
      try { return resolveImageRenderProtocol("auto", ctx.renderer?.capabilities ?? null, Boolean(ctx.renderer?.resolution)) !== "blocks" } catch { return false }
    }
    /** kitty by its own word in the environment: pictures are expected even before it has answered the capability query
     * and told its size in pixels. Until then nothing is drawn, for at most WAIT_FOR_PICTURES; only a terminal that has
     * not answered by then gets the characters (which have the same shape). */
    const kitty = options.pictures !== false && glyphs !== "ascii" && (process.env.TERM === "xterm-kitty" || Boolean(process.env.KITTY_WINDOW_ID))
    const dimmed = () => ctx.keymap.mode.current() !== "base"
    const [snap, setSnap] = createSignal<Snapshot>({ phase: "idle", live: false, open: false, levels: [], tail: [] })
    const [flash, setFlash] = createSignal(false)
    let page: string | undefined                            // the page the recording was started on
    let editor: any                                         // the composer the recording goes into
    let prompt: any                                         // the composer the symbol stands in: the last one that had the keyboard

    /** Settled text into the composer, at the cursor. Nothing else is done with it: the user decides. */
    const insert = (text: string): boolean => {
      const own = ctx.ui.prompt                             // Core 5.55 on: the host's own way in
      if (own?.insert) {
        const took = own.insert(text) !== false               // false: the host had no composer to take it
        note(ctx, { step: "text", chars: text.length, host: true, took })
        if (took) return true
      }
      const target = editor && !editor.isDestroyed ? editor : ctx.renderer.currentFocusedEditor
      if (!target || target.isDestroyed || typeof target.insertText !== "function") return false
      // After Latin letters or digits a Latin word starts with a space (only where the cursor's place is certain:
      // in plain ASCII before it)
      const before = typeof target.plainText === "string" && typeof target.cursorOffset === "number" ? target.plainText.slice(0, target.cursorOffset) : ""
      if (before && /^[\x20-\x7e\n]*$/.test(before) && latin.test(before[before.length - 1]) && latin.test(text[0])) text = " " + text
      target.insertText(text)
      setTimeout(() => {                                    // as the host does after its own inserts
        if (target.isDestroyed) return
        target.getLayoutNode?.().markDirty?.()
        ctx.renderer.requestRender()
      }, 0)
      note(ctx, { step: "text", chars: text.length })
      return true
    }
    let shown = 0, later: ReturnType<typeof setTimeout> | undefined
    const show = () => { later = undefined; shown = performance.now(); setSnap(voice.snapshot()) }
    const voice = new Voice(settings, {
      changed: () => {
        const next = voice.snapshot(), now = snap()
        if (next.phase !== now.phase) note(ctx, { step: "phase", phase: next.phase })
        if (next.message !== now.message) note(ctx, { step: "said", trouble: Boolean(next.trouble), shown: Boolean(next.message) })
        if (next.v100 !== now.v100) note(ctx, { step: "v100", reason: next.v100 ?? null })
        // A new level alone is drawn at the ripple's pace (samples arrive in bursts); anything else at once
        const only = next.phase === now.phase && next.message === now.message && next.v100 === now.v100 && next.live === now.live && next.open === now.open
          && next.tail.length === now.tail.length && next.tail.every((piece, at) => piece.text === now.tail[at].text)
        if (!only || performance.now() - shown >= FRAME) { if (later) clearTimeout(later); show() }
        else later ??= setTimeout(show, FRAME - (performance.now() - shown))
      },
      insert,
      log: (entry) => writeLog(options.voiceLog ?? voiceLog(), entry),
      refused: () => { setFlash(true); setTimeout(() => setFlash(false), 220) },
    })

    const voiceKeys = (): string[] => { const list = ctx.keymap.shortcuts?.("voice.toggle"); return list?.length ? [...list] : [options.key ?? "alt+v"] }
    /** The voice key, a click on the symbol, /voice and the palette. Without a press of the voice key or a click behind
     * it, it only says how to start. */
    /** The V100's state, looked at without a session every 5 s, and right before a recording when the last look said
     * it could not be used. */
    let looking: Promise<void> | undefined, lookTimer: ReturnType<typeof setTimeout> | undefined, stopped = false
    const look = (): Promise<void> => (looking ??= (async () => {
      const remote = endpoints(options).remote
      if (remote && snap().phase === "idle") voice.setV100(await v100(remote, options.timeout ?? 3000))
      else if (!remote) voice.setV100(undefined)
    })().finally(() => {
      looking = undefined
      if (lookTimer) clearTimeout(lookTimer)
      if (!stopped) lookTimer = setTimeout(() => void look(), LOOK)
    }))
    void look()

    let sharedMic: Capture | undefined
    const toggle = async (event: unknown) => {
      if (sharedMic) { voice.say("相机对话正在使用麦克风"); return }
      const gesture = real(event, voiceKeys())
      note(ctx, { step: "toggle", gesture: gesture?.by ?? null, phase: snap().phase })
      if (snap().phase === "arming" || snap().phase === "recording") { voice.stop(); return }
      if (snap().phase !== "idle") return
      if (!gesture) { voice.say(`按 ${voiceKeys()[0]} 或点这个符号说话`); return }
      if (!ctx.ui.prompt?.insert && ctx.renderer.currentFocusedEditor !== prompt) { voice.say("先点一下输入框，文字要放进去", true); return }
      editor = prompt
      page = pageOf(ctx.ui.router.current())
      Object.assign(settings, endpoints(options))
      if (voice.snapshot().v100) await look()               // perhaps it is back: look before saying no
      if (stopped || sharedMic || page !== pageOf(ctx.ui.router.current()) || dimmed()) return
      voice.start(gesture)
    }

    function Commands() {
      ctx.keymap.layer(() => ({
        mode: "global",
        commands: [{
          id: "voice.toggle", title: "语音输入", description: "Dictate into the composer", group: "语音", bind: options.key ?? "alt+v",
          palette: true, slash: { name: "voice" },
          run: (_input: string | undefined, event?: unknown) => {
            if (ctx.keymap.mode.current() !== "base") return false        // a dialog has the keyboard: not ours
            toggle(event)
          },
        }],
      }))
      const capturing = createMemo(() => snap().phase === "arming" || snap().phase === "recording")
      // Esc also stops, and is the only other key taken, only while the microphone is open
      ctx.keymap.layer(() => ({
        enabled: capturing,
        priority: 10,
        commands: [{ bind: "escape", title: "Stop voice input", group: "语音", run: () => { note(ctx, { step: "escape" }); voice.stop() } }],
      }))
      // Another page: the recording ends there and then, and nothing more is put anywhere
      createEffect(() => { const now = pageOf(ctx.ui.router.current()); if (snap().phase !== "idle" && page !== undefined && now !== page) voice.abort() })
      // The composer lost the keyboard (a dialog, a permission question) or is gone: the microphone closes; what was
      // said still goes into the composer if it is there
      const watch = setInterval(() => {
        if (!capturing() || ctx.ui.prompt?.insert) return
        if (!editor || editor.isDestroyed || ctx.renderer.currentFocusedEditor !== editor) voice.stop()
      }, 200)
      onCleanup(() => clearInterval(watch))
      // A few words about what happened go away by themselves
      createEffect(on(() => snap().phase === "idle" && snap().message, (message) => {
        if (!message) return
        const timer = setTimeout(() => voice.say(undefined), SAID)
        onCleanup(() => clearTimeout(timer))
      }))
      return null
    }

    /** Whether an editor is a prompt's composer (and not a dialog's one-line input). */
    const composer = (node: any) => node instanceof TextareaRenderable && !(node instanceof InputRenderable) && Boolean(node.parent?.parent)
    const visible = (node: any) => { for (let at = node; at; at = at.parent) if (at.visible === false) return false; return true }

    type Place = { left: number; right: number; label: number; top: number; surface: RGBA; padded: boolean }
    /** Where the prompt box's bottom line is on the screen now: its inner edges, its row and its surface. */
    const locate = (): Place | undefined => {
      const focused = ctx.renderer.currentFocusedEditor
      if (!dimmed() && composer(focused)) prompt = focused      // a dialog's own field is no composer
      if (!prompt || prompt.isDestroyed || !visible(prompt)) { if (prompt?.isDestroyed) prompt = undefined; return undefined }
      const inside = prompt.parent                              // the box's surface: padding, the text, the bottom line
      // What is laid out and shown (a part the host keeps for later has no place yet)
      const drawn = (node: any) => (node.getChildren?.() ?? []).filter((child: any) => typeof child.screenX === "number" && child.width > 0 && child.visible !== false)
      const rows = drawn(inside)
      const line = rows[rows.length - 1]                        // "Build · model …", with what the host puts at its right
      const surface: RGBA = inside.backgroundColor?.a ? inside.backgroundColor : ctx.theme.background.base
      if (!line || line === prompt || !(line.width > 0)) return { left: inside.screenX + 2, right: inside.screenX + inside.width - 2, label: inside.screenX + 2, top: inside.screenY + inside.height - 1, surface, padded: false }
      const parts = drawn(line)
      const own = parts.length > 1 ? parts[parts.length - 1] : undefined          // the host's own right end, if it has one
      const right = own ? own.screenX - 1 : line.screenX + line.width
      // Where the line's own words end: the right end of the last thing drawn in its first part
      const end = (node: any): number => { const inner = drawn(node); return inner.length ? Math.max(...inner.map(end)) : node.screenX + node.width }
      const label = parts[0] && parts[0] !== own ? Math.min(right, end(parts[0])) : line.screenX
      // The line's own padding row above it (the host's paddingTop={1}): always empty, the symbol's upper row
      return { left: line.screenX, right, label, top: line.screenY + line.height - 1, surface, padded: line.height >= 2 }
    }

    /** The symbol's line over the prompt box's bottom line, kept there frame by frame. */
    function Laid() {
      const [place, setPlace] = createSignal<Place>()
      // The terminal's size in pixels: asked for again by the renderer after every resize, and not announced
      const [screen, setScreen] = createSignal<{ width: number; height: number } | undefined>(undefined, { equals: (a, b) => a?.width === b?.width && a?.height === b?.height })
      const [draws, setDraws] = createSignal(pictures())
      const [patient, setPatient] = createSignal(kitty)
      const patience = setTimeout(() => setPatient(false), WAIT_FOR_PICTURES)
      onCleanup(() => clearTimeout(patience))
      const look = () => {
        const next = locate(), now = place()
        const resolution = ctx.renderer?.resolution
        setScreen(resolution?.width && resolution?.height ? { width: resolution.width, height: resolution.height } : undefined)
        // Whether pictures are drawn, asked again with every look: a terminal that answers its capability query late (a
        // busy machine) gets pictures as soon as it has answered, not text for the rest of the run
        setDraws(pictures())
        if (next?.left !== now?.left || next?.right !== now?.right || next?.label !== now?.label || next?.top !== now?.top || next?.padded !== now?.padded || !same(next?.surface, now?.surface)) setPlace(next)
      }
      look()
      ctx.renderer.on?.("frame", look)                       // after every picture: a box that moved is followed in the next one
      const timer = setInterval(look, 150)                   // and when nothing is drawn for a while
      onCleanup(() => { ctx.renderer.off?.("frame", look); clearInterval(timer) })
      const dimensions = useTerminalDimensions()
      /** A cell in pixels, when pictures are drawn; the last one known while the terminal is asked again (a resize). */
      const cell = createMemo((before: { width: number; height: number } | undefined) => {
        const resolution = screen(), { width, height } = dimensions()
        if (!draws()) return before && kitty ? before : undefined
        return resolution && width && height ? { width: resolution.width / width, height: resolution.height / height } : before
      }, undefined, { equals: (a, b) => a?.width === b?.width && a?.height === b?.height })
      /** kitty that has not yet told its size: nothing yet, rather than characters for a moment. */
      const waiting = () => !cell() && kitty && patient()
      const cells = () => (cell() ? PICTURE_CELLS : cellWidth(symbol))
      const middle = typeof options.middle === "number" && options.middle > 0 && options.middle < 1 ? options.middle : MIDDLE
      const laid = createMemo(() => {
        const at = place()
        if (!at) return undefined
        const max = Math.max(0, at.right - at.left)
        const planned = plan(snap(), max, cells())
        return { planned, over: cover(planned.width, max, at.right - at.label - 1, snap().phase === "idle" && !planned.words.length, cells()) }
      })
      return (
        <Show when={place() && laid() && laid()!.over.cells > cells() && !waiting()}>
          <box position="absolute" zIndex={LAYER} left={place()!.right - laid()!.over.cells} top={place()!.top} width={laid()!.over.cells} height={1}>
            <Inbox snap={snap()} plan={laid()!.planned} cut={laid()!.over.cut} flash={flash()} glyphs={glyphs} symbol={symbol} middle={middle} cell={cell()}
              theme={ctx.theme} surface={place()!.surface} onPress={toggle} />
          </box>
        </Show>
      )
    }

    /** With the host's own place inside the prompt box (Core 5.55): the same line, held at the box's lower right by
     * the box itself. */
    function Placed() {
      const dimensions = useTerminalDimensions()
      const laid = createMemo(() => plan(snap(), Math.max(12, Math.min(70, dimensions().width - 12)), cellWidth(symbol)))
      return (
        <box position="absolute" zIndex={10} right={0} bottom={0} width={laid().width} height={1}>
          <Inbox snap={snap()} plan={laid()} flash={flash()} glyphs={glyphs} symbol={symbol} theme={ctx.theme}
            surface={ctx.theme.decrease(ctx.theme.background.raised.base)} onPress={toggle} />
        </box>
      )
    }

    note(ctx, { step: "setup", glyphs, pictures: pictures(), kitty })
    // Core 5.55's prompt.input slot wraps only the textarea, not the box, and draws no pictures: the line stays laid
    // over the box from its own geometry, the host's slot only on request
    const slotted = Boolean(ctx.ui.prompt?.insert) && options.overlay === false
    const live = ctx.ui.panel?.registerLive?.({
      camera(event: unknown, visible: () => boolean, update: (view: View) => void) {
        if (!real(event, ["return"]) || stopped || dimmed() || (event instanceof MouseEvent && event.button !== 0)) throw new Error("请点击相机开始对话")
        const preview = new Preview(visible, update)
        preview.start()
        preview.conversation(true)
        return { stop: () => preview.stop() }
      },
      microphone(event: unknown, frame: (pcm: Uint8Array, at: number) => void, lost: () => void) {
        const gesture = real(event, ["return"])
        if (!gesture || stopped || dimmed() || (event instanceof MouseEvent && event.button !== 0)) throw new Error("请点击开麦对话")
        if (sharedMic || voice.snapshot().phase !== "idle") throw new Error("请先结束当前听写")
        const mic = sharedMic = new Capture(settings.capture)
        const close = () => {
          if (sharedMic !== mic) return
          sharedMic = undefined
          mic.stop()
        }
        try {
          mic.start(gesture, {
            frame: (pcm, at) => { if (sharedMic === mic) frame(pcm, at) },
            end: () => { if (sharedMic === mic) { sharedMic = undefined; lost() } },
          })
        } catch (error) { close(); throw error }
        return close
      },
    })
    const releases = [
      ...(live ? [live] : []),
      slotted ? ctx.ui.slot({ append: "prompt.input", render: () => <Placed /> })
        : ctx.ui.slot({ append: "app", render: () => <Laid /> }),
      ctx.ui.slot({ append: "app", render: () => <Commands /> }),
    ]
    return () => {
      stopped = true
      if (lookTimer) clearTimeout(lookTimer)
      sharedMic?.stop()
      voice.dispose()                                       // kills the recorder
      if (later) clearTimeout(later)
      for (const release of releases) release()
    }
  },
}
