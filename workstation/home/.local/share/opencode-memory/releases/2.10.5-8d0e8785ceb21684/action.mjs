// Action-triggered recall (the user's design of 2026-11-30): the moment the agent is about to change a file or run a command
// is when memory matters most, more than the user's words ("帮我优化下图片小字识别" names no parameter; the agent's edit of
// bonsai.service adding --image-min-tokens does). Before a tool call that changes something, its anchors (the parameters and
// flags it sets, the file or service it changes, the names in what it writes) are looked up exactly, in a few milliseconds:
//   - an anti-pattern whose tried approach holds what the call sets (a specific option or parameter, or two different things
//     of the call) stops the call once, with what went wrong and what to do instead (the same call again goes through: the
//     agent may know better this time);
//   - an anti-pattern that only shares one name with the call, and a rule of the user's about the same file or service, are
//     added to what the call answers, once in a session, without stopping it.
// A call that only reads never repeats an approach: it is neither stopped nor annotated (2026-12-03: a `grep … ~/.nebula; ls
// ~/.nebula/nebula-cli/conversations/` was stopped because an anti-pattern about wiring the Nebula CLI's model into
// OpenCode holds the words "Nebula CLI"; a path that is read is no approach that is tried).

import os from "node:os"
import { aliasKey, namesProject } from "./store.mjs"
import { words } from "./segment.mjs"
import { readerFor } from "./access.mjs"
import { day } from "./view.mjs"

const WATCHED = new Set(["shell", "bash", "sudo", "edit", "write", "multiedit", "patch", "apply_patch"])
const COMMANDS = new Set(["shell", "bash", "sudo"])
/** This machine, as a host scope names it (`host:<name>`). */
const HOST = aliasKey(os.hostname())
const ACK_MS = 15 * 60_000

// ---------------------------------------------------------------------------------------------------------------------------
// Whether a shell command only reads

/** Programs that only read what they are given (with the exceptions of MUTATING_ARGS and SUBCOMMANDS below). */
// prettier-ignore
const READERS = new Set([
  "ls", "ll", "la", "dir", "cat", "tac", "nl", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "ag", "ack", "find", "fd", "fdfind",
  "locate", "stat", "file", "wc", "du", "df", "readlink", "realpath", "basename", "dirname", "pwd", "which", "whereis", "type", "echo", "printf",
  "date", "cal", "sort", "uniq", "cut", "tr", "paste", "join", "comm", "column", "fold", "fmt", "expand", "rev", "awk", "gawk", "mawk", "sed", "jq",
  "yq", "diff", "cmp", "sdiff", "colordiff", "sha256sum", "sha1sum", "sha512sum", "md5sum", "b2sum", "cksum", "xxd", "hexdump", "od", "strings",
  "tree", "ps", "pgrep", "pidof", "pstree", "free", "uptime", "uname", "hostname", "id", "whoami", "groups", "who", "w", "last", "env", "printenv",
  "locale", "getconf", "nproc", "lscpu", "lsblk", "lsusb", "lspci", "lsmod", "lsof", "lsattr", "findmnt", "ss", "netstat", "ping", "dig",
  "nslookup", "host", "getent", "nvidia-smi", "test", "[", "[[", "true", "false", ":", "sleep", "cd", "pushd", "popd", "export", "set", "unset",
  "shopt", "seq", "expr", "bc", "numfmt", "zcat", "zgrep", "zless", "bzcat", "xzcat", "zipinfo", "pdfinfo", "identify", "ffprobe", "mediainfo",
  "lsb_release", "dpkg-query", "apt-cache", "journalctl", "systemd-analyze", "pw-dump", "xdpyinfo", "xprop", "xwininfo", "atq", "wait", "local",
  "declare", "readonly", "return", "exit", "break", "continue", "command", "builtin", "hash", "getopt", "tty", "stty", "ulimit", "umask", "nmcli",
])

/** Arguments that make one of those programs change something. */
const MUTATING_ARGS = {
  find: /^-(?:delete|exec|execdir|ok|okdir|fprint0?|fprintf|fls)$/,
  fd: /^(?:-x|-X|--exec|--exec-batch)$/,
  fdfind: /^(?:-x|-X|--exec|--exec-batch)$/,
  sed: /^(?:-[a-zA-Z]*i|--in-place)/,
  awk: /^(?:-i|--include=inplace|inplace)$/,
  gawk: /^(?:-i|--include=inplace|inplace)$/,
  sort: /^(?:-o|--output)/,
  yq: /^(?:-i|--inplace)/,
  date: /^(?:-s|--set)/,
  hostname: /^[^-]/,
  journalctl: /^--(?:rotate|vacuum-|flush|sync|relinquish-var|setup-keys|update-catalog)/,
  "nvidia-smi": /^(?:-pl|--power-limit|-r|--gpu-reset|-e|--ecc-config|-c|--compute-mode|-pm|--persistence-mode|-ac|-rac|-acp|-am|-caa|-p)$/,
  nmcli: /^(?:up|down|add|modify|mod|delete|del|connect|disconnect|reload|on|off|set|edit|import|clone|rescan|reapply)$/,
  stty: /^[^-]/,
  ulimit: /^\d/,
  umask: /^\d/,
  env: /^(?!-|\w+=)/, // `env PROGRAM …` runs a program: judged by evaluating the rest, see simpleReads
  command: /^(?!-v$|-V$)/,
  builtin: /./,
  set: /^[^-+]/,
}

