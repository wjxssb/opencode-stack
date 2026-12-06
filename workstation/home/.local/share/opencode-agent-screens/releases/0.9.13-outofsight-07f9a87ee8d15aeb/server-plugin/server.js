// In sight: what an agent's shell command starts is seen by the user, in that session's side panel (2026-11-29).
//
// The user, after an agent had run a watch emulator with -no-window and driven it with adb for an hour while nothing showed
// anywhere: "无论调用什么都不能自己在后面后台偷偷做 … 至少要出现在侧栏，这样才能 agent 和人才好交互". This plugin is the shell
// half of that (agent-screens does the panel half: a window an agent's command opens is a card of its session, an adb
// device is a live card):
//
//   1. A program an agent's command starts with a window opens on the agent screen (:418), whose every window is a card of
//      the side panel, not on the user's own desktop (where it took the user's focus and was no card) - DISPLAY and
//      XAUTHORITY of the command point there while the agent screen runs.
//   2. A command that would run a program out of anyone's sight is refused before it starts, in words that say what to do
//      instead: a virtual screen of its own (Xvfb, xvfb-run, Xvnc), an emulator or VM without its window, a headless
//      browser, Blender/GIMP without their interface, Qt/SDL drawing nowhere, a display other than the agent screen,
//      Playwright tests without --headed. Batch conversions without a window (soffice --convert-to) are not programs
//      anyone works in and stay allowed.
//   3. Before a command that uses adb runs, the agent-screens feed is told ({"op": "device"}): each device it reaches is
//      shown live in the session's panel with the step (点按 (219, 300), 截屏, 运行测试 …) and a ring where it taps.
//
// Only agent commands are touched (Core gives them OPENCODE_SESSION_ID); the user's own terminals are not.

import { existsSync } from "node:fs"
import net from "node:net"
import os from "node:os"
import path from "node:path"

