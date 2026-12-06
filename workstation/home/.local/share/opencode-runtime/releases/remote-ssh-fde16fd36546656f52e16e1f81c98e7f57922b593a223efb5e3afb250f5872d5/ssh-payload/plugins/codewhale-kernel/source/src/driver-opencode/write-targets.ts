// Paths a tool call is about to write, for claim checks and task write records.
//
// Structured tools name their files. `patch` names them in its hunk headers. For `shell`
// this is a best-effort reading of the command text, not a shell: it finds literal output
// redirections and the operands of a fixed set of file-changing commands, following
// literal `cd`. Anything computed at run time (variables, command substitution, globs,
// other programs that write files) is counted as unresolved and never guessed.
import { statSync } from "node:fs"
import { basename, isAbsolute, resolve as resolvePath } from "node:path"

export interface WriteTargets {
  /** Absolute paths, deduplicated, in order of appearance. */
  paths: string[]
  /**
   * Directories a tree-wide operation rewrites (git reset --hard, stash, clean, merge...).
   * Checked against other actors' claims, but never recorded or claimed: taking a whole
   * worktree for a task would lock everyone else out of it.
   */
  checkOnly: string[]
  /** Write targets that could not be resolved statically (dynamic words, find -delete, xargs). */
  unresolved: number
}

const STRUCTURED = new Set(["write", "edit", "multiedit", "notebook_edit"])
const PATCH = new Set(["patch", "apply_patch"])
const SHELL = new Set(["shell", "bash"])

export function writeTargets(tool: string, input: any, cwd: string, home = process.env.HOME ?? ""): WriteTargets {
  input = input ?? {}
  if (STRUCTURED.has(tool)) {
    const raw = input.filePath ?? input.file_path ?? input.path
    return typeof raw === "string" && raw ? { paths: [abs(cwd, raw)], checkOnly: [], unresolved: 0 } : { paths: [], checkOnly: [], unresolved: 0 }
  }
  if (PATCH.has(tool)) return patchTargets(String(input.patchText ?? input.patch ?? input.input ?? ""), cwd)
  if (SHELL.has(tool) && typeof input.command === "string")
    return shellTargets(input.command, typeof input.workdir === "string" && input.workdir ? abs(cwd, input.workdir) : cwd, home)
  return { paths: [], checkOnly: [], unresolved: 0 }
}

const abs = (cwd: string, p: string) => (isAbsolute(p) ? resolvePath(p) : resolvePath(cwd, p))

function uniq(paths: string[]) {
  return [...new Set(paths)]
}

// ---------------------------------------------------------------------------
// patch: "*** Add File: p", "*** Update File: p" (+ "*** Move to: q"), "*** Delete File: p"
// ---------------------------------------------------------------------------

export function patchTargets(text: string, cwd: string): WriteTargets {
  const out: string[] = []
  for (const line of text.split("\n")) {
    const m = /^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$/.exec(line.trimEnd())
    if (m && m[1]!.trim()) out.push(abs(cwd, m[1]!.trim()))
  }
  return { paths: uniq(out), checkOnly: [], unresolved: 0 }
}

// ---------------------------------------------------------------------------
// shell
// ---------------------------------------------------------------------------

type Tok = { kind: "word"; text: string; dynamic: boolean } | { kind: "op"; text: string }

const OPS = ["&&", "||", ";;", "&>>", ">>", ">|", "&>", "<<-", "<<<", "<<", ";", "|", "&", "(", ")", ">", "<", "\n"]

