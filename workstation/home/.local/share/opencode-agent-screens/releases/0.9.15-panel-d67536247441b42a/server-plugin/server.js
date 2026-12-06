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
//   4. (2026-11-30) A command that would put a window on the user's own desktop with no card - by handing what it opens to a
//      program already running there (gnome-terminal, nautilus, xdg-open, VS Code, a browser on the user's profile …), by
//      starting it under the user's service manager (systemd-run --user without --scope) - or that changes the desktop itself
//      out of the user's sight (gsettings set, dconf write, gnome-extensions, D-Bus calls to the shell), is refused: the user's
//      words were "桌面… 非必须就不桌面 … 不要让 agent 自己在后台自己打开一个窗口 … 用户根本看不见，也交互不了，也审计不了".
//      The panel tool shows files, pages, programs and terminals; the desktop tools act on the desktop, visibly.
//   5. While the agent screen is down, an agent command gets no display at all: a window it opens fails, in words, instead
//      of appearing on the user's own desktop with no card.
//
// Only agent commands are touched (Core gives them OPENCODE_SESSION_ID); the user's own terminals are not.

import { existsSync, readdirSync, readFileSync } from "node:fs"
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
  exec: ["-a"],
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
 * command substitution the shell runs inside double quotes or an unquoted here-document. Two sets of word indices go with
 * them (review 2026-12-01, round 4): `quoted`, words that had quotes or a backslash in them, which are never a shell's
 * reserved word (`"case" in; xdg-open …` runs a program called case, then xdg-open); `glued`, words that start right after
 * a ")" or "`", which belong to the word of a substitution that ended there (`$(date).tgz`). A "$(" or "`" separator has
 * glued: true when a word goes on into it (`x=$(…)`, `$(a)$(b)`); a "(" or "$(" separator right before another "(" has
 * arithmetic: true, a ")" right before another ")" double: true. */
export function words(text) {
  const out = [], pending = [], subs = [], quoted = new Set(), glued = new Set()
  let word = null, quote = null, marked = false, from = 0
  const begin = (i) => { if (word === null) { word = ""; from = i } }
  const push = () => {
    if (word !== null) {
      if (marked) quoted.add(out.length)
      if (from > 0 && (text[from - 1] === ")" || text[from - 1] === "`")) glued.add(out.length)
      out.push(word)
    }
    word = null
    marked = false
  }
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
    if (c === "'" || c === '"') { begin(i); quote = c; marked = true; continue }
    if (c === "\\" && i + 1 < text.length) { begin(i); marked = true; word += text[++i]; continue }
    if (c === "\n") {
      push()
      out.push({ sep: "\n" })
      if (pending.length) i = skipBodies(text, i + 1, pending, subs) - 1
      continue
    }
    if (/\s/.test(c)) { push(); continue }
    if ((c === "$" && text[i + 1] === "(") || c === "`") {
      const into = word !== null || (i > 0 && (text[i - 1] === ")" || text[i - 1] === "`"))
      push()
      out.push({ sep: c === "`" ? "`" : "$(", glued: into, ...(c === "$" && text[i + 2] === "(" ? { arithmetic: true } : {}) })
      if (c === "$") i++
      continue
    }
    if (c === "<" && text[i + 1] === "<" && text[i + 2] !== "<") {     // a here-document: its body is data
      push()
      i += 2
      let strip = false
      if (text[i] === "-") { strip = true; i++ }
      while (text[i] === " " || text[i] === "\t") i++
      let delim = "", isQuoted = false
      while (i < text.length && !/[\s;&|()<>]/.test(text[i])) {
        if (text[i] === "'" || text[i] === '"' || text[i] === "\\") isQuoted = true
        else delim += text[i]
        i++
      }
      i--
      if (delim) pending.push({ delim, strip, quoted: isQuoted })
      continue
    }
    if (";&|()<>".includes(c)) {
      push()
      if (c === "<" || c === ">") { // a redirection's target is no command
        while (text[i + 1] === ">" || text[i + 1] === "&" || text[i + 1] === "<") i++
        out.push({ redirect: true })
      } else out.push(c === "(" && text[i + 1] === "(" ? { sep: c, arithmetic: true } : c === ")" && text[i + 1] === ")" ? { sep: c, double: true } : { sep: c })
      continue
    }
    begin(i)
    word += c
  }
  push()
  const all = [...out, ...subs.map((sub) => ({ sub }))]
  all.quoted = quoted
  all.glued = glued
  return all
}

/** A scope of the shell's variables (review 2026-12-01, round 3). kind: "root", the shell that runs the text; "sub", a
 * subshell ( … ), $( … ), `…`, a pipeline's part, a background job or a child shell (bash -c): it starts from a copy of its
 * parent's variables and what it changes ends with it; "cond", a body that may never run (if/while/until/for/case, a
 * function's body, what follows && or ||): what it adds does not carry over, what it takes away or changes is taken as
 * done; "group", { … }: the shell's own, unless it is piped or in the background (then a "sub"). */
const scopeOf = (kind, parent) => ({ kind, parent })

/** Programs whose name, coming out of a substitution as a command's name, is refused (review 2026-12-01, round 4:
 * `$(command -v xdg-open) URL`): what the checks below look for by name. */
function namesProgram(word) {
  const name = path.basename(word)
  return (installed(word) && desktopProgram(name)) || CHROMIUM.has(name) ||
    FIREFOX.has(name) || BROWSERS.has(name) || SCREENS.has(name) || DESKTOP_TOOLS.has(name) || /^qdbus\d*$/.test(name) ||
    name === "emulator" || /^qemu-system-/.test(name) || /^blender(-\d.*)?$/.test(name) || /^gimp/.test(name) ||
    ["soffice", "libreoffice", "scrcpy", "VBoxHeadless", "VBoxManage"].includes(name)
}

/** Whether a command's name is the installed program of that name: a bare name (found on PATH) or one in a system install
 * folder (/usr, /bin, /sbin, /opt, /snap, flatpak's exports, ~/.local/bin). A project's own script that shares a desktop
 * program's base name (./scripts/snapshot, ./slack, bin/discord, /home/…/project/slack) is not (review round 6). Browsers,
 * Python and the emulator are still known by base name wherever they are: Playwright's chromium, a venv's python and the
 * SDK's emulator are the real programs in a folder of their own. */
function installed(word) {
  if (!word.includes("/")) return true
  const home = os.homedir()
  const full = word.replace(/^(?:~|\$HOME|\$\{HOME\})(?=\/)/, home)
  if (!full.startsWith("/")) return false
  const at = path.posix.normalize(full)
  return /^\/(?:usr|bin|sbin|opt|snap)\//.test(at) || /^\/var\/lib\/flatpak\/exports\/bin\//.test(at) ||
    [".local/bin", ".local/share/flatpak/exports/bin"].some((folder) => at.startsWith(path.join(home, folder) + "/"))
}

/** The programs that hand a window to a copy on the user's desktop, known by name: only as installed() (review round 6). */
const desktopProgram = (name) => TERMINALS.has(name) || OPENERS.has(name) || SINGLE.has(name) || SERVICES.has(name) || CODE.has(name)

/** Brace expansion of a word: `{a,b}c` gives ac and bc (review 2026-12-01, round 4: `{xdg-open,URL}` runs xdg-open URL),
 * `{x..y}` and `{x..y..step}` the sequence (round 5: `cod{e..e} .` runs code). Null when it gives more than `limit` words or
 * takes more work than `budget`, one budget for the whole expansion (round 5: alternatives that expand to nothing never
 * counted, and 90 characters took 3.8 s); `${…}` is a parameter, no brace expansion. */