export const AGENT_DISPLAY = ":418"
const RUN = process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid?.() ?? 0}`
const FEED = path.join(RUN, "opencode-agent-screens", "feed.sock")
const XAUTH = path.join(os.homedir(), ".local/state/opencode-browser-private-display/Xauthority")
const SOCKET = `/tmp/.X11-unix/X${AGENT_DISPLAY.slice(1)}`
const FEED_WAIT_MS = 1500
const SHELL_TOOLS = new Set(["shell", "bash"])

const WRAPPERS = new Set(["sudo", "env", "nohup", "setsid", "exec", "command", "builtin", "time", "nice", "ionice", "stdbuf",
  "timeout", "unbuffer", "chrt", "taskset", "systemd-run", "xargs", "flock", "caffeinate", "strace", "ltrace", "gdb", "dbus-run-session"])
const SHELLS = new Set(["bash", "sh", "zsh", "dash", "fish", "ksh"])
const BROWSERS = new Set(["google-chrome", "google-chrome-stable", "google-chrome-beta", "chrome", "chromium", "chromium-browser",
  "firefox", "firefox-esr", "msedge", "microsoft-edge", "microsoft-edge-stable", "brave", "brave-browser", "opera", "vivaldi"])
const SCREENS = new Set(["Xvfb", "xvfb-run", "Xvnc", "Xdummy", "vncserver", "tigervncserver", "tightvncserver", "Xtigervnc", "x11vnc-virtual"])
const BATCH_OFFICE = new Set(["--convert-to", "--cat", "--print-to-file", "-p", "--print"])
const ASSIGN = /^[A-Za-z_][A-Za-z0-9_]*=/
const DECLARE = new Set(["export", "declare", "typeset", "local", "readonly"])
// Options of a wrapper that take the next word, and words a wrapper takes before the command (timeout's duration, …)
const WITH_ARGUMENT = {
  env: ["-u", "--unset", "-C", "--chdir", "-S", "--split-string"],
  sudo: ["-u", "--user", "-g", "--group", "-C", "-D", "-h", "-p", "-U", "-r", "-t"],
  timeout: ["-s", "--signal", "-k", "--kill-after"],
  nice: ["-n", "--adjustment"],
  ionice: ["-c", "-n", "-p", "-t"],
  stdbuf: ["-i", "-o", "-e"],
  "systemd-run": ["-p", "--property", "--unit", "-u", "--description", "--slice", "-E", "--setenv", "--working-directory", "-M", "-H", "--uid", "--gid", "--nice"],
  flock: ["-w", "--timeout", "-E", "--conflict-exit-code"],
  xargs: ["-I", "-n", "-P", "-d", "-a", "-L", "-s", "-E"],
  strace: ["-e", "-o", "-p", "-s", "-u"],
  ltrace: ["-e", "-o", "-p", "-s", "-u"],
  taskset: ["-p"],
  chrt: ["-p"],
}
const POSITIONAL = { timeout: 1, taskset: 1, chrt: 1, flock: 1 }
// Shell words that start or join compound commands: what follows them is a command all the same (Codex on #69:
// `if true; then chromium --headless; fi` was read as a program called "then").
const LEADING = new Set(["if", "then", "else", "elif", "do", "while", "until", "!", "{", "time", "coproc"])
// Words that are a clause of their own, never a program: `for n in 1 2`, `case $x in`, `fi`, `done`, `esac`, `}`.
const CLAUSES = new Set(["for", "select", "case", "fi", "done", "esac", "}", "in", "function"])
const assign = (env, word) => {
  const at = word.indexOf("=")
  env[word.slice(0, at)] = word.slice(at + 1)
}

// ---- reading a command --------------------------------------------------------------------------------------------------
/** The index of the ")" that closes the "(" at `open`, quotes and nesting followed; the text's end when there is none. */
function closing(text, open) {
  let depth = 0, quote = null
  for (let j = open; j < text.length; j++) {
    const c = text[j]
    if (quote) {
      if (c === quote) quote = null
      else if (c === "\\" && quote === '"') j++
      continue
    }
    if (c === "'" || c === '"') { quote = c; continue }
    if (c === "\\") { j++; continue }
    if (c === "(") depth++
    else if (c === ")" && --depth === 0) return j
  }
  return text.length
}

/** The commands a text runs although it is data to the shell: $( … ) and `…` in an unquoted here-document's body. */
function substitutions(text) {
  const out = []
  for (let i = 0; i < text.length; i++) {
    if (text[i] === "\\") { i++; continue }
    if (text[i] === "$" && text[i + 1] === "(") {
      const end = closing(text, i + 1)
      out.push(text.slice(i + 2, end))
      i = end
    } else if (text[i] === "`") {
      const end = text.indexOf("`", i + 1)
      out.push(text.slice(i + 1, end < 0 ? text.length : end))
      i = end < 0 ? text.length : end
    }
  }
  return out
}

/** Past the bodies of the here-documents that started on the line just ended (at: the start of the next line). Their text is
 * data, never a command; an unquoted one's substitutions run all the same and are kept in `subs`. */
function skipBodies(text, at, pending, subs) {
  let i = at
  while (pending.length) {
    const { delim, strip, quoted } = pending.shift()
    const body = []
    while (i < text.length) {
      const nl = text.indexOf("\n", i)
      const end = nl < 0 ? text.length : nl
      const line = text.slice(i, end)
      i = end + 1
      if ((strip ? line.replace(/^\t+/, "") : line) === delim) break
      body.push(line)
    }
    if (!quoted) subs.push(...substitutions(body.join("\n")))
  }
  return Math.min(i, text.length)
}

/** Words of a shell text, quotes removed, with the separators between simple commands as their own words, and {sub} for a
 * command substitution the shell runs inside double quotes or an unquoted here-document. */