/** Words with quotes removed; `dynamic` when a part is expanded at run time. Heredoc bodies are skipped. */
export function tokenize(src: string): Tok[] {
  const toks: Tok[] = []
  const heredocs: { delim: string; strip: boolean }[] = []
  let i = 0
  while (i < src.length) {
    const c = src[i]!
    if (c === "\n" && heredocs.length) {
      toks.push({ kind: "op", text: "\n" })
      i++
      // Skip each pending heredoc body up to its delimiter line.
      for (const h of heredocs.splice(0)) {
        while (i < src.length) {
          const end = src.indexOf("\n", i)
          const line = src.slice(i, end < 0 ? src.length : end)
          i = end < 0 ? src.length : end + 1
          if ((h.strip ? line.replace(/^\t+/, "") : line) === h.delim) break
        }
      }
      continue
    }
    if (c === " " || c === "\t" || (c === "\\" && src[i + 1] === "\n")) {
      i += c === "\\" ? 2 : 1
      continue
    }
    if (c === "#" && (i === 0 || /\s|;|&|\|/.test(src[i - 1]!))) {
      while (i < src.length && src[i] !== "\n") i++
      continue
    }
    // An fd number glued to a redirection (2>, 1>>) belongs to the operator.
    const fd = /^\d+(?=>|<)/.exec(src.slice(i))
    if (fd) i += fd[0].length
    const op = OPS.find((o) => src.startsWith(o, i))
    if (op) {
      i += op.length
      if (op === ">" && src[i] === "&") {
        // >&2, >&- : fd duplication, no file.
        i++
        const w = readWord(src, i)
        i = w.end
        continue
      }
      toks.push({ kind: "op", text: op })
      if (op === "<<" || op === "<<-") {
        while (src[i] === " " || src[i] === "\t") i++
        const w = readWord(src, i)
        i = w.end
        heredocs.push({ delim: w.text, strip: op === "<<-" })
        toks.push({ kind: "word", text: w.text, dynamic: false })
      }
      continue
    }
    const w = readWord(src, i)
    i = w.end
    toks.push({ kind: "word", text: w.text, dynamic: w.dynamic })
  }
  return toks
}