/** Programs that read or change by their first word after the options. */
// prettier-ignore
const SUBCOMMANDS = {
  git: new Set(["status", "log", "diff", "show", "rev-parse", "ls-files", "ls-tree", "cat-file", "describe", "blame", "shortlog", "merge-base",
    "rev-list", "name-rev", "for-each-ref", "show-ref", "diff-tree", "whatchanged", "count-objects", "check-ignore", "var", "version", "help", "grep"]),
  systemctl: new Set(["status", "show", "cat", "is-active", "is-enabled", "is-failed", "list-units", "list-unit-files", "list-timers", "list-sockets",
    "list-dependencies", "list-jobs", "get-default", "show-environment", "help"]),
  docker: new Set(["ps", "images", "inspect", "logs", "top", "version", "info", "port", "history", "diff"]),
  podman: new Set(["ps", "images", "inspect", "logs", "top", "version", "info", "port", "history", "diff"]),
  dpkg: new Set(["-l", "-L", "-s", "-S", "-p", "--list", "--listfiles", "--status", "--search", "--print-avail", "--get-selections", "--version"]),
  apt: new Set(["list", "show", "policy", "search", "depends", "rdepends"]),
  snap: new Set(["list", "info", "version"]),
  flatpak: new Set(["list", "info"]),
  pip: new Set(["list", "show", "freeze", "check"]),
  pip3: new Set(["list", "show", "freeze", "check"]),
  npm: new Set(["ls", "list", "view", "outdated", "root", "prefix"]),
  gh: new Set(["status"]),
  pactl: new Set(["list", "info", "stat", "get-default-sink", "get-default-source", "get-sink-volume", "get-source-volume", "get-sink-mute", "get-source-mute"]),
  "pw-cli": new Set(["info", "ls", "dump"]),
  wpctl: new Set(["status", "inspect", "get-volume"]),
  gsettings: new Set(["get", "list-schemas", "list-keys", "list-recursively", "range", "describe", "writable"]),
  dconf: new Set(["read", "list", "dump"]),
  loginctl: new Set(["list-sessions", "list-users", "list-seats", "session-status", "user-status", "seat-status", "show-session", "show-user", "show-seat"]),
  timedatectl: new Set(["status", "show", "list-timezones", "timesync-status"]),
  resolvectl: new Set(["status", "query", "statistics"]),
  coredumpctl: new Set(["list", "info"]),
  crontab: new Set(["-l"]),
  wmctrl: new Set(["-l", "-lG", "-lp", "-lx", "-d", "-m"]),
  ocsvc: new Set(["status", "update-status"]),
  "opencode-files": new Set(["status", "inspect", "doctor", "history", "provenance", "schema"]),
  "qwen-switch": new Set(["list", "status"]),
  adb: new Set(["devices", "get-state", "get-serialno", "version"]),
  ip: new Set(["a", "addr", "address", "r", "route", "l", "link", "n", "neigh", "rule"]),
  tar: new Set([]), // by its mode letters, see simpleReads
  unzip: new Set(["-l", "-t", "-Z", "-p", "-v"]),
  "7z": new Set(["l", "t"]),
}
/** gh's reading forms: `gh <noun> <verb>`. */
const GH_READS = /^(?:pr|issue|run|release|repo|workflow|cache|label|gist|search|auth|extension|ruleset|variable)\s+(?:list|view|status|checks|diff|watch)\b|^search\s+\w+/
/** `git <sub>` forms that read only when nothing after them creates or deletes. */
const GIT_LISTS = {
  branch: /^(?:-a|-r|-v|-vv|--all|--remotes|--list|-l|--show-current|--contains|--merged|--no-merged|--format=.*|--sort=.*|--color.*|--no-color)$/,
  tag: /^(?:-l|--list|-n\d*|--contains|--sort=.*|--format=.*)$/,
  remote: /^(?:-v|--verbose|show|get-url)$/,
  stash: /^(?:list|show)$/,
  worktree: /^list$/,
  config: /^(?:--get|--get-all|--get-regexp|--list|-l|--show-origin|--show-scope|--global|--local|--system)$/,
  reflog: /^(?:show)?$/,
}
/** Words a segment may begin with that are the shell's own. */
const KEYWORDS = new Set(["do", "then", "else", "elif", "!", "{", "}", "(", ")", "if", "while", "until", "fi", "done", "time"])

/**
 * The simple commands of a shell command line: each a list of words (quotes removed), with whether it writes to a file by
 * redirection, the files it is redirected into (`targets`) and the text of a here-document it is given (`body`). Commands
 * inside $(…) and backticks are listed too. `null` when the line is not understood (an unclosed quote).
 */