export function words(text) {
  const out = [], pending = [], subs = []
  let word = null, quote = null
  const push = () => { if (word !== null) out.push(word); word = null }
  for (let i = 0; i < text.length; i++) {
    const c = text[i]
    if (quote === "'") {
      if (c === "'") quote = null
      else word += c
      continue
    }
    if (quote === '"') {
      if (c === '"') quote = null
      else if (c === "\\" && i + 1 < text.length) word += text[++i]
      else if (c === "$" && text[i + 1] === "(") {    // runs, quotes or not
        const end = closing(text, i + 1)
        out.push({ sub: text.slice(i + 2, end) })
        word += text.slice(i, end + 1)
        i = end
      } else if (c === "`") {
        const end = text.indexOf("`", i + 1)
        const stop = end < 0 ? text.length : end
        out.push({ sub: text.slice(i + 1, stop) })
        word += text.slice(i, stop + 1)
        i = stop
      } else word += c
      continue
    }
    if (c === "'" || c === '"') { quote = c; word ??= ""; continue }
    if (c === "\\" && i + 1 < text.length) { word = (word ?? "") + text[++i]; continue }
    if (c === "\n") {
      push()
      out.push({ sep: "\n" })
      if (pending.length) i = skipBodies(text, i + 1, pending, subs) - 1
      continue
    }
    if (/\s/.test(c)) { push(); continue }
    if (c === "$" && text[i + 1] === "(") { push(); out.push({ sep: "$(" }); i++; continue }
    if (c === "<" && text[i + 1] === "<" && text[i + 2] !== "<") {     // a here-document: its body is data
      push()
      i += 2
      let strip = false
      if (text[i] === "-") { strip = true; i++ }
      while (text[i] === " " || text[i] === "\t") i++
      let delim = "", quoted = false
      while (i < text.length && !/[\s;&|()<>]/.test(text[i])) {
        if (text[i] === "'" || text[i] === '"' || text[i] === "\\") quoted = true
        else delim += text[i]
        i++
      }
      i--
      if (delim) pending.push({ delim, strip, quoted })
      continue
    }
    if (";&|()`<>".includes(c)) {
      push()
      if (c === "<" || c === ">") { // a redirection's target is no command
        while (text[i + 1] === ">" || text[i + 1] === "&" || text[i + 1] === "<") i++
        out.push({ redirect: true })
      } else out.push({ sep: c })
      continue
    }
    word = (word ?? "") + c
  }
  push()
  return [...out, ...subs.map((sub) => ({ sub }))]
}

/** The simple commands of a shell text: [{argv, env}], also those inside bash -c "…" and $( … ). */
export function commands(text, depth = 0) {
  const list = []
  let current = []
  const flush = () => {
    if (current.length) list.push(current)
    current = []
  }
  const ws = words(text)
  const nested = []
  for (let i = 0; i < ws.length; i++) {
    const w = ws[i]
    if (typeof w === "object") {
      if (w.sub !== undefined) { nested.push(w.sub); continue }
      if (w.redirect) { i++; continue }        // skip the file a redirection names
      flush()
      continue
    }
    current.push(w)
  }
  flush()
  const out = []
  for (const raw of list) {
    const env = {}
    let argv = raw.slice()
    // leading assignments, then wrappers with their own options and words before the command
    for (;;) {
      while (argv.length && ASSIGN.test(argv[0])) assign(env, argv.shift())
      const head = argv[0] ? path.basename(argv[0]) : ""
      if (LEADING.has(argv[0])) {
        argv.shift()
        continue
      }
      if (CLAUSES.has(argv[0])) {
        argv = []
        break
      }
      if (DECLARE.has(head)) {
        for (const a of argv.slice(1)) if (ASSIGN.test(a)) assign(env, a)
        argv = []
        break
      }
      if (!WRAPPERS.has(head)) break
      argv.shift()
      const takes = WITH_ARGUMENT[head] ?? []
      while (argv.length && argv[0].startsWith("-") && argv[0] !== "-") {
        const option = argv.shift()
        if (option === "--") break
        if (takes.includes(option) && argv.length) {
          const value = argv.shift()
          if (head === "env" && (option === "-S" || option === "--split-string")) argv.unshift(...value.split(/\s+/).filter(Boolean))
        }
      }
      if (head === "env") while (argv.length && ASSIGN.test(argv[0])) assign(env, argv.shift())
      for (let n = POSITIONAL[head] ?? 0; n > 0 && argv.length; n--) argv.shift()
    }
    out.push({ argv, env, name: argv[0] ? path.basename(argv[0]) : "" })
    const name = argv[0] ? path.basename(argv[0]) : ""
    if (depth < 3 && SHELLS.has(name)) {
      // -c alone or among other one-letter options (bash -lc, sh -ec, bash -xec; Codex on #69): the next word is the command
      const c = argv.findIndex((a, i) => i > 0 && /^-[A-Za-z]*c[A-Za-z]*$/.test(a))
      if (c >= 0 && argv[c + 1]) out.push(...commands(argv[c + 1], depth + 1))
    }
  }
  if (depth < 3) for (const sub of nested) out.push(...commands(sub, depth + 1))
  return out
}