function readWord(src: string, start: number): { text: string; dynamic: boolean; end: number } {
  let i = start
  let text = ""
  let dynamic = false
  const stop = (ch: string) => /[\s;&|()<>]/.test(ch)
  while (i < src.length && !stop(src[i]!)) {
    const c = src[i]!
    if (c === "\\") {
      text += src[i + 1] ?? ""
      i += 2
    } else if (c === "'") {
      const end = src.indexOf("'", i + 1)
      text += src.slice(i + 1, end < 0 ? src.length : end)
      i = end < 0 ? src.length : end + 1
    } else if (c === '"') {
      i++
      while (i < src.length && src[i] !== '"') {
        if (src[i] === "\\" && i + 1 < src.length) {
          text += src[i + 1]
          i += 2
          continue
        }
        if (src[i] === "$" || src[i] === "`") dynamic = true
        if (src.startsWith("$(", i)) {
          i = skipParens(src, i + 1)
          continue
        }
        text += src[i]
        i++
      }
      i++
    } else if (c === "$") {
      dynamic = true
      if (src[i + 1] === "(") i = skipParens(src, i + 1)
      else if (src[i + 1] === "{") i = Math.max(src.indexOf("}", i) + 1, i + 2)
      else {
        i++
        while (i < src.length && /[A-Za-z0-9_?@*#!$-]/.test(src[i]!)) i++
      }
    } else if (c === "`") {
      dynamic = true
      const end = src.indexOf("`", i + 1)
      i = end < 0 ? src.length : end + 1
    } else {
      if (c === "*" || c === "?" || c === "[" || c === "{") dynamic = true
      text += c
      i++
    }
  }
  return { text, dynamic, end: i }
}

function skipParens(src: string, open: number): number {
  let depth = 0
  for (let i = open; i < src.length; i++) {
    if (src[i] === "(") depth++
    else if (src[i] === ")" && --depth === 0) return i + 1
  }
  return src.length
}

/** Commands whose every operand is written (created, changed or removed). */
const ALL_OPERANDS = new Set(["touch", "rm", "rmdir", "truncate", "shred", "unlink", "tee"])
/** Commands that write their last operand (or the -t directory). */
const LAST_OPERAND = new Set(["cp", "install", "ln", "rsync"])
/** Options that take a separate value, per command (so the value is not read as an operand). */
const VALUE_OPTS: Record<string, Set<string>> = {
  truncate: new Set(["-s", "--size", "-r", "--reference"]),
  cp: new Set(["-S", "--suffix"]),
  install: new Set(["-m", "--mode", "-o", "--owner", "-g", "--group", "-S", "--suffix"]),
  ln: new Set(["-S", "--suffix"]),
  mv: new Set(["-S", "--suffix"]),
  sed: new Set(["-l", "--line-length"]),
  rsync: new Set(["-e", "--rsh", "--exclude", "--include", "--filter", "-f"]),
}
const WRAPPERS = new Set(["sudo", "env", "command", "builtin", "nohup", "time", "exec", "nice", "ionice", "stdbuf", "timeout"])
/** Shell keywords that may precede a command in a compound statement. */
const KEYWORDS = new Set(["{", "}", "!", "if", "then", "else", "elif", "do", "while", "until"])
/** git subcommands that name the paths they rewrite (after `--` or as operands). */
const GIT_PATHS = new Set(["checkout", "restore", "rm", "mv"])
/** git subcommands that rewrite the working tree as a whole. */
const GIT_TREE = new Set(["reset", "stash", "clean", "switch", "merge", "rebase", "pull", "apply", "am", "cherry-pick", "revert", "checkout"])

export function shellTargets(command: string, workdir: string, home = ""): WriteTargets {
  const toks = tokenize(command)
  const out: string[] = []
  const tree: string[] = []
  let unresolved = 0
  let cwd: string | null = workdir
  const push = (w: Tok | undefined, dirTarget?: string[]) => {
    if (!w || w.kind !== "word") return
    let p = w.text
    if (p.startsWith("~/") && home) p = home + p.slice(1)
    if (w.dynamic || p.startsWith("~") || (!isAbsolute(p) && cwd === null)) {
      unresolved++
      return
    }
    if (!p || /^\/dev\//.test(p)) return
    const target = abs(cwd ?? "/", p)
    if (dirTarget && isDir(target, p)) for (const src of dirTarget) out.push(resolvePath(target, basename(src)))
    else out.push(target)
  }

  // Split into simple commands at control operators; redirections stay with their command.
  let cmd: Tok[] = []
  const flush = () => {
    const words: Tok[] = []
    for (let k = 0; k < cmd.length; k++) {
      const t = cmd[k]!
      if (t.kind === "op" && (t.text === ">" || t.text === ">>" || t.text === ">|" || t.text === "&>" || t.text === "&>>")) push(cmd[++k])
      else if (t.kind === "op" && (t.text === "<" || t.text === "<<" || t.text === "<<-" || t.text === "<<<")) k++
      else if (t.kind === "word") words.push(t)
    }
    cmd = []
    // Leading assignments and wrappers (with their options) do not name the command.
    let j = 0
    while (j < words.length) {
      const w = words[j] as Extract<Tok, { kind: "word" }>
      if (/^[A-Za-z_][A-Za-z0-9_]*=/.test(w.text) || KEYWORDS.has(w.text)) j++
      else if (WRAPPERS.has(w.text)) {
        j++
        while (j < words.length && ((words[j] as any).text.startsWith("-") || (w.text === "timeout" && /^\d/.test((words[j] as any).text)))) j++
      } else break
    }
    const name = (words[j] as any)?.text as string | undefined
    if (!name) return
    const args = words.slice(j + 1) as Extract<Tok, { kind: "word" }>[]
    if (name === "cd" || name === "pushd") {
      const target = args.find((a) => !a.text.startsWith("-"))
      if (!target) cwd = home || null
      else if (target.dynamic || target.text.startsWith("~") && !home) cwd = null
      else cwd = abs(cwd ?? "/", target.text.startsWith("~/") ? home + target.text.slice(1) : target.text === "~" ? home : target.text)
      return
    }
    if (name === "xargs" || (name === "find" && args.some((a) => a.text === "-delete" || a.text === "-exec" || a.text === "-execdir"))) {
      unresolved++
      return
    }
    if (name === "git") {
      // Global options before the subcommand (-C dir changes the tree).
      let k = 0
      let dir: string | null = cwd
      while (k < args.length && args[k]!.text.startsWith("-")) {
        if (args[k]!.text === "-C") {
          const d = args[k + 1]
          dir = d && !d.dynamic && dir !== null ? abs(dir, d.text) : null
          k++
        } else if (args[k]!.text === "-c") k++
        k++
      }
      const sub = args[k]?.text
      const rest = args.slice(k + 1)
      if (!sub) return
      const dash = rest.findIndex((a) => a.text === "--")
      const paths = GIT_PATHS.has(sub) ? (dash >= 0 ? rest.slice(dash + 1) : sub === "rm" || sub === "mv" || sub === "restore" ? rest.filter((a) => !a.text.startsWith("-")) : []) : []
      if (paths.length) {
        const saved = cwd
        cwd = dir
        for (const p of paths) push(p)
        cwd = saved
      } else if (GIT_TREE.has(sub) && !(sub === "stash" && rest[0] && /^(list|show)$/.test(rest[0].text))) {
        if (dir === null) unresolved++
        else tree.push(dir)
      }
      return
    }
    if (name === "dd") {
      for (const a of args) if (a.text.startsWith("of=")) push({ ...a, text: a.text.slice(3) })
      return
    }
    const operands: Extract<Tok, { kind: "word" }>[] = []
    let targetDir: Extract<Tok, { kind: "word" }> | undefined
    let inPlace = false
    let script = name !== "sed"
    const values = VALUE_OPTS[name] ?? new Set<string>()
    let endOfOpts = false
    for (let k = 0; k < args.length; k++) {
      const a = args[k]!
      if (!endOfOpts && a.text === "--") {
        endOfOpts = true
        continue
      }
      if (!endOfOpts && a.text.startsWith("-") && a.text !== "-") {
        if (name === "sed") {
          if (/^-[A-Za-z]*i/.test(a.text) || a.text.startsWith("--in-place")) inPlace = true
          if (a.text === "-e" || a.text === "--expression" || a.text === "-f" || a.text === "--file") {
            script = true
            k++
          } else if (/^-[A-Za-z]*[ef]$/.test(a.text) && !a.text.startsWith("--")) {
            script = true
            k++
          }
        }
        if ((a.text === "-t" || a.text === "--target-directory") && LAST_OPERAND.has(name)) targetDir = args[++k]
        else if (a.text.startsWith("--target-directory=") && LAST_OPERAND.has(name)) targetDir = { ...a, text: a.text.slice("--target-directory=".length) }
        else if (values.has(a.text)) k++
        continue
      }
      if (name === "sed" && !script) {
        script = true
        continue
      }
      operands.push(a)
    }
    if (ALL_OPERANDS.has(name) || name === "mv") {
      // mv removes its sources and writes its destination.
      if (name === "mv" && operands.length >= 2) {
        for (const o of operands.slice(0, -1)) push(o)
        push(operands.at(-1), operands.slice(0, -1).map((o) => o.text))
      } else for (const o of operands) push(o)
    } else if (LAST_OPERAND.has(name)) {
      if (targetDir) {
        for (const o of operands) push({ ...targetDir, text: `${targetDir.text.replace(/\/+$/, "")}/${basename(o.text)}`, dynamic: targetDir.dynamic || o.dynamic })
      } else if (operands.length >= 2) push(operands.at(-1), operands.slice(0, -1).map((o) => o.text))
    } else if (name === "sed" && inPlace) for (const o of operands) push(o)
  }

  for (const t of toks) {
    if (t.kind === "op" && (t.text === ";" || t.text === "&&" || t.text === "||" || t.text === "|" || t.text === "&" || t.text === "\n" || t.text === "(" || t.text === ")" || t.text === ";;")) {
      flush()
      continue
    }
    cmd.push(t)
  }
  flush()
  return { paths: uniq(out), checkOnly: uniq(tree), unresolved }
}

function isDir(target: string, raw: string) {
  if (raw.endsWith("/")) return true
  try {
    return statSync(target).isDirectory()
  } catch {
    return false
  }
}