function braces(word, limit = 64, budget = { left: 1 << 20 }) {
  budget.left -= word.length + 1
  if (budget.left < 0) return null
  // the pairs of braces, in one pass, with the commas each holds itself
  const stack = [], groups = []
  for (let j = 0; j < word.length; j++) {
    const c = word[j]
    if (c === "{") stack.push({ open: j, commas: [] })
    else if (c === "," && stack.length) stack[stack.length - 1].commas.push(j)
    else if (c === "}" && stack.length) { const group = stack.pop(); group.close = j; groups.push(group) }
  }
  groups.sort((x, y) => x.open - y.open)
  // the leftmost that expands; what it gives is expanded further
  for (const group of groups) {
    if (word[group.open - 1] === "$") continue
    let alternatives
    if (group.commas.length) {
      let from = group.open + 1
      alternatives = [...group.commas, group.close].map((at) => { const part = word.slice(from, at); from = at + 1; return part })
    } else {
      alternatives = sequence(word.slice(group.open + 1, group.close), limit)
      if (alternatives === undefined) continue
      if (alternatives === null) return null
    }
    const pre = word.slice(0, group.open), post = word.slice(group.close + 1), out = new Set()
    for (const alternative of new Set(alternatives)) {
      const each = braces(pre + alternative + post, limit, budget)
      if (each === null) return null
      for (const w of each) if (w !== "") { out.add(w); if (out.size > limit) return null }
    }
    return [...out]
  }
  return [word]
}

/** The words of a brace sequence `x..y[..step]` (integers, zero-padded when one is, or single letters); undefined when it is
 * none (then the braces are text), null when it is more than `limit` words. */
function sequence(inner, limit) {
  const m = /^(?:(-?\d+)\.\.(-?\d+)|([A-Za-z])\.\.([A-Za-z]))(?:\.\.(-?\d+))?$/.exec(inner)
  if (!m) return undefined
  const numbers = m[1] !== undefined
  const from = numbers ? Number(m[1]) : m[3].charCodeAt(0), to = numbers ? Number(m[2]) : m[4].charCodeAt(0)
  const step = Math.abs(Number(m[5] ?? 1)) || 1
  if (!Number.isSafeInteger(from) || !Number.isSafeInteger(to) || Math.floor(Math.abs(to - from) / step) + 1 > limit) return null
  const width = numbers && (/^-?0\d/.test(m[1]) || /^-?0\d/.test(m[2])) ? Math.max(m[1].length, m[2].length) : 0
  const out = []
  for (let v = from; from <= to ? v <= to : v >= to; v += from <= to ? step : -step) {
    if (!numbers) out.push(String.fromCharCode(v))
    else out.push(width ? (v < 0 ? "-" + String(-v).padStart(width - 1, "0") : String(v).padStart(width, "0")) : String(v))
  }
  return out
}

/** A placeholder for a word that is a substitution's output: \0 + its number in the reading's `subs` + \0 (round 5: what it
 * names is read only for a command's name, from its words, by substitutedName). */
const SUBSTITUTED = "\0"
/** What one reading of a command text shares: the substitutions met ({named, from, to, ws}) and how many more ways to read a
 * name built from them (or from variables) it may still try. */
const reading = () => ({ subs: [], budget: 1 << 16 })

/** The program a command name built from substitutions may run, "?" when there are too many ways to read it, undefined when
 * none (review 2026-12-01, round 4: `$(command -v xdg-open) URL`; round 5: `$(echo xdg)-open URL`, `$(echo xdg-ope)n URL`).
 * A substitution is taken to give one of the words written in it, or nothing; the name is what they make with the text
 * around them. Its last part after a "/" written as text is that text (`$(find . -name code -type d)/run.sh` runs run.sh). */
function substitutedName(word, ctx) {
  const pieces = []
  word.split(SUBSTITUTED).forEach((part, k) => {
    if (k % 2) { pieces.push(ctx.subs[Number(part)] ?? { named: "", from: 0, to: 0, ws: [] }); return }
    // text, with what double quotes kept of a substitution as it was written (`"$(command -v xdg-open)"`)
    let at = 0
    for (let i = 0; i < part.length; i++) {
      let end = -1, inner
      if (part[i] === "$" && part[i + 1] === "(") { end = closing(part, i + 1); inner = part.slice(i + 2, end) }
      else if (part[i] === "`") { end = part.indexOf("`", i + 1); if (end < 0) end = part.length; inner = part.slice(i + 1, end) }
      if (end < 0) continue
      const ws = words(inner)
      const named = ws.findLast((w) => typeof w === "string" && namesProgram(w))
      pieces.push(part.slice(at, i), { named: named ? path.basename(named) : "", from: 0, to: ws.length, ws })
      at = i = end + 1
      i--
    }
    pieces.push(part.slice(at))
  })
  const isSub = (piece) => typeof piece !== "string"
  const last = pieces.findLastIndex(isSub)
  if (last < 0 || pieces.slice(last + 1).join("").includes("/")) return undefined
  const subs = pieces.filter(isSub)
  if (subs.length === 1 && !pieces.some((piece) => typeof piece === "string" && piece)) return subs[0].named || undefined
  // text glued to them: every way they may make a name
  let ways = 1
  const options = []
  for (const sub of subs) {
    if (sub.to - sub.from > ctx.budget) return "?"
    ctx.budget -= sub.to - sub.from
    const option = ["", ...new Set(sub.ws.slice(sub.from, sub.to).filter((w) => typeof w === "string"))]
    options.push(option)
    ways *= option.length
    if (ways > ctx.budget) return "?"
  }
  ctx.budget -= ways
  for (let n = 0; n < ways; n++) {
    let rest = n, k = 0, candidate = ""
    for (const piece of pieces) {
      if (!isSub(piece)) { candidate += piece; continue }
      const option = options[k++]
      candidate += option[rest % option.length]
      rest = Math.floor(rest / option.length)
    }
    const name = path.basename(candidate)
    if (namesProgram(name)) return name
  }
  return undefined
}