// ---- what is out of sight -----------------------------------------------------------------------------------------------
const refuse = (what, instead) => `Out of sight: ${what} The user could not see it or what you do in it. ${instead}`

/** Why this command would run something nobody sees, or null. */
export function outOfSight(command) {
  const assigned = {}
  for (const { argv, env, name } of commands(command)) {
    Object.assign(assigned, env)
    const args = argv.slice(1)
    const has = (...flags) => args.some((a) => flags.some((f) => a === f || a.startsWith(f + "=")))
    for (const [key, value] of Object.entries(env)) {
      const why = environmentWhy(key, value)
      if (why) return why
    }
    if (SCREENS.has(name))
      return refuse(`\`${name}\` starts a screen of its own that nobody looks at.`,
        "Start the program itself without it: whatever has a window opens on the agent screen, in the user's side panel.")
    if (name === "emulator" || /^qemu-system-/.test(name)) {
      if (/-headless$/.test(name) || has("-no-window", "-qt-hide-window", "-nographic", "-no-graphic") || args.some((a, i) => a === "-display" && args[i + 1] === "none") || has("-vnc"))
        return refuse(`\`${name}\` with ${args.find((a) => /^-(no-window|qt-hide-window|nographic|no-graphic|vnc|display)$/.test(a)) ?? "no window"} runs the device with no window.`,
          "Start it without that option: its window opens in the user's side panel, and the adb steps you take there are shown on it.")
    }
    if (BROWSERS.has(name) && args.some((a) => /^--?headless(=|$)/.test(a)))
      return refuse(`\`${name} --headless\` runs a browser nobody sees.`,
        "Use the web tools (their pages are tabs of the side panel), or start the browser without --headless: it opens on the agent screen, in the panel.")
    if (/^blender(-\d.*)?$/.test(name) && has("-b", "--background"))
      return refuse("`blender -b` runs Blender without its window.",
        "Use the blender tools (Blender's window, and its background jobs as the 「Blender 后台」 card, are in the side panel), or start blender without -b.")
    if (name === "gimp-console" || /^gimp-console/.test(name) || (/^gimp(-\d.*)?$/.test(name) && has("-i", "--no-interface")))
      return refuse("GIMP without its interface works where nobody sees it.",
        "Use the GIMP tools with mode \"gui\" (shown in the side panel), or start gimp without -i.")
    if ((name === "soffice" || name === "libreoffice" || name === "lowriter" || name === "localc" || name === "loimpress") && has("--headless") && !args.some((a) => BATCH_OFFICE.has(a.split("=")[0])))
      return refuse("`soffice --headless` without a conversion runs LibreOffice where nobody sees it.",
        "Start it without --headless to work in it (it opens in the side panel); a file conversion with --convert-to is fine headless.")
    if (name === "scrcpy" && has("--no-window", "--no-display", "-N", "--no-video-playback", "--no-playback"))
      return refuse("`scrcpy` without its window mirrors the device to nobody.",
        "Start it without that option, or simply use adb: every device you reach with adb is shown live in the side panel.")
    if (name === "VBoxHeadless" || (name === "VBoxManage" && args.includes("startvm") && args.some((a, i) => (a === "--type" && args[i + 1] === "headless") || a === "--type=headless")))
      return refuse("a headless VirtualBox VM runs where nobody sees it.", "Start it with its window (--type gui): it opens in the side panel.")
    if (/^(npx|pnpm|yarn|bunx)$/.test(name) && args[0] === "playwright" && args[1] === "test" && !has("--headed", "--ui", "--debug"))
      return refuse("`playwright test` runs its browsers headless.", "Add --headed: the browsers open on the agent screen, in the side panel.")
    if (name === "playwright" && args[0] === "test" && !has("--headed", "--ui", "--debug"))
      return refuse("`playwright test` runs its browsers headless.", "Add --headed: the browsers open on the agent screen, in the side panel.")
  }
  return null
}

