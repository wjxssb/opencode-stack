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

import { createHash } from "node:crypto"
import { chmodSync, existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs"
import net from "node:net"
import os from "node:os"
import path from "node:path"

export const AGENT_DISPLAY = ":418"
const RUN = process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid?.() ?? 0}`
const FEED = path.join(RUN, "opencode-agent-screens", "feed.sock")
const UNSEEN = path.join(RUN, "opencode-agent-screens", "unseen.json")
const UNSEEN_FRESH_MS = 60_000
const XAUTH = path.join(os.homedir(), ".local/state/opencode-browser-private-display/Xauthority")
const SOCKET = `/tmp/.X11-unix/X${AGENT_DISPLAY.slice(1)}`
const FEED_WAIT_MS = 1500
const SHELL_TOOLS = new Set(["shell", "bash"])

const WRAPPERS = new Set(["sudo", "env", "nohup", "setsid", "exec", "command", "builtin", "time", "nice", "ionice", "stdbuf",
  "timeout", "unbuffer", "chrt", "taskset", "systemd-run", "xargs", "flock", "caffeinate", "strace", "ltrace", "gdb", "dbus-run-session",
  // (2026-12-03) what runs a program in a space of its own is looked through too: `unshare … sh -c 'Xvfb …'`, `bwrap … Xvfb`
  "unshare", "bwrap", "firejail", "doas", "pkexec", "fakeroot", "nsenter"])
const SHELLS = new Set(["bash", "sh", "zsh", "dash", "fish", "ksh"])
const BROWSERS = new Set(["google-chrome", "google-chrome-stable", "google-chrome-beta", "chrome", "chromium", "chromium-browser",
  "firefox", "firefox-esr", "msedge", "microsoft-edge", "microsoft-edge-stable", "brave", "brave-browser", "opera", "vivaldi"])
const SCREENS = new Set(["Xvfb", "xvfb-run", "Xvnc", "Xdummy", "vncserver", "tigervncserver", "tightvncserver", "Xtigervnc", "x11vnc-virtual",
  "Xorg", "Xwayland", "xvfb-maybe"])
/** Browsers that have no window at all. */
const WINDOWLESS = new Set(["chrome-headless-shell", "headless_shell"])
const BATCH_OFFICE = new Set(["--convert-to", "--cat", "--print-to-file", "-p", "--print"])
const ASSIGN = /^[A-Za-z_][A-Za-z0-9_]*\+?=/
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
  unshare: ["--map-user", "--map-group", "--map-users", "--map-groups", "--propagation", "--setgroups", "-R", "--root", "-w", "--wd",
    "-S", "--setuid", "-G", "--setgid", "--monotonic", "--boottime", "--load-interp"],
  bwrap: ["--tmpfs", "--proc", "--dev", "--dir", "--mqueue", "--remount-ro", "--chdir", "--unsetenv", "--uid", "--gid", "--hostname",
    "--perms", "--size", "--lock-file", "--sync-fd", "--block-fd", "--userns-block-fd", "--info-fd", "--json-status-fd", "--seccomp",
    "--add-seccomp-fd", "--exec-label", "--file-label", "--userns", "--userns2", "--pidns", "--args", "--cap-add", "--cap-drop",
    "--argv0", "--overlay-src", "--tmp-overlay", "--ro-overlay"],
  doas: ["-u", "-C"],
  pkexec: ["--user"],
  nsenter: ["-t", "--target", "-S", "--setuid", "-G", "--setgid"],
}
/** Options of a wrapper that take more than one word after them. */
const ARITY = {
  bwrap: { "--bind": 2, "--bind-try": 2, "--dev-bind": 2, "--dev-bind-try": 2, "--ro-bind": 2, "--ro-bind-try": 2, "--symlink": 2,
    "--setenv": 2, "--file": 2, "--bind-data": 2, "--ro-bind-data": 2, "--chmod": 2, "--bind-fd": 2, "--ro-bind-fd": 2, "--overlay": 3 },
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
    const { delim, strip, quoted, here } = pending.shift()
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
    if (here) here.body = body.map((line) => line + "\n").join("")      // each line with the newline that ends it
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
      // inside double quotes a backslash only takes the next character's meaning when that is $ ` " \ or the line's end;
      // before any other it is a backslash ("a\nb" is a, backslash, n, b: what echo -e or a shell fed it makes of that
      // is theirs; round 4: dropped here, `echo -e "ls\nxdg-open a" | sh` was read as one word lsnxdg-open)
      else if (c === "\\" && i + 1 < text.length) {
        const after = text[i + 1]
        if ("$`\"\\\n".includes(after)) { i++; if (after !== "\n") word += after } else word += c
      }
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
    // $'…': the shell itself makes the escapes ($'ls\nxdg-open a' is two lines); $"…" is a double-quoted string
    if (c === "$" && text[i + 1] === "'") {
      begin(i)
      marked = true
      let j = i + 2
      for (; j < text.length && text[j] !== "'"; j++) {
        if (text[j] !== "\\" || j + 1 >= text.length) { word += text[j]; continue }
        const e = text[++j]
        const hex = e === "x" ? /^[0-9A-Fa-f]{1,2}/.exec(text.slice(j + 1)) : e === "u" ? /^[0-9A-Fa-f]{1,4}/.exec(text.slice(j + 1)) : null
        const octal = /[0-7]/.test(e) ? /^[0-7]{1,3}/.exec(text.slice(j)) : null
        if (hex) { word += String.fromCharCode(parseInt(hex[0], 16)); j += hex[0].length }
        else if (octal) { word += String.fromCharCode(parseInt(octal[0], 8)); j += octal[0].length - 1 }
        else word += { n: "\n", t: "\t", r: "\r", a: "\x07", b: "\b", e: "\x1b", E: "\x1b", f: "\f", v: "\v" }[e] ?? e
      }
      i = j
      continue
    }
    if (c === "$" && text[i + 1] === '"') { begin(i); continue }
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
      // its body is kept for the command it is given to: a shell reads it as commands (2026-12-03: `bash <<'EOF' …`)
      if (delim) { const here = { body: "" }; pending.push({ delim, strip, quoted: isQuoted, here }); out.push({ here }) }
      continue
    }
    if (";&|()<>".includes(c)) {
      // `2>file`, `1>file`: the digits written right before a redirection are the descriptor it redirects, no word of
      // the command (round 6: which output goes to the file decides what a pipe passes on)
      let fd
      if ((c === "<" || c === ">") && word !== null && !marked && /^\d+$/.test(word) && from + word.length === i) { fd = Number(word); word = null }
      push()
      if (c === "<" || c === ">") { // a redirection's target is no command
        const string = c === "<" && text[i + 1] === "<" && text[i + 2] === "<"       // <<< word: the command's input
        const append = c === ">" && text[i + 1] === ">"                              // >> file: added to what is there
        while (text[i + 1] === ">" || text[i + 1] === "&" || text[i + 1] === "<") i++
        out.push({ redirect: true, ...(fd !== undefined ? { fd } : {}), ...(string ? { string: true } : c === ">" && text[i] !== "&" ? { write: true, ...(append ? { append: true } : {}) }
          : c === "<" && text[i] !== "&" ? { read: true } : {}) })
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
const scopeOf = (kind, parent) => ({ kind, parent, ...(parent?.shell ? { shell: parent.shell } : {}) })
/** Which shell a program's name is, as far as it matters for what its builtins print: "bash", "dash" (sh where /bin/sh is
 * dash, ash, busybox), "zsh"; undefined when not known (ksh, fish, a shell this does not know, no name). */
let binSh
function shellKind(name) {
  const base = path.basename(String(name ?? ""))
  if (base === "sh") {
    if (binSh === undefined) { try { binSh = path.basename(realpathSync("/bin/sh")) } catch { binSh = "" } }
    return binSh === "sh" ? undefined : shellKind(binSh)
  }
  return base === "bash" ? "bash" : /^(?:dash|ash|busybox)$/.test(base) ? "dash" : base === "zsh" ? "zsh" : undefined
}
/** A scope for the text a shell (or something that hands text to one) runs: `shell` is that shell's kind, not the one around it. */
const shellScope = (parent, shell) => { const scope = scopeOf("sub", parent); if (shell) scope.shell = shell; else delete scope.shell; return scope }

/** Programs whose name, coming out of a substitution as a command's name, is refused (review 2026-12-01, round 4:
 * `$(command -v xdg-open) URL`): what the checks below look for by name. */
function namesProgram(word) {
  const name = path.basename(word)
  return (installed(word) && desktopProgram(name)) || CHROMIUM.has(name) ||
    FIREFOX.has(name) || BROWSERS.has(name) || SCREENS.has(name) || WINDOWLESS.has(name) || DESKTOP_TOOLS.has(name) || /^qdbus\d*$/.test(name) ||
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
const reading = (options = {}) => ({ subs: [], budget: 1 << 16, written: new Map(), files: 0, cwd: options.cwd, dirs: new Map(), unknown: 0 })

// ---- commands a text runs that are not its own words (2026-12-03) ---------------------------------------------------------
// The audit of 2026-12-03 found the check read only the words of the command itself: `bash <<'EOF' … xdg-open …`,
// `echo '… --headless …' | sh`, `bash /tmp/s.sh`, `tmux new -d 'xvfb-run …'` and `docker run -e DISPLAY=:0 …` all went by.
// What a shell is given as its input, the script file it is named, and what a program that runs another is told to run are
// read as commands too. A here-document for any other program stays data (`cat <<EOF > notes.md`).
/** The largest script file read, and how many of them one command may make the check read. */
const SCRIPT_BYTES = 128 * 1024
const SCRIPT_FILES = 8
/** Where a relative path is taken to be when the directory the command runs in is not known: nowhere on the disk, so that a
 * file the command writes and then runs is still the same file, and nothing else is read. */
const NOWHERE = "/proc/self/in-sight-no-directory"

/** The directory the commands of a shell scope run in now: where a `cd` of that scope (or of one around it) went, else the
 * directory the command was started in. Codex on wjxssb/opencode-setup#76, round 3: `cd sub && bash run.sh` was judged by
 * the run.sh of the starting directory. */
function dirOf(ctx, scope) {
  if (!ctx.dirs.size) return ctx.cwd || NOWHERE             // (no cd in the text: nothing to look up, however deep it nests)
  if (ctx.lost) return somewhere(ctx)
  let s = scope
  for (let n = 0; s && n < 256; n++, s = s.parent) if (ctx.dirs.has(s)) return ctx.dirs.get(s)
  return s ? somewhere(ctx) : ctx.cwd || NOWHERE
}
/** A directory nobody knows: no file is read from it, and a file the text writes there and then runs is still the same. */
const somewhere = (ctx) => `${NOWHERE}/unknown-${++ctx.unknown}`
/** `cd` (pushd, popd) in a scope: `to` is where, null when that cannot be told. A subshell's own change ends with it; a
 * group's is the shell's; one in a body that may not run (after && or ||, in an if or a loop) leaves the shell's
 * directory unknown from there on. */
function moved(ctx, scope, to) {
  let dir = to ?? somewhere(ctx)
  ctx.dirs.set(scope, dir)
  let n = 0
  for (let s = scope; s.parent && (s.kind === "group" || s.kind === "cond"); s = s.parent) {
    if (++n > 64) { ctx.lost = true; break }               // nested deeper than anyone writes: nowhere is known from here on
    if (s.kind === "cond") dir = somewhere(ctx)
    ctx.dirs.set(s.parent, dir)
  }
}

/** The path a word names, or undefined when the shell would compute it (a variable other than HOME, a substitution, a glob). */
function located(word, cwd) {
  if (typeof word !== "string" || !word || word.includes(SUBSTITUTED)) return undefined
  const full = word.replace(/^(?:~|\$HOME|\$\{HOME\})(?=\/|$)/, os.homedir())
  if (/[$`*?[\]{}]/.test(full)) return undefined
  return path.resolve(cwd || NOWHERE, full)
}

/** The text of a script the command names, {text, disk}: what the command itself wrote there before (`cat > s.sh <<EOF … ;
 * bash s.sh`), else the file when it is a regular one of at most SCRIPT_BYTES (disk: true); undefined when there is none
 * to read. */
function fileText(word, ctx, cwd) {
  const at = located(word, cwd)
  if (!at) return undefined
  // (null: the text wrote it with something this cannot tell: not the file as it was on the disk either)
  if (ctx.written.has(at)) return ctx.written.get(at) === null ? undefined : { text: ctx.written.get(at) }
  if (ctx.files >= SCRIPT_FILES) return undefined
  try {
    const found = statSync(at)
    if (!found.isFile() || found.size > SCRIPT_BYTES) return undefined
    ctx.files++
    const text = readFileSync(at, "utf8")
    return text.includes("\0") ? undefined : { text, disk: true }
  } catch { return undefined }
}

/** The commands of a script's text. Those of a file on the disk are marked (fromFile): a script that was there before is
 * read for the programs it names, not held to the rule against a program hidden in a variable, which is for the text the
 * agent writes itself (replay of 14 days, 2026-12-03: an ordinary script that runs `$TOOL …` was refused). */
function scripted(found, depth, scope, nesting, ctx) {
  const lists = ctx.listsProgram
  const inner = commands(found.text, depth, scope, nesting, ctx)
  if (found.disk) {
    ctx.listsProgram = lists
    for (const entry of inner) { entry.fromFile = true; entry.source = found.text }
  }
  return inner
}

/** What printf writes: its format with its arguments put in, the format used again while arguments are left, as printf
 * does it (%s, %b, %c, %q and the numbers, with flags and widths taken as the plain value, %%); undefined for a format with
 * any other directive (%(…)T, %n, %*s): unknown output, not judged. Codex on #76, round 2: format and arguments joined by newlines made a command of
 * each argument (`printf 'echo %s\n' 'chromium --headless' | sh` only prints). */
function printed(args) {
  const [format, ...rest] = args
  if (format === undefined) return ""
  const directive = /%(?:%|([-+ #0]*)(\d+)?(?:\.(\d+))?([sbdiqcuxXoeEfgG]))/g
  if (/%(?![-+ #0]*\d*(?:\.\d+)?[sbdiqcuxXoeEfgG%])/.test(format)) return undefined
  const takes = (format.match(directive) ?? []).filter((d) => d !== "%%").length
  // a width pads, a precision cuts a text short: the bytes as printf writes them, so that what a shell is given is what it
  // runs (Codex on #76, round 9: `printf '%.4s -i\n' gimp-extra | bash` runs gimp -i and was read as gimp-extra -i)
  let unknown = false
  const padded = (text, flags, width) => {
    const room = Number(width ?? 0) - [...text].length
    return room > 0 ? (flags.includes("-") ? text + " ".repeat(room) : " ".repeat(room) + text) : text
  }
  // %q: the argument quoted for reuse as shell input, as bash quotes it (Codex on #76, round 8: `printf 'echo %q\n'
  // 'foo; gimp -i' | bash` only prints; the raw argument was read as two commands)
  // A % an escape produced is a character, not a directive: printf converts escapes and copies them, it does not
  // read what they produced as a format (Codex on #76, round 13: `printf 'echo \x25s\n' 'foo; gimp -i'` prints %s).
  // The escaped ones are put aside before the directives are read, and put back after.
  const MADE_PERCENT = "\u0000"
  const marked = format.replace(/\\\\|\\0{0,2}45|\\x25/gi, (m) => (m === "\\\\" ? m : MADE_PERCENT))
  const once = () => unescaped(marked).replace(directive, (d, flags, width, precision, kind) => {
    if (d === "%%") return "%"
    const given = rest.shift() ?? ""
    if (kind === "s" || kind === "b") return padded(precision === undefined ? (kind === "b" ? unescaped(given) : given)
      : (kind === "b" ? unescaped(given) : given).slice(0, Number(precision)), flags, width)
    if (kind === "c") return precision === undefined ? padded([...given].slice(0, 1).join(""), flags, width) : (unknown = true, "")
    if (kind === "q") return precision === undefined ? padded(shellQuoted(given), flags, width) : (unknown = true, "")
    // a number written as printf writes it is not made here: what it writes is not told
    if (flags !== "" || width !== undefined || precision !== undefined) { unknown = true; return "" }
    return given
  })
  let text = once()
  for (let n = 0; takes && rest.length && n < 256; n++) text += once()
  return unknown ? undefined : text.split(MADE_PERCENT).join("%")
}

/** A word quoted as bash's printf %q quotes it: '' for nothing, each character that means something to the shell after a
 * backslash, and $'…' when it holds a character that cannot be written so (a newline, a tab, another control). */
function shellQuoted(word) {
  if (word === "") return "''"
  if (/[\x00-\x1f\x7f]/.test(word))
    return "$'" + [...word].map((c) => c === "'" ? "\\'" : c === "\\" ? "\\\\" : c === "\n" ? "\\n" : c === "\t" ? "\\t" : c === "\r" ? "\\r"
      : c.charCodeAt(0) < 32 || c.charCodeAt(0) === 127 ? "\\" + c.charCodeAt(0).toString(8).padStart(3, "0") : c).join("") + "'"
  return word.replace(/[^A-Za-z0-9_@%+=:,.\/-]/g, (c) => "\\" + c)
}

/** A text with its backslash escapes made, as echo -e, printf's format and %b make them: \\n \\t \\r \\\\ and the rest of
 * the letters, \\0NNN and \\NNN (octal), \\xHH; \\c ends the output. One pass: `\\\\n` is a backslash and an n. */
function unescaped(text, told = {}) {
  let out = ""
  for (let i = 0; i < text.length; i++) {
    if (text[i] !== "\\" || i + 1 >= text.length) { out += text[i]; continue }
    const e = text[++i]
    const hex = e === "x" ? /^[0-9A-Fa-f]{1,2}/.exec(text.slice(i + 1)) : null
    const octal = /[0-7]/.test(e) ? /^0?[0-7]{1,3}/.exec(text.slice(i)) : null
    if (e === "c") { told.cut = true; break }
    if (hex) { out += String.fromCharCode(parseInt(hex[0], 16)); i += hex[0].length }
    else if (octal) { out += String.fromCharCode(parseInt(octal[0], 8)); i += octal[0].length - 1 }
    else out += { n: "\n", t: "\t", r: "\r", a: "\x07", b: "\b", e: "\x1b", f: "\f", v: "\v", "\\": "\\" }[e] ?? "\\" + e
  }
  return out
}

/** What echo writes, as the shell that runs it has it (Codex on wjxssb/opencode-setup#76, round 4: escapes were always
 * made, so `echo -E 'echo foo\\nchromium --headless' | bash` was read as two commands):
 *   bash's own echo and /bin/echo: -n -e -E are options, escapes only with -e (not known once the text names xpg_echo);
 *   dash's (sh on this machine): only -n is an option, escapes always;
 *   zsh's: the same options, escapes unless -E.
 * When the shell is not known: what all of them write alike (no backslash in it, no -e / -E), else undefined: unknown
 * output, not judged. */
function echoed(args, shell, ctx) {
  // What it writes ends with a newline unless -n says not (or \c cut it short): the bytes as they are, so that pieces put
  // together are the file that runs (Codex on #76, round 5: `printf 'gim' > f; printf 'p -i' >> f` is gimp -i).
  let newline = true
  const options = () => {
    let escapes
    while (args.length && /^-[neE]+$/.test(args[0])) for (const letter of args.shift().slice(1)) { if (letter === "n") newline = false; else escapes = letter === "e" }
    return escapes
  }
  const written = (escapes) => {
    const told = {}
    const text = escapes ? unescaped(args.join(" "), told) : args.join(" ")
    return text + (newline && !told.cut ? "\n" : "")
  }
  if (shell === "bash" || shell === "external") {
    const escapes = options() ?? false
    if (shell === "bash" && ctx.xpg && args.some((a) => a.includes("\\"))) return undefined
    return written(escapes)
  }
  if (shell === "dash") {
    if (args[0] === "-n") { args.shift(); newline = false }
    return written(true)
  }
  if (shell === "zsh") return written(options() ?? true)
  if (args.some((a) => a.includes("\\")) || (/^-[neE]+$/.test(args[0] ?? "") && args[0] !== "-n")) return undefined
  if (args[0] === "-n") { args.shift(); newline = false }
  return written(false)
}

/** What a command writes to its output as far as its words tell: echo's and printf's words, cat's input when it names no
 * file (`fed`: the here-document, here-string or pipe it reads), else undefined (also for what cannot be told faithfully:
 * cat with options, echo in a shell that is not known). `shell`: the kind of shell that runs it. */
function produced(raw, fed, ctx, cwd, shell) {
  let k = 0
  while (k < raw.length && ASSIGN.test(raw[k])) k++
  const name = raw[k] ? path.basename(raw[k]) : ""
  const args = raw.slice(k + 1)
  if (name === "echo") return echoed(args, raw[k].includes("/") ? "external" : shell, ctx)
  if (name === "printf") {
    if (args[0] === "-v" || /^-v./.test(args[0] ?? "")) return undefined
    if (args[0] === "--") args.shift()
    return printed(args)
  }
  // tee writes what it reads to its output as well as to its files
  if (name === "tee") return fed
  if (name === "cat") {
    if (args.some((a) => /^-[A-Za-z-]/.test(a) && a !== "--")) return undefined       // -n, -A …: not the text as it is
    // its files one after the other, as they are (`-`: its input); one that cannot be read makes the whole unknown
    const files = args.filter((a) => a !== "--")
    if (!files.length) return fed
    const texts = files.map((file) => file === "-" ? fed : fileText(file, ctx, cwd)?.text)
    return texts.every((text) => text !== undefined) ? texts.join("") : undefined
  }
  return undefined
}

/** The script file a shell is named (`bash [options] file [arguments]`); undefined when it reads its commands from its input;
 * null when it runs nothing (`bash -n file` only reads it for its syntax). */
function scriptOperand(argv) {
  let runs = true
  for (let i = 1; i < argv.length; i++) {
    const a = argv[i]
    if (a === "--" || a === "-") return runs ? argv[i + 1] : null
    if (["-o", "+o", "-O", "+O", "--rcfile", "--init-file"].includes(a)) { if (argv[i + 1] === "noexec") runs = a[0] === "+"; i++; continue }
    if (/^[-+]/.test(a)) {
      if (/^-[A-Za-z]*n[A-Za-z]*$/.test(a)) runs = false
      if (/^\+[A-Za-z]*n[A-Za-z]*$/.test(a)) runs = true
      if (/^-[A-Za-z]*s[A-Za-z]*$/.test(a)) return runs ? undefined : null
      continue
    }
    return runs ? a : null
  }
  return runs ? undefined : null
}

/** The value of an option given as `-c value`, `--command value`, `--command=value` or among one-letter options (`-qc value`). */
function optionValue(args, letter, ...long) {
  for (let i = 0; i < args.length; i++) {
    const a = args[i]
    if (a === "--") return undefined
    for (const name of long) if (a.startsWith(name + "=")) return a.slice(name.length + 1)
    if (long.includes(a) || new RegExp(`^-[A-Za-z]*${letter}$`).test(a)) return args[i + 1]
  }
  return undefined
}

/** Where a carrier's own leading options end: the first word that is no option of its own (`valued`: the options whose
 * value is the next word). What follows, options included, is the command it runs (Codex on #76, round 6: `watch -n 1
 * gimp -i` was read as gimp alone, its -i taken for watch's). */
function leading(args, valued = []) {
  let i = 0
  while (i < args.length && args[i].startsWith("-") && args[i] !== "-") {
    if (args[i] === "--") return i + 1
    i += valued.includes(args[i]) ? 2 : 1
  }
  return i
}

/** The words that are no option, `valued`: the options whose value is the next word. */
function operands(args, valued = []) {
  const out = []
  for (let i = 0; i < args.length; i++) {
    const a = args[i]
    if (a === "--") { out.push(...args.slice(i + 1)); break }
    if (valued.includes(a)) { i++; continue }
    if (a.startsWith("-") && a !== "-") continue
    out.push(a)
  }
  return out
}

const CARRIERS = new Set(["script", "su", "runuser", "watch", "tmux", "screen", "docker", "podman", "nerdctl", "ssh"])
const TMUX_GLOBAL = ["-L", "-S", "-f", "-T", "-c"]
const TMUX_VALUED = ["-c", "-e", "-F", "-n", "-s", "-t", "-x", "-y", "-l", "-p", "-T", "-E", "-b", "-N"]
const TMUX_RUNS = new Set(["new-session", "new", "new-window", "neww", "split-window", "splitw", "respawn-pane", "respawnp",
  "respawn-window", "respawnw", "run-shell", "run", "display-popup", "popup", "pipe-pane", "pipep", "if-shell", "if"])
const TMUX_KEY = /^(?:Enter|KPEnter|Escape|Tab|BTab|Space|BSpace|Up|Down|Left|Right|Home|End|[CMS]-.+|F\d+)$/
const SCREEN_VALUED = /^-(?:[A-Za-z]*[SceshptT]|Logfile)$/
/** docker's and podman's options of run, create and exec that stand alone; every other one takes the next word. */
const CONTAINER_FLAGS = new Set(["-d", "--detach", "-i", "--interactive", "-t", "--tty", "--rm", "--privileged", "-P", "--publish-all",
  "--read-only", "--init", "--no-healthcheck", "--oom-kill-disable", "--sig-proxy", "-q", "--quiet", "--replace", "--rmi", "--help",
  "--no-deps", "-T", "--no-TTY", "--build", "--service-ports", "--use-aliases", "--latest", "-l", "--tls-verify", "--no-hosts"])
const CONTAINER_GLOBAL = ["-H", "--host", "-c", "--context", "--config", "-l", "--log-level", "--tlscacert", "--tlscert", "--tlskey",
  "--root", "--runroot", "--url", "--connection", "--identity", "--storage-driver", "-f", "--file", "-p", "--project-name"]
const SSH_VALUED = "bcDEeFIiJLlmOoPpQRSWwB"
const LOCAL_HOSTS = () => new Set(["localhost", "127.0.0.1", "::1", "[::1]", "ip6-localhost", os.hostname()])

/** What a program that runs another is told to run: [{text}] a shell text, [{argv, env}] a command's words. script -c,
 * su -c, watch, tmux (new-session … 'cmd', send-keys), screen, docker / podman run and exec, ssh to this machine or with
 * X forwarding (-X, -Y: its windows come to the display of the command). */
function carried(name, argv) {
  const args = argv.slice(1)
  // a project's own script that is called like one of these runs what it likes with its words: not read as theirs
  if (CARRIERS.has(name) && !installed(argv[0])) return []
  if (name === "script" || name === "su" || name === "runuser") {
    const text = optionValue(args, "c", "--command", "--session-command")
    return text ? [{ text }] : []
  }
  if (name === "watch") {
    // Its own options, one-letter ones bundled too (`-xn 1`: -n takes the next word, so the command starts after it;
    // own review of round 11, where `watch -xn 1 gimp -i` read "1" as the program).
    let at = 0, exec = false
    while (at < args.length && args[at].startsWith("-") && args[at] !== "-") {
      const option = args[at]
      if (option === "--") { at += 1; break }
      const short = !option.startsWith("--")
      // -x / --exec: watch execs the words itself instead of `sh -c`, so they are a command's words and the shell's
      // characters among them are that command's data (Codex on #76, round 11: `watch -x -n 1 echo 'hi; gimp -i'`
      // prints the string and starts nothing).
      if (option === "--exec" || (short && option.includes("x"))) exec = true
      at += option === "--interval" || (short && /n$/.test(option)) ? 2 : 1
    }
    const rest = args.slice(at)
    if (!rest.length) return []
    return exec ? [{ argv: rest }] : [{ text: rest.join(" ") }]
  }
  if (name === "tmux") {
    let i = 0
    while (i < args.length && args[i].startsWith("-")) i += TMUX_GLOBAL.includes(args[i]) ? 2 : 1
    const verb = args[i]
    const rest = args.slice(i + 1).slice(leading(args.slice(i + 1), TMUX_VALUED))
    if (TMUX_RUNS.has(verb)) return rest.length ? [{ text: rest.join(" ") }] : []
    if (verb === "send-keys" || verb === "send") {
      // what is typed is read as a command whether or not its Enter comes with it: the Enter can follow in a call of
      // its own (`tmux send-keys 'xdg-open x'`, then `tmux send-keys Enter`)
      const typed = rest.filter((word) => !TMUX_KEY.test(word))
      return typed.length ? [{ text: typed.join(" ") }] : []
    }
    return []
  }
  if (name === "screen") {
    const x = args.indexOf("-X")
    if (x >= 0) return args[x + 1] === "stuff" && args[x + 2] ? [{ text: args[x + 2].replace(/\\n|\^M|\\r/g, "\n") }]
      : ["screen", "exec"].includes(args[x + 1]) && args[x + 2] ? [{ argv: args.slice(x + 2) }] : []
    let i = 0
    while (i < args.length && args[i].startsWith("-")) i += SCREEN_VALUED.test(args[i]) ? 2 : 1
    return i < args.length ? [{ argv: args.slice(i) }] : []
  }
  if (name === "docker" || name === "podman" || name === "nerdctl") {
    let i = 0
    while (i < args.length && args[i].startsWith("-")) i += CONTAINER_GLOBAL.includes(args[i]) ? 2 : 1
    if (args[i] === "container" || args[i] === "compose") {
      i++
      while (i < args.length && args[i].startsWith("-")) i += CONTAINER_GLOBAL.includes(args[i]) ? 2 : 1
    }
    if (!["run", "create", "exec"].includes(args[i])) return []
    const env = {}, found = []
    const set = (word) => { if (ASSIGN.test(word)) assign(env, word) }
    for (i++; i < args.length; i++) {
      const a = args[i]
      if (a === "--") { i++; break }
      if (!a.startsWith("-")) break
      if (a === "-e" || a === "--env") { set(args[++i] ?? ""); continue }
      if (a.startsWith("--env=")) { set(a.slice(6)); continue }
      if (/^-e./.test(a)) { set(a.slice(2)); continue }
      if (CONTAINER_FLAGS.has(a) || a.includes("=") || /^-[ditPq]+$/.test(a)) continue
      i++
    }
    // the image, the container or the service, then the command (a word among its arguments is no command: `docker exec c
    // ls /usr/bin/Xvfb`)
    const rest = args.slice(i + 1)
    if (rest.length) found.push({ argv: rest, env })
    else if (Object.keys(env).length) found.push({ argv: ["true"], env })
    return found
  }
  if (PACKAGE_RUNNERS.has(name) || Object.hasOwn(RUNNER_VERBS, name)) {
    let rest = args
    if (Object.hasOwn(RUNNER_VERBS, name)) {
      let v = 0
      while (v < args.length && args[v].startsWith("-")) v += RUNNER_VALUED.includes(args[v]) ? 2 : 1
      if (!RUNNER_VERBS[name].includes(args[v])) return []
      rest = args.slice(v + 1)
    }
    let i = 0
    for (; i < rest.length && rest[i].startsWith("-"); i++) {
      if (rest[i] === "--") { i++; break }
      if (rest[i] === "-c" || rest[i] === "--call") return rest[i + 1] ? [{ text: rest[i + 1] }] : []
      if (rest[i].startsWith("--call=")) return [{ text: rest[i].slice(7) }]
      if (RUNNER_VALUED.includes(rest[i])) i++
    }
    return i < rest.length ? [{ argv: [programOf(rest[i]), ...rest.slice(i + 1)] }] : []
  }
  // python -m playwright …: Playwright's own command
  if (PYTHON.test(name)) {
    const m = args.findIndex((a) => /^-[A-Za-z]*m$/.test(a) || a === "-mplaywright")
    if (m >= 0 && (args[m] === "-mplaywright" || args[m + 1] === "playwright")) return [{ argv: ["playwright", ...args.slice(args[m] === "-mplaywright" ? m + 1 : m + 2)] }]
    return []
  }
  if (MANAGERS.has(name) && args[0] === "run") {
    let i = 1
    while (i < args.length && args[i].startsWith("-") && args[i] !== "--") i += MANAGER_VALUED.includes(args[i]) ? 2 : 1
    if (args[i] === "--") i++
    return i < args.length ? [{ argv: args.slice(i) }] : []
  }
  if (name === "ssh") {
    let forwards = false, i = 0
    for (; i < args.length && args[i].startsWith("-") && args[i] !== "--"; i++) {
      const a = args[i]
      for (let k = 1; k < a.length; k++) {
        if (a[k] === "X" || a[k] === "Y") forwards = true
        if (SSH_VALUED.includes(a[k])) {
          const value = k + 1 < a.length ? a.slice(k + 1) : args[++i] ?? ""
          if (a[k] === "o" && /^ForwardX11(?:Trusted)?[= ]\s*yes$/i.test(value)) forwards = true
          break
        }
      }
    }
    if (args[i] === "--") i++
    const host = (args[i] ?? "").replace(/^.*@/, "")
    const rest = args.slice(i + 1)
    return rest.length && (forwards || LOCAL_HOSTS().has(host)) ? [{ text: rest.join(" ") }] : []
  }
  return []
}

/** Package runners: `npx [options] program …`, and `pnpm exec`, `npm exec`, `yarn dlx`, `bun x` … (2026-12-03: only
 * `npx playwright test` was read; `npx --yes playwright test`, `pnpm exec`, `npm exec` and `bun x` went by). */
const PACKAGE_RUNNERS = new Set(["npx", "bunx", "pnpx"])
const RUNNER_VERBS = { pnpm: ["exec", "dlx"], npm: ["exec", "x"], yarn: ["exec", "dlx"], bun: ["x"] }
const RUNNER_VALUED = ["-p", "--package", "-w", "--workspace", "--filter", "-C", "--dir", "--prefix", "--cwd"]
/** The program a package name runs: without its version, and Playwright's packages by the name of their program. */
function programOf(word) {
  const name = word.replace(/(?<=.)@[^/@]*$/, "")
  return /^(@playwright\/test|playwright-core|@playwright\/cli)$/.test(name) ? "playwright" : name.slice(name.lastIndexOf("/") + 1)
}

/** Environment managers whose `run` starts the command that follows their own options. */
const MANAGERS = new Set(["uv", "poetry", "pipenv", "pdm", "hatch", "rye", "conda", "mamba", "micromamba"])
const MANAGER_VALUED = ["-n", "--name", "-p", "--prefix", "--with", "--python", "--project", "--directory", "--env-file", "--group",
  "--extra", "--package", "--with-requirements", "--index", "--cwd"]

/** Programs that run the commands on their input later, out of the session altogether. */
const QUEUES = new Set(["at", "batch"])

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

/** A shell word as text that reads back as that word. */
const quotedWord = (word) => /^[A-Za-z0-9_@%+=:,./-]+$/.test(word) ? word : `'${String(word).replace(/'/g, `'\\''`)}'`

/** The first way of reading a command whose name is made of variables under which the command, with its other words, is
 * refused (outOfSight), or undefined. Each variable takes each value the text gives it; one the text gives none is left out
 * (its value comes from elsewhere and is not read here). {name: "?"} when there are too many ways to try. */
function refusedWay(entry, values, ctx, display, options) {
  if ((options.nested ?? 0) >= 2) return undefined
  const word = entry.argv[0] ?? ""
  const found = word.match(EXPANSION) ?? []
  if (!found.length) return undefined
  const pieces = word.split(EXPANSION)
  const choices = found.map((e) => values.get(expandedVariable(e)) ?? [])
  if (choices.some((choice) => !choice.length)) return undefined
  let ways = 1
  for (const choice of choices) { ways *= choice.length; if (ways > 64) return { name: "?" } }
  const rest = entry.argv.slice(1).map(quotedWord).join(" ")
  for (let n = 0; n < ways; n++) {
    let left = n, made = pieces[0]
    choices.forEach((choice, k) => { made += choice[left % choice.length] + pieces[k + 1]; left = Math.floor(left / choice.length) })
    if (!made.trim() || /[$`]/.test(made)) continue
    const why = outOfSight(`${made} ${rest}`, display, { ...options, nested: (options.nested ?? 0) + 1 })
    if (why) return { name: made.trim().split(/\s+/)[0], why }
  }
  return undefined
}

/** Whether a command's name with variables in it is a program the text itself names: its last part after a "/" is written
 * as text, and no variable in it holds a value with a space in it (which would make the first word the program). `$HOME/bin/tool`
 * runs tool whatever else the command assigns (2026-12-03: refused once any variable held a program's name). */
function plainTail(word, values) {
  const marked = word.replace(EXPANSION, "\x01")
  if (marked.slice(marked.lastIndexOf("/") + 1).includes("\x01")) return false
  return (word.match(EXPANSION) ?? []).every((e) => (values.get(expandedVariable(e)) ?? []).every((v) => !/[\s\0]/.test(v)))
}

/** The commands of a text (commands()), with the program put in where a command's name is one variable that the text gives
 * one value, in the forms read here and in no other way (`E=~/Android/Sdk/emulator/emulator; $E -list-avds` is the emulator
 * asked for its list, 2026-12-03: refused as a program hidden in a variable; `c=xdg-open; $c URL` is xdg-open, refused as
 * that). Any other name made of variables stays as it was read. Also what the text assigns each variable. */
/** How often a text names a variable where it may be set: as a word of its own (`E=…`, `read E`, `export E`, `for E in`) or
 * in `${E:=…}`; not where it is read (`$E`, `${E}`), nor as an option's letter or a part of a path (`grep -E`, `./E`). */
const settings = (text, name) => (text.match(new RegExp(`(?<![A-Za-z0-9_$\\-./{])${name}(?![A-Za-z0-9_])|\\$\\{${name}:?=|-v${name}(?![A-Za-z0-9_])`, "g")) ?? []).length
const HOME_FIRST = /^(?:~|\$HOME|\$\{HOME\})(?=\/)/
const ONE_VARIABLE = /^\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})$/