/** A parameter expansion in a word ($x, ${x…}, $1, $@ …), and the variable it names. */
const EXPANSION = /\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*|\$[0-9@*#?$!-]/g
const expandedVariable = (expansion) => /^\$\{?[#!]?([A-Za-z_][A-Za-z0-9_]*)/.exec(expansion)?.[1]

/** The program a command name made of variables may run, "?" when there are too many ways to read it (review 2026-12-01,
 * round 5: `c=xdg-open; $c URL`): each variable is taken to hold one of the values the text assigns it, or nothing. Its last
 * part after a "/" written as text is that text (`$HOME/bin/tool`). */
function expandedName(word, values, ctx) {
  const marked = word.replace(EXPANSION, "\x01")
  if (!marked.slice(marked.lastIndexOf("/") + 1).includes("\x01")) return undefined
  const pieces = word.split(EXPANSION), found = word.match(EXPANSION) ?? []
  const options = found.map((e) => ["", ...(values.get(expandedVariable(e)) ?? [])])
  let ways = 1
  for (const option of options) { ways *= option.length; if (ways > ctx.budget) return "?" }
  ctx.budget -= ways
  for (let n = 0; n < ways; n++) {
    let rest = n, candidate = pieces[0]
    options.forEach((option, k) => {
      candidate += option[rest % option.length] + pieces[k + 1]
      rest = Math.floor(rest / option.length)
    })
    const field = candidate.trim().split(/\s+/)[0] ?? ""
    const name = path.basename(field)
    if (namesProgram(name) || (field.includes(SUBSTITUTED) && substitutedName(field, ctx))) return name
  }
  return undefined
}

/** Whether an assigned value names a program checked here (as a word of it, or what a substitution in it names). */
const holdsProgram = (value, ctx) => value.split(/\s+/).some((field) => field &&
  (namesProgram(path.basename(field)) || ((field.includes(SUBSTITUTED) || /\$\(|`/.test(field)) && substitutedName(field, ctx) !== undefined)))

/** The simple commands of a shell text: [{argv, env, name, via, depth, scope, …}], also those inside bash -c "…", eval,
 * find -exec and $( … ). depth: 0 for a command of the shell that runs the text itself; higher inside a subshell, a
 * pipeline's part, a background job or a child shell. scope: the variables it reads and changes (scopeOf above; eval runs
 * in the scope of its own command). exported: what export / declare -x give the environment ({name: value}, undefined for a
 * bare name); unexported: the names unset / export -n / declare +x take from it; unset / cleared: what env -u / env -i take
 * from this command's own; conditional: it runs only after && or ||; tracked: the variable names it sets or takes in the
 * forms above; hidden: the program a substitution that is the command's name names. */
export function commands(text, depth = 0, root = scopeOf("root", null), nesting = 0, ctx = reading()) {
  const ws = words(text)
  // A for, select or case that never closes was no construct (`"case" in; …`, a stray `for`): its words are read again as
  // commands, the fail-safe side (review 2026-12-01, round 4). Every pass makes its unclosed openers plain words.
  const plain = new Set(ws.quoted)
  let list
  for (let pass = 0; ; pass++) {
    const scanned = scan(ws, plain, root, ctx)
    list = scanned.list
    if (!scanned.unclosed.length) break
    for (const at of scanned.unclosed) plain.add(at)
    if (pass === 3) {
      ws.forEach((w, k) => { if (w === "for" || w === "select" || w === "case") plain.add(k) })
      list = scan(ws, plain, root, ctx).list
      break
    }
  }
  const out = []
  const parse = nesting < 3
  for (const { raw, scope: at, sub: inner, before: sepBefore, after: sepAfter, subs: nested } of list) {
    // what $( … ) inside double quotes or a here-document runs comes before the command
    if (parse) for (const text of nested) out.push(...commands(text, depth + 1, scopeOf("sub", at), nesting + 1, ctx))
    if (!raw.length) continue
    // a pipeline's parts and a background job run in subshells of their own; what follows && or || may not run
    const piped = sepBefore === "|" || sepAfter === "|" || sepAfter === "&"
    const andOr = sepBefore === "&&" || sepBefore === "||"
    const own = inner > 0 || piped
    simple(raw, {
      depth: depth + (own ? 1 : 0), scope: piped ? scopeOf("sub", at) : andOr ? scopeOf("cond", at) : at,
      ...(andOr ? { conditional: true } : {}),
    }, {}, out, nesting, ctx)
  }
  return out
}

/** One simple command's words (raw) read: assignments, wrappers, the program and its arguments, into `out`, with what it
 * runs itself (bash -c, eval, find -exec). */
function simple(raw, entry, inherited, out, nesting, ctx) {
  const parse = nesting < 3
  const env = { ...inherited }
  const tracked = []
  const put = (word) => {
    assign(env, word)
    tracked.push(word.slice(0, word.indexOf("=")))
    if (holdsProgram(word.slice(word.indexOf("=") + 1), ctx)) entry.holdsProgram = true
  }
  // a variable's name the shell computes (`read ${V}BACKEND`, `export ${V}X=…`): which one it sets is unknown (round 5)
  const computed = (word) => /[$`\0]/.test(word.split("=")[0])
  let argv = raw.slice()
  /** The wrappers the command runs under, with their options: systemd-run --user without --scope starts it elsewhere. */
  const via = []
  // leading assignments, then wrappers with their own options and words before the command
  for (;;) {
    while (argv.length && ASSIGN.test(argv[0])) put(argv.shift())
    if (argv.length && argv[0].includes("{") && argv[0].includes("}") && (argv[0].includes(",") || argv[0].includes(".."))) {
      const expanded = braces(argv[0])
      if (!expanded) { entry.unreadable = argv[0]; break }
      argv.splice(0, 1, ...expanded)
    }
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
      const options = argv.slice(1).filter((a) => /^[-+][A-Za-z]+$/.test(a))
      const minus = options.filter((a) => a.startsWith("-")).join("")
      const names = argv.slice(1).filter((a) => !/^[-+]/.test(a))
      if (names.some(computed)) entry.dynamic = true
      for (const a of names) {
        if (ASSIGN.test(a)) put(a)
        else if (/^[A-Za-z_][A-Za-z0-9_]*$/.test(a)) tracked.push(a)
      }
      // export, declare/typeset -x: the environment of what runs next; export -n and declare/typeset +x take a name out
      const exporting = head === "export" || ((head === "declare" || head === "typeset") && /x/.test(minus))
      const unexporting = (head === "export" && /n/.test(minus)) || (head !== "export" && options.some((a) => /^\+[A-Za-z]*x/.test(a)))
      if (unexporting) entry.unexported = names.map((a) => a.split("=")[0])
      else if (exporting) entry.exported = Object.fromEntries(names.map((a) => ASSIGN.test(a) ? [a.slice(0, a.indexOf("=")), a.slice(a.indexOf("=") + 1)] : [a, undefined]))
      argv = []
      break
    }
    if (head === "unset" && !argv.slice(1).some((a) => /^-[A-Za-z]*f/.test(a))) {
      entry.unexported = argv.slice(1).filter((a) => !a.startsWith("-"))
      if (entry.unexported.some(computed)) entry.dynamic = true
      tracked.push(...entry.unexported)
      entry.removed = true
      argv = []
      break
    }
    if (!WRAPPERS.has(head)) break
    argv.shift()
    const wrapper = { name: head, options: [], values: [], words: [] }
    via.push(wrapper)
    const takes = WITH_ARGUMENT[head] ?? []
    while (argv.length && argv[0].startsWith("-") && argv[0] !== "-") {
      const option = argv.shift()
      if (option === "--") break
      wrapper.options.push(option)
      wrapper.words.push(option)
      if (takes.includes(option) && argv.length) {
        const value = argv.shift()
        wrapper.values.push([option, value])
        wrapper.words.push(value)
        if (head === "env" && (option === "-S" || option === "--split-string")) argv.unshift(...value.split(/\s+/).filter(Boolean))
        if (head === "env" && (option === "-u" || option === "--unset")) { (entry.unset ??= []).push(value); tracked.push(value) }
      }
      if (head === "env" && /^--unset=/.test(option)) { (entry.unset ??= []).push(option.slice(8)); tracked.push(option.slice(8)) }
      if (head === "env" && /^-u./.test(option)) { (entry.unset ??= []).push(option.slice(2)); tracked.push(option.slice(2)) }   // -uNAME
      if (head === "env" && (option === "-i" || option === "--ignore-environment")) entry.cleared = true
    }
    if (head === "env" && argv[0] === "-") { argv.shift(); entry.cleared = true }
    if (head === "env") while (argv.length && ASSIGN.test(argv[0])) put(argv.shift())
    // `command -v x` / `command -V x` says whether x exists and runs nothing (review 2026-11-30: refused as if it ran x)
    if (head === "command" && wrapper.options.some((o) => /^-[A-Za-z]*[vV]/.test(o))) {
      argv = []
      break
    }
    for (let n = POSITIONAL[head] ?? 0; n > 0 && argv.length; n--) argv.shift()
  }
  const name = argv[0] ? path.basename(argv[0]) : ""
  // braces left as they are (more than could be expanded): what the name runs is unknown (round 5)
  if (!entry.unreadable && name.includes("{") && /\{[^{}]*(?:,|\.\.)[^{}]*\}/.test(name)) entry.unreadable = argv[0]
  // a command whose name is a substitution's output: unknown, refused when the substitution names a program checked here
  // (also one inside double quotes, whose text the word keeps: `"$(echo xdg-open)" URL`), alone or with text glued to it
  const hidden = argv[0] && (argv[0].includes(SUBSTITUTED) || /\$\(|`/.test(argv[0])) ? substitutedName(argv[0], ctx) : undefined
  // a command whose name is a variable's value: read by toDesktop with the values the whole text assigns (round 5)
  const expansion = argv[0] && EXPANSION.test(argv[0]) ? argv[0] : undefined
  EXPANSION.lastIndex = 0
  // what sets a variable whose name the shell computes (round 5: `read ${V}BACKEND <<< dconf`, `printf -v ${V}BACKEND`,
  // `eval "${V}BACKEND=dconf"`, `let`, `mapfile`)
  const args = argv.slice(1)
  if ((["read", "mapfile", "readarray", "eval"].includes(name) && args.some((a) => /[$`\0]/.test(a))) ||
    (name === "let" && args.some(computed)) ||
    (name === "printf" && args.some((a, i) => (a === "-v" && /[$`\0]/.test(args[i + 1] ?? "")) || (/^-v./.test(a) && /[$`\0]/.test(a)))))
    entry.dynamic = true
  out.push({ ...entry, argv, env, name, via, tracked, ...(hidden ? { hidden } : {}), ...(expansion ? { expansion } : {}) })
  if (!parse) return
  if (SHELLS.has(name)) {
    // -c alone or among other one-letter options (bash -lc, sh -ec, bash -xec; Codex on #69): the next word is the command
    const c = argv.findIndex((a, i) => i > 0 && /^-[A-Za-z]*c[A-Za-z]*$/.test(a))
    if (c >= 0 && argv[c + 1]) out.push(...commands(argv[c + 1], entry.depth + 1, scopeOf("sub", entry.scope), nesting + 1, ctx))
  }
  // eval runs its words as a command line of the shell itself (review 2026-11-30: `eval xdg-open x` went by; round 3:
  // `eval unset X` takes X from the shell running it)
  if (name === "eval" && argv.length > 1) out.push(...commands(argv.slice(1).join(" "), entry.depth, entry.scope, nesting + 1, ctx))
  // find -exec / -execdir / -ok / -okdir runs the words up to ; or + as a command of its own (review 2026-12-01, round 4)
  if (name === "find") {
    for (let k = 1; k < argv.length; k++) {
      if (!["-exec", "-execdir", "-ok", "-okdir"].includes(argv[k])) continue
      let end = k + 1
      while (end < argv.length && argv[end] !== ";" && argv[end] !== "+") end++
      if (end > k + 1) simple(argv.slice(k + 1, end), { depth: entry.depth + 1, scope: scopeOf("sub", entry.scope) }, env, out, nesting + 1, ctx)
      k = end
    }
  }
}

/** For each index of ws, the last index up to it of a word that names a program of namesProgram (-1: none): the program a
 * substitution between two indices names is found at once (a scan per substitution was quadratic when they nest). */
function lastNames(ws) {
  const last = new Int32Array(ws.length)
  let at = -1
  for (let k = 0; k < ws.length; k++) {
    if (typeof ws[k] === "string" && namesProgram(ws[k])) at = k
    last[k] = at
  }
  return last
}

/** The simple commands of words(text), as their raw words with the scope they run in; `plain`: indices of words that are
 * no reserved word. unclosed: the indices of the for/select/case openers still open at the end. */
function scan(ws, plain, root, ctx) {
  const list = []
  const frames = []                       // open compound commands and subshells: {type, scope, outer, mode, at, saved}
  let subshells = 0                       // how many of them are subshells ( … ), $( … ), `…`
  const top = () => frames[frames.length - 1]
  const scope = () => top()?.scope ?? root
  const pushFrame = (frame) => { frames.push(frame); if (frame.type === "(" || frame.type === "`") subshells++ }
  const popFrame = () => { const frame = frames.pop(); if (frame && (frame.type === "(" || frame.type === "`")) subshells--; return frame }
  let current = [], before = "", start = null, subs = []
  let funcBody = false                    // the next { or ( is a function's body
  let funcName = false                    // the next word names a function (`function name`)
  let closedGroup = null                  // a { … } just closed: piped or sent to the background, it was a subshell
  let target = 0                          // a redirection's target: 1 its first piece comes next, 2 a piece of it was read
  let afterSub = null                     // a substitution just ended: "keep" (it is a word of the command), "drop" (no word)
  const glued = ws.glued ?? new Set()
  const names = lastNames(ws)
  const flush = (after = "") => {
    const arithmetic = top()?.arithmetic
    if (current.length) {
      arithmetic?.entries.push(list.length)
      list.push({ raw: current, ...start, before, after, subs })
    }
    else if (subs.length) list.push({ raw: [], ...(start ?? { scope: scope(), sub: subshells }), before, after, subs })
    current = []
    subs = []
    start = null
  }
  const open = (type, kind, extra = {}) => {
    pushFrame({ type, scope: scopeOf(kind, scope()), outer: scope(), ...extra })
    before = ""
  }
  // $( … ), `…`, <( … ): what runs inside is a command of its own; the command around it goes on after it, the substitution
  // one of its words (review 2026-12-01, round 4: `echo $(pwd) code` was read as a command called code). No word in a
  // redirection's target, a for's list or a case's word or pattern.
  const openSub = (type, at, into, drop, inTarget) => {
    const here = { scope: scope(), sub: subshells }
    const saved = { current, start, before, subs, funcBody, funcName, here, into, drop, inTarget, at }
    const arithmetic = type === "(" && ws[at].arithmetic ? { entries: [] } : undefined     // a $( … ) inside one is not
    current = []
    start = null
    subs = []
    funcBody = funcName = false
    target = 0
    open(type, "sub", { saved, ...(arithmetic ? { arithmetic } : {}) })
  }
  // (( … )) and $(( … )): arithmetic when they close with "))" (bash reads them so; else they are subshells), their words
  // then no command and what they assign no form commands() follows (review 2026-12-01, round 4: `(( GSETTINGS_BACKEND=1 ))`).
  // Parentheses inside one belong to it; a $( … ) inside has commands of its own.
  const arithmeticAt = (starts) => top()?.arithmetic ?? (starts ? { entries: [] } : undefined)
  const settle = (frame, at) => {
    const own = frame.arithmetic
    if (!own || own.closer !== frame || !ws[at - 1]?.double) return
    for (const k of own.entries) list[k].raw = []
  }
  const closeSub = (at) => {
    flush(")")
    const frame = popFrame(), s = frame.saved
    settle(frame, at)
    ;({ current, start, before, subs, funcBody, funcName } = s)
    closedGroup = null
    target = s.inTarget ? 2 : 0
    if (s.drop) { afterSub = "drop"; return }
    const named = at > 0 ? names[at - 1] : -1
    const word = SUBSTITUTED + (ctx.subs.push({ named: named > s.at ? path.basename(ws[named]) : "", from: s.at + 1, to: at, ws }) - 1) + SUBSTITUTED
    if (s.into && current.length) current[current.length - 1] += word
    else {
      if (!current.length) start = s.here
      current.push(word)
    }
    afterSub = "keep"
  }
  for (let i = 0; i < ws.length; i++) {
    const w = ws[i]
    const f = top()
    if (typeof w === "object" && w.sub !== undefined) { subs.push(w.sub); continue }
    const was = afterSub
    afterSub = null
    if (typeof w === "object") {
      if (w.redirect) { target = 1; continue }
      let sep = w.sep
      // a substitution's end: back to the command around it
      if ((sep === ")" && f?.saved) || (sep === "`" && f?.type === "`")) { closeSub(i); continue }
      const inTarget = target === 1 || (target === 2 && w.glued)
      target = 0
      if (sep === "$(" || sep === "`" || (sep === "(" && inTarget)) {
        openSub(sep === "`" ? "`" : "(", i, w.glued, inTarget || f?.mode === "head" || f?.mode === "pattern", inTarget)
        const opened = top()
        if (opened.arithmetic && !opened.arithmetic.closer) opened.arithmetic.closer = opened
        continue
      }
      if ((sep === "|" || sep === "&") && ws[i + 1]?.sep === sep) { sep += sep; i++ }      // || and &&
      else if (sep === "&" && ws[i + 1]?.redirect) sep = "&>"                                // &>file, no background job
      else if (sep === "|" && ws[i + 1]?.sep === "&") i++                                    // |&, a pipe all the same
      if (closedGroup && (sep === "|" || sep === "&")) closedGroup.kind = "sub"
      closedGroup = null
      funcName = false                                                                        // `function;`: no name follows
      // a case's patterns: `x)`, `(x)`, `x|y)` - the ) starts an arm and closes no subshell
      if (f?.type === "case" && f.mode === "pattern") {
        if (sep === ")") { f.mode = "body"; f.scope = scopeOf("cond", f.outer); before = "" }
        continue
      }
      // ;; ;& ;;& end a case's arm
      if (f?.type === "case" && sep === ";" && (ws[i + 1]?.sep === ";" || ws[i + 1]?.sep === "&")) {
        flush(";")
        i++
        if (ws[i + 1]?.sep === "&") i++
        f.mode = "pattern"
        f.scope = f.outer
        before = ""
        continue
      }
      // a function's definition, `name ( )`: its body may never run
      if (sep === "(" && ws[i + 1]?.sep === ")") {
        if (current.length === 1 && !ASSIGN.test(current[0])) { current = []; funcBody = true }
        i++                                                // also after `function name`, or an empty array `a=()`
        continue
      }
      flush(sep)
      before = sep
      if (sep === "(") {
        const arithmetic = arithmeticAt(w.arithmetic)
        open("(", "sub", arithmetic ? { arithmetic } : {})
        if (arithmetic && !arithmetic.closer) arithmetic.closer = top()
      } else if (sep === ")") { if (f?.type === "(") settle(popFrame(), i) }
      if (sep === "(" && funcBody) funcBody = false
      continue
    }
    closedGroup = null
    // a redirection's target, and what is glued to it, is no word of the command
    if (target === 1 || (target === 2 && glued.has(i))) { target = 2; continue }
    target = 0
    // what goes on right after a substitution belongs to its word
    if (was && glued.has(i)) {
      if (was === "keep" && current.length) current[current.length - 1] += w
      continue
    }
    const reserved = !plain.has(i)
    // the words of a for's or select's list and of a case's word: no command (what they substitute is)
    if (f?.mode === "head") {
      // a for's list that names a program: a loop variable may hold it (round 5: `for c in xdg-open; do $c URL; done`)
      if (f.type === "loop" && namesProgram(w)) ctx.listsProgram = true
      if (f.type === "loop" && reserved) {
        f.count = (f.count ?? 0) + 1
        // the list ends at `do` or `{` after ; or a newline, or right after the name (`for x do`, `for x in a; { …; }`)
        if ((w === "do" || w === "{") && (ws[i - 1]?.sep === ";" || ws[i - 1]?.sep === "\n" || f.count === 2)) {
          f.mode = undefined
          f.scope = scopeOf("cond", f.outer)
          if (w === "{") f.type = "{"
          before = ""
        }
      } else if (f.type === "case" && w === "in" && reserved) f.mode = "pattern"
      continue
    }
    if (f?.type === "case" && f.mode === "pattern") {
      if (w === "esac" && reserved) popFrame()
      continue
    }
    if (funcName) { funcName = false; funcBody = true; continue }
    if (!current.length && reserved) {
      // shell words that open, divide or close a compound command
      const branch = () => { f.scope = scopeOf("cond", f.outer); before = "" }
      if (w === "if") { open("if", "cond"); continue }
      if ((w === "then" || w === "elif" || w === "else") && f?.type === "if") { branch(); continue }
      if (w === "fi" && f?.type === "if") { popFrame(); continue }
      if (w === "while" || w === "until") { open("loop", "cond"); continue }
      if (w === "for" || w === "select") { open("loop", "cond", { mode: "head", at: i }); continue }
      if (w === "do" && f?.type === "loop") { branch(); continue }
      if (w === "done" && f?.type === "loop") { popFrame(); continue }
      if (w === "case") { open("case", "cond", { mode: "head", at: i }); continue }
      if (w === "esac" && f?.type === "case") { popFrame(); continue }
      if (w === "function") { funcName = true; continue }
      if (w === "{") {
        open("{", funcBody || before === "&&" || before === "||" ? "cond" : "group")
        funcBody = false
        continue
      }
      if (w === "}" && f?.type === "{") { popFrame(); if (f.scope.kind === "group") closedGroup = f.scope; continue }
      if (w === "!") continue
    }
    if (!current.length) start = { scope: scope(), sub: subshells }
    current.push(w)
  }
  flush()
  const unclosed = frames.filter((frame) => frame.at !== undefined).map((frame) => frame.at)
  // a substitution left open: the command around it is a command all the same
  while (frames.length) {
    const { saved } = popFrame()
    if (saved?.current.length) list.push({ raw: saved.current, ...(saved.start ?? saved.here), before: saved.before, after: "", subs: saved.subs })
  }
  return { list, unclosed }
}

// ---- what is out of sight -----------------------------------------------------------------------------------------------
const refuse = (what, instead) => `Out of sight: ${what} The user could not see it or what you do in it. ${instead}`

// ---- what lands on the user's own desktop ------------------------------------------------------------------------------
const onDesktop = (what, instead) =>
  `Out of sight: ${what} It would open on the user's own desktop, as no card of the side panel, where they neither expected it nor can follow what you do in it. ${instead}`
const PANEL = "Show it in the side panel instead: the panel tool's open takes a file, a folder, a web page, a program or a terminal, and the user sees it there and can mark it."
const DESKTOP = "When the task really is on the user's own desktop (they asked for it there), use desktop_look, then desktop_act (\"open\" starts an application), and desktop_look with compare after it."
/** Terminals that hand a new window to the one server already running on the user's desktop. */
const TERMINALS = new Set(["gnome-terminal", "gnome-terminal.wrapper", "kgx", "gnome-console", "ptyxis", "tilix", "xfce4-terminal", "mate-terminal",
  "konsole", "terminator", "x-terminal-emulator"])
/** Openers: whatever they open goes to the user's default program, mostly a copy already running on their desktop. */
const OPENERS = new Set(["xdg-open", "gnome-open", "exo-open", "kde-open", "kde-open5", "kde-open6", "kioclient", "kioclient5", "kioclient6",
  "sensible-browser", "x-www-browser", "www-browser", "gtk-launch", "gtk4-launch", "dex", "mimeopen"])
/** Single-copy programs: a second start hands its file or window to the copy running on the user's desktop (D-Bus, a socket). */
const SINGLE = new Set(["nautilus", "nemo", "thunar", "caja", "dolphin", "gedit", "gnome-text-editor", "evince", "papers", "eog", "loupe",
  "totem", "showtime", "gnome-calculator", "gnome-system-monitor", "gnome-control-center", "gnome-tweaks", "dconf-editor", "seahorse",
  "file-roller", "baobab", "gnome-disks", "gnome-clocks", "yelp", "gnome-characters", "gnome-logs", "gnome-font-viewer", "gnome-extensions-app",
  "gnome-maps", "gnome-weather", "gnome-calendar", "gnome-contacts", "gnome-software", "simple-scan", "snapshot", "cheese", "rhythmbox",
  "lollypop", "shotwell", "gnome-boxes", "epiphany", "geary", "wechat", "qq", "telegram-desktop", "discord", "slack", "spotify", "steam",
  "obsidian", "zotero", "thunderbird"])
/** VS Code and its forks: one copy per user, a second start hands its folder to it. */
const CODE = new Set(["code", "code-insiders", "code-oss", "codium", "vscodium", "cursor", "windsurf"])
/** What VS Code (and a fork) answers in the terminal, opening no window. */
const CODE_ANSWERS = /^(-v|--version|-h|--help|-s|--status|--list-extensions|--show-versions|--install-extension|--uninstall-extension|--locate-extension)$/
/** Asking a program for its version or its help opens no window, whatever the program (review 2026-11-30). */
const ANSWERS = /^(--version|-h|--help|--help-[a-z-]+)$/

/** Programs the session bus starts as unique applications (Exec=… --gapplication-service): a second start of one hands its
 * window to the copy on the user's desktop. Read once from the D-Bus service files; the list above covers the usual ones. */
export function gapplicationServices(folders = ["/usr/share/dbus-1/services", "/usr/local/share/dbus-1/services",
  path.join(os.homedir(), ".local/share/dbus-1/services")]) {
  const found = new Set()
  for (const folder of folders) {
    let names = []
    try { names = readdirSync(folder) } catch { continue }
    for (const file of names) {
      if (!file.endsWith(".service")) continue
      try {
        const exec = /^Exec=(\S+)\s.*--gapplication-service/m.exec(readFileSync(path.join(folder, file), "utf8"))
        if (exec) found.add(path.basename(exec[1]))
      } catch {}
    }
  }
  return found
}
const SERVICES = (() => { try { return gapplicationServices() } catch { return new Set() } })()

const CHROMIUM = new Set(["google-chrome", "google-chrome-stable", "google-chrome-beta", "chrome", "chromium", "chromium-browser", "msedge",
  "microsoft-edge", "microsoft-edge-stable", "brave", "brave-browser", "opera", "vivaldi"])
const FIREFOX = new Set(["firefox", "firefox-esr"])
/** Names on the user's session bus that belong to their desktop or to a program running on it. */
const GNOME_BUS = /\b(?:org\.gnome\.|org\.freedesktop\.(?:ScreenSaver|portal|Notifications|login1|FileManager1|Application)\b|ca\.desrt\.dconf|org\.kde\.|org\.mozilla\.|org\.chromium\.)/
const PYTHON = /^python[0-9.]*$/

/** The subcommand: the first word that is no option (`takes`: options whose value is the next word). */
function subcommand(args, takes = []) {
  for (let i = 0; i < args.length; i++) {
    if (takes.includes(args[i])) { i++; continue }
    if (!args[i].startsWith("-")) return args[i]
  }
  return undefined
}

/** D-Bus methods that only read: asking them changes nothing of the user's desktop (review 2026-12-01). */
const BUS_READS = new Set(["org.freedesktop.DBus.Introspectable.Introspect", "org.freedesktop.DBus.Properties.Get",
  "org.freedesktop.DBus.Properties.GetAll", "org.freedesktop.DBus.Peer.Ping", "org.freedesktop.DBus.Peer.GetMachineId"])
/** Whether a D-Bus command line only lists names or calls a method of BUS_READS. qdbus with fewer than three words lists
 * services, paths or members; its third word may also be a bare property name, which with a value sets it. */
function positionals(args, takes = [], from = 0) {
  const out = []
  for (let i = from; i < args.length; i++) {
    if (takes.includes(args[i])) { i++; continue }
    if (!args[i].startsWith("-")) out.push(args[i])
  }
  return out
}
function busReads(name, args) {
  const positional = (from, takes = []) => positionals(args, takes, from)
  if (/^qdbus\d*$/.test(name)) {
    const words = positional(0, ["--bus"])
    return words.length < 3 || BUS_READS.has(words[2])
  }
  if (name === "dbus-send") {
    const words = positional(0)
    return words.length < 2 || BUS_READS.has(words[1])
  }
  if (name === "gdbus") {
    // GOption: the last --method / -m given is the one called (review 2026-12-01, round 3)
    let method
    for (let i = 0; i < args.length; i++) {
      if (args[i] === "--method" || args[i] === "-m") method = args[++i]
      else if (args[i].startsWith("--method=")) method = args[i].slice(9)
    }
    return BUS_READS.has(method)
  }
  if (name === "busctl") {
    const at = args.indexOf("call")
    const words = at < 0 ? [] : positional(at + 1)
    return words.length >= 4 && BUS_READS.has(`${words[2]}.${words[3]}`)
  }
  return false
}

/** Options of a terminal (gnome-terminal, kgx, ptyxis, konsole, tilix, xfce4-terminal, mate-terminal, terminator) whose
 * value is the next word. One a terminal reads as a flag only makes its --version count as no answer: refused, the safe side. */
const VALUED = new Set(["--title", "-t", "-T", "--working-directory", "--workdir", "-w", "-d", "--profile", "-p", "--geometry", "-g",
  "--role", "-r", "--zoom", "--tab-with-profile", "--window-with-profile", "--class", "--name", "--display", "--load-config", "--app-id",
  "--fd", "--layout", "-l", "--config", "--classname", "-c", "--icon", "-I", "--font", "--action", "-s", "--session", "--startup-id",
  "--tab-title", "--hold-title", "--group", "--profile-dir"])
/** Whether a terminal or an opener is asked only for its version or help: among its own options, before what it runs
 * (--, -e, -x, --command …) or the first word that is no option (review 2026-12-01: `gnome-terminal -- htop --version`). */
function ownAnswers(args) {
  for (let i = 0; i < args.length; i++) {
    const a = args[i]
    if (VALUED.has(a)) { i++; continue }       // --title --version: a title, no question (review 2026-12-01, round 3)
    if (a === "--" || a === "-e" || a === "-x" || a === "--command" || a.startsWith("--command=") || a === "--execute" || !a.startsWith("-")) return false
    if (ANSWERS.test(a)) return true
  }
  return false
}

/** The DISPLAY that systemd-run's own -E/--setenv give the program: the last one counts (review 2026-12-01). */
function setDisplay(wrapper) {
  let display
  const ws = wrapper.words
  for (let i = 0; i < ws.length; i++) {
    let value
    if (ws[i] === "-E" || ws[i] === "--setenv") value = ws[++i]
    else if (ws[i].startsWith("--setenv=")) value = ws[i].slice(9)
    else if (/^-E./.test(ws[i])) value = ws[i].slice(2)
    if (value !== undefined && /^DISPLAY(=|$)/.test(value)) display = value.slice(8)
  }
  return display
}

/** Settings backends of GIO that never write the user's dconf; any other name (empty, unknown) falls back to dconf. */
const OWN_BACKENDS = new Set(["memory", "keyfile", "null"])
/** Programs that change the desktop or ask a program on it (a substitution that names one, as a command's name, is refused). */
const DESKTOP_TOOLS = new Set(["gsettings", "dconf", "gnome-extensions", "gnome-shell-extension-tool", "gdbus", "busctl", "dbus-send",
  "gio", "gapplication", "flatpak"])
/** The variables toDesktop follows through the shell's scopes (only these: a scope's copy stays small; review 2026-12-01,
 * round 4: thousands of exports with a scope per && made a 95 KB command take 12 s). */
const FOLLOWED = ["GSETTINGS_BACKEND"]
/** Where a name occurs in a text as a variable's name, other than where its value is only read ($X, ${X}, ${X:-…},
 * ${#X} …; review 2026-12-01, round 5: `echo $GSETTINGS_BACKEND` changes nothing). */
const occurrences = (text, name) => (text.match(new RegExp(`(?<![A-Za-z0-9_])${name}(?![A-Za-z0-9_])`, "g"))?.length ?? 0) -
  (text.match(new RegExp(`\\$${name}(?![A-Za-z0-9_])|\\$\\{#?${name}(?=\\}|:?[-+])`, "g"))?.length ?? 0)

/** Whether a D-Bus command line talks to the user's session bus (where their desktop and its programs are). */
function sessionBus(name, args) {
  const has = (...flags) => args.some((a) => flags.some((f) => a === f || a.startsWith(f + "=")))
  if (name === "gdbus") return has("--session", "-e", "--address", "-a")                 // -e is --session; one of them is required
  if (name === "busctl") return has("--user", "--address")                                 // the system bus unless --user
  if (name === "dbus-send" || /^qdbus\d*$/.test(name)) return !has("--system", "--peer")   // the session bus unless told otherwise
  return false
}

/** Why this command would put a window on the user's own desktop, or change the desktop out of their sight; null when not. */
export function toDesktop(command, display = AGENT_DISPLAY) {
  // The environment a program gets: what the shell running the text has exported (export / declare -x, not taken back by
  // unset / export -n, not inside a subshell or a child shell), then env -i / -u, then its own assignments in front of it
  // or env's, which are that command's alone (Codex on #73: `env GSETTINGS_BACKEND=memory true; gsettings set …` went by;
  // review 2026-12-01: a bare `X=v;` reaches no child, `(export X=v)` and `bash -c 'export X=v'` end with their shell).
  // Each scope has its own copy (review 2026-12-01, round 3: a subshell, bash -c and a body that may not run, see scopeOf);
  // only the variables of FOLLOWED are kept.
  const states = new Map(), open = []
  const copy = (state) => ({ shell: { ...state.shell }, exported: new Set(state.exported) })
  const close = () => {
    const scope = open.pop(), child = states.get(scope), parent = states.get(open[open.length - 1])
    states.delete(scope)
    if (!parent) return
    if (scope.kind === "group") Object.assign(parent, child)
    else if (scope.kind === "cond") {
      // what may not have happened: only what is the same either way stays
      for (const key of Object.keys(parent.shell)) if (child.shell[key] !== parent.shell[key]) delete parent.shell[key]
      for (const key of parent.exported) if (!child.exported.has(key)) parent.exported.delete(key)
    }
  }
  const ctx = reading()
  const list = commands(command, 0, scopeOf("root", null), 0, ctx)
  // The values the text assigns each variable, for a command whose name is a variable (round 5: `c=xdg-open; $c URL`), and
  // whether any of them names a program checked here (then such a command is refused whatever variable it reads).
  const values = new Map()
  for (const entry of list) {
    for (const [key, value] of [...Object.entries(entry.env), ...Object.entries(entry.exported ?? {})])
      if (value !== undefined) values.set(key, [...(values.get(key) ?? []), value])
  }
  const programAssigned = ctx.listsProgram || list.some((entry) => entry.holdsProgram)
  // A followed variable set in any other way than the forms commands() reads (+=, read, printf -v, a for's name, ${X:=v},
  // let, mapfile, an arithmetic …), or a script sourced (`source f`, `. f`) may set it to anything (review 2026-12-01,
  // round 4): its value is unknown from there on.
  const unknown = new Set(FOLLOWED.filter((name) =>
    occurrences(command, name) > list.reduce((n, entry) => n + entry.tracked.filter((t) => t === name).length, 0)))
  for (const entry of list) {
    const { argv, env, name, via } = entry
    if (entry.unreadable)
      return refuse(`a command whose name is a brace expansion too large to read (\`${entry.unreadable.slice(0, 40)}\`) may run any program.`,
        "Name the program itself. " + PANEL)
    if (entry.hidden)
      return refuse(entry.hidden === "?" ? "a command whose name substitutions give may run any program; there are too many ways to read it."
        : `a command whose name a substitution gives runs \`${entry.hidden}\`, unseen by this check.`, "Name the program itself. " + PANEL)
    if (entry.expansion) {
      const held = programAssigned ? "a program" : expandedName(entry.expansion, values, ctx)
      if (held)
        return refuse(held === "?" ? "a command whose name variables give may run any program; there are too many ways to read it."
          : `a command whose name is a variable (\`${entry.expansion}\`) runs ${held === "a program" ? "a program the command assigns to a variable" : `\`${held}\``}, unseen by this check.`,
          "Name the program itself. " + PANEL)
    }
    if (name === "source" || name === ".") for (const key of FOLLOWED) unknown.add(key)
    // the scopes from the innermost one already open to the command's own (each found once: linear in the text)
    const missing = []
    let reached = entry.scope
    while (reached && !states.has(reached)) { missing.push(reached); reached = reached.parent }
    while (open.length && open[open.length - 1] !== reached) close()
    for (let k = missing.length - 1; k >= 0; k--) {
      states.set(missing[k], open.length ? copy(states.get(open[open.length - 1])) : { shell: {}, exported: new Set() })
      open.push(missing[k])
    }
    const state = states.get(entry.scope)
    const assigned = {}
    for (const key of FOLLOWED) {
      if (!entry.cleared && state.exported.has(key) && key in state.shell) assigned[key] = state.shell[key]
      if (entry.unset?.includes(key)) delete assigned[key]
      if (unknown.has(key)) assigned[key] = undefined
      // set on the command itself (inline, or env's), it is what the command gets, however it was set before (round 5)
      if (key in env) assigned[key] = env[key]
    }
    if (!name) {
      for (const key of FOLLOWED) {
        if (entry.exported && key in entry.exported) {
          if (entry.exported[key] !== undefined) state.shell[key] = entry.exported[key]
          state.exported.add(key)
        } else if (!entry.exported && key in env) state.shell[key] = env[key]
        if (entry.unexported?.includes(key)) {
          state.exported.delete(key)
          if (entry.removed) delete state.shell[key]
        }
      }
    }
    // a variable whose name the shell computes may be one followed: its value is unknown from here on, in this scope (round 5)
    if (entry.dynamic) for (const key of FOLLOWED) delete state.shell[key]
    const args = argv.slice(1)
    const has = (...flags) => args.some((a) => flags.some((f) => a === f || a.startsWith(f + "=")))
    // Under the user's service manager (not a --scope of this command) a program gets the manager's own DISPLAY and session
    // bus, the user's: whatever it is, it is refused unless the command gives it the agent screen itself.
    const userManager = via.find((w) => w.name === "systemd-run" && w.options.includes("--user") && !w.options.includes("--scope"))
    if (userManager && name) {
      const given = setDisplay(userManager)
      if (given === undefined || !agentDisplay(resolvedDisplay(given, display)))
        return onDesktop(`\`systemd-run --user\` without --scope starts \`${name}\` under the user's service manager, with the display and session of their desktop.`,
          "Run it directly (with background:true when it must outlive the call), or add --scope: then it runs as part of this command and a window it opens is on the agent screen, in the side panel.")
    }
    const answers = args.some((a) => ANSWERS.test(a))
    // a project's own script named like a desktop program is none of them (review round 6)
    const listed = argv[0] && installed(argv[0]) ? name : ""
    if (TERMINALS.has(listed) && !ownAnswers(args))
      return onDesktop(`\`${name}\` hands its window to the terminal server already running on the user's desktop.`,
        "For a terminal the user can watch and type in, use the panel tool's open with terminal:true; to run a command, run it with your shell tool. " + DESKTOP)
    if (((OPENERS.has(listed) && !ownAnswers(args)) || (name === "gio" && ["open", "launch"].includes(args[0]))))
      return onDesktop(`\`${name === "gio" ? "gio " + args[0] : name}\` hands what it opens to the user's default program, a copy running on their desktop.`, PANEL)
    // -m alone or after other one-letter options (-Im webbrowser, -Imwebbrowser; review 2026-12-01)
    const module = (a, i) => { const m = /^-[bBdEhiIOPqRsSuvx]*m(.*)$/.exec(a); return m ? (m[1] || args[i + 1]) : undefined }
    if (PYTHON.test(name) && args.some((a, i) => module(a, i) === "webbrowser" || (/^-[A-Za-z]*c$/.test(a) && /\bwebbrowser\b/.test(args[i + 1] ?? ""))))
      return onDesktop("Python's webbrowser hands the page to the user's default browser, a copy running on their desktop.",
        "Use the web tools (web_open: the agent's own Chrome, its pages are tabs of the side panel).")
    if (name === "flatpak" && subcommand(args, ["--installation", "--arch", "--branch", "--command", "--runtime"]) === "run")
      return onDesktop("`flatpak run` starts the app with the user's desktop session: its window and its single copy are theirs.", `${PANEL} ${DESKTOP}`)
    if (name === "gapplication" && ["launch", "action"].includes(args[0]))
      return onDesktop(`\`gapplication ${args[0]}\` asks the application on the user's session bus, a copy on their desktop.`, `${PANEL} ${DESKTOP}`)
    if (CODE.has(listed) && !args.some((a) => CODE_ANSWERS.test(a)))
      return onDesktop(`\`${name}\` hands a second start to the copy that runs (or starts one) on the user's desktop session.`, `${PANEL} ${DESKTOP}`)
    if ((SINGLE.has(listed) || SERVICES.has(listed)) && !answers)
      return onDesktop(`\`${name}\` hands a second start to the copy that runs (or starts one) on the user's desktop session.`, `${PANEL} ${DESKTOP}`)
    if (CHROMIUM.has(name) && !has("--user-data-dir") && !has("--headless") && !has("--version", "--help"))
      return onDesktop(`\`${name}\` without --user-data-dir opens on the user's own browser profile, in the copy running on their desktop.`,
        "Use the web tools (web_open: the agent's own Chrome, its pages are tabs of the side panel).")
    if (FIREFOX.has(name) && !(has("--profile", "-profile", "-P") && has("--no-remote", "-no-remote", "--new-instance", "-new-instance")) && !has("-headless", "--headless", "--version", "-v", "--help", "-h"))
      return onDesktop(`\`${name}\` without its own profile and --no-remote opens in the user's own Firefox.`, "Use the web tools (web_open): their pages are tabs of the side panel.")
    // The desktop itself: what it looks like and how it behaves are the user's, changed only where they see it. A settings
    // backend of its own (GSETTINGS_BACKEND=memory, keyfile, null) is no change of theirs; dconf compile only writes a file.
    // Reading over D-Bus (listing, Introspect, Properties.Get, Peer.Ping) changes nothing either.
    const sub = subcommand(args, name === "gsettings" ? ["--schemadir"] : name === "busctl" ? ["-H", "--host", "-M", "--machine"] : [])
    // Under xargs the words that follow come from its input: a verb not on the command line may be any (round 3)
    const unknownVerb = via.some((w) => w.name === "xargs") && (
      (["gsettings", "dconf", "gnome-extensions", "gdbus", "busctl"].includes(name) && sub === undefined) ||
      (name === "dbus-send" && positionals(args).length < 2) || (/^qdbus\d*$/.test(name) && positionals(args, ["--bus"]).length < 3))
    const setting = (unknownVerb && !(name === "gsettings" && OWN_BACKENDS.has(assigned.GSETTINGS_BACKEND))) ||
      (name === "gsettings" && ["set", "reset", "reset-recursively"].includes(sub) && !OWN_BACKENDS.has(assigned.GSETTINGS_BACKEND)) ||
      (name === "dconf" && ["write", "reset", "load", "update"].includes(sub)) ||
      (name === "gnome-extensions" && ["enable", "disable", "install", "uninstall", "reset", "prefs"].includes(sub)) ||
      (name === "gnome-shell-extension-tool") ||
      (name === "busctl" && sessionBus(name, args) && args.some((a) => ["call", "set-property", "emit"].includes(a)) && GNOME_BUS.test(args.join(" ")) && !busReads(name, args)) ||
      (name === "gdbus" && ["call", "emit"].includes(sub) && sessionBus(name, args) && GNOME_BUS.test(args.join(" ")) && !(sub === "call" && busReads(name, args))) ||
      ((name === "dbus-send" || /^qdbus\d*$/.test(name)) && sessionBus(name, args) && GNOME_BUS.test(args.join(" ")) && !busReads(name, args))
    if (setting)
      return onDesktop(`\`${name} ${sub ?? ""}\` changes the user's own desktop, or asks a program on it, where they do not see it happen.`,
        "Change it where they see it: desktop_look, then desktop_act in the program that owns the setting (Settings, Tweaks, the extension's own window), and desktop_look with compare after it; or tell them the exact command and let them run it.")
  }
  return null
}

/** Why this command would run something nobody sees, or null. */
export function outOfSight(command, display = AGENT_DISPLAY) {
  const desktop = toDesktop(command, display)
  if (desktop) return desktop
  for (const { argv, env, name } of commands(command)) {
    const args = argv.slice(1)
    const has = (...flags) => args.some((a) => flags.some((f) => a === f || a.startsWith(f + "=")))
    for (const [key, value] of Object.entries(env)) {
      const why = environmentWhy(key, value, display)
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

/** The agent screen, or one of its screen numbers (:418.0; review round 6). */
const agentDisplay = (value) => new RegExp(`^${AGENT_DISPLAY}(\\.\\d+)?$`).test(value)

/** What a DISPLAY word gives when the command runs with DISPLAY = `current` (null: unset): `$DISPLAY`, `${DISPLAY}` and
 * `${DISPLAY:-w}`, `${DISPLAY-w}`, `${DISPLAY:=w}`, `${DISPLAY=w}`, `${DISPLAY:+w}`, `${DISPLAY+w}` with a plain w; any other
 * word as it is (one with an expansion left in it is no screen anyone knows, and refused). Agent commands get DISPLAY only
 * from this plugin: the agent screen while it runs, else none (review round 6: `export DISPLAY=${DISPLAY:-:0}` was refused). */
function resolvedDisplay(value, current) {
  if (value === "$DISPLAY" || value === "${DISPLAY}") return current ?? ""
  const m = /^\$\{DISPLAY(:?)([-=+])([^$`{}]*)\}$/.exec(value)
  if (!m) return value
  const set = current !== null && current !== undefined && (m[1] ? current !== "" : true)
  return m[2] === "+" ? (set ? m[3] : "") : set ? current : m[3]
}

function environmentWhy(key, value, display = AGENT_DISPLAY) {
  if (key === "DISPLAY") value = resolvedDisplay(value, display)
  if (key === "DISPLAY" && value !== "" && !agentDisplay(value))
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
  const screen = (options.screen ?? agentScreen)()
  // checked with the DISPLAY the command gets: the agent screen, or none while it is down (review round 6)
  const why = outOfSight(invocation.command, screen ? screen.DISPLAY : null)
  if (why) throw new Error(why)
  if (screen) {
    Object.assign(env, screen)
    if (!screen.XAUTHORITY) delete env.XAUTHORITY
  } else {
    // The agent screen is down: a window the command opens fails, saying it has no display, instead of appearing on the
    // user's own desktop as no card of the side panel.
    delete env.DISPLAY
    delete env.XAUTHORITY
  }
  delete env.WAYLAND_DISPLAY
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