function environmentWhy(key, value) {
  if (key === "DISPLAY" && value !== "" && value !== AGENT_DISPLAY)
    return refuse(`DISPLAY=${value} sends windows to a screen other than the agent screen.`,
      `Leave DISPLAY as it is (${AGENT_DISPLAY}): windows open in the user's side panel. The user's own desktop is reached only with the desktop tools.`)
  if (key === "QT_QPA_PLATFORM" && /^(offscreen|minimal|vnc)/.test(value))
    return refuse(`QT_QPA_PLATFORM=${value} draws a Qt program nowhere.`, "Leave it out: the window opens in the side panel.")
  if (key === "SDL_VIDEODRIVER" && /^(dummy|offscreen|evdev)$/.test(value))
    return refuse(`SDL_VIDEODRIVER=${value} draws an SDL program nowhere.`, "Leave it out: the window opens in the side panel.")
  if (key === "MOZ_HEADLESS" && value && value !== "0")
    return refuse("MOZ_HEADLESS runs Firefox headless.", "Leave it out: Firefox opens in the side panel.")
  return null
}

export function namesAdb(command) {
  return commands(command).some(({ name }) => name === "adb") || /(?:^|[\s;|&(`'"=])adb(?=$|[\s'";|&)])/.test(command)
}

// ---- the agent screen ---------------------------------------------------------------------------------------------------
export function agentScreen(exists = existsSync) {
  return exists(SOCKET) && exists(FEED) ? { DISPLAY: AGENT_DISPLAY, ...(exists(XAUTH) ? { XAUTHORITY: XAUTH } : {}) } : null
}

/** One request to the agent-screens feed; null when it does not answer in time. */
export function ask(request, socket = FEED, waitMs = FEED_WAIT_MS) {
  return new Promise((resolve) => {
    let done = false, buffer = ""
    const finish = (value) => { if (!done) { done = true; try { client.destroy() } catch {} resolve(value) } }
    const client = net.createConnection(socket)
    const timer = setTimeout(() => finish(null), waitMs)
    timer.unref?.()
    client.on("connect", () => client.write(JSON.stringify(request) + "\n"))
    client.on("data", (chunk) => {
      buffer += chunk.toString("utf8")
      const nl = buffer.indexOf("\n")
      if (nl >= 0) {
        clearTimeout(timer)
        try { finish(JSON.parse(buffer.slice(0, nl))) } catch { finish(null) }
      }
    })
    client.on("error", () => { clearTimeout(timer); finish(null) })
  })
}

/** What the shell hook does to one agent command: refuses it (throws) or points its windows at the agent screen. */
export async function before(invocation, options = {}) {
  const env = invocation?.env
  const session = env?.OPENCODE_SESSION_ID
  if (!env || typeof session !== "string" || typeof invocation.command !== "string") return { touched: false }
  const why = outOfSight(invocation.command)
  if (why) throw new Error(why)
  const screen = (options.screen ?? agentScreen)()
  if (screen) {
    Object.assign(env, screen)
    if (!screen.XAUTHORITY) delete env.XAUTHORITY
    delete env.WAYLAND_DISPLAY
  }
  let device = null
  if (screen && namesAdb(invocation.command))
    device = await (options.ask ?? ask)({ op: "device", session, command: invocation.command })
  return { touched: true, screen: !!screen, device }
}

/** The agent's shell tool call itself: refused before it runs, so that the agent reads why (a refusal in the shell hook
 * below reaches it only as a failed command). */
export function toolBefore(event) {
  if (!SHELL_TOOLS.has(String(event?.tool ?? ""))) return
  const command = event?.input?.command
  if (typeof command !== "string") return
  const why = outOfSight(command)
  if (why) throw new Error(why)
}

export default {
  id: "in-sight",
  setup: async (ctx) => {
    const registrations = []
    try {
      registrations.push(await ctx.tool?.hook?.("execute.before", async (event) => toolBefore(event)))
    } catch (err) {
      console.error("[in-sight] tool hook registration unavailable:", err?.message)
    }
    try {
      registrations.push(await ctx.shell?.hook?.("create.before", async (invocation) => {
        await before(invocation)
      }))
    } catch (err) {
      console.error("[in-sight] shell hook registration unavailable:", err?.message)
    }
    return () => Promise.all(registrations.map((r) => r?.dispose?.())).then(() => undefined)
  },
}