function resolvedCommands(command, options = {}) {
  const ctx = reading(options)
  const root = scopeOf("root", null)
  const shell = shellKind(options.shell)          // the shell that runs the command, when the caller knows it (the shell hook does)
  if (shell) root.shell = shell
  let list = commands(command, 0, root, 0, ctx)
  let values = new Map()
  // the text a command stands in: the command's own, or the script file it was read from
  const textOf = (entry) => entry.source ?? command
  // What a variable's words run may itself be named by a variable (a script they start): read again, a few times at most.
  for (let round = 0; round < 4; round++) {
    // The values the text gives each variable, in its order. A value built from other variables (`c=$a$b`, `a=${a}p`) or
    // added to (`a+=p`) is also held as what those pieces make together: a program's name put together from pieces
    // is that program's name (round 5).
    values = new Map()
    const latest = (name) => { const held = values.get(name); return held?.[held.length - 1] }
    const hold = (entry, key, value) => {
      let known = true
      const made = value.replace(EXPANSION, (e) => { const one = ONE_VARIABLE.exec(e); const part = one ? latest(one[1] ?? one[2]) : undefined; if (part === undefined) known = false; return part ?? e })
      values.set(key, [...(values.get(key) ?? []), value])
      if (known && made !== value) { values.get(key).push(made); if (holdsProgram(made, ctx)) entry.holdsProgram = true }
    }
    for (const entry of list) {
      for (const [key, value] of [...Object.entries(entry.env), ...Object.entries(entry.exported ?? {})]) if (value !== undefined) hold(entry, key, value)
      for (const [name, more] of entry.appended ?? []) {
        const whole = (latest(name) ?? "") + more
        hold(entry, name, whole)
        if (holdsProgram(whole, ctx)) entry.holdsProgram = true
      }
    }
    const now = list
    const tracked = (name, text) => now.reduce((n, entry) => n + (textOf(entry) === text ? entry.tracked.filter((t) => t === name).length : 0), 0)
    // a variable may be set where this cannot follow (a name the shell computes, a script sourced that was not read):
    // then no variable is taken for its one value, and the guard on commands named by variables stands as it was
    // (`eval $C` is no such place: what it runs is the variable's words, read below like any command a variable names)
    const blind = now.some((entry) => entry.unread || (entry.dynamic && !(entry.name === "eval" && entry.argv.slice(1).every((a) => ONE_VARIABLE.test(a) || !/[$`\0]/.test(a)))))
    /** The one value the text gives a variable, set in the forms read here and in no other way; else undefined. */
    const single = (name, text) => {
      const held = values.get(name)
      return !blind && held && new Set(held).size === 1 && held[0].trim() && !/[$`\0*?[\]{}]/.test(held[0].replace(HOME_FIRST, "")) &&
        settings(text, name) === tracked(name, text) ? held[0] : undefined
    }
    const out = []
    let again = false
    for (const entry of now) {
      // A command's name made of variables that each hold one value (`$C`, `$a$b`, `$D/xdg-open`): the word they make
      let value = entry.expansion
      if (value !== undefined) {
        let known = true
        value = value.replace(EXPANSION, (e) => {
          const one = ONE_VARIABLE.exec(e)
          const held = one ? single(one[1] ?? one[2], textOf(entry)) : undefined
          if (held === undefined) known = false
          return held ?? e
        })
        if (!known) value = undefined
      }
      if (value !== undefined && value.trim()) {
        // The words the variables hold are the command: read again by the parser every command goes through, so that a
        // wrapper among them, an environment it sets and a shell it starts are seen (Codex on wjxssb/opencode-setup#76,
        // round 2: `C="env DISPLAY=:0 gimp"; $C` became a command called env with nothing of it looked at; round 5: a
        // name in two variables, `a=time; b=out; $a$b 30 xvfb-run x`, is the name they make together).
        const { argv, env, name: _name, via, tracked: before, expansion: _expansion, hidden: _hidden, ...rest } = entry
        const made = []
        simple([...value.trim().split(/\s+/), ...argv.slice(1)], rest, env, made, 1, ctx)
        if (made.length) {
          made[0].via = [...via, ...made[0].via]
          made[0].tracked = [...before, ...made[0].tracked]
          for (const each of made) { if (entry.fromFile) each.fromFile = true; if (entry.source && !each.source) each.source = entry.source }
          out.push(...made)
          again = again || made.length > 1
          continue
        }
      }
      out.push(entry)
    }
    list = out
    if (!again) break
  }
  return { list, ctx, values }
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
  if (text.includes("xpg_echo")) ctx.xpg = true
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
  let last = null                          // the command before, when a pipe follows it: what it writes is the next one's input
  let chained = null                       // where a cd earlier in the same && chain went
  for (const { raw, scope: at, sub: inner, before: sepBefore, after: sepAfter, subs: nested, docs = [], outs = [], ins = [] } of list) {
    // what $( … ) inside double quotes or a here-document runs comes before the command
    if (parse) for (const text of nested) out.push(...commands(text, depth + 1, scopeOf("sub", at), nesting + 1, ctx))
    if (!raw.length) {
      // a group, a loop or a subshell written into a file (`{ …; } > f`, `done > f`): what the file holds then is not told
      for (const { target, append } of outs) { const where = located(target, dirOf(ctx, at)); if (where && !append) ctx.written.set(where, null) }
      continue
    }
    // a pipeline's parts and a background job run in subshells of their own; what follows && or || may not run
    const piped = sepBefore === "|" || sepAfter === "|" || sepAfter === "&"
    const andOr = sepBefore === "&&" || sepBefore === "||"
    const own = inner > 0 || piped
    const scope = piped ? scopeOf("sub", at) : andOr ? scopeOf("cond", at) : at
    // along `a && cd x && b`, b runs where the cd went (it runs only if the cd did); after the chain that is not known
    if (sepBefore !== "&&") chained = null
    else if (chained !== null && !piped) ctx.dirs.set(scope, chained)
    const cwd = dirOf(ctx, scope)
    // Its input: what is written with it (a here-document or here-string) or the file it is given (`bash < run.sh` reads
    // that file as its commands, Codex on #76, round 9), else what the command before it in the pipe writes. Of several,
    // the last one in the line is the one it reads, whichever kind it is (round 10: the first file won over a later one).
    const given = [...docs.filter((doc) => (doc.fd ?? 0) === 0).map((doc, k) => ({ at: doc.at ?? k, body: doc.body })),
      ...ins.filter((one) => (one.fd ?? 0) === 0)]
      .toSorted((a, b) => (a.at ?? 0) - (b.at ?? 0))
      .at(-1)
    const fed = given
      ? "body" in given
        ? given.body
        : fileText(given.target, ctx, cwd)?.text
      : sepBefore === "|" && last
        ? last.text
        : undefined
    const text = produced(raw, fed, ctx, cwd, scope.shell)
    // its output goes on down the pipe unless it is written into a file (Codex on #76, round 6: `printf 'gimp -i' >
    // /tmp/notes | bash` gives bash nothing to read); then the next command reads nothing
    last = sepAfter === "|" ? { text: outs.some((o) => (o.fd ?? 1) === 1) ? "" : text } : null
    // a file it writes: read again when the same text runs it (`cat > /tmp/s.sh <<EOF … EOF; bash /tmp/s.sh`)
    const first = raw.find((word) => !ASSIGN.test(word))
    const tee = first && path.basename(first) === "tee" ? raw.slice(raw.indexOf(first) + 1) : null
    const written = tee ? [...outs, ...operands(tee).map((target) => ({ target, append: tee.some((a) => /^-[A-Za-z]*a|^--append$/.test(a)) }))] : outs
    const content = tee ? fed : text
    // Of several stdout redirections the output reaches only the last one; the ones before it are made and emptied, and
    // nothing is written into them (Codex on #76, round 11: `printf 'gimp -i' > first.sh > second.sh` leaves first.sh
    // empty). tee's own files each get what tee passes on.
    const lastOut = outs.reduce((at, one, k) => ((one.fd ?? 1) === 1 ? k : at), -1)
    for (const [k, { target, append, fd }] of written.entries()) {
      const where = located(target, cwd)
      if (!where) continue
      if (k < outs.length && k !== lastOut && (fd ?? 1) === 1) {
        if (!append) ctx.written.set(where, "")        // `> f` makes it empty; `>> f` leaves it as it was
        continue
      }
      // what a descriptor other than the output writes into the file (`2> f`) is not the output (Codex on #76, round 7:
      // `printf 'gimp -i' 2> f; bash f` was read as gimp -i): not told
      if ((fd ?? 1) !== 1) { ctx.written.set(where, null); continue }
      // `>> file`, tee -a: added to what the file holds (what the text wrote there before, else the file on the disk);
      // written with something this cannot tell, the file is no longer the one on the disk: not read at all
      // The file is the pieces as they were written, byte after byte: nothing is put between them (round 5: a newline
      // between `printf 'gim'` and `printf 'p -i'` made two commands of one gimp -i).
      const before = append ? (ctx.written.has(where) ? ctx.written.get(where) : fileText(target, ctx, cwd)?.text) : undefined
      if (content === undefined) { if (!append) ctx.written.set(where, null) }
      else ctx.written.set(where, (before ?? "") + content)
    }
    simple(raw, {
      depth: depth + (own ? 1 : 0), scope,
      // where this command stands, not where the text ends up: a `cd` after it must not move it (Codex on #76,
      // round 15)
      ...(cwd && cwd !== NOWHERE ? { cwd } : {}),
      ...(andOr ? { conditional: true } : {}), ...(fed !== undefined ? { fed } : {}),
    }, {}, out, nesting, ctx)
    if (sepBefore === "&&" && ctx.dirs.has(scope)) chained = ctx.dirs.get(scope)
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
    const at = word.indexOf("=")
    if (word[at - 1] === "+") {
      // NAME+=more: what the variable holds grows by it; put together where the values are gathered (resolvedCommands)
      const name = word.slice(0, at - 1)
      // (not among the forms that are followed: a variable added to is one whose value is not taken for known)
      ;(entry.appended ??= []).push([name, word.slice(at + 1)])
      if (name === "DISPLAY") env.DISPLAY = "?"            // (a display built in pieces is no screen anyone knows)
      return
    }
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
      else if (exporting) entry.exported = Object.fromEntries(names.map((a) => !ASSIGN.test(a) ? [a, undefined]
        : a[a.indexOf("=") - 1] === "+" ? [a.slice(0, a.indexOf("=") - 1), undefined] : [a.slice(0, a.indexOf("=")), a.slice(a.indexOf("=") + 1)]))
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
      const several = ARITY[head]?.[option]
      if (several) {
        const values = argv.splice(0, several)
        wrapper.words.push(...values)
        // bwrap --setenv NAME VALUE: the environment of what it runs
        if (option === "--setenv" && values.length === 2 && /^[A-Za-z_][A-Za-z0-9_]*$/.test(values[0])) put(`${values[0]}=${values[1]}`)
      } else if (takes.includes(option) && argv.length) {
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
  const self = { ...entry, argv, env, name, via, tracked, ...(hidden ? { hidden } : {}), ...(expansion ? { expansion } : {}) }
  out.push(self)
  // the directory changes for what follows in this scope (dirOf)
  if ((name === "cd" || name === "pushd" || name === "popd") && entry.scope) {
    const operand = argv.slice(1).find((a) => a === "-" || !a.startsWith("-"))
    moved(ctx, entry.scope, name === "popd" || operand === "-" ? null : operand === undefined ? (name === "cd" ? os.homedir() : null)
      : located(operand, dirOf(ctx, entry.scope)) ?? null)
  }
  if (!parse) return
  if (SHELLS.has(name)) {
    // -c alone or among other one-letter options (bash -lc, sh -ec, bash -xec; Codex on #69): the next word is the command
    const c = argv.findIndex((a, i) => i > 0 && /^-[A-Za-z]*c[A-Za-z]*$/.test(a))
    if (c >= 0 && argv[c + 1]) out.push(...commands(argv[c + 1], entry.depth + 1, shellScope(entry.scope, shellKind(name)), nesting + 1, ctx))
    else if (c < 0) {
      // no -c: the script file it is named, else its input (a here-document, a here-string, echo or printf through a pipe;
      // also named as a file: bash /dev/stdin)
      const script = scriptOperand(argv)
      const input = script !== undefined && script !== null && /^\/(?:dev\/stdin|dev\/fd\/0|proc\/self\/fd\/0)$/.test(script)
      const found = script === null ? undefined : script !== undefined && !input ? fileText(script, ctx, dirOf(ctx, entry.scope)) : entry.fed ? { text: entry.fed } : undefined
      if (found) out.push(...scripted(found, entry.depth + 1, shellScope(entry.scope, shellKind(name)), nesting + 1, ctx))
    }
  }
  // source and . run a file's commands in the shell itself
  if ((name === "source" || name === ".") && argv[1]) {
    const found = fileText(argv[1], ctx, dirOf(ctx, entry.scope))
    if (found) out.push(...scripted(found, entry.depth, entry.scope, nesting + 1, ctx))
    else self.unread = true          // what it sets is not known (resolvedCommands)
  }
  if (QUEUES.has(name) && installed(argv[0])) {
    const file = optionValue(argv.slice(1), "f", "--file")
    const found = file ? fileText(file, ctx, dirOf(ctx, entry.scope)) : entry.fed ? { text: entry.fed } : undefined
    if (found) out.push(...scripted(found, entry.depth + 1, shellScope(entry.scope, shellKind("sh")), nesting + 1, ctx))
  }
  // a script the same text wrote and now runs by its name (`cat > ./run.sh <<EOF … EOF; chmod +x run.sh; ./run.sh`)
  if (argv[0]?.includes("/") && ctx.written.size) {
    const where = located(argv[0], dirOf(ctx, entry.scope))
    const text = where ? ctx.written.get(where) ?? undefined : undefined
    // (run by the shell its first line names, else by the one that starts it)
    const named = /^#!\s*(?:\S*\/env\s+)?(\S+)/.exec(text ?? "")
    if (text) out.push(...commands(text, entry.depth + 1, named ? shellScope(entry.scope, shellKind(named[1])) : scopeOf("sub", entry.scope), nesting + 1, ctx))
  }
  for (const inner of carried(name, argv)) {
    // (the text is run by a shell this cannot name: the user's login shell, tmux's default, the other machine's; watch
    // and npx -c use sh)
    const within = { depth: entry.depth + 1, scope: shellScope(entry.scope, name === "watch" || PACKAGE_RUNNERS.has(name) ? shellKind("sh") : undefined) }
    if (inner.text !== undefined) out.push(...commands(inner.text, within.depth, within.scope, nesting + 1, ctx))
    else simple(inner.argv, { ...within, ...(entry.fed !== undefined ? { fed: entry.fed } : {}) }, inner.env ?? {}, out, nesting + 1, ctx)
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
  let docs = [], outs = [], ins = []      // the command's input written with it (<<, <<<), the files it writes (> file) and the file it reads (< file)
  let inputs = 0                          // their order: redirections are made left to right, so the last one is read
  let redirect = null                     // the redirection whose target comes next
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
      list.push({ raw: current, ...start, before, after, subs, docs, outs, ins })
    }
    else if (subs.length || outs.length) list.push({ raw: [], ...(start ?? { scope: scope(), sub: subshells }), before, after, subs, outs, ins: [] })
    current = []
    subs = []
    docs = []
    ins = []
    inputs = 0
    outs = []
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
    const saved = { current, start, before, subs, docs, outs, funcBody, funcName, here, into, drop, inTarget, at }
    const arithmetic = type === "(" && ws[at].arithmetic ? { entries: [] } : undefined     // a $( … ) inside one is not
    current = []
    start = null
    subs = []
    docs = []
    outs = []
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
    ;({ current, start, before, subs, docs, outs, funcBody, funcName } = s)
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
    if (typeof w === "object" && w.here) { w.here.at = inputs++; docs.push(w.here); continue }
    const was = afterSub
    afterSub = null
    if (typeof w === "object") {
      if (w.redirect) { target = 1; redirect = w; continue }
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
    if (target === 1 || (target === 2 && glued.has(i))) {
      // A here-string written to another descriptor (`3<<< …`) is not what the command reads as its input: the
      // pipe before it still is (Codex on #76, round 14).
      if (target === 1 && redirect?.string) docs.push({ body: w + "\n", at: inputs++, fd: redirect.fd ?? 0 })
      else if (target === 1 && redirect?.read) ins.push({ target: w, fd: redirect.fd ?? 0, at: inputs++ })
      else if (target === 1 && redirect?.write) outs.push({ target: w, append: !!redirect.append, fd: redirect.fd ?? 1 })
      target = 2
      continue
    }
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
      // `for DISPLAY in :0 :1`: DISPLAY is in the environment, so each program in the loop gets each of these
      if (f.type === "loop") {
        f.words = (f.words ?? 0) + 1
        if (f.words === 1) f.variable = w
        else if (f.variable === "DISPLAY" && !(reserved && (w === "in" || w === "do"))) (ctx.displays ??= []).push(w)
      }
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
    if (saved?.current.length) list.push({ raw: saved.current, ...(saved.start ?? saved.here), before: saved.before, after: "", subs: saved.subs, docs: saved.docs, outs: saved.outs })
  }
  return { list, unclosed }
}

// ---- what is out of sight -----------------------------------------------------------------------------------------------
const refuse = (what, instead) => `Out of sight: ${what} The user could not see it or what you do in it. ${instead}`

// ---- what lands on the user's own desktop ------------------------------------------------------------------------------
const onDesktop = (what, instead) =>
  `Out of sight: ${what} It would open on the user's own desktop, as no card of the side panel, where they neither expected it nor can follow what you do in it. ${instead}`
const PANEL = "Show it in the side panel instead: the panel tool's open takes a file, a folder, a web page, a program (app; with path, that file in it) or a terminal, and the user sees it there and can mark it."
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
  "org.freedesktop.DBus.Properties.GetAll", "org.freedesktop.DBus.Peer.Ping", "org.freedesktop.DBus.Peer.GetMachineId",
  // whether the screen is locked or idle, and which names are on the bus: asked, nothing changes (2026-12-03: refused)
  "org.gnome.ScreenSaver.GetActive", "org.gnome.ScreenSaver.GetActiveTime", "org.freedesktop.ScreenSaver.GetActive",
  "org.freedesktop.ScreenSaver.GetActiveTime", "org.freedesktop.ScreenSaver.GetSessionIdleTime", "org.gnome.Mutter.IdleMonitor.GetIdletime",
  "org.freedesktop.DBus.ListNames", "org.freedesktop.DBus.ListActivatableNames", "org.freedesktop.DBus.NameHasOwner",
  "org.freedesktop.DBus.GetNameOwner", "org.freedesktop.DBus.GetId"])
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

const terminalWhy = (name) => onDesktop(`\`${name}\` hands its window to the terminal server already running on the user's desktop.`,
  "For a terminal the user can watch and type in, use the panel tool's open with terminal:true; to run a command, run it with your shell tool. " + DESKTOP)
const openerWhy = (name) => onDesktop(`\`${name}\` hands what it opens to the user's default program, a copy running on their desktop.`, PANEL)

/** Why this command would put a window on the user's own desktop, or change the desktop out of their sight; null when not. */
export function toDesktop(command, display = AGENT_DISPLAY, options = {}) {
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
  // The values the text assigns each variable, for a command whose name is a variable (round 5: `c=xdg-open; $c URL`), and
  // whether any of them names a program checked here (then such a command is refused whatever variable it reads).
  const { list, ctx, values } = resolvedCommands(command, options)
  const programAssigned = ctx.listsProgram || list.some((entry) => entry.holdsProgram && !entry.fromFile)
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
    if (entry.expansion && !plainTail(entry.expansion, values)) {
      const held = programAssigned && !entry.fromFile ? "a program" : expandedName(entry.expansion, values, ctx)
      if (held)
        return refuse(held === "?" ? "a command whose name variables give may run any program; there are too many ways to read it."
          : `a command whose name is a variable (\`${entry.expansion}\`) runs ${held === "a program" ? "a program the command assigns to a variable" : `\`${held}\``}, unseen by this check.`,
          "Name the program itself. " + PANEL)
      // Each way the variables can be read, with the command's other words, is a command of its own, checked whole: a
      // wrapper, a shell or a runner the variables make starts what follows it (Codex on #76, round 5: `a=su; a+=do;
      // $a -u x Xvfb :5`, `a=time; b=out; $a$b 30 xvfb-run …` passed, their names being no program checked here).
      const way = refusedWay(entry, values, ctx, display, options)
      if (way)
        return refuse(way.name === "?" ? "a command whose name variables give may run any program; there are too many ways to read it."
          : `a command whose name is a variable (\`${entry.expansion}\`) may run \`${way.name}\`, and that is refused here: ${way.why.replace(/^Out of sight: /, "").split(" The user could not see it")[0]}`,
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
    if (TERMINALS.has(listed) && !ownAnswers(args)) return terminalWhy(name)
    if (((OPENERS.has(listed) && !ownAnswers(args)) || (name === "gio" && ["open", "launch"].includes(args[0]))))
      return openerWhy(name === "gio" ? "gio " + args[0] : name)
    // -m alone or after other one-letter options (-Im webbrowser, -Imwebbrowser; review 2026-12-01)
    const module = (a, i) => { const m = /^-[bBdEhiIOPqRsSuvx]*m(.*)$/.exec(a); return m ? (m[1] || args[i + 1]) : undefined }
    if (PYTHON.test(name) && args.some((a, i) => module(a, i) === "webbrowser" || (/^-[A-Za-z]*c$/.test(a) && /\bwebbrowser\b/.test(args[i + 1] ?? ""))))
      return onDesktop("Python's webbrowser hands the page to the user's default browser, a copy running on their desktop.",
        "Use the web tools (web_open: the agent's own Chrome, its pages are tabs of the side panel).")
    if (name === "flatpak" && subcommand(args, ["--installation", "--arch", "--branch", "--command", "--runtime"]) === "run")
      return onDesktop("`flatpak run` starts the app with the user's desktop session: its window and its single copy are theirs.", `${PANEL} ${DESKTOP}`)
    if (name === "gapplication" && ["launch", "action"].includes(args[0]))
      return onDesktop(`\`gapplication ${args[0]}\` asks the application on the user's session bus, a copy on their desktop.`, `${PANEL} ${DESKTOP}`)
    // LibreOffice keeps one copy per profile: a second start hands its file to the copy that runs, the user's own when
    // theirs is open (2026-12-03). Its batch uses (--headless --convert-to …) and a profile of its own are not that.
    if (OFFICE.test(listed) && !has("--headless", "--invisible") && !answers && !args.some((a) => /^-env:UserInstallation=/.test(a) || BATCH_OFFICE.has(a.split("=")[0])))
      return onDesktop(`\`${name}\` keeps one copy per profile: started again, it hands its file to the copy that runs, on the user's own desktop when theirs is open.`,
        `${PANEL} To work in a copy of your own: sandbox_open with this command and gui: true.`)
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

// ---- looking at the screen and acting on it from a shell command (2026-12-03) ----------------------------------------------
// The agent screen carries more than the agent's own windows: the user's whole desktop and their own programs are cards of it
// (the 「整个桌面」 card draws the user's display there, a mirror card passes keys and clicks on to the user's real window). A
// command that grabs the screen showed the model the user's desktop without desktop_look ever asking; one that injects input
// typed into the user's program without desktop_act. Both are refused on any display: looking and acting go through the
// panel tool (a card) or the desktop tools (the desktop), where the user sees it, can mark it and answer.
const LOOK = "Look and act where the user sees it: for a card of the side panel, the panel tool's look and act; for the user's own desktop, desktop_look and desktop_act; for a tool's own window, that tool's screenshot operation."
const behind = (what) => `Out of sight: ${what} The user's own desktop and programs are cards of the agent screen too, and what a shell command sees or does there shows nowhere in the side panel. ${LOOK}`
/** Programs that take a picture of a screen, or serve it to someone else. */
const GRABBERS = new Set(["scrot", "xwd", "maim", "grim", "gnome-screenshot", "spectacle", "flameshot", "x11vnc", "xfce4-screenshooter",
  "ksnip", "shutter", "recordmydesktop", "wf-recorder", "byzanz-record"])
/** Programs that send keys and clicks to a screen. */
const INJECTORS = new Set(["xte", "ydotool", "wtype", "dotool", "xmacroplay", "xvkbd"])
/** xdotool's verbs that only ask about windows (kept allowed: `xdotool search --name x` gives window ids, no picture and no
 * input), and the ones that act; a chain is refused when any word of it acts. */
const XDOTOOL_READS = ["search", "getwindowname", "getwindowpid", "getwindowgeometry", "getwindowclassname", "getdisplaygeometry",
  "getmouselocation", "getactivewindow", "getwindowfocus", "get_num_desktops", "get_desktop", "get_desktop_for_window",
  "get_desktop_viewport", "version", "help", "--version", "--help", "-v", "-h"]
const XDOTOOL_ACTS = ["key", "keydown", "keyup", "type", "click", "mousedown", "mouseup", "mousemove", "mousemove_relative",
  "windowactivate", "windowfocus", "windowmove", "windowsize", "windowkill", "windowclose", "windowquit", "windowminimize",
  "windowmap", "windowunmap", "windowraise", "windowlower", "windowreparent", "windowstate", "set_window", "set_desktop",
  "set_num_desktops", "set_desktop_for_window", "set_desktop_viewport", "exec", "behave", "behave_screen_edge", "selectwindow", "-"]
const GRABS = { grab: (name) => behind(`\`${name}\` takes a picture of the screen.`),
  inject: (name) => behind(`\`${name}\` sends keys and clicks to the screen.`),
  xdotool: behind("`xdotool` sends keys, clicks and window changes to the screen (only its window queries, such as `xdotool search`, are left)."),
  import: behind("`import -window` (ImageMagick) takes a picture of the screen."),
  clipboard: (name) => behind(`\`${name}\` reads the clipboard: what the user copied, or pasted into a card.`),
  wmctrl: behind("`wmctrl` moves, closes or raises windows of the screen (listing them with -l is left)."),
  record: (name) => behind(`\`${name}\` records the screen.`),
  keys: behind("`xinput test` reads every key typed on the screen."),
}

/** open-computer-use (`ocu`, shipped in the Core release and on an agent shell's PATH; also its cli.py / server.py run by
 * path). Only what reads windows by name is left: doctor, windows, list-apps, cursor-position, help, version, and observe
 * / act without any screenshot spelling (argparse takes "--s", "--scr" … for --screenshot) or pixel coordinates. Everything
 * else is refused, whatever it is called: input, screenshot, snapshot, record, mcp (JSON-RPC on stdin), call (JSON args,
 * files, escapes cannot be read for what they do) (2026-12-06 round 3, reviewed: a denylist was got round four ways). */
const OCU = new Set(["ocu", "open-computer-use"])
const OCU_RUNTIME = /(?:^|\/)integrations\/opencode-desktop\/(?:cli|server)\.py$|(?:^|\/)bin\/(?:ocu|open-computer-use)$/
const OCU_READS = new Set(["", "doctor", "windows", "list-apps", "cursor-position", "help", "version", "--help", "-h", "--version"])
const OCU_PIXELS = /^--(?:to-)?[xy](?:=|$)/
const OCU_PICTURE = /^--s|visual/i
function ocuWhy(name, args) {
  const verb = args[0] ?? ""
  if (OCU_READS.has(verb)) return null
  if (verb === "observe" || verb === "act") {
    if (args.some((a) => OCU_PICTURE.test(a))) return GRABS.grab(`${name} ${verb} with a screenshot`)
    if (args.some((a) => OCU_PIXELS.test(a)))
      return behind(`\`${name} act\` with --x/--y clicks pixels of a picture you never saw: nothing checks what is there or whether you could read it. Act on a window's part by --name/--role, or aim by sight with the tools that check it.`)
    return null
  }
  if (verb === "screenshot" || verb === "snapshot") return GRABS.grab(`${name} ${verb}`)
  if (verb === "record") return GRABS.record(`${name} record`)
  return GRABS.inject(`${name} ${verb}`)
}

/** Why a command grabs the screen or injects input, or null. The shims of shimTable refuse the same uses. */
function behindWhy(name, args) {
  if (OCU.has(name)) return ocuWhy(name, args)
  const runtime = args.findIndex((a) => OCU_RUNTIME.test(a))         // python3 …/opencode-desktop/cli.py act …
  if (runtime >= 0) return /server\.py$/.test(args[runtime]) ? GRABS.inject("open-computer-use server.py (its MCP server)") : ocuWhy("ocu", args.slice(runtime + 1))
  if (GRABBERS.has(name)) return GRABS.grab(name)
  if (INJECTORS.has(name)) return GRABS.inject(name)
  if (name === "xdotool" && !(XDOTOOL_READS.includes(args[0] ?? "") && !args.some((a) => XDOTOOL_ACTS.includes(a)))) return GRABS.xdotool
  if (name === "import" && args.some((a) => a === "-window" || a === "-screen")) return GRABS.import
  if ((name === "convert" || name === "magick") && args.some((a) => /^x:/.test(a))) return GRABS.grab(`${name} x:`)
  if (name === "xclip" && args.some((a) => /^-o/.test(a))) return GRABS.clipboard("xclip -o")
  if (name === "xsel" && args.some((a) => a === "--output" || /^-[A-Za-z]{0,2}o/.test(a))) return GRABS.clipboard("xsel -o")
  if (name === "wl-paste") return GRABS.clipboard(name)
  if (name === "wmctrl" && args.some((a) => !/^-[lpGxdmhV]{1,3}$/.test(a))) return GRABS.wmctrl
  if (["ffmpeg", "ffplay", "avconv"].includes(name) && args.some((a) => ["x11grab", "xcbgrab", "kmsgrab"].includes(a))) return GRABS.record(`${name} -f x11grab`)
  if (/^gst-launch(-\d.*)?$/.test(name) && args.some((a) => /(?:^|[\s!])(?:ximagesrc|kmssrc)/.test(a))) return GRABS.record(`${name} ximagesrc`)
  if (name === "xinput" && /^(?:--)?test/.test(args[0] ?? "")) return GRABS.keys
  return null
}
/** Modules a program written into the command imports to grab the screen or to send it input. */
const PY_GRABS = "pyautogui|mss|pynput|pyscreenshot|pyscreeze|xdo|uinput|pyatspi|dogtail"
/** python-xlib speaks all of X: refused when the program also names what reads pixels, keys or the clipboard or sends input
 * (replay of 14 days, 2026-12-03: twelve commands that only read RandR properties with it were refused). */
const PY_XLIB = /(?:^|[\n;])[ \t]*(?:import|from)[ \t]+[^\n;#]*?\b(Xlib)\b/
const XLIB_ACTS = /\b(?:get_image|fake_input|xtest|warp_pointer|send_event|grab_(?:pointer|keyboard|key|button|server)|record_(?:create|enable)_context|query_keymap|convert_selection|set_input_focus|composite|shm|xfixes|damage|xinput)\b/
const PY_GRAB = [new RegExp(`(?:^|[\\n;])[ \\t]*import[ \\t]+[^\\n;#]*?\\b(${PY_GRABS})\\b`), new RegExp(`(?:^|[\\n;])[ \\t]*from[ \\t]+(${PY_GRABS})\\b`),
  /\b(ImageGrab)\b/, /gi\.repository[ \t]+import[^\n]*\b(Atspi)\b/,
  /\b(XGetImage|XShmGetImage|XTestFakeKeyEvent|XTestFakeButtonEvent|XTestFakeMotionEvent|XWarpPointer|XSendEvent)\b/]     // libX11 through ctypes

const windowlessWhy = (name) => refuse(`\`${name}\` is a browser with no window at all.`,
  "Use the web tools (their pages are tabs of the side panel), or a browser with its window: it opens on the agent screen, in the panel.")
const OFFICE = /^(?:soffice|libreoffice|loffice|lowriter|localc|loimpress|lodraw|lomath|lobase)$/
const screenWhy = (name) => refuse(`\`${name}\` starts a screen of its own that nobody looks at.`,
  "Start the program itself without it: whatever has a window opens on the agent screen, in the user's side panel.")

/** What `read` puts into the variable `wanted` from its input `fed`: the field at its place among the names (the last name
 * takes the rest of the line); undefined when read does not name it, "?" when the value cannot be told (no input known,
 * -d / -n / -N / -a change how it is cut). */
function readInto(wanted, args, fed) {
  const names = operands(args, ["-d", "-n", "-N", "-p", "-t", "-u", "-a", "-i"])
  const at = names.indexOf(wanted)
  if (at < 0) return undefined
  if (fed === undefined || args.some((a) => /^-[A-Za-z]*[dnNa]/.test(a))) return "?"
  const fields = fed.split("\n")[0].trim().split(/\s+/)
  return at === names.length - 1 ? fields.slice(at).join(" ") : fields[at] ?? ""
}

/** The display a program is given by an option of its own (`-display :0`, `--display=:0`): it counts like DISPLAY=
 * (2026-12-03: `xterm -display :0`, `zenity --display=:0` went to the user's own desktop). */
function displayOption(args) {
  for (let i = 0; i < args.length; i++) {
    const m = /^--?display(?:=(.*))?$/.exec(args[i])
    if (m && (m[1] ?? args[i + 1]) !== undefined) return m[1] ?? args[i + 1]
  }
  return undefined
}
/** Programs whose arguments are words to print, search for or compare: no option of theirs sends a window anywhere. */
const WORDS_ONLY = new Set(["echo", "printf", "grep", "egrep", "fgrep", "rg", "ag", "ack", "sed", "awk", "gawk", "cat", "git", "man", "which",
  "type", "test", "[", "[[", "find", "ls", "jq", "diff", "wc", "head", "tail", "sort", "tr", "cut", "tee", "logger", "true", ":"])
const NAMES_DISPLAY = /^[A-Za-z0-9.\-[\]]*:\d+(?:\.\d+)?$/

// ---- a program written into the command (python -c, node -e, a here-document for either) ----------------------------------
/** The string literals, names and brackets of a program's text (Python or JavaScript), in order: {s: text} a string, {w: name}
 * a name with its dots, {p: char} anything else. Comments are left out; what a formatted string computes is one word "x". */
function lexed(code, python) {
  const out = []
  // `bare`: the text with what its strings hold and its comments blanked out, place for place: what the program does, not
  // the words it carries (Codex on wjxssb/opencode-setup#76: a word in a string or in data was taken for an action)
  const bare = code.split("")
  const blank = (from, to) => { for (let k = from; k < to && k < bare.length; k++) if (bare[k] !== "\n") bare[k] = " " }
  for (let i = 0; i < code.length; i++) {
    const c = code[i]
    if (/\s/.test(c)) continue
    if (python ? c === "#" : c === "/" && code[i + 1] === "/") { const nl = code.indexOf("\n", i); const end = nl < 0 ? code.length : nl; blank(i, end); i = end; continue }
    if (!python && c === "/" && code[i + 1] === "*") { const at = code.indexOf("*/", i + 2); const end = at < 0 ? code.length : at + 1; blank(i, end + 1); i = end; continue }
    if (c === "'" || c === '"' || (!python && c === "`")) {
      const close = python && code.startsWith(c.repeat(3), i) ? c.repeat(3) : c
      let j = i + close.length, text = ""
      // r"…": its backslashes are characters of the text, not escapes (Codex on #76, round 10: `os.system(r"echo
      // safe\ngimp -i")` prints one line and was read as two commands). The prefix stands before the quote.
      const prefix = out[out.length - 1]
      const prefixed = python && prefix?.w !== undefined && prefix.end === i && /^[rRbBuUfF]{1,2}$/.test(prefix.w)
      const raw = prefixed && /[rR]/.test(prefix.w)
      while (j < code.length && !code.startsWith(close, j)) {
        if (code[j] === "\\" && j + 1 < code.length) {
          const e = code[j + 1]
          text += raw ? code[j] + e : e === "n" ? "\n" : e === "t" ? "\t" : e
          j += 2
          continue
        }
        if (close.length === 1 && c !== "`" && code[j] === "\n") break       // a string left open ends with its line
        text += code[j++]
      }
      const formatted = c === "`" || (prefixed && /[fF]/.test(prefix.w))
      if (prefixed) out.pop()
      const computed = formatted && (c === "`" ? /\$\{/ : /\{/).test(text)
      out.push({ s: formatted ? text.replace(c === "`" ? /\$\{[^}]*\}/g : /\{[^{}]*\}/g, "x") : text, ...(computed ? { f: true } : {}), ...(c === "`" ? { t: true } : {}) })
      for (let k = i + close.length; k < j; k++) bare[k] = " "
      i = j + close.length - 1
      continue
    }
    if (/[A-Za-z_$]/.test(c)) {
      let j = i
      while (j < code.length && /[A-Za-z0-9_$.]/.test(code[j])) j++
      out.push({ w: code.slice(i, j), end: j })
      i = j - 1
      continue
    }
    out.push({ p: c })
  }
  out.bare = bare.join("")
  return out
}

/** The parts between the commas of the bracket that opens at tokens[at] (at most `most` tokens are read), and where it ends. */
function grouped(tokens, at, most = 600) {
  const parts = [[]]
  let depth = 0, j = at
  for (; j < tokens.length && j - at < most; j++) {
    const p = tokens[j].p
    if (p && "([{".includes(p)) { if (++depth === 1) continue }
    else if (p && ")]}".includes(p)) { if (--depth === 0) break }
    else if (p === "," && depth === 1) { parts.push([]); continue }
    parts[parts.length - 1].push(tokens[j])
  }
  return { parts: parts.filter((part) => part.length), end: j }
}
const shellWord = (word) => `'${word.replaceAll("'", `'\\''`)}'`
/** The words of a list of a program's text: its strings, and "x" for whatever the program computes. */
const listed = (tokens, at) => grouped(tokens, at).parts.map((part) => part.length === 1 && part[0].s !== undefined ? part[0].s : "x")

/** Functions that start a program: by the last part of their name (subprocess.run, sp.Popen, os.system, child_process.spawn). */
const PY_CALLS = new Set(["run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput", "system", "popen",
  "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv",
  "spawnve", "spawnvp", "spawnvpe", "posix_spawn", "posix_spawnp", "startfile", "spawn", "create_subprocess_exec", "create_subprocess_shell"])
const JS_CALLS = new Set(["spawn", "spawnSync", "exec", "execSync", "execFile", "execFileSync", "Command", "$"])
/** Names of these that many other things are called too (`app.run("0.0.0.0")`, `db.exec("…")`, `client.call("snapshot")`):
 * they start a program only as a function of its own or of one of these owners (or a name the text gives one of them). */
const PY_GENERIC = new Set(["run", "call", "system", "spawn", "popen"])
const PY_OWNERS = ["subprocess", "os", "pexpect", "asyncio", "sh", "commands"]
const JS_GENERIC = new Set(["spawn", "exec", "Command", "$"])
const JS_OWNERS = ["child_process", "childProcess", "cp", "Bun", "Deno", "execa", "zx"]
const CHILD_PROCESS = /^(?:(?:node:)?child_process|subprocess|os|pexpect)$/      // require("child_process").exec, __import__("os").system

/** The names a program's text gives the modules that start programs (`import subprocess as sp`, `const cp = require("child_process")`). */
function owners(code, python) {
  const found = new Set(python ? PY_OWNERS : JS_OWNERS)
  const patterns = python ? [/\bimport[ \t]+(?:subprocess|os|pexpect|asyncio)[ \t]+as[ \t]+([A-Za-z_][A-Za-z0-9_]*)/g,
    /(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*(?:subprocess|os|pexpect)(?![A-Za-z0-9_.(])/g]            // sp = subprocess
    : [/\b([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:await\s+import|require)\(\s*['"`](?:node:)?child_process['"`]/g,
      /\bimport\s+(?:\*\s+as\s+)?([A-Za-z_$][A-Za-z0-9_$]*)\s+from\s+['"`](?:node:)?child_process['"`]/g]
  for (const pattern of patterns) for (const m of code.matchAll(pattern)) found.add(m[1])
  return found
}

/** Whether tokens[i] names a function that starts a program (see launches). `own`: whether a name many other things have
 * too counts when it stands alone (the text takes it from a module that starts programs: `from subprocess import run`,
 * `const { exec } = require("child_process")`). */
function starts(tokens, i, calls, generic, known, own) {
  const name = tokens[i].w
  const at = name.lastIndexOf(".")
  const last = name.slice(at + 1)
  if (!calls.has(last)) return false
  if (!generic.has(last)) return true
  if (at >= 0) return known.has(name.slice(0, at).split(".").pop())
  // as a method of something computed, only of require("child_process") or __import__("os") itself; else a function of its own
  if (tokens[i - 1]?.p === ".") return tokens[i - 2]?.p === ")" && CHILD_PROCESS.test(tokens[i - 3]?.s ?? "")
  return own(last)
}

/** What a program's text starts: `texts`, the command lines as shell texts (the first argument of each call of `calls`: a
 * list of words, or a string with a list of arguments after it; a tagged template of $ (zx, Bun)); `names`, the variables
 * such a call is given; `any`, whether it starts anything at all. */
/**
 * The token ranges of functions this program defines and never mentions again: what is written in them is not run
 * (Codex on #76, round 17: `function launchLater() { execSync("gimp -i") }` with nothing calling it was refused).
 * A name mentioned anywhere else — called, passed, exported — is not one of these, so nothing that could run is
 * left out. JavaScript only: a Python body has no closing mark to go by.
 */
function uncalled(tokens, python) {
  if (python) return []
  const mentions = new Map()
  for (const t of tokens) if (t.w !== undefined) mentions.set(t.w, (mentions.get(t.w) ?? 0) + 1)
  const out = []
  for (let i = 0; i + 2 < tokens.length; i++) {
    if (tokens[i].w !== "function" || tokens[i + 1].w === undefined || tokens[i + 2].p !== "(") continue
    if ((mentions.get(tokens[i + 1].w) ?? 0) !== 1) continue
    // Only a function standing as a statement of its own: `const f = function go(){…}; f()` and
    // `(function go(){…})()` both run, and their name is still written once (own review).
    const before = tokens[i - 1]
    if (before !== undefined && before.p !== ";" && before.p !== "}" && before.p !== "{") continue
    let k = i + 2, depth = 0
    for (; k < tokens.length; k++) {
      if (tokens[k].p === "(") depth++
      else if (tokens[k].p === ")") { depth--; if (depth === 0) break }
    }
    if (tokens[k + 1]?.p !== "{") continue
    let body = 0
    for (k = k + 1; k < tokens.length; k++) {
      if (tokens[k].p === "{") body++
      else if (tokens[k].p === "}") {
        body--
        // …and nothing calls it on the spot either
        if (body === 0) { if (tokens[k + 1]?.p !== "(") out.push([i, k]); break }
      }
    }
  }
  return out
}

function launches(tokens, calls, generic, known, own, skip = []) {
  const texts = [], names = new Set(), ranges = [], dirs = [], envs = []
  // What each named list is given to: a list made in a variable runs where that launch says, with its environment
  // (Codex on #76, round 16: `cmd = [...]; run(cmd, cwd="child")` was read beside the outer command). Every launch
  // that uses it is kept, not only the last (round 17: two launches of one list, one of them in another folder).
  const context = new Map()
  let any = false
  for (let i = 0; i + 1 < tokens.length; i++) {
    const name = tokens[i].w
    // getattr(subprocess, "run")( … ): the call is the bracket after it
    if (skip.some(([from, to]) => i >= from && i <= to)) continue
    const got = name === "getattr" && tokens[i + 1]?.p === "(" && known.has(tokens[i + 2]?.w) && tokens[i + 3]?.p === "," &&
      calls.has(tokens[i + 4]?.s) && tokens[i + 5]?.p === ")" && tokens[i + 6]?.p === "("
    if (name === undefined || !(got || starts(tokens, i, calls, generic, known, own))) continue
    const at = got ? i + 6 : i + 1
    const next = tokens[at]
    if (!got && name.endsWith("$")) {          // only as a tagged template: $`cmd`; $("…") is someone's selector
      if (next.s !== undefined && next.t) { any = true; texts.push(next.s); dirs.push(undefined); envs.push({ own: false }) }
      continue
    }
    if (next.p !== "(") continue
    any = true
    const { parts, end } = grouped(tokens, at)
    // The folder this launch gives its child (cwd="child", cwd: "child"): the script it names is that folder's,
    // not the one beside the outer command (Codex on #76, round 13).
    const here = givenCwd(parts)
    // env={…} / env: {…} hands the child an environment of its own: what the shell around it has is not its
    // (Codex on #76, round 15: `run(["bash","-c","DISPLAY=${DISPLAY-:0} gimp"], env={})` went by).
    const ownEnv = parts.some((part) => part.some((t, k) => t.w === "env" && (part[k + 1]?.p === "=" || part[k + 1]?.p === ":")))
    // …and the DISPLAY that environment itself holds, when it names one: a replaced environment is not an empty
    // one (Codex on #76, round 16: `env={"DISPLAY": ":418"}` was read as no display at all).
    const envDisplay = ownEnv ? givenDisplay(parts) : undefined
    ranges.push([at, end])            // what the call is given: among it, a DISPLAY is the environment of what it starts
    // the variables that are the command itself (`run(cmd)`, `run(cmd + ["-q"])`, `spawn(cmd[0], cmd.slice(1))`), not
    // those among a list's words (`run(["dpkg", "-S", *tools])`)
    // (also the one a list is made of whole: `run([*cmd])`, `spawn(...cmd)`)
    const head = parts[0] ?? []
    const spread = head[0]?.p === "[" ? 1 : 0
    // a name this call is given: the list it holds runs where this call says, with the environment it gives
    const name_ = (word) => {
      names.add(word)
      const held = context.get(word) ?? []
      if (!held.some((one) => one.here === here && one.ownEnv === ownEnv && one.envDisplay === envDisplay))
        held.push({ here, ownEnv, envDisplay })
      context.set(word, held)
    }
    if (head[spread]?.p === "*" && head[spread + 1]?.w !== undefined) name_(head[spread + 1].w.split(".")[0])
    if (head[spread]?.p === "." && head[spread + 1]?.p === "." && head[spread + 2]?.p === "." && head[spread + 3]?.w !== undefined) name_(head[spread + 3].w.split(".")[0])
    for (const part of parts.slice(0, 1)) {
      let depth = 0
      for (const t of part) {
        if (t.p && "([{".includes(t.p)) depth++
        else if (t.p && ")]}".includes(t.p)) depth--
        else if (t.w !== undefined && depth === 0) name_(t.w.split(".")[0])
      }
    }
    // shell: true (Node) / shell=True (Python): what follows is given to a shell, so the characters in it are the
    // shell's own and not a command's data (Codex on #76, round 17: `spawnSync("echo", ["safe; gimp -i"], {shell:
    // true})` runs gimp).
    const viaShell = parts.some((part) =>
      part.some((t, k) => (t.w === "shell" || t.s === "shell") && (part[k + 1]?.p === ":" || part[k + 1]?.p === "=") &&
        (part[k + 2]?.w === "true" || part[k + 2]?.w === "True" || part[k + 2]?.s !== undefined)))
    const first = parts[0] ?? []
    if (!first.length) { while (dirs.length < texts.length) { dirs.push(here); envs.push({ own: ownEnv, display: envDisplay }) }; continue }
    // os.execl(path, arg0, arg1, …), os.spawnlp(mode, file, arg0, arg1, …): the file, then the arguments after arg0
    // (Codex on #76, round 7: `os.execl("/usr/bin/gimp", "gimp", "-i")` was read as gimp alone)
    const fn = (got ? tokens[i + 4].s : name).split(".").pop()
    // os.execv(file, args), os.spawnv(mode, file, args), os.posix_spawn(path, argv, env): the file, then the words of
    // the list after it, its first (the program's own name) left out (Codex on #76, round 10: only the file was read)
    if (/^(?:(?:exec|spawn)v(?:p|e|pe)?|posix_spawnp?)$/.test(fn)) {
      const from = fn.startsWith("spawn") && !fn.startsWith("spawnv") ? 1 : fn === "posix_spawn" || fn === "posix_spawnp" ? 0 : fn.startsWith("spawn") ? 1 : 0
      const scalar = (part) => (part?.length === 1 && part[0].s !== undefined ? part[0].s : part?.length === 1 && part[0].w !== undefined ? "x" : null)
      const file = scalar(parts[from])
      const list = parts[from + 1]
      const at = list && (list[0]?.p === "[" || list[0]?.p === "(") ? tokens.indexOf(list[0]) : -1
      if (file !== null && at >= 0) texts.push([file, ...listed(tokens, at).slice(1)].map(shellWord).join(" "))
      else if (file !== null) texts.push(shellWord(file))
      while (dirs.length < texts.length) { dirs.push(here); envs.push({ own: ownEnv, display: envDisplay }) }
      continue
    }
    // asyncio.create_subprocess_exec(program, *args, …): the program, then every word after it, up to the first
    // keyword argument (Codex on #76, round 12: only the program was read, so ("gimp", "-i") went by).
    if (fn === "create_subprocess_exec") {
      const scalar = (part) => (part?.length === 1 && part[0].s !== undefined ? part[0].s : part?.length === 1 && part[0].w !== undefined ? "x" : null)
      const file = scalar(parts[0])
      const words = []
      for (const part of parts.slice(1)) {
        if (part.length >= 2 && part[0].w !== undefined && part[1].p === "=") break      // stdout=…, env=…, cwd=…
        const word = scalar(part)
        if (word === null) break
        words.push(word)
      }
      if (file !== null) texts.push([file, ...words].map(shellWord).join(" "))
      while (dirs.length < texts.length) { dirs.push(here); envs.push({ own: ownEnv, display: envDisplay }) }
      continue
    }
    if (/^(?:exec|spawn)l(?:p|e|pe)?$/.test(fn)) {
      const scalar = (part) => part.length === 1 && part[0].s !== undefined ? part[0].s : part.length === 1 && part[0].w !== undefined ? "x" : null
      const from = fn.startsWith("spawn") ? 1 : 0
      const file = scalar(parts[from] ?? [])
      if (file !== null) texts.push([file, ...parts.slice(from + 2).map(scalar).filter((word) => word !== null)].map(shellWord).join(" "))
      while (dirs.length < texts.length) { dirs.push(here); envs.push({ own: ownEnv, display: envDisplay }) }
      continue
    }
    // executable="…" replaces the program while the list stays its argv: `run(["echo", "-i"], executable="gimp")`
    // starts gimp with -i, and reading the list alone checked echo (Codex on #76, round 14).
    const override = givenWord(parts, "executable")
    if (first[0].p === "[" || first[0].p === "(") {
      const ws = listed(first, 0)
      if (override !== undefined) { if (ws.length || override) texts.push([override, ...ws.slice(1)].map(shellWord).join(" ")) }
      else if (ws.length) texts.push(viaShell ? ws.join(" ") : ws.map(shellWord).join(" "))
    } else if (override !== undefined && first[0].s !== undefined) {
      texts.push([override, ...(parts[1]?.[0]?.p === "[" ? listed(parts[1], 0).slice(1) : [])].map(shellWord).join(" "))
    } else if (first[0].s !== undefined) {
      let text = first.map((t) => t.s !== undefined ? t.s : t.w !== undefined ? "x" : "").join("")
      if (parts[1]?.[0]?.p === "[") text += " " + listed(parts[1], 0).map((word) => viaShell ? word : shellWord(word)).join(" ")
      texts.push(text)
    } else if (/(?:^|\.)split$/.test(first[0].w ?? "") && first[1]?.p === "(" && first[2]?.s !== undefined) {
      texts.push(first[2].s)                                                                                      // run(shlex.split("…"))
    } else {
      const ws = parts.filter((part) => part.length === 1 && part[0].s !== undefined).map((part) => part[0].s)   // os.spawnlp(mode, "x", …)
      if (ws.length) texts.push(ws.map(shellWord).join(" "))
    }
    while (dirs.length < texts.length) { dirs.push(here); envs.push({ own: ownEnv, display: envDisplay }) }
  }
  return { texts, names, any, ranges, dirs, envs, context }
}

/** The DISPLAY an environment given to a launch holds ({"DISPLAY": ":0"}, { DISPLAY: ":0" }); undefined for none. */
function givenDisplay(parts) {
  for (const part of parts)
    for (let k = 0; k + 2 < part.length; k++) {
      const key = part[k].s !== undefined ? part[k].s : part[k].w
      if (key === "DISPLAY" && (part[k + 1]?.p === ":" || part[k + 1]?.p === "=") && part[k + 2]?.s !== undefined) return part[k + 2].s
    }
  return undefined
}

/** A word a launch is given by name (cwd="x", executable="y", { cwd: "x" }); undefined when it says none. */
function givenWord(parts, key) {
  for (const part of parts)
    for (let k = 0; k + 2 < part.length; k++)
      if (part[k].w === key && (part[k + 1]?.p === "=" || part[k + 1]?.p === ":") && part[k + 2]?.s !== undefined) return part[k + 2].s
  return undefined
}

/** The working directory a launch is given, when it says one in so many words (cwd="x", cwd: "x"); else undefined. */
function givenCwd(parts) {
  // `cwd="x"` (Python) and `{ cwd: "x" }` (JS) alike; a "cwd" in quotes is a string, not this option.
  return givenWord(parts, "cwd")
}

/** Whether a program's text launches a browser (Playwright, Puppeteer) without a window: each launch by its own options
 * (Codex on #76, round 7: one launch with headless off let every other launch of the text through). A launch whose
 * options are given in a variable or spread (`launch(**opts)`, `launch(opts)`) counts as headed when the text turns
 * headless off somewhere; one with its options written out is headed only when they turn it off. */
function launchesHidden(tokens, bare, python) {
  const call = python ? /(?:^|\.)(?:launch|launch_persistent_context)$/ : /(?:^|\.)(?:launch|launchPersistentContext|launchServer)$/
  const off = (t, k, flat) => t.w === "headless" && flat[k + 1]?.p === (python ? "=" : ":") && flat[k + 2]?.w === (python ? "False" : "false")
  const on = (t, k, flat) => t.w === "headless" && flat[k + 1]?.p === (python ? "=" : ":") && flat[k + 2]?.w !== (python ? "False" : "false")
  for (let i = 0; i + 1 < tokens.length; i++) {
    if (tokens[i].w === undefined || !call.test(tokens[i].w) || tokens[i + 1]?.p !== "(") continue
    const { parts } = grouped(tokens, i + 1)
    const flat = parts.flat()
    if (flat.some((t, k) => off(t, k, flat))) continue
    if (flat.some((t, k) => on(t, k, flat))) return true
    const opaque = parts.some((part) => (part.length === 1 && part[0].w !== undefined) || part[0]?.p === "*" || part[0]?.p === "..." || part[0]?.p === ".")
    if (opaque && (python ? /\bheadless\s*=\s*False\b/ : /\bheadless\s*:\s*false\b/).test(bare)) continue
    return true
  }
  return false
}

/** Lists of words a program's text keeps in a variable that it then starts (`cmd = ["xvfb-run", …]; subprocess.run(cmd)`),
 * when they begin with a program refused wherever it runs, or a browser with --headless among them. `names`: the
 * variables given to the calls that start programs. Any other list of words is data: the names of programs to look for
 * (`for p in ["scrot", "xdotool"]: shutil.which(p)`), columns, choices (Codex on #76). */
function namedLists(tokens, names) {
  const found = []
  for (let i = 2; i < tokens.length; i++) {
    if (tokens[i - 1].p !== "=" || !names.has(tokens[i - 2].w) || tokens[i - 3]?.p === "=") continue
    const name = tokens[i - 2].w
    // a command line kept as one string (`cmd = "xvfb-run -a pytest"; run(cmd, shell=True)`)
    if (tokens[i].s !== undefined) { found.push({ text: tokens[i].s, name }); continue }
    if ((tokens[i].p !== "[" && tokens[i].p !== "(") || tokens[i + 1]?.s === undefined) continue
    // a list given to a call that starts programs is the command line it starts, judged as one (Codex on #76, round 8:
    // `cmd = ["gimp", "-i"]; subprocess.run(cmd)` passed while the same list given to run() was refused)
    found.push({ text: listed(tokens, i).map(shellWord).join(" "), name })
  }
  return found
}
const NODES = new Set(["node", "nodejs", "bun", "deno", "tsx", "ts-node"])
/** The program a command gives its interpreter in its own words: `python -c CODE`, `node -e CODE`, or the interpreter's input
 * when it names no script (`python3 - <<'PY'`); {python, text}, or undefined. */
function inlineCode(name, args, fed) {
  if (PYTHON.test(name) || /^(?:pypy[0-9.]*|ipython3?)$/.test(name)) {
    for (let i = 0; i < args.length; i++) {
      const a = args[i]
      if (/^-[A-Za-z]*c$/.test(a)) return args[i + 1] !== undefined ? { python: true, text: args[i + 1] } : undefined
      if (a === "-") break
      if (/^-[A-Za-z]*m$/.test(a)) return undefined
      if (a === "-W" || a === "-X") { i++; continue }
      if (!a.startsWith("-")) return undefined       // a script file: its input is data
    }
    return fed !== undefined ? { python: true, text: fed } : undefined
  }
  if (NODES.has(name)) {
    if (name === "deno" && args[0] === "eval") { const text = args.slice(1).find((a) => !a.startsWith("-")); return text ? { text } : undefined }
    for (let i = 0; i < args.length; i++) {
      const a = args[i]
      if (/^(?:-e|--eval|-p|--print|-pe)$/.test(a)) return args[i + 1] !== undefined ? { text: args[i + 1] } : undefined
      if (/^--(?:eval|print)=/.test(a)) return { text: a.slice(a.indexOf("=") + 1) }
      if (a === "-") break
      if (["-r", "--require", "--import", "--loader", "-C", "--conditions"].includes(a)) { i++; continue }
      if (!a.startsWith("-")) return undefined
    }
    return fed !== undefined ? { text: fed } : undefined
  }
  return undefined
}

const HEADLESS = (name) => refuse(`the ${name} in this command runs a browser headless.`,
  "Use the web tools (their pages are tabs of the side panel), or launch the browser with headless off: it opens on the agent screen, in the panel.")
/** The displays a program's text sets itself, as its code does it (never a word in a string or a comment): the process's own
 * environment (os.environ["DISPLAY"] = …, os.putenv, process.env.DISPLAY = …, Tk(screenName=…)); and, when the program
 * starts programs (`launching`), the environment it writes for them ({"DISPLAY": …}, DISPLAY=…). `unset`: the command has
 * no display of its own, so a default (setdefault) takes effect. A value the program computes is not known, and not judged. */
function displaysSet(tokens, python, ranges, unset) {
  const found = []
  // Within a call that starts a program, or within what is written into an environment: anywhere else a "DISPLAY" in a
  // dictionary is a word of the program's own data (Codex on #76, round 9: `print(json.dumps({"DISPLAY": ":0"}))` beside
  // a `run(["true"])` was refused).
  const inCall = (k) => ranges.some(([from, to]) => k > from && k < to)
  const word = (k, pattern) => tokens[k]?.w !== undefined && pattern.test(tokens[k].w)
  const p = (k, c) => tokens[k]?.p === c
  const named = (k) => tokens[k]?.s === "DISPLAY"
  // a value that is a name the program gives one string and no other (`d = ":0"; os.environ["DISPLAY"] = d`) is that string
  const constant = (name) => {
    const given = tokens.flatMap((t, k) => t.w === name && p(k + 1, "=") && !p(k + 2, "=") && !p(k - 1, ".") ? [tokens[k + 2]] : [])
    return given.length === 1 && given[0]?.s !== undefined && !given[0].f ? given[0].s : undefined
  }
  const value = (k) => {
    const t = tokens[k]
    const held = t?.s !== undefined ? (t.f ? undefined : t.s) : t?.w !== undefined && /^[A-Za-z_$][A-Za-z0-9_$]*$/.test(t.w) ? constant(t.w) : undefined
    if (held !== undefined) found.push(held)
  }
  // the names of the dictionaries the text hands a launch as its environment (`e = {"DISPLAY": ":0"}; run(cmd, env=e)`)
  const kept = new Set(tokens.flatMap((t, k) => word(k, /(?:^|\.)env$/) && p(k + 1, python ? "=" : ":") && tokens[k + 2]?.w !== undefined ? [tokens[k + 2].w] : []))
  let within = -1                       // up to here the words are what os.environ.update( … ) / Object.assign(process.env, … ) is given
  for (let i = 0; i < tokens.length; i++) {
    if ((python ? word(i, /(?:^|\.)environ\.update$/) : word(i, /^Object\.assign$/) && word(i + 2, /^process\.env$/)) && p(i + 1, "(")) within = Math.max(within, grouped(tokens, i + 1).end)
    if (python && word(i, /(?:^|\.)environ$/) && p(i + 1, "|") && p(i + 2, "=") && p(i + 3, "{")) within = Math.max(within, grouped(tokens, i + 3).end)     // os.environ |= {…}
    // env={…} / env: {…} given to a call, and a dictionary made for that
    if (word(i, /(?:^|\.)env$/) && p(i + 1, python ? "=" : ":") && (p(i + 2, "{") || (python && word(i + 2, /^dict$/) && p(i + 3, "("))))
      within = Math.max(within, grouped(tokens, p(i + 2, "{") ? i + 2 : i + 3).end)
    if (tokens[i]?.w !== undefined && kept.has(tokens[i].w) && p(i + 1, "=") && !p(i + 2, "=") && p(i + 2, "{")) within = Math.max(within, grouped(tokens, i + 2).end)
    if (python && word(i, /(?:^|\.)environ\.__setitem__$/) && p(i + 1, "(") && named(i + 2) && p(i + 3, ",")) value(i + 4)
    const launching = i < within || inCall(i)
    if (python) {
      if (word(i, /(?:^|\.)environ$/) && p(i + 1, "[") && named(i + 2) && p(i + 3, "]") && p(i + 4, "=")) value(i + 5)
      else if (word(i, /(?:^|\.)putenv$/) && p(i + 1, "(") && named(i + 2) && p(i + 3, ",")) value(i + 4)
      else if (unset && word(i, /(?:^|\.)setdefault$/) && p(i + 1, "(") && named(i + 2) && p(i + 3, ",")) value(i + 4)
      else if (word(i, /^screenName$/) && p(i + 1, "=")) value(i + 2)
      else if (launching && named(i) && p(i + 1, ":")) value(i + 2)
      else if (launching && word(i, /^DISPLAY$/) && p(i + 1, "=")) value(i + 2)
    } else if (word(i, /^process\.env\.DISPLAY$/) && p(i + 1, "=")) value(i + 2)
    else if (word(i, /^process\.env$/) && p(i + 1, "[") && named(i + 2) && p(i + 3, "]") && p(i + 4, "=")) value(i + 5)
    else if (launching && (named(i) || word(i, /^DISPLAY$/)) && p(i + 1, ":")) value(i + 2)
  }
  return found
}

/** The modules a script takes in: require("x"), import … from "x", import "x", import("x"). */
function modules(tokens) {
  const found = []
  tokens.forEach((t, i) => {
    if (t.s === undefined) return
    const before = tokens[i - 1]
    if (before?.w === "from" || before?.w === "import" || (before?.p === "(" && /^(?:require|import)$/.test(tokens[i - 2]?.w ?? ""))) found.push(t.s)
  })
  return found
}
const JS_GRABS = /^(?:robotjs|@nut-tree(?:-fork)?\/.+|screenshot-desktop|node-screenshots|x11|uiohook-napi)$/

/** Why a program written into the command would start something out of sight, or null: the programs it starts (read as
 * commands), a screen of its own, a browser it launches headless, a display other than the agent screen. It is read for
 * what it does: a word in a string, in a comment or in data it only writes down or prints is no action (Codex on
 * wjxssb/opencode-setup#76: JSON.stringify({headless: true}) and an argparse option --headless were refused, and with
 * them ordinary file writing and inspection). When that cannot be told, the command is let through. */
function codeWhy(code, python, display, options) {
  const level = (options.level ?? 0) + 1
  if (level > 3) return null
  const inner = { ...options, level }
  const tokens = lexed(code, python)
  const bare = tokens.bare
  // a name many things have (run, call, exec, spawn) standing alone: only when the text takes it from where programs start
  // (under another name too: `from subprocess import run as r`, `const { exec: e } = require("child_process")`; `import *`
  // takes them all)
  const taken = new Set(), renamed = new Map()
  let all = false
  const take = (items, as) => {
    for (const item of items.split(",")) {
      const [name, other] = item.trim().replace(/[()]/g, "").split(as).map((part) => part.trim())
      if (name === "*") all = true
      if (name) taken.add(name)
      if (name && other) renamed.set(other, name)
    }
  }
  if (python) for (const m of bare.matchAll(/\bfrom[ \t]+(?:subprocess|os|pexpect|asyncio)[ \t]+import[ \t]+([^\n;]+)/g)) take(m[1], /\s+as\s+/)
  else {
    for (const m of code.matchAll(/\{([^}]*)\}\s*=\s*(?:await\s+import|require)\(\s*['"`](?:node:)?child_process['"`]/g)) take(m[1], /\s*:\s*/)
    for (const m of code.matchAll(/\bimport\s*\{([^}]*)\}\s*from\s*['"`](?:node:)?child_process['"`]/g)) take(m[1], /\s+as\s+/)
  }
  // (`run = subprocess.run`, `const sh = require("child_process").execSync`)
  for (const m of (python ? bare : code).matchAll(python ? /(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*(?:subprocess|os|pexpect)\.([A-Za-z_][A-Za-z0-9_]*)(?![A-Za-z0-9_.(])/g
    : /\b([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*require\(\s*['"`](?:node:)?child_process['"`]\s*\)\.([A-Za-z_$][A-Za-z0-9_$]*)(?![A-Za-z0-9_$(])/g)) {
    taken.add(m[2])
    if (m[1] !== m[2]) renamed.set(m[1], m[2])
  }
  for (const t of tokens) if (t.w !== undefined && renamed.has(t.w)) t.w = renamed.get(t.w)
  // A program in a string that the program runs is a program: read the same way. Run, not made: compile("…") and
  // new Function("…") only build a code object or a function; their text counts when that is run (exec(compile(…)),
  // code = compile(…); exec(code), new Function("…")(), f = new Function("…"); f()). Codex on #76, round 3.
  const simpleName = (t) => t?.w !== undefined && /^[A-Za-z_$][A-Za-z0-9_$]*$/.test(t.w)
  /** Where the one value the program gives a name stands (the token after `name =`), or -1. */
  const given = (name) => {
    const at = tokens.flatMap((t, k) => t.w === name && tokens[k + 1]?.p === "=" && tokens[k + 2]?.p !== "=" && tokens[k - 1]?.p !== "." ? [k + 2] : [])
    return at.length === 1 ? at[0] : -1
  }
  /** The source text that stands at tokens[k]: a string, compile("…", …) of one, or a name given one of these once. */
  const sourceAt = (k, deep = 0) => {
    const t = tokens[k]
    if (t?.s !== undefined) return t.s
    if (python && t?.w === "compile" && tokens[k + 1]?.p === "(" && tokens[k + 2]?.s !== undefined) return tokens[k + 2].s
    if (simpleName(t) && deep < 2 && tokens[k + 1]?.p !== "(") { const at = given(t.w); return at < 0 ? undefined : sourceAt(at, deep + 1) }
    return undefined
  }
  for (let i = 0; i + 2 < tokens.length; i++) {
    const name = tokens[i].w
    if (name === undefined || tokens[i - 1]?.p === "." || tokens[i + 1].p !== "(") continue
    let body
    if (python ? /^(?:exec|eval)$/.test(name) : /^(?:eval|(?:vm\.)?runIn(?:This|New)Context)$/.test(name)) body = sourceAt(i + 2)
    else if (!python && name === "Function") {
      const { parts, end } = grouped(tokens, i + 1)
      let after = end + 1
      while (tokens[after]?.p === ")") after++
      let k = i - 1
      if (tokens[k]?.w === "new") k--
      const kept = tokens[k]?.p === "=" && simpleName(tokens[k - 1]) ? tokens[k - 1].w : undefined
      const called = tokens[after]?.p === "(" || (kept !== undefined && tokens.some((t, j) => j !== k - 1 &&
        ((t.w === kept && tokens[j + 1]?.p === "(") || t.w === `${kept}.call` || t.w === `${kept}.apply`)))
      const last = parts[parts.length - 1]
      if (called && last?.length === 1 && last[0].s !== undefined) body = last[0].s
    }
    const why = body !== undefined ? codeWhy(body, python, display, inner) : null
    if (why) return why
  }
  const own = python ? (name) => all || taken.has(name)
    : (name) => name === "$" ? /\bzx\b|\bexeca\b|\bBun\b|\bbun\b/.test(code) : name !== "Command" && /child_process/.test(code)
  const asleep = uncalled(tokens, python)
  const started = python ? launches(tokens, PY_CALLS, PY_GENERIC, owners(bare, true), own, asleep)
    : launches(tokens, JS_CALLS, JS_GENERIC, owners(code, false), own, asleep)
  // Each launch is read where it runs and with the environment it is given: a child given cwd="x" runs x's own
  // script (round 13), and one given an environment of its own has the display that environment names, or none
  // at all — `${DISPLAY-:0}` then means :0 (rounds 15 and 16). A list made in a variable is read with the
  // context of the launch it is given to, not of the text around it.
  const launched = [
    ...started.texts.map((text, k) => ({ text, at: started.dirs?.[k], env: started.envs?.[k] })),
    ...namedLists(tokens, started.names).flatMap((one) => {
      const held = started.context?.get(one.name) ?? []
      if (!held.length) return [{ text: one.text, at: undefined, env: undefined }]
      return held.map((ctx) => ({ text: one.text, at: ctx.here, env: { own: ctx.ownEnv, display: ctx.envDisplay } }))
    }),
  ]
  for (const one of launched) {
    const where = one.at === undefined ? inner : { ...inner, cwd: one.at.startsWith("/") ? one.at : path.join(inner.cwd || process.cwd(), one.at) }
    const its = one.env?.own ? (one.env.display === undefined ? null : resolvedDisplay(one.env.display, display)) : display
    const why = outOfSight(one.text, its, where)
    if (why) return why
  }
  for (const value of displaysSet(tokens, python, started.ranges, !display)) {
    const why = value ? environmentWhy("DISPLAY", value, display) : null
    if (why) return why
  }
  // (python: also the modules taken in by their name in a string, __import__("x"), importlib.import_module("x"))
  const taking = python ? tokens.flatMap((t, i) => t.w !== undefined && /(?:^|\.)(?:__import__|import_module)$/.test(t.w) && tokens[i + 1]?.p === "(" &&
    tokens[i + 2]?.s !== undefined ? [tokens[i + 2].s.split(".")[0]] : []) : modules(tokens)
  const named = python ? taking.find((name) => new RegExp(`^(?:${PY_GRABS}|ImageGrab|Atspi)$`).test(name) || (name === "Xlib" && XLIB_ACTS.test(bare))) : taking.find((name) => JS_GRABS.test(name))
  const grabs = (python ? PY_GRAB.map((pattern) => pattern.exec(bare)).find(Boolean) ?? (XLIB_ACTS.test(bare) ? PY_XLIB.exec(bare) : null) : null) ?? (named ? [named, named] : null)
  if (grabs) return behind(`the ${python ? "Python program" : "script"} in this command uses ${grabs[1]}, which grabs the screen or sends it keys and clicks.`)
  if (python) {
    const screen = /(?:^|[\n;])[ \t]*(?:import|from)[ \t]+(pyvirtualdisplay|xvfbwrapper)\b/.exec(bare) ?? [taking.find((name) => /^(?:pyvirtualdisplay|xvfbwrapper)$/.test(name))].filter(Boolean).map((name) => [name, name])[0]
    if (screen) return screenWhy(screen[1])
    if (/(?:^|[\n;])[ \t]*(?:import|from)[ \t]+webbrowser\b/.test(bare) || taking.includes("webbrowser"))
      return onDesktop("Python's webbrowser hands the page to the user's default browser, a copy running on their desktop.",
        "Use the web tools (web_open: the agent's own Chrome, its pages are tabs of the side panel).")
    // A browser the program launches: Playwright's is headless unless told otherwise; Selenium's has its window unless told
    // otherwise. A headless setting with no launch in the program is a word.
    const playwright = /\b(?:playwright|pyppeteer)\b/.test(bare) && /\.launch(?:_persistent_context)?\s*\(/.test(bare)
    const selenium = /\b(?:selenium|seleniumwire|undetected_chromedriver|splinter|helium)\b/.test(bare) &&
      /\b(?:Chrome|Firefox|Edge|Chromium|Remote|Browser|start_chrome|start_firefox)\s*\(/.test(bare)
    const told = /\bheadless\s*=\s*True\b|\bset_headless\s*\(/.test(bare) ||
      tokens.some((t, i) => t.w !== undefined && /(?:^|\.)add_argument$/.test(t.w) && tokens[i + 1]?.p === "(" && /^--?headless/.test(tokens[i + 2]?.s ?? ""))
    if ((playwright && launchesHidden(tokens, bare, true)) || (selenium && told)) return HEADLESS("Python program")
  } else {
    const playwright = taking.some((name) => /playwright|puppeteer/.test(name)) && /\.launch(?:PersistentContext|Server)?\s*\(/.test(bare)
    const selenium = taking.some((name) => /selenium-webdriver/.test(name)) && /\.build\s*\(/.test(bare)
    const told = /\.headless\s*\(/.test(bare) || tokens.some((t) => t.s !== undefined && /^--?headless/.test(t.s))
    if ((playwright && launchesHidden(tokens, bare, false)) || (selenium && told)) return HEADLESS("script")
  }
  return null
}

/** Why this command would run something nobody sees, or null. `options.cwd`: the directory it runs in (for the script files
 * it names). */
export function outOfSight(command, display = AGENT_DISPLAY, options = {}) {
  const desktop = toDesktop(command, display, options)
  if (desktop) return desktop
  const read = resolvedCommands(command, options)
  for (const value of read.ctx.displays ?? []) {
    const why = environmentWhy("DISPLAY", value, display)
    if (why) return why
  }
  for (const { argv, env, name, fed, cleared, unset, scope, cwd } of read.list) {
    const args = argv.slice(1)
    const has = (...flags) => args.some((a) => flags.some((f) => a === f || a.startsWith(f + "=")))
    for (const [key, value] of Object.entries(env)) {
      const why = environmentWhy(key, value, display)
      if (why) return why
    }
    if (SCREENS.has(name)) return screenWhy(name)
    const grabs = behindWhy(name, args)
    if (grabs) return grabs
    // qemu's and the emulator's -display names a way of drawing, no screen (checked below)
    // (nor do the words of a program that only prints, searches or compares them: `echo xterm -display :0`)
    const shown = name === "emulator" || /^qemu-system-/.test(name) || WORDS_ONLY.has(name) ? undefined : displayOption(args)
    if (shown !== undefined) {
      const value = resolvedDisplay(shown, display)
      if (NAMES_DISPLAY.test(value) && !agentDisplay(value)) return environmentWhy("DISPLAY", value, display)
    }
    // DISPLAY set in a way that is no assignment: `printf -v DISPLAY :0`, `read DISPLAY <<< :0`
    // (the value as the builtin makes it: printf's format applied, read's fields in the order of its names. DISPLAY is in
    // the environment already: read into it, every program started after gets what was read; a value that is not known
    // is no screen anyone knows)
    const named = name === "printf" ? (args[0] === "-v" && args[1] === "DISPLAY" ? printed(args.slice(2)) ?? "?" : args[0] === "-vDISPLAY" ? printed(args.slice(1)) ?? "?" : undefined)
      : name === "read" ? readInto("DISPLAY", args, fed) : undefined
    if (named !== undefined) {
      const why = environmentWhy("DISPLAY", named, display)
      if (why) return why
    }
    const code = inlineCode(name, args, fed)
    if (code) {
      // the display its own children get: DISPLAY as this command's environment leaves it, which a wrapper may have
      // taken away (Codex on #76, round 11: after `env -u DISPLAY`, a setdefault("DISPLAY", ":0") inside the program is
      // the one that counts)
      const within = "DISPLAY" in env ? resolvedDisplay(env.DISPLAY, display)
        : cleared || unset?.includes("DISPLAY") ? null : display
      // and the folder it is started from: `cd child && python3 -c '…bash run.sh…'` runs child's own script
      // (Codex on #76, round 14).
      const at = cwd ?? dirOf(read.ctx, scope)
      const why = codeWhy(code.text, !!code.python, within, at && at !== NOWHERE ? { ...options, cwd: at } : options)
      if (why) return why
    }
    if (name === "emulator" || /^qemu-system-/.test(name)) {
      if (/-headless$/.test(name) || has("-no-window", "-qt-hide-window", "-nographic", "-no-graphic") || args.some((a, i) => a === "-display" && /^(none|egl-headless|vnc|dbus)/.test(args[i + 1] ?? "")) || has("-vnc"))
        return refuse(`\`${name}\` with ${args.find((a) => /^-(no-window|qt-hide-window|nographic|no-graphic|vnc|display)$/.test(a)) ?? "no window"} runs the device with no window.`,
          "Start it without that option: its window opens in the user's side panel, and the adb steps you take there are shown on it.")
    }
    // also Firefox's --screenshot (it implies -headless) and Chromium on the headless ozone platform (2026-12-03)
    if (BROWSERS.has(name) && (args.some((a) => /^--?headless(=|$)/.test(a) || a === "--ozone-platform=headless") || (FIREFOX.has(name) && has("--screenshot", "-screenshot"))))
      return refuse(`\`${name} --headless\` runs a browser nobody sees.`,
        "Use the web tools (their pages are tabs of the side panel), or start the browser without --headless: it opens on the agent screen, in the panel.")
    if (WINDOWLESS.has(name)) return windowlessWhy(name)
    if (name === "xpra" && ["start", "start-desktop", "start-monitor", "seamless", "desktop", "monitor", "upgrade", "upgrade-desktop", "recover"].includes(args[0]))
      return screenWhy(`xpra ${args[0]}`)
    if (name === "xpra" && /^shadow/.test(args[0] ?? "")) return GRABS.grab(`xpra ${args[0]}`)
    if (name === "weston" && args.some((a, i) => /^(?:--backend=|-B)(?:headless|rdp|vnc|pipewire)/.test(a) || (["-B", "--backend"].includes(args[i - 1]) && /^(?:headless|rdp|vnc|pipewire)/.test(a))))
      return screenWhy("weston on a backend without a window")
    if (name === "gamescope" && has("--headless")) return screenWhy("gamescope --headless")
    if (/^blender(-\d.*)?$/.test(name) && has("-b", "--background"))
      return refuse("`blender -b` runs Blender without its window.",
        "Use the blender tools (Blender's window, and its background jobs as the 「Blender 后台」 card, are in the side panel), or start blender without -b.")
    // -i also among other one-letter options (`gimp -idf`, 2026-12-03)
    if (name === "gimp-console" || /^gimp-console/.test(name) || (/^gimp(-\d.*)?$/.test(name) && (has("-i", "--no-interface") || args.some((a) => /^-[idfsnacpv]*i[idfsnacpv]*$/.test(a)))))
      return refuse("GIMP without its interface works where nobody sees it.",
        "Use the GIMP tools with mode \"gui\" (shown in the side panel), or start gimp without -i.")
    if (OFFICE.test(name) && has("--headless", "--invisible") && !args.some((a) => BATCH_OFFICE.has(a.split("=")[0])))
      return refuse("`soffice --headless` without a conversion runs LibreOffice where nobody sees it.",
        "Start it without --headless to work in it (it opens in the side panel); a file conversion with --convert-to is fine headless.")
    if (name === "scrcpy" && has("--no-window", "--no-display", "-N", "--no-video-playback", "--no-playback"))
      return refuse("`scrcpy` without its window mirrors the device to nobody.",
        "Start it without that option, or simply use adb: every device you reach with adb is shown live in the side panel.")
    if (name === "VBoxHeadless" || (name === "VBoxManage" && args.includes("startvm") && args.some((a, i) => (a === "--type" && args[i + 1] === "headless") || a === "--type=headless")))
      return refuse("a headless VirtualBox VM runs where nobody sees it.", "Start it with its window (--type gui): it opens in the side panel.")
    // (listing the tests or asking for help starts no browser)
    if (/^(npx|pnpm|yarn|bunx)$/.test(name) && args[0] === "playwright" && args[1] === "test" && !has("--headed", "--ui", "--debug", "--list", "--help", "-h"))
      return refuse("`playwright test` runs its browsers headless.", "Add --headed: the browsers open on the agent screen, in the side panel.")
    if (name === "playwright" && args[0] === "test" && !has("--headed", "--ui", "--debug", "--list", "--help", "-h"))
      return refuse("`playwright test` runs its browsers headless.", "Add --headed: the browsers open on the agent screen, in the side panel.")
    if (name === "playwright" && ["screenshot", "pdf"].includes(args[0]))
      return refuse(`\`playwright ${args[0]}\` opens the page in a browser nobody sees.`,
        "Use the web tools: web_open shows the page as a tab of the side panel, and its own screenshot is of what the user sees there.")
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
  // the agent screen is an X display: a Wayland display a command names is the user's own compositor (2026-12-03)
  if (key === "WAYLAND_DISPLAY" && value && !value.includes("$"))
    return refuse(`WAYLAND_DISPLAY=${value} sends windows to the user's own desktop, not the agent screen.`,
      `Leave it out: windows open on the agent screen (${AGENT_DISPLAY}), in the user's side panel. The user's own desktop is reached only with the desktop tools.`)
  if (key === "GDK_BACKEND" && /(^|,)broadway/.test(value))
    return refuse("GDK_BACKEND=broadway draws a GTK program into a web socket nobody looks at.", "Leave it out: the window opens in the side panel.")
  return null
}

/** Whether a command uses adb: a command of it is adb (wherever it is installed), a variable is given adb or its path
 * (`A=~/.local/bin/adb; $A devices`: 145 of 222 real adb commands were written so and missed, audit 2026-12-03), or the
 * word adb stands in it as a command would (`xargs adb`, inside a quoted command line). */
export function namesAdb(command) {
  const held = (value) => typeof value === "string" && path.basename(value.trim().split(/\s+/)[0] ?? "") === "adb"
  return commands(command).some(({ name, env, exported }) => name === "adb" || Object.values(env).some(held) || Object.values(exported ?? {}).some(held)) ||
    /(?:^|[\s;|&(`'"=])adb(?=$|[\s'";|&)])/.test(command)
}

// ---- refused wherever it is started from --------------------------------------------------------------------------------
// The check above reads the command's text. What a script, make or a child process starts is not in it: for the programs that
// are out of sight whatever their arguments, an agent command's PATH starts with a folder of small programs of the same
// names, each of which says the same refusal and ends with 126 (2026-12-03). They are made in the runtime directory, in a
// folder named by what they contain, so that a new release makes a new one and an old command keeps the one it has.
const SHIM_ROOT = path.join(RUN, "opencode-in-sight")
/** A shim's condition (shell text) under which it hands over to the real program: asked for its version or help only. */
const ANSWERS_ONLY = `case "$#:\${1:-}" in 1:--version|1:--help|1:-h|1:--manual) real "$@";; esac`

/** The programs refused from wherever they are started: {name: {why, pass}}; `pass` is the shell text that calls `real "$@"`
 * for the uses that stay allowed. */
export function shimTable() {
  const table = {}
  for (const name of SCREENS) table[name] = { why: screenWhy(name) }
  for (const name of WINDOWLESS) table[name] = { why: windowlessWhy(name) }
  for (const name of OPENERS) table[name] = { why: openerWhy(name), pass: ANSWERS_ONLY }
  for (const name of TERMINALS) table[name] = { why: terminalWhy(name), pass: ANSWERS_ONLY }
  table.gio = { why: openerWhy("gio open"), pass: `case "\${1:-}" in open|launch) ;; *) real "$@";; esac` }
  // grabbing the screen and injecting input (behindWhy): the same uses, told from the arguments
  const unless = (patterns) => `ok=1; for a in "$@"; do case "$a" in ${patterns}) ok=0;; esac; done; [ "$ok" = 1 ] && real "$@"`
  for (const name of GRABBERS) table[name] = { why: GRABS.grab(name) }
  for (const name of INJECTORS) table[name] = { why: GRABS.inject(name) }
  table.xdotool = { why: GRABS.xdotool, pass: `ok=1; case "\${1:-}" in ${XDOTOOL_READS.join("|")}) ;; *) ok=0;; esac
for a in "$@"; do case "$a" in ${XDOTOOL_ACTS.join("|")}) ok=0;; esac; done; [ "$ok" = 1 ] && real "$@"` }
  table.import = { why: GRABS.import, pass: unless("-window|-screen") }
  table.xclip = { why: GRABS.clipboard("xclip -o"), pass: unless("-o*") }
  table.xsel = { why: GRABS.clipboard("xsel -o"), pass: unless("--output|-o*|-[A-Za-z]o*|-[A-Za-z][A-Za-z]o*") }
  table["wl-paste"] = { why: GRABS.clipboard("wl-paste") }
  table.wmctrl = { why: GRABS.wmctrl, pass: `ok=1; for a in "$@"; do case "$a" in -[lpGxdmhV]|-[lpGxdmhV][lpGxdmhV]|-[lpGxdmhV][lpGxdmhV][lpGxdmhV]) ;; *) ok=0;; esac; done; [ "$ok" = 1 ] && real "$@"` }
  for (const name of ["ffmpeg", "ffplay"]) table[name] = { why: GRABS.record(`${name} -f x11grab`), pass: unless("x11grab|xcbgrab|kmsgrab") }
  table["gst-launch-1.0"] = { why: GRABS.record("gst-launch-1.0 ximagesrc"), pass: unless(`ximagesrc*|kmssrc*|*[\\ !]ximagesrc*|*[\\ !]kmssrc*`) }
  for (const name of OCU) table[name] = { why: GRABS.inject(`${name} (anything but reading windows by name)`), pass: `ok=0
case "\${1:-}" in
  ""|doctor|windows|list-apps|cursor-position|help|version|--help|-h|--version) ok=1;;
  observe|act) ok=1; for a in "$@"; do case "$a" in --s*|*[Vv]isual*|--x|--x=*|--y|--y=*|--to-x|--to-x=*|--to-y|--to-y=*) ok=0;; esac; done;;
esac
[ "$ok" = 1 ] && real "$@"` }
  return table
}

function shimText(name, why, pass = "") {
  return `#!/bin/sh
# in-sight (agent-screens): \`${name}\` is refused in an agent's command, whatever starts it (a script, make, a child process).
# Made by server-plugin/server.js; an agent command's PATH starts with this folder.
real() {
  here=\${0%/*}; rest=; old=$IFS; IFS=:; set -f
  for d in $PATH; do [ "$d" = "$here" ] || [ -z "$d" ] || rest="\${rest:+$rest:}$d"; done
  IFS=$old; set +f
  PATH=$rest; export PATH
  exec ${name} "$@"
}
${pass}
printf '%s\\n' '${why.replaceAll("'", `'\\''`)}' >&2
exit 126
`
}

/** The folder of shims, made when it is not there yet; throws when it cannot be made. */
export function shimFolder(root = SHIM_ROOT, table = shimTable()) {
  const names = Object.keys(table).sort()
  const texts = names.map((name) => shimText(name, table[name].why, table[name].pass))
  const digest = createHash("sha256").update(JSON.stringify([names, texts])).digest("hex").slice(0, 16)
  const folder = path.join(root, `shims-${digest}`)
  if (existsSync(path.join(folder, ".complete"))) return folder
  const tmp = `${folder}.${process.pid}.tmp`
  rmSync(tmp, { recursive: true, force: true })
  mkdirSync(tmp, { recursive: true, mode: 0o700 })
  names.forEach((name, k) => { writeFileSync(path.join(tmp, name), texts[k]); chmodSync(path.join(tmp, name), 0o555) })
  writeFileSync(path.join(tmp, ".complete"), digest + "\n")
  try { renameSync(tmp, folder) } catch (err) {
    rmSync(tmp, { recursive: true, force: true })
    if (!existsSync(path.join(folder, ".complete"))) throw err      // not: another process made it meanwhile
  }
  return folder
}
let shimWarned = false
function shims() {
  try { return shimFolder() } catch (err) {
    if (!shimWarned) console.error("[in-sight] no shim folder:", err?.message)
    shimWarned = true
    return null
  }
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
  const why = outOfSight(invocation.command, screen ? screen.DISPLAY : null, {
    ...(typeof invocation.cwd === "string" ? { cwd: invocation.cwd } : {}), ...(typeof invocation.shell === "string" ? { shell: invocation.shell } : {}) })
  if (why) throw new Error(why)
  // what the command's text does not show (a script, make, a child process) meets the refusing shims first on its PATH
  const folder = (options.shims ?? shims)()
  // (the rest of PATH as it was, its empty parts too: an empty part is the working directory, Codex on #76, round 7)
  if (folder) {
    const given = String(env.PATH ?? process.env.PATH ?? "/usr/local/bin:/usr/bin:/bin")
    env.PATH = [folder, ...(given === "" ? [] : given.split(":").filter((dir) => dir !== folder))].join(":")
  }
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
  return { touched: true, screen: !!screen, device, shims: folder ?? null }
}

/** The agent's shell tool call itself: refused before it runs, so that the agent reads why (a refusal in the shell hook
 * below reaches it only as a failed command). */
export function toolBefore(event) {
  if (!SHELL_TOOLS.has(String(event?.tool ?? ""))) return
  const command = event?.input?.command
  if (typeof command !== "string") return
  const cwd = event?.input?.workdir
  const why = outOfSight(command, AGENT_DISPLAY, typeof cwd === "string" && path.isAbsolute(cwd) ? { cwd } : {})
  if (why) throw new Error(why)
}

/** The agent-screens service's word on windows nobody sees (unseen.json, panel_watchers.write_unseen): the line to add to a
 * shell result of `session`, or null. The Agent 屏幕 view is shut (the user closed it, and it stays shut for a while; or it
 * did not come up) and no side panel shows the session: its windows are on the agent screen with nobody looking. */
export function unseenNote(session, file = UNSEEN, now = Date.now()) {
  let told
  try { told = JSON.parse(readFileSync(file, "utf8")) } catch { return null }
  const mine = typeof session === "string" && session && told?.sessions && Object.hasOwn(told.sessions, session) ? told.sessions[session] : undefined
  if (!mine || typeof told.at !== "number" || now - told.at * 1000 > UNSEEN_FRESH_MS) return null
  const count = Number(mine.windows) || 1
  if (told.why === "sidebar_closed" || (Array.isArray(told.in_panel) && told.in_panel.includes(session))) {
    return `[in-sight] ${count === 1 ? "A window" : `${count} windows`} this session opened is in this session's closed side panel (its corner icon is lit green for the user, and Agent 屏幕 stayed closed): ` +
      "tell them it is there if they want to open it, or show what you need shown with the panel tool (front)."
  }
  const why =
    told.why === "view_did_not_open"
      ? "the Agent 屏幕 view did not come up"
      : told.why === "no_auto_popup"
        ? "Agent 屏幕 stays closed until the user opens it"
        : "the user closed the Agent 屏幕 view"
  return `[in-sight] ${count === 1 ? "A window" : `${count} windows`} this session opened on the agent screen ${count === 1 ? "is" : "are"} in nobody's sight right now: ${why} and no side panel shows this session. ` +
    "Do not wait on a window the user cannot see: tell them it is there (it is a card of this session's side panel), or show what you need shown with the panel tool."
}

/** After an agent's shell command: when a window of its session is in nobody's sight, the result says so (2026-12-03). */
export function toolAfter(event, options = {}) {
  if (!SHELL_TOOLS.has(String(event?.tool ?? "")) || event?.status !== "completed" || !event.result) return
  const note = unseenNote(event.sessionID, options.file, options.now)
  if (!note) return
  const content = event.result.content
  const parts = Array.isArray(content) ? content : typeof content === "string" && content ? [{ type: "text", text: content }] : []
  event.result = { ...event.result, content: [...parts, { type: "text", text: note }] }
}

/** A call of the desktop tools (desktop_look, desktop_act, under whatever prefix a server gives them). */
const DESKTOP_TOOL = /(?:^|[_.:/-])desktop_(look|act)$/
const DESKTOP_WAIT_S = 8
/** While a desktop tool call is open (its before hook ran, its after hook has not) the feed is told again this often; the
 * feed takes a call for over when it heard nothing of it for a minute (desktop_card.TOOL_STALE). A call whose after hook
 * never comes (it should not happen) is renewed for DESKTOP_MOST_MS at most: three times the desktop tool's longest wait
 * (its permission question stays open 600 s). When Core or this plugin ends, the renewing ends with it. */
const DESKTOP_RENEW_MS = 20_000
const DESKTOP_MOST_MS = 30 * 60_000
/** The desktop tool calls that are open: call id -> the timer that renews it. Each call by its own id: calls overlap (the
 * desktop server answers each on a thread of its own), and one that returns must not end another's word (Codex on
 * wjxssb/opencode-setup#76, round 4). */
const desktopCalls = new Map()
let desktopCount = 0
/** The id a call has in both hooks: the host's dispatch identity, else the tool call's id; a number of its own when the
 * host gives neither (then the after hook finds it by session and tool: the oldest such call). */
function desktopCall(event, tool, begins) {
  const given = event?.executionID ?? event?.id
  if (typeof given === "string" && given) return given.slice(0, 120)
  const prefix = `${event?.sessionID ?? ""}:${tool}:`
  if (begins) return `${prefix}${++desktopCount}`
  return [...desktopCalls.keys()].find((call) => call.startsWith(prefix)) ?? `${prefix}0`
}

/** Before an agent's call of a desktop tool runs: the feed is told, and answers once 「整个桌面」 is up (it sleeps while
 * nobody wants it, desktop_card.py) and says that the agent is at the desktop: what the call does is in the side panel
 * from its first moment (Codex on wjxssb/opencode-setup#76, round 3: the desktop tool writes its step down only when it
 * ended, so the card woke after the step). The call goes on whatever the feed says, after DESKTOP_WAIT_S at most; while
 * it is open (waiting for the user's permission, acting) the feed is told again every DESKTOP_RENEW_MS. */
export async function desktopBefore(event, options = {}) {
  const found = DESKTOP_TOOL.exec(String(event?.tool ?? ""))
  if (!found) return null
  const tool = `desktop_${found[1]}`, call = desktopCall(event, tool, true)
  const tell = (more, waitMs) => (options.ask ?? ask)({ op: "desktop_wake", call, session: event.sessionID, tool, ...more }, options.socket ?? FEED, waitMs)
  const began = Date.now()
  clearInterval(desktopCalls.get(call))
  const timer = setInterval(() => {
    if (Date.now() - began > (options.mostMs ?? DESKTOP_MOST_MS)) { clearInterval(timer); desktopCalls.delete(call); return }
    Promise.resolve(tell({ renew: true, wait: 0 }, 1500)).catch(() => {})
  }, options.renewMs ?? DESKTOP_RENEW_MS)
  timer.unref?.()
  desktopCalls.set(call, timer)
  return tell({ wait: DESKTOP_WAIT_S }, (DESKTOP_WAIT_S + 1.5) * 1000)
}

/** After it returned (or failed): that call is over; the card stops saying that the agent is at the desktop once no call is open. */
export async function desktopAfter(event, options = {}) {
  const found = DESKTOP_TOOL.exec(String(event?.tool ?? ""))
  if (!found) return null
  const tool = `desktop_${found[1]}`, call = desktopCall(event, tool, false)
  clearInterval(desktopCalls.get(call))
  desktopCalls.delete(call)
  return (options.ask ?? ask)({ op: "desktop_done", call, session: event.sessionID, tool }, options.socket ?? FEED, 1500)
}
// ---- which conversations run (2026-12-26) -------------------------------------------------------------------------
// The user: "侧栏关了，要求程序也关，不能占资源". The feed ends what a closed panel held, but never under an agent that is at
// work, and only this process knows which are. Said at every change, and every 20 s in case the feed was started anew.
const TURNS_EVERY_MS = 20_000
const TURN_ENDS = new Set(["session.execution.succeeded", "session.execution.failed", "session.execution.interrupted", "session.deleted"])

/** Follows the turns of a host's conversations and tells the feed. Returns {ran(sessionID), running(), stop()}. */
export function followTurns(ctx, options = {}) {
  const tell = options.ask ?? ask, every = options.everyMs ?? TURNS_EVERY_MS
  const running = new Map(), stop = new AbortController()
  let saying = false, again = false
  const say = async () => {
    if (saying) { again = true; return }
    saying = true
    try {
      do {
        again = false
        await tell({ op: "turns", from: String(process.pid), running: [...running.keys()] })
      } while (again && !stop.signal.aborted)
    } catch {} finally { saying = false }
  }
  const ended = (id, turn) => {
    if (!running.has(id) || (turn && running.get(id) !== turn)) return
    running.delete(id)
    void say()
  }
  const ran = (id) => {
    if (typeof id !== "string" || running.has(id) || stop.signal.aborted) return
    const turn = {}
    running.set(id, turn)
    void say()
    // Its end is an event; one that was missed (the stream began anew) is known from the host's own wait.
    Promise.resolve().then(() => ctx.session?.wait?.({ sessionID: id }) ?? new Promise(() => {})).then(() => ended(id, turn), () => {})
  }
  void (async () => {
    let delay = 250
    while (!stop.signal.aborted && ctx.event?.subscribe) {
      try {
        for await (const event of ctx.event.subscribe({ signal: stop.signal })) {
          delay = 250
          const id = (event?.data ?? event?.properties ?? {}).sessionID
          if (event?.type === "session.execution.started") ran(id)
          else if (TURN_ENDS.has(event?.type)) ended(id)
        }
      } catch {}
      if (stop.signal.aborted) return
      await new Promise((resolve) => { setTimeout(resolve, delay).unref?.() })
      delay = Math.min(delay * 2, 10_000)
    }
  })()
  const timer = setInterval(() => void say(), every)
  timer.unref?.()
  void say()
  return { ran, running: () => [...running.keys()], stop: () => { stop.abort(); clearInterval(timer) } }
}

/** How many desktop tool calls are open (for the tests). */
export const desktopOpen = () => desktopCalls.size

export default {
  id: "in-sight",
  setup: async (ctx) => {
    const registrations = []
    const turns = followTurns(ctx)
    registrations.push({ dispose: turns.stop })
    try {
      registrations.push(await ctx.tool?.hook?.("execute.before", async (event) => {
        turns.ran(event?.sessionID)
        toolBefore(event)
        try { await desktopBefore(event) } catch {}
      }))
    } catch (err) {
      console.error("[in-sight] tool hook registration unavailable:", err?.message)
    }
    try {
      registrations.push(await ctx.tool?.hook?.("execute.after", async (event) => {
        try { toolAfter(event) } catch {}
        try { await desktopAfter(event) } catch {}
      }))
    } catch (err) {
      console.error("[in-sight] tool after-hook registration unavailable:", err?.message)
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