export function simpleCommands(line) {
  const out = []
  const text = String(line ?? "")
  let i = 0
  let words_ = []
  let word = null
  let writes = false
  let targets = []
  const push = () => {
    if (word !== null) words_.push(word)
    word = null
  }
  const end = (body) => {
    push()
    if (words_.length || writes) out.push({ words: words_, writes, ...(targets.length ? { targets } : {}), ...(body ? { body } : {}) })
    words_ = []
    writes = false
    targets = []
  }
  const inner = (body) => {
    const found = simpleCommands(body)
    if (found === null) return false
    out.push(...found)
    return true
  }
  /** The end of a $( … ) that opens at `from` (the index after "$("), nesting and quotes respected; -1 when it does not close. */
  const closing = (from) => {
    let depth = 1
    for (let j = from; j < text.length; j++) {
      const c = text[j]
      if (c === "\\") j++
      else if (c === "'") {
        j = text.indexOf("'", j + 1)
        if (j < 0) return -1
      } else if (c === "(") depth++
      else if (c === ")" && --depth === 0) return j
    }
    return -1
  }
  while (i < text.length) {
    const c = text[i]
    if (c === "\\") {
      word = (word ?? "") + (text[i + 1] === "\n" ? "" : (text[i + 1] ?? ""))
      i += 2
    } else if (c === "'") {
      const close = text.indexOf("'", i + 1)
      if (close < 0) return null
      word = (word ?? "") + text.slice(i + 1, close)
      i = close + 1
    } else if (c === '"') {
      let j = i + 1
      let value = ""
      for (; j < text.length && text[j] !== '"'; j++) {
        if (text[j] === "\\") value += text[++j] ?? ""
        else if (text[j] === "$" && text[j + 1] === "(" && text[j + 2] === "(") {
          const close = text.indexOf("))", j + 3)
          if (close < 0) return null
          value += "0"
          j = close + 1
        } else if (text[j] === "$" && text[j + 1] === "(") {
          const close = closing(j + 2)
          if (close < 0 || !inner(text.slice(j + 2, close))) return null
          value += "$()"
          j = close
        } else if (text[j] === "`") {
          const close = text.indexOf("`", j + 1)
          if (close < 0 || !inner(text.slice(j + 1, close))) return null
          value += "$()"
          j = close
        } else value += text[j]
      }
      if (j >= text.length) return null
      word = (word ?? "") + value
      i = j + 1
    } else if (c === "$" && text[i + 1] === "(" && text[i + 2] === "(") {
      // $(( … )): arithmetic, no command
      const close = text.indexOf("))", i + 3)
      if (close < 0) return null
      word = (word ?? "") + "0"
      i = close + 2
    } else if (c === "$" && text[i + 1] === "(") {
      const close = closing(i + 2)
      if (close < 0 || !inner(text.slice(i + 2, close))) return null
      word = (word ?? "") + "$()"
      i = close + 1
    } else if (c === "`") {
      const close = text.indexOf("`", i + 1)
      if (close < 0 || !inner(text.slice(i + 1, close))) return null
      word = (word ?? "") + "$()"
      i = close + 1
    } else if ((c === "<" || c === ">") && text[i + 1] === "(") {
      // <(…) reads what a command prints; >(…) feeds one: the command inside is listed, and >( counts as writing.
      const close = closing(i + 2)
      if (close < 0 || !inner(text.slice(i + 2, close))) return null
      if (c === ">") writes = true
      word = (word ?? "") + "<()"
      i = close + 1
    } else if (c === ">" || (c === "&" && text[i + 1] === ">")) {
      // A redirection of output: to another descriptor (>&2, 2>&1) or to /dev/null is no file written.
      if (word !== null && /^\d+$/.test(word)) word = null
      push()
      let j = i + (c === "&" ? 2 : 1)
      if (text[j] === ">" || text[j] === "|") j++
      if (text[j] === "&") {
        j++
        while (j < text.length && /[\d-]/.test(text[j])) j++
        // `>&file` (no descriptor) writes a file
        if (!/[\d-]/.test(text[j - 1])) writes = true
        i = j
        continue
      }
      while (text[j] === " " || text[j] === "\t") j++
      let target = ""
      let quote = null
      for (; j < text.length; j++) {
        const t = text[j]
        if (quote) {
          if (t === quote) quote = null
          else target += t
        } else if (t === "'" || t === '"') quote = t
        else if (/[\s;|&<>()]/.test(t)) break
        else target += t
      }
      if (target !== "/dev/null") {
        writes = true
        if (target) targets.push(target)
      }
      i = j
    } else if (c === "<") {
      // Input: a file read, a here-document or a here-string. Their text is data, not commands.
      push()
      if (text[i + 1] === "<" && text[i + 2] !== "<") {
        const head = /^<<-?\s*(['"]?)([\w.-]+)\1/.exec(text.slice(i))
        if (!head) return null
        const newline = text.indexOf("\n", i + head[0].length)
        // The rest of the line belongs to the command; the body runs to the closing word.
        const rest = newline < 0 ? text.slice(i + head[0].length) : text.slice(i + head[0].length, newline)
        const body = newline < 0 ? "" : text.slice(newline + 1)
        const closeAt = new RegExp(`^[\\t ]*${head[2].replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}[\\t ]*$`, "m").exec(body)
        const after = closeAt ? body.slice(closeAt.index + closeAt[0].length) : ""
        const tail = simpleCommandsOfTail(rest)
        if (tail === null) return null
        if (tail.writes) writes = true
        words_.push(...tail.words)
        targets.push(...(tail.targets ?? []))
        // The body is what the command is given: where the command writes a file or changes something, it is what is written.
        end(closeAt ? body.slice(0, closeAt.index) : body)
        for (const extra of tail.more) out.push(extra)
        const then = simpleCommands(after)
        if (then === null) return null
        out.push(...then)
        return out
      }
      i += text[i + 1] === "<" ? 3 : 1
      while (text[i] === " " || text[i] === "\t") i++
      // the operand is skipped as a word
      let quote = null
      for (; i < text.length; i++) {
        const t = text[i]
        if (quote) {
          if (t === quote) quote = null
        } else if (t === "'" || t === '"') quote = t
        else if (/[\s;|&<>()]/.test(t)) break
      }
    } else if (c === ";" || c === "\n" || c === "|" || c === "&") {
      end()
      i += (c === "|" || c === "&") && text[i + 1] === c ? 2 : 1
      if (c === ";" && text[i] === ";") i++
    } else if (c === "(" || c === ")") {
      end()
      i++
    } else if (c === " " || c === "\t" || c === "\r") {
      push()
      i++
    } else if (c === "#" && word === null) {
      const newline = text.indexOf("\n", i)
      i = newline < 0 ? text.length : newline
    } else {
      word = (word ?? "") + c
      i++
    }
  }
  end()
  return out
}

/** What stands on a here-document's own line after its opening word: more words and redirections of the same command, then other commands. */
function simpleCommandsOfTail(rest) {
  const found = simpleCommands(rest)
  if (found === null) return null
  if (!found.length) return { words: [], writes: false, more: [] }
  return { words: found[0].words, writes: found[0].writes, targets: found[0].targets, more: found.slice(1) }
}

/** Whether one simple command only reads. */
function simpleReads({ words: all, writes }) {
  if (writes) return false
  let list = [...all]
  // the shell's own words, assignments, and wrappers that run what follows them
  for (;;) {
    while (list.length && (KEYWORDS.has(list[0]) || /^[A-Za-z_][A-Za-z0-9_]*=/.test(list[0]))) list = list.slice(1)
    if (!list.length) return true
    const head = list[0]
    // `for name in words`: the words are only listed (a command substitution among them is judged on its own)
    if (head === "for" || head === "select") return list[2] === "in"
    if (head === "case" || head === "function" || head === "eval" || head === "source" || head === "." || head === "exec" || head === "sudo") return false
    if (head === "nice" || head === "ionice" || head === "stdbuf" || head === "nohup" || head === "setsid") {
      list = list.slice(1)
      while (list.length && list[0].startsWith("-")) list = list.slice(/^-[ncio]$/.test(list[0]) ? 2 : 1)
      continue
    }
    if (head === "timeout") {
      list = list.slice(1)
      while (list.length && list[0].startsWith("-")) list = list.slice(/^-[ks]$/.test(list[0]) ? 2 : 1)
      list = list.slice(1) // the duration
      continue
    }
    if (head === "env") {
      list = list.slice(1)
      while (list.length && (list[0] === "-i" || list[0] === "-" || /^[A-Za-z_][A-Za-z0-9_]*=/.test(list[0]) || (list[0] === "-u" && list.length > 1))) list = list.slice(list[0] === "-u" ? 2 : 1)
      if (!list.length) return true
      continue
    }
    if (head === "xargs") {
      list = list.slice(1)
      while (list.length && list[0].startsWith("-")) list = list.slice(/^-[nPILdsEa]$/.test(list[0]) ? 2 : 1)
      if (!list.length) return true // xargs alone echoes
      continue
    }
    break
  }
  const name = list[0].replace(/^.*\//, "")
  const args = list.slice(1)
  // asking a program what it is
  if (args.length === 1 && /^(?:--version|-V|--help)$/.test(args[0])) return true
  if (name === "ssh") return remoteReads(args, /^-[bcDEeFIiJLlmOopQRSWw]$/, /^-[LRDNf]/)
  if (name === "adb") {
    const rest = args[0] === "-s" || args[0] === "-t" ? args.slice(2) : args[0] === "-d" || args[0] === "-e" ? args.slice(1) : args
    if (rest[0] === "shell") return rest.length > 1 && readOnlyCommand(rest.slice(1).join(" "))
    if (rest[0] === "logcat") return rest.includes("-d") && !rest.includes("-c")
    return SUBCOMMANDS.adb.has(rest[0] ?? "")
  }
  if (name === "curl") {
    // A GET that prints: no other method, nothing sent, nothing saved.
    const method = args.findIndex((a) => a === "-X" || a === "--request")
    if (method >= 0 && !/^(?:GET|HEAD)$/i.test(args[method + 1] ?? "")) return false
    return !args.some((a) => /^(?:-X(?!GET$|HEAD$).|--request=(?!GET$|HEAD$)|-[a-zA-Z]*[oOTdFcD]|--output|--remote-name|--upload-file|--data|--form|--cookie-jar|--dump-header|--json)/.test(a))
  }
  // wget saves a file unless it only checks (--spider) or prints (-O -)
  if (name === "wget") return args.includes("--spider") || args.some((a, k) => /^-q?O-$/.test(a) || (/^-q?O$/.test(a) && args[k + 1] === "-"))
  if (name === "tar") {
    const mode = args.find((a) => !a.startsWith("--")) ?? ""
    const long = args.filter((a) => a.startsWith("--"))
    if (long.some((a) => /^--(?:create|extract|get|append|update|delete|catenate|concatenate)$/.test(a))) return false
    return long.includes("--list") || (/t/.test(mode.replace(/^-/, "")) && !/[cxruA]/.test(mode.replace(/^-/, "")))
  }
  if (name === "git") {
    let rest = args
    while (rest.length && rest[0].startsWith("-")) rest = rest.slice(/^(?:-C|-c|--git-dir|--work-tree|--namespace)$/.test(rest[0]) ? 2 : 1)
    const sub = rest[0] ?? ""
    if (SUBCOMMANDS.git.has(sub)) return true
    const lists = GIT_LISTS[sub]
    if (!lists) return false
    const after = rest.slice(1)
    if (sub === "config") return after.some((a) => /^(?:--get|--get-all|--get-regexp|--list|-l)$/.test(a))
    if (sub === "stash" || sub === "worktree" || sub === "remote") return after.length === 0 ? sub !== "stash" && sub !== "worktree" : lists.test(after[0])
    return after.every((a) => lists.test(a))
  }
  if (name === "gh") return GH_READS.test(args.join(" ")) || (args[0] === "api" && !args.some((a) => /^(?:-X|--method|-f|-F|--field|--raw-field|--input)/.test(a)))
  if (name === "ip") {
    const rest = args.filter((a) => !a.startsWith("-"))
    return (rest.length === 0 || SUBCOMMANDS.ip.has(rest[0])) && !rest.some((a) => /^(?:add|del|delete|set|flush|change|replace|append)$/.test(a))
  }
  const subs = SUBCOMMANDS[name]
  if (subs) {
    const first = name === "systemctl" || name === "docker" || name === "podman" || name === "loginctl" || name === "timedatectl" ? args.find((a) => !a.startsWith("-")) : args[0]
    if (name === "systemctl" && first === undefined) return true // bare systemctl lists units
    if ((name === "timedatectl" || name === "crontab" || name === "wmctrl") && first === undefined) return name === "timedatectl"
    if (name === "docker" && first === "compose") return ["ps", "logs", "config", "ls", "images", "top", "version"].includes(args.filter((a) => !a.startsWith("-"))[1] ?? "")
    return subs.has(first ?? "")
  }
  if (!READERS.has(name)) return false
  const mutating = MUTATING_ARGS[name]
  if (!mutating) return true
  if (name === "command") return args[0] === "-v" || args[0] === "-V"
  if (name === "hostname") return args.every((a) => a.startsWith("-"))
  return !args.some((a) => mutating.test(a))
}

/** `ssh [options] host command…`: reads when the command it runs there reads; a tunnel, a background session or a login shell does not count as reading. */
function remoteReads(args, withValue, never) {
  let rest = args
  while (rest.length && rest[0].startsWith("-")) {
    if (never.test(rest[0])) return false
    rest = rest.slice(withValue.test(rest[0]) ? 2 : 1)
  }
  if (rest.length < 2) return false
  return readOnlyCommand(rest.slice(1).join(" "))
}

/** Whether a shell command only reads: every simple command in it does, and none writes a file by redirection. Unsure is false. */
export function readOnlyCommand(command) {
  const list = simpleCommands(command)
  return list !== null && list.every(simpleReads)
}

// ---------------------------------------------------------------------------------------------------------------------------
// The anchors of a call

/** Flags every program has: one of them alone says nothing about what is tried. */
// prettier-ignore
const COMMON_FLAGS = new Set(["--user", "--system", "--force", "--recursive", "--verbose", "--quiet", "--silent", "--help", "--version", "--all", "--yes",
  "--no-pager", "--output", "--input", "--file", "--name", "--type", "--format", "--json", "--dry-run", "--config", "--global", "--local", "--list",
  "--delete", "--update", "--debug", "--color", "--no-color", "--port", "--host", "--timeout", "--directory", "--path", "--target", "--source",
  "--include", "--exclude", "--follow", "--lines", "--since", "--until", "--tail", "--head", "--message", "--branch", "--remote", "--tags",
  "--parents", "--preserve", "--interactive", "--no-verify", "--watch", "--save", "--save-dev", "--prefix", "--scope", "--collect", "--pipe",
  "--stat", "--oneline", "--cached", "--staged", "--amend", "--no-edit", "--rebase", "--depth", "--single-branch", "--model", "--limit", "--now"])

const FLAG = /(?<![\w-])--[a-z][a-z0-9]*(?:-[a-z0-9]+)*/gi
const NAMED = /[\w@-]+\.(?:service|timer|socket|target|mount|mjs|cjs|js|ts|tsx|jsx|py|sh|json|jsonc|toml|ya?ml|conf|cfg|ini|desktop|gguf|safetensors|md|lock|env)\b/gi
// Not the rest of an option ("no-pager" of --no-pager) and not part of a longer word.
const TERM = /(?<![\w-])[a-z0-9]+(?:[._:-][a-z0-9]+)+/gi
// A parameter that is set, by its name: `num_ctx=8192`, `"autoRecall": false`, `MemoryMax=8G`, `CUDA_VISIBLE_DEVICES=1`. Only names that
// are someone's own (several words in one: snake_case, camelCase, CONSTANT_CASE); "timeout" or "enabled" alone say nothing.
const PARAM = /(?<![\w.-])([A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+|[a-z][a-z0-9]*(?:[A-Z][a-z0-9]+)+|[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+)(?=["']?\s*[:=])/g

/**
 * The anchors of what a text sets or names: {text, kind}. `flag`: a long option or a named parameter that is set (a specific
 * one is the strongest sign of an approach; an option every program has says little: `common`). `name`: a file or unit by its
 * name. `term`: another technical term.
 */
function anchorsIn(text) {
  const t = String(text ?? "").slice(0, 4000)
  const out = new Map()
  const add = (value, kind) => {
    const key = value.toLowerCase()
    if (aliasKey(key).length >= 5 && !out.has(key)) out.set(key, kind)
  }
  for (const flag of t.match(FLAG) ?? []) if (flag.length >= 6) add(flag, COMMON_FLAGS.has(flag.toLowerCase()) ? "common" : "flag")
  for (const param of t.match(PARAM) ?? []) if (param.length >= 6) add(param, "flag")
  for (const name of t.match(NAMED) ?? []) add(name, "name")
  for (const term of t.match(TERM) ?? []) if (term.length >= 6) add(term, "term")
  return out
}

/** Files that hold prose, not settings: what is written into them names things without setting them. */
const PROSE = /\.(?:md|markdown|txt|rst|adoc|tex|typ|html?|csv|tsv|log|pdf|docx?|pptx?|xlsx?|srt|vtt|ipynb)$/i

/** The file a path names, as its last name and its last two. */
function fileAnchors(file) {
  const parts = String(file ?? "").split("/").filter(Boolean)
  const out = []
  if (parts.length) out.push(parts.at(-1).toLowerCase())
  if (parts.length >= 2) out.push(parts.slice(-2).join("/").toLowerCase())
  return out
}

/**
 * What a call would change, as anchors: [{text, kind}] with kind `flag` (a specific option it sets), `common` (an option every
 * program has), `target` (the file or unit it changes), `name`/`term` (names in what it writes or runs). Empty for a call that
 * only reads, and for tools that are not watched.
 */
export function actionAnchors(tool, input = {}) {
  if (!WATCHED.has(tool)) return []
  const out = new Map()
  const add = (text, kind) => {
    if (aliasKey(text).length < 5) return
    // the stronger kind wins for the same words
    const rank = { flag: 4, target: 3, name: 2, term: 1, common: 0 }
    if (!out.has(text) || rank[kind] > rank[out.get(text)]) out.set(text, kind)
  }
  if (COMMANDS.has(tool)) {
    const ofLine = (line, depth) => {
      const list = simpleCommands(line)
      const changes = list === null ? [] : list.filter((item) => !simpleReads(item))
      // The words of a changing command with the files it is redirected into: `printf … > bonsai.service` works on that file
      // though it is no word of printf's (Codex on #75). A line this cannot read is taken whole: better an anchor too many
      // than a repeat of a failed approach unseen.
      const changing = list === null ? [String(line ?? "")] : changes.map((item) => [...item.words, ...(item.targets ?? [])].join(" "))
      // The files and units a changing command names are what it works on.
      for (const text of changing) for (const [value, kind] of anchorsIn(text)) add(value, kind === "name" ? "target" : kind)
      for (const item of changes) {
        if (!item.body) continue
        const program = item.words.find((value) => !/^(?:sudo|env|nice|timeout|\d+[smh]?|-\S*|\w+=.*)$/.test(value)) ?? ""
        if (/^(?:ba|z|da|k)?sh$/.test(program.split("/").pop()) && !item.words.includes("-c")) {
          // A here-document given to a shell is commands: read as a line of its own.
          if (depth < 2) ofLine(item.body, depth + 1)
        } else if (item.targets?.length || /^tee$/.test(program.split("/").pop())) {
          // One written into a file (`cat > unit <<EOF`, `tee file <<EOF`) is that file's content: read like the content of an
          // edit, and like it not when everything it goes into is a document. One given to another program (a script for an
          // interpreter) is neither: what it mentions is not what it sets.
          const into = [...(item.targets ?? []), ...(program.endsWith("tee") ? item.words.slice(item.words.indexOf(program) + 1).filter((value) => !value.startsWith("-")) : [])]
          if (into.length && into.every((file) => PROSE.test(file))) continue
          for (const [value, kind] of anchorsIn(item.body)) add(value, kind)
        }
      }
    }
    ofLine(input.command, 0)
  } else {
    const files = [input.path, input.filePath, input.file].filter(Boolean).map(String)
    for (const header of String(input.patchText ?? input.patch ?? "").match(/^(?:\*\*\* (?:Update|Add|Delete) File: |\+\+\+ b\/|--- a\/)(.+)$/gm) ?? [])
      files.push(header.replace(/^(?:\*\*\* (?:Update|Add|Delete) File: |\+\+\+ b\/|--- a\/)/, "").trim())
    for (const file of files) for (const name of fileAnchors(file)) add(name, "target")
    // What is written sets something only in a file that is read as configuration or code. In a document (a report, notes, a page)
    // the same words are prose about them (2026-11-20, replayed: an audit report in Markdown that names --desktop and --cloud was
    // stopped as if it set them).
    if (files.length && files.every((file) => PROSE.test(file))) return [...out].map(([text, kind]) => ({ text, kind }))
    // Edit, write, multiedit and the native patch tool (its input is patchText, with the files in its headers: Codex on #73).
    const written = [input.newString ?? input.content ?? input.patchText ?? input.patch ?? "", ...(Array.isArray(input.edits) ? input.edits.map((edit) => edit?.newString ?? "") : [])]
    for (const text of written) for (const [value, kind] of anchorsIn(text)) add(value, kind)
  }
  return [...out].map(([text, kind]) => ({ text, kind })).slice(0, 32)
}

/** The anchors of a tool call as words (what is looked up). */
export function anchors(tool, input = {}) {
  return actionAnchors(tool, input).map((anchor) => anchor.text)
}

const escaped = (value) => value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")
const lower = (text) => String(text ?? "").normalize("NFKC").toLowerCase()
const spaced = (text) => text.replace(/[\s._:\/\\-]+/g, " ").trim()
/**
 * Whether a text names an anchor, as the thing it is: an option as that option ("--restart", not the word restart), a parameter
 * as that name, a file, unit or term as whole words whatever separates them ("Nebula CLI" names nebula-cli; "watch-video"
 * does not name video). Containment in text squashed together stopped 244 of 1,767 real calls, none of them rightly (replay of
 * 2026-12-03): "-video" inside "GetPlayAddress/api/video", "-shell" inside "gnome-shell", "desktop" inside a Windows path.
 */
function holds(text, anchor) {
  const t = lower(text)
  if (anchor.text.startsWith("--")) return new RegExp(`(?<![\\w-])${escaped(anchor.text)}(?![\\w-])`).test(t)
  if (anchor.kind === "flag") return new RegExp(`(?<![a-z0-9_])${escaped(anchor.text)}(?![a-z0-9_])`).test(t)
  return new RegExp(`(?<![a-z0-9])${escaped(spaced(anchor.text))}(?![a-z0-9])`).test(spaced(t))
}

/**
 * How much of a failed approach a call repeats, from the anchors of the call that the approach's own words hold:
 * - `stop`: a specific option or parameter it sets, or two different things of the approach (the file or unit it changes, the
 *   names in what it writes or runs) together in one changing call;
 * - `near`: one name in common: worth a line with the answer, not a stop;
 * - null: nothing but options every program has.
 */
export function repeats(hits) {
  const distinct = hits.filter((hit) => hit.kind !== "common")
  if (!distinct.length) return null
  if (distinct.some((hit) => hit.kind === "flag")) return "stop"
  // A file by its last name and by its last two names is one thing.
  const things = new Set(distinct.map((hit) => (hit.kind === "target" ? `target:${hit.text.split("/").at(-1)}` : hit.text)))
  return things.size >= 2 ? "stop" : "near"
}

/**
 * What memory has to say before this call: {stop: [anti-pattern facts the call repeats], notes: [rule facts about what it
 * changes, anti-patterns it comes near]}. `scopes`: the project at hand; another project's facts never come. A call that only
 * reads gets nothing.
 */
export function recallForAction(store, { tool, input, scopes = [], allowSpecial = [], allowFact = () => true, reader = null }) {
  // The request's reader (access.mjs): the sections open now, the agent's tiers; `allowFact` only narrows further.
  reader = readerFor(store, { reader, allowSpecial })
  const found = actionAnchors(tool, input)
  const names = found.map((anchor) => anchor.text)
  if (!found.length) return { stop: [], notes: [], anchors: [] }
  const expression = [...new Set(names.flatMap((a) => words(a)))].map((w) => `"${w.replaceAll('"', '""')}"`).join(" OR ")
  // Another project's fact only when a path segment or word of the call is that project's name (Claude review on #73, round
  // 2: project "api" matched inside "--rapid-start").
  // A fact about another machine only when the call names that machine (`scp … win:…`); one about this machine always.
  const allowed = (f) => {
    if (f.scope?.startsWith("host:")) return f.scope.slice(5) === HOST || namesProject(said(tool, input), f.scope.slice(5))
    return !f.scope?.startsWith("repo:") || scopes.includes(f.scope) || names.some((a) => namesProject(a, f.scope.slice(5)))
  }
  const stop = []
  const notes = []
  // Read down the matches until enough are found, not a fixed top 40 filtered afterwards: plain facts naming the same file
  // or service would otherwise crowd out the one rule or failed approach about it (Codex's round-6 finding, same class).
  for (const row of store.lexical(expression, 400)) {
    if (stop.length >= 2 && notes.length >= 3) break
    const fact = store.fact(row.id)
    // Under the sections open now, as every other reader (Codex on #73: a closed health section's rule came back here).
    if (!fact || fact.status !== "active" || !allowed(fact) || reader.lapsed(fact)) continue
    if (!reader.visible(fact) || !allowFact(fact)) continue
    // What is said to a command's answer is work: a fact marked personal is not put there (2026-12-03: a private habit would have
    // been appended to 19 command results).
    // (A special category is governed by the sections open now, above.)
    if (fact.sensitivity === "personal") continue
    if (fact.kind === "anti_pattern" && fact.detail?.tried) {
      const hits = found.filter((a) => holds(fact.detail.tried, a))
      const how = repeats(hits)
      const anchor = hits.filter((hit) => hit.kind !== "common").map((hit) => hit.text).join(", ")
      if (how === "stop") stop.push({ fact, anchor })
      else if (how === "near") notes.push({ fact, anchor, near: true })
    } else if (fact.memory_type === "procedural" || fact.kind === "feedback") {
      // A rule is about what is changed or set: the file, the unit, the option; a name that only appears in what is written is not it.
      const hits = found.filter((a) => (a.kind === "target" || a.kind === "flag" || a.kind === "name") && holds(fact.text, a))
      if (hits.length) notes.push({ fact, anchor: hits.map((hit) => hit.text).join(", ") })
    }
  }
  return { stop: stop.slice(0, 2), notes: notes.slice(0, 3), anchors: names }
}

/** The words of a call in which another machine or project may be named: what it runs, or where and what it writes. */
const said = (tool, input = {}) =>
  COMMANDS.has(tool) ? String(input.command ?? "").slice(0, 4000) : [input.path, input.filePath, input.file].filter(Boolean).join(" ")

const failed = ({ fact, anchor }) => {
  const d = fact.detail
  return `${day(fact.valid_from ?? fact.recorded_at)} ${anchor}: tried ${d.tried}${d.condition ? ` (${d.condition})` : ""} → ${d.effect ?? "it did not work"}${d.instead ? `; instead: ${d.instead}` : ""} [${fact.id}]`
}

/** The words with which a call is stopped. */
export function stopMessage(stop) {
  return [
    "Memory: this was tried before and did not work (the user's own record):",
    ...stop.map((item) => `- ${failed(item)}`),
    "Nothing was run. If this time is different (another setup, a deliberate retry the user asked for), make the same call again and it goes through; otherwise take the way that worked.",
  ].join("\n")
}

/** The note added to what a call answers. */
export function noteText(notes) {
  const rules = notes.filter((note) => !note.near)
  const near = notes.filter((note) => note.near)
  return [
    ...(rules.length ? ["Memory: the user's rules about what this call touched:", ...rules.map(({ fact, anchor }) => `- ${anchor}: ${fact.text}${fact.condition ? `（${fact.condition}）` : ""}`)] : []),
    ...(near.length ? ["Memory: near what this call touched, something was tried before and did not work (the user's own record; for you to know, nothing was stopped):", ...near.map((item) => `- ${failed(item)}`)] : []),
  ].join("\n")
}

/** Remembers the calls that were stopped once, so that the same call again goes through. */
export function createAcknowledgements() {
  const seen = new Map()
  return {
    first(key, now = Date.now()) {
      for (const [k, at] of seen) if (now - at > ACK_MS) seen.delete(k)
      if (seen.has(key)) return false
      seen.set(key, now)
      return true
    },
  }
}

/** Remembers what a session was already told, so that a rule about a file comes with the first change of it, not with every one. */
export function createTold(limit = 2000) {
  const seen = new Set()
  return {
    first(session, id) {
      const key = `${session}\u0000${id}`
      if (seen.has(key)) return false
      seen.add(key)
      if (seen.size > limit) seen.delete(seen.values().next().value)
      return true
    },
  }
}

export { WATCHED }
