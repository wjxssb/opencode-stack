import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createRequire } from 'node:module'

// One statement per topic, each placed once (2026-10-30 audit: the output-path rule was sent five times per request
// and still gave reusable programs no home, so agents re-downloaded tools into per-task scratch).
export const WHERE_FILES = 'Where files go: project edits stay in their repository. Programs you install for reuse go in ~/.local/opt/<name>/ with their commands linked into ~/.local/bin (on PATH), so later sessions find them. Everything else this task produces goes in its work package, $OPENCODE_WORK: scratch and downloads in $OPENCODE_SCRATCH, files the user keeps in $OPENCODE_WORK/deliverables, receipts in evidence/, scripts in ops/, logs in logs/, pre-images in backups/. Using $OPENCODE_WORK or $OPENCODE_SCRATCH in a shell command creates the package; after that its real path is listed in context for the write/edit tools. Do not create a new folder directly in the home directory unless the user names it, and keep nothing the user needs in /tmp (wiped at reboot).'
export const OUTPUT_PATH_CONTRACT = WHERE_FILES
export const SHELL_CONTRACT = WHERE_FILES + ' Shell jobs: a process that must keep running uses its own call {command:"<server>",background:true}; an & job inside a command ends when the command ends (the result names any job it stopped); setsid is refused. A launcher that returns on its own, such as code --new-window <directory>, may run normally in the foreground. Set timeout in milliseconds for bounded work; 0 disables it. If supervisor_wait is advertised, wait with the returned job/shell ID; otherwise end your response and let the completion notice resume you. A running/PENDING/NOT_PROVEN background result is expected, not a failure needing another probe.'
export const FILE_CONTRACT = 'Workspace CLI: opencode-files (run it through shell, alone in its call; plain VAR=value assignments may precede it). Native write/edit into a work package registers the file and returns its artifact ID; reuse that ID. Files created there by shell are adopted when the package is finished or handed off (opencode-files finish <package> --state complete|partial|blocked). Any work package may be added to: new files and folders, by shell or write/edit. What already exists in a package that is not yours changes through write/edit or opencode-files (move/archive by ID), so its history stays. To take a package over, run opencode-files continue <package>; it then is $OPENCODE_WORK. Read-only roles (including research) do not create packages or publish files; they return findings to their caller, and a caller-supplied package path grants them no write permission. SuperTask owns execution task state; a package state is only file workflow context.'
export const HANDOFF_CONTRACT = 'For continuation: opencode-files handoff <exact-work-package> --from <payload.json>. The reader runs inspect once; PASS_FRESH completes inspection; opencode-files continue <package> then takes it over. MD is a snapshot; stable IDs/relationships come from committed workspace Ledger. Memory/Trace references never grant authority.'

export function parseShell(parserPath) {
  return createRequire(import.meta.url)(parserPath).syntax
}

const redirectOps = new WeakMap()
function outputOps(syntax) {
  if (redirectOps.has(syntax)) return redirectOps.get(syntax)
  const ops = new Set()
  const tree = syntax.NewParser(syntax.Variant(syntax.LangBash)).Parse(': > a; : >> a; : >| a; : &> a; : &>> a', 'output-operators.sh')
  syntax.Walk(tree, n => { if (!n) return false; if (syntax.NodeType(n) === 'Redirect') ops.add(n.Op); return true })
  redirectOps.set(syntax, ops)
  return ops
}

const unescape = (value, quoted) => value.replace(quoted ? /\\([$`"\\\n])/g : /\\([\s\S])/g, (_, v) => v === '\n' ? '' : v)

// `home` is passed only for shell target words: a plain $HOME/${HOME} then expands
// (unquoted, only when it cannot split or glob). Controller checks never pass it.
function literal(syntax, node, quoted = false, home) {
  if (!node || typeof node !== 'object') return undefined
  const kind = syntax.NodeType(node)
  if (kind === 'Lit') return unescape(node.Value, quoted)
  if (kind === 'SglQuoted' && !node.Dollar) return node.Value
  if (kind === 'ParamExp' && home !== undefined && node.Param?.Value === 'HOME' && (quoted || !/[\s*?[]/.test(home))
      && !node.Excl && !node.Length && !node.Width && !node.Names && !node.Index && !node.Slice && !node.Repl && !node.Exp) return home
  if ((kind === 'Word' || kind === 'DblQuoted') && Array.isArray(node.Parts)) {
    const values = node.Parts.map(p => literal(syntax, p, kind === 'DblQuoted', home))
    if (values.every(v => v !== undefined)) return values.join('')
  }
  return undefined
}

// getpwnam for a ~login prefix: the current account, then local passwd entries.
function accountHome(name) {
  try { const user = os.userInfo(); if (user.username === name) return user.homedir } catch {}
  try { return fs.readFileSync('/etc/passwd', 'utf8').split('\n').map(line => line.split(':')).find(f => f.length === 7 && f[0] === name)?.[5] } catch {}
}

// Static value of a target word as bash expands it: quote removal, a leading unquoted
// tilde prefix (~ = $HOME, ~login = passwd home, ~+ = $PWD) and plain $HOME. ~-, ~N
// and unknown logins depend on runtime state and stay unresolved (undefined).
// `anchored`: the value does not depend on the working directory.
function targetWord(syntax, word, shell) {
  const parts = word?.Parts ?? []
  const head = parts[0] && syntax.NodeType(parts[0]) === 'Lit' ? parts[0].Value : ''
  const slash = head.indexOf('/')
  // The tilde prefix runs to the first unquoted slash; any quoting in it disables expansion.
  const prefix = head.startsWith('~') && (slash >= 0 || parts.length === 1) ? head.slice(1, slash < 0 ? undefined : slash) : undefined
  if (prefix === undefined || prefix.includes('\\')) {
    const value = literal(syntax, word, false, shell.home)
    return value === undefined ? undefined : { value, anchored: path.isAbsolute(value) }
  }
  const base = prefix === '' ? shell.home : prefix === '+' ? shell.cwd : /^[A-Za-z_][A-Za-z0-9._-]*\$?$/.test(prefix) ? accountHome(prefix) : undefined
  const tail = [unescape(head.slice(prefix.length + 1), false), ...parts.slice(1).map(p => literal(syntax, p, false, shell.home))]
  if (typeof base !== 'string' || !path.isAbsolute(base) || tail.includes(undefined)) return undefined
  return { value: base + tail.join(''), anchored: prefix !== '+' }
}

const paramAssignOps = new WeakMap()
function assignOps(syntax) {
  if (paramAssignOps.has(syntax)) return paramAssignOps.get(syntax)
  const ops = new Set()
  const tree = syntax.NewParser(syntax.Variant(syntax.LangBash)).Parse(': ${a=b} ${a:=b}', 'assign-operators.sh')
  syntax.Walk(tree, n => { if (!n) return false; if (syntax.NodeType(n) === 'ParamExp' && n.Exp) ops.add(n.Exp.Op); return true })
  paramAssignOps.set(syntax, ops)
  return ops
}

// An assignment, loop variable, ${HOME=...}/${HOME:=...} or builtin name operand rebinding
// HOME changes what ~ and $HOME mean in this command; then neither is resolved statically.
const homeBuiltins = ['unset', 'read', 'printf', 'getopts', 'mapfile', 'readarray', 'let', 'export', 'declare', 'typeset', 'local', 'readonly']
function rebindsHome(syntax, tree) {
  let found = false
  syntax.Walk(tree, node => {
    if (!node || found) return false
    const kind = syntax.NodeType(node)
    if ((kind === 'Assign' || kind === 'WordIter') && node.Name?.Value === 'HOME') found = true
    if (kind === 'ParamExp' && node.Param?.Value === 'HOME' && node.Exp && assignOps(syntax).has(node.Exp.Op)) found = true
    if (kind === 'CallExpr') {
      const words = (node.Args ?? []).map(n => literal(syntax, n))
      if (words.some(w => homeBuiltins.includes(w)) && words.some(w => /^HOME(?:$|\+?=|\[)/.test(w ?? ''))) found = true
    }
    return !found
  })
  return found
}

// Static leading text of a dynamic word, e.g. "--output=" of --output="$OUT".
function lead(syntax, node, home) {
  let text = ''
  for (const part of node?.Parts ?? []) {
    const value = literal(syntax, part, syntax.NodeType(node) === 'DblQuoted', home)
    if (value === undefined) return text + (syntax.NodeType(part) === 'DblQuoted' ? lead(syntax, part, home) : '')
    text += value
  }
  return text
}

// getopt_long option tables. short: "ab:c::" (":" takes a value, "::" only an attached one);
// long: "name name= name=?" (none / required / optional "=value"); alias: letter -> long name.
// Closed tables (coreutils 9.4, sudo 1.9) accept unique long prefixes and refuse unknown
// options; open ones (curl, wget) list only what matters and treat the rest as flags.
function spec(short, long, alias = {}, extra = {}) {
  const letters = new Map()
  for (let i = 0; i < short.length; i++) {
    const kind = short[i + 1] === ':' ? (short[i + 2] === ':' ? 2 : 1) : 0
    letters.set(short[i], kind); i += kind
  }
  const names = new Map((long + ' help version').split(' ').filter(Boolean).map(n => n.endsWith('=?') ? [n.slice(0, -2), 2] : n.endsWith('=') ? [n.slice(0, -1), 1] : [n, 0]))
  return { letters, names, alias, ...extra }
}

// Parse words[start..]: options map name -> [{value} attached text (undefined if dynamic) |
// {at} index of the value word | {}], operands are word indexes. GNU permutes options and
// operands; `stop` ends at the first operand (a wrapper's command). `heads` is the static
// prefix of each word, so --target-directory="$D" is still recognized as an option.
function getopt(words, heads, start, table, stop) {
  const options = new Map(), operands = []
  const put = (name, entry) => options.set(name, [...(options.get(name) ?? []), entry])
  let unknown = false, i = start
  for (; i < words.length; i++) {
    const word = words[i] ?? heads[i], whole = words[i] !== undefined
    if (whole && word === '--') { i++; break }
    const special = whole && table.special?.(word)
    if (special) { put(special, { value: word }); continue }
    if ((whole && word === '-') || !word.startsWith('-')) { if (stop) break; operands.push(i); continue }
    if (word.startsWith('--')) {
      const eq = word.indexOf('='), given = word.slice(2, eq < 0 ? undefined : eq)
      if (!whole && eq < 0) { unknown = true; continue }
      const prefixed = table.open ? [] : [...table.names.keys()].filter(n => n.startsWith(given))
      const name = table.names.has(given) ? given : prefixed.length === 1 ? prefixed[0] : undefined
      if (name === undefined) { unknown ||= !table.open; continue }
      put(name, eq >= 0 ? { value: whole ? word.slice(eq + 1) : undefined } : table.names.get(name) === 1 ? { at: ++i } : {})
      continue
    }
    for (let k = 1; ; k++) {
      if (k >= word.length) { unknown ||= !whole; break }
      const letter = word[k], kind = table.letters.get(letter), attached = k + 1 < word.length || !whole
      if (kind === undefined && !table.open) unknown = true
      if (kind === 1 || (kind === 2 && attached)) { put(table.alias[letter] ?? letter, attached ? { value: whole ? word.slice(k + 1) : undefined } : { at: ++i }); break }
      put(table.alias[letter] ?? letter, {})
    }
  }
  if (!stop) for (; i < words.length; i++) operands.push(i)
  return { options, operands, rest: i, unknown }
}

// Which operands/option values a command writes. Option values (modes, owners, sizes, dates,
// reference files) and the leading MODE/OWNER operand are never targets. mv sources stay
// targets: they are removed from their location. null marks a runtime-chosen name.
// alter: the command removes or changes what is already there (true = every target, or the operands that are);
// the others only add, which any work package accepts (shellRefusal).
const owner = (o, operands) => o.has('reference') ? operands : operands.slice(1)
const writers = new Map(Object.entries({
  mkdir: spec('pvZm:', 'mode= parents verbose context=?'),
  touch: spec('acfhmd:r:t:', 'no-create date= no-dereference reference= time='),
  truncate: spec('cor:s:', 'no-create io-blocks reference= size=', {}, { alter: true }),
  tee: spec('aip', 'append ignore-interrupts output-error=?'),
  rm: spec('fiIrRdv', 'force interactive=? one-file-system no-preserve-root preserve-root=? recursive dir verbose', {}, { alter: true }),
  rmdir: spec('pv', 'ignore-fail-on-non-empty parents verbose', {}, { alter: true }),
  // chmod also takes a mode spelled as an option (-w, -rwx); then there is no MODE operand.
  chmod: spec('Rcfv', 'changes silent quiet verbose no-preserve-root preserve-root reference= recursive', {},
    { special: w => /^-[^-]/.test(w) && /[rwxXstugoa,+=0-7]/.test(w.slice(1)) && 'mode', select: (o, operands) => o.has('mode') ? operands : owner(o, operands), alter: true }),
  chown: spec('cfvhRHLP', 'changes silent quiet verbose dereference no-dereference from= no-preserve-root preserve-root reference= recursive', {}, { select: owner, alter: true }),
  chgrp: spec('cfvhRHLP', 'changes silent quiet verbose dereference no-dereference no-preserve-root preserve-root reference= recursive', {}, { select: owner, alter: true }),
  cp: spec('abdfHilLnPpRrsTuvxZS:t:', 'archive attributes-only backup=? copy-contents debug force interactive link dereference no-clobber no-dereference preserve=? no-preserve= parents recursive reflink=? remove-destination sparse= strip-trailing-slashes symbolic-link suffix= target-directory= no-target-directory update=? verbose one-file-system context=?',
    { t: 'target-directory' }, { select: (o, operands) => o.get('target-directory') ?? (operands.length >= 2 ? operands.slice(-1) : []) }),
  mv: spec('bfinTuvZS:t:', 'backup=? debug force interactive no-clobber no-copy strip-trailing-slashes suffix= target-directory= no-target-directory update=? verbose context',
    { t: 'target-directory' }, { select: (o, operands) => o.has('target-directory') ? [...o.get('target-directory'), ...operands] : operands.length >= 2 ? operands : [],
      alter: (o, operands) => o.has('target-directory') ? operands : operands.slice(0, -1) }),
  install: spec('bcCdDpsTvZg:m:o:S:t:', 'backup=? compare directory debug group= mode= owner= preserve-timestamps strip strip-program= suffix= target-directory= no-target-directory verbose preserve-context context=?',
    { t: 'target-directory', d: 'directory' }, { select: (o, operands) => o.has('directory') ? operands : o.get('target-directory') ?? (operands.length >= 2 ? operands.slice(-1) : []) }),
  // -O/-J/--output-dir/--config pick the file name at run time; a URL is never a path.
  curl: spec('E:K:C:b:c:d:D:F:P:H:h:m:o:U:Q:r:e:X:Y:y:t:z:T:u:A:w:x:', 'output= output-dir= config= remote-name remote-name-all remote-header-name',
    { o: 'output', O: 'remote-name', J: 'remote-header-name', K: 'config' },
    { open: true, select: o => ['output-dir', 'config'].some(n => o.has(n)) ? [null] : [...(o.get('output') ?? []), ...(['remote-name', 'remote-name-all', 'remote-header-name'].some(n => o.has(n)) ? [null] : [])] }),
  // Without -O wget names the download after the URL; -o/-a are log files.
  wget: spec('e:o:a:i:B:t:O:T:w:Q:P:U:l:A:R:D:I:X:n:', 'output-document= output-file= append-output= execute= config= spider',
    { O: 'output-document', o: 'output-file', a: 'append-output', e: 'execute' },
    { open: true, select: o => [...['output-document', 'output-file', 'append-output'].flatMap(n => o.get(n) ?? []), ...((!o.has('output-document') && !o.has('spider')) || o.has('execute') || o.has('config') ? [null] : [])] }),
}))

// Commands that run their operand command. Parsing follows it; nothing is executed or elevated.
// dynamic: changes the directory or runs through a shell (like cd); opaque: the command or its
// paths cannot be read statically; none: no command runs.
const wrappers = new Map(Object.entries({
  env: spec('i0vu:C:S:', 'ignore-environment null unset= chdir= split-string= block-signal=? default-signal=? ignore-signal=? list-signal-handling debug',
    { C: 'chdir', S: 'split-string' }, { special: w => w === '-' && 'ignore-environment', assigns: true, dynamic: ['chdir'], opaque: ['split-string'] }),
  sudo: spec('ABbEeHiKklNnPSsVva:C:c:D:g:p:R:r:T:t:U:u:h::', 'askpass auth-type= background bell close-from= login-class= chdir= preserve-env=? edit group= set-home host= login remove-timestamp reset-timestamp list no-update non-interactive preserve-groups prompt= chroot= role= stdin shell type= command-timeout= other-user= user= validate',
    { D: 'chdir', R: 'chroot', i: 'login', s: 'shell', e: 'edit', l: 'list', v: 'validate', K: 'remove-timestamp', V: 'version', h: 'help' },
    { assigns: true, dynamic: ['chdir', 'login', 'shell'], opaque: ['chroot', 'edit'], none: ['list', 'validate', 'remove-timestamp'] }),
  command: spec('pvV', '', {}, { none: ['v', 'V'] }),
  builtin: spec('', ''),
  exec: spec('cla:', ''),
  nice: spec('n:', 'adjustment=', {}, { special: w => /^-[-+]?\d/.test(w) && 'adjustment' }),
  nohup: spec('', ''),
  timeout: spec('vk:s:', 'preserve-status foreground kill-after= signal= verbose', {}, { skip: 1 }),
  stdbuf: spec('i:o:e:', 'input= output= error='),
}))
function unwrap(words, heads) {
  const call = { index: 0, dynamic: false, partial: false }
  for (let depth = 0; depth < 8; depth++) {
    const name = typeof words[call.index] === 'string' ? path.basename(words[call.index]) : undefined
    const table = wrappers.get(name)
    if (!table) return { ...call, name }
    const { options, rest, unknown } = getopt(words, heads, call.index + 1, table, true)
    const has = names => names?.some(n => options.has(n))
    if (unknown || has(table.opaque)) return { ...call, partial: true }
    if (has(['help', 'version', ...(table.none ?? [])])) return call
    if (has(table.dynamic)) call.dynamic = true
    call.index = rest + (table.skip ?? 0)
    while (table.assigns && call.index < words.length && (words[call.index] ?? heads[call.index]).includes('=')) call.index++
    if (call.index >= words.length) return call
    if (words[call.index] === undefined) return { ...call, partial: true }
  }
  return { ...call, partial: true }
}

// `home` is the HOME the shell will expand ~ and $HOME with (its inherited environment).
export function shellTargets(command, cwd, syntax, home = os.homedir(), managedRoot = path.join(home, 'opencode')) {
  const targets = []
  let tree
  try { tree = syntax.NewParser(syntax.Variant(syntax.LangBash)).Parse(command, 'files-policy.sh') }
  catch { return { targets, coverage: 'unsupported-syntax' } }
  let dynamic = false, partial = false
  const shell = { cwd, home: typeof home === 'string' && path.isAbsolute(home) && !rebindsHome(syntax, tree) ? home : undefined }
  const add = (word, alter = false) => {
    const found = targetWord(syntax, word, shell)
    if (found) targets.push({ path: path.resolve(cwd, found.value), anchored: found.anchored, alter })
    else partial = true
    return found
  }
  syntax.Walk(tree, node => {
    if (!node) return false
    if (syntax.NodeType(node) === 'Redirect' && outputOps(syntax).has(node.Op) && !add(node.Word)) dynamic = true
    if (syntax.NodeType(node) !== 'CallExpr' || !Array.isArray(node.Args)) return true
    const words = node.Args.map(n => literal(syntax, n, false, shell.home))
    const heads = node.Args.map((n, i) => words[i] ?? lead(syntax, n, shell.home))
    const call = unwrap(words, heads)
    if (call.dynamic || ['cd', 'pushd', 'popd', 'eval', 'bash', 'sh', 'python', 'python3', 'node', 'bun'].includes(call.name)) dynamic = true
    if (call.partial) partial = true
    const table = writers.get(call.name)
    if (!table) return true
    const { options, operands, unknown } = getopt(words, heads, call.index + 1, table, false)
    // An option this table does not know may take a value: claim nothing rather than guess.
    if (unknown) { partial = true; return true }
    const altered = typeof table.alter === 'function' ? table.alter(options, operands) : []
    for (const entry of (table.select ?? ((o, all) => all))(options, operands)) {
      const index = typeof entry === 'number' ? entry : entry?.at
      const alter = table.alter === true || (typeof entry === 'number' && altered.includes(entry))
      if (entry === null || (index === undefined && entry.value === undefined)) partial = true
      else if (index === undefined) { if (entry.value !== '-') targets.push({ path: path.resolve(cwd, entry.value), anchored: path.isAbsolute(entry.value), alter }) }
      else if (index < words.length && words[index] !== '-') add(node.Args[index], alter)
    }
    // cp/install/mv directory operands name a container, not the files replaced inside it.
    // Expand static destinations before the package-owner guard, including recursive merges.
    if (['cp', 'install', 'mv'].includes(call.name) && !options.has('directory')) {
      const entries = options.get('target-directory') ?? (operands.length >= 2 ? operands.slice(-1) : [])
      const sources = options.has('target-directory') ? operands : operands.slice(0, -1)
      const resolve = entry => {
        const index = typeof entry === 'number' ? entry : entry?.at
        return index === undefined ? (entry?.value === undefined ? undefined : { value: entry.value, anchored: path.isAbsolute(entry.value) }) : targetWord(syntax, node.Args[index], shell)
      }
      for (const entry of entries) {
        const dest = resolve(entry)
        if (!dest) continue
        const directory = path.resolve(cwd, dest.value)
        if (!fs.statSync(directory, { throwIfNoEntry: false })?.isDirectory()) continue
        // Physical aliases must receive the same ownership decision as their destination.
        const physical = fs.realpathSync(directory)
        if (!physical.startsWith(path.join(managedRoot, 'work') + path.sep)) continue
        const base = targets.find(t => t.path === directory)
        let uncertain = options.has('parents') || options.has('strip-program')
        let remaining = 10000
        const visit = (source, target, anchored, root = false) => {
          if (--remaining < 0) { uncertain = true; return }
          let stat
          try { stat = fs.lstatSync(source, { throwIfNoEntry: false }) } catch { uncertain = true; return }
          if (!stat) { uncertain = true; return }
          const recursive = ['r', 'R', 'a', 'recursive', 'archive'].some(flag => options.has(flag))
          const preserveLink = call.name === 'mv' || (call.name === 'cp' && !options.has('L') && !options.has('dereference') && !(root && options.has('H'))
            && (recursive || ['P', 'd', 'no-dereference', 's', 'symbolic-link'].some(flag => options.has(flag))))
          if (stat.isSymbolicLink() && !preserveLink) { uncertain = true; return }
          let parent = target
          const tail = []
          while (!fs.existsSync(parent) && path.dirname(parent) !== parent) { tail.unshift(path.basename(parent)); parent = path.dirname(parent) }
          targets.push({ path: path.join(fs.realpathSync(parent), ...tail), anchored, alter: false })
          if (stat.isDirectory()) {
            if (call.name === 'install') { uncertain = true; return }
            let children
            try { children = fs.readdirSync(source) } catch { uncertain = true; return }
            for (const child of children) visit(path.join(source, child), path.join(target, child), anchored)
          }
        }
        for (const source of sources) {
          const from = resolve(source)
          if (!from || (dynamic && !from.anchored)) { uncertain = true; continue }
          const target = options.has('T') || options.has('no-target-directory') || /\/\.\/?$/.test(from.value) ? physical : path.join(physical, path.basename(path.resolve(cwd, from.value)))
          visit(path.resolve(cwd, from.value), target, dest.anchored, true)
        }
        // Runtime-created sources or complex naming cannot safely claim addition-only writes.
        if (uncertain) {
          if (base) base.alter = true
          targets.push({ path: physical, anchored: dest.anchored, alter: true })
        }
      }
    }
    return true
  })
  // A cd/embedded script can change relative resolution; keep only working-directory-independent targets then.
  const kept = targets.filter(t => !dynamic || t.anchored)
  return { targets: kept.map(t => t.path), alters: kept.filter(t => t.alter).map(t => t.path), coverage: dynamic || partial ? 'partial-dynamic' : 'static-targets-only' }
}

// Native FileAccess.resolvePath: only "~" and "~/..." are home-relative; "~user" is not expanded.
export function nativePath(cwd, value, home = os.homedir()) {
  return path.resolve(cwd, value === '~' ? home : value.startsWith('~/') ? path.join(home, value.slice(2)) : value)
}

export function nativeTargets(tool, input, cwd, home = os.homedir()) {
  if (['write', 'edit'].includes(tool)) {
    const value = input?.path ?? input?.filePath
    return typeof value === 'string' ? [nativePath(cwd, value, home)] : []
  }
  if (['patch', 'apply_patch'].includes(tool)) {
    const text = input?.patchText ?? input?.patch ?? input?.input
    if (typeof text !== 'string') return []
    return [...text.matchAll(/^\*\*\* (?:Add File|Update File|Move to|Delete File): (.+)$/gm)].map(m => nativePath(cwd, m[1].trim(), home))
  }
  return []
}

export function checkTarget(target, home, allow = [], ready = {}) {
  target = path.resolve(target)
  home = path.resolve(home)
  // Resolve the existing parent prefix: a link into home must not bypass the same rule.
  let ancestor = target
  const tail = []
  while (!fs.existsSync(ancestor) && path.dirname(ancestor) !== ancestor) {
    tail.unshift(path.basename(ancestor)); ancestor = path.dirname(ancestor)
  }
  const physical = path.join(fs.realpathSync(ancestor), ...tail)
  const permitted = allow.some(p => target === path.resolve(p) || physical === path.resolve(p))
  if (permitted) return null
  if (!fs.existsSync(physical) && physical.startsWith(path.join(home, '.config') + path.sep)
      && /(?:\.bak(?:[.-]|$)|\.before[.-]|\.preimage[.-])/.test(path.basename(physical)))
    return 'Refused, nothing ran: ' + physical + ' would leave a backup beside the live configuration. Put pre-images in ' + (ready.work ? path.join(ready.work, 'backups') : '$OPENCODE_WORK/backups') + ' and note the original path.'
  const relative = path.relative(home, physical)
  if (relative.startsWith('..') || path.isAbsolute(relative) || !relative || relative.startsWith('.')) return null
  const first = relative.split(path.sep)[0]
  if (fs.existsSync(path.join(home, first))) return null
  return homeRefusal(path.join(home, first), home, ready)
}

/** The refusal for a new folder directly in home, naming a ready place for each kind of output. */
export function homeRefusal(entry, home, ready = {}) {
  const name = path.basename(entry)
  const work = ready.work ?? '$OPENCODE_WORK'
  return 'Refused, nothing ran: ' + entry + ' would be a new folder directly in the home directory. ' +
    'A program installed for reuse: ' + path.join(home, '.local/opt', name) + '/ with its commands linked into ' + path.join(home, '.local/bin') + ' (on PATH). ' +
    'Scratch or downloads for this task: ' + path.join(work, 'tmp', name) + '. Files the user keeps: ' + path.join(work, 'deliverables', name) + '. ' +
    (ready.created ? 'That work package was just created for this session. ' : '') +
    'If the user asked for ' + entry + ' by name, ask them to allow it in ~/.config/opencode/files-policy.json.'
}

export function journal(root, event, targets, coverage) {
  const day = new Date().toISOString().slice(0, 10)
  const folder = path.join(root, 'records', day)
  fs.mkdirSync(folder, { recursive: true, mode: 0o700 })
  const file = path.join(folder, 'operations.jsonl')
  if (fs.existsSync(file) && fs.statSync(file).size > 5 * 1024 * 1024)
    fs.renameSync(file, file + '.' + Date.now())
  // No commands, input contents, output contents, error strings or credentials in the journal.
  const row = { schema:'opencode.tool-observation/v1', authority:'observation only; mutation facts are in control/operations.jsonl; runtime execution belongs to Trace', at: new Date().toISOString(), session: event.sessionID, call: event.id,
    tool: event.tool, status: event.status, targets, coverage }
  fs.appendFileSync(file, JSON.stringify(row) + '\n', { mode: 0o600 })
}

// One installed controller invocation; plain scalar path/ID variables are data.
// No other executable, redirection, expansion with side effects, pipeline or async statement.
const correlationKeys=['OPENCODE_WORKSPACE_AGENT','OPENCODE_WORKSPACE_SESSION','OPENCODE_WORKSPACE_CALL']
// Accept an absolute installed launcher alias only when it resolves to this controller. correlateController
// then rewrites it to the immutable CLI path, so a later alias replacement cannot select another executable.
function controllerName(name,cli) {
  if(name==='opencode-files'||name===cli)return true
  if(typeof name!=='string'||!path.isAbsolute(name))return false
  try{return fs.realpathSync(name)===fs.realpathSync(cli)}catch{return false}
}
function scalarWord(node,syntax) {
  if(!node)return false
  const kind=syntax.NodeType(node)
  if(kind==='Lit'||kind==='SglQuoted')return literal(syntax,node)!==undefined
  if(kind==='Word'||kind==='DblQuoted')return node.Parts.every(p=>scalarWord(p,syntax))
  return kind==='ParamExp'&&/^[A-Za-z_][A-Za-z0-9_]*$/.test(node.Param?.Value??'')
    &&!node.Excl&&!node.Length&&!node.Width&&!node.Names&&!node.Index&&!node.Slice&&!node.Repl&&!node.Exp
}
function invocation(command,syntax,home,cli,trustedCorrelation) {
  let tree
  try{tree=syntax.NewParser(syntax.Variant(syntax.LangBash)).Parse(command,'controller.sh')}catch{return}
  if(!tree.Stmts?.length)return
  for(const [index,stmt] of tree.Stmts.entries()) {
    const call=stmt.Cmd
    if(stmt.Background||stmt.Redirs?.length||!call||syntax.NodeType(call)!=='CallExpr')return
    for(const assign of call.Assigns??[]) {
      const name=assign.Name?.Value??''
      if(correlationKeys.includes(name)) {if(!trustedCorrelation)return}
      else if(!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)||/^(?:HOME|PATH|ENV|SHELL|BASH.*|PYTHON.*|LD_.*|OPENCODE_.*)$/.test(name))return
      if(assign.Append||assign.Naked||assign.Array||assign.Index||!scalarWord(assign.Value,syntax))return
    }
    if(index<tree.Stmts.length-1) {if(call.Args?.length||!call.Assigns?.length)return;continue}
    if(!call.Args?.length)return
    const name=literal(syntax,call.Args[0])
    if(!controllerName(name,cli)||call.Args.length<2||!call.Args.slice(1).every(n=>scalarWord(n,syntax)))return
    const words=call.Args.map(n=>literal(syntax,n))
    if(words.some(v=>['native-prepare','native-finish'].includes(v)))return
    for(let i=1;i<words.length;i++) {
      if(words[i]==='--home' && (words[i+1]===undefined||path.resolve(words[++i])!==home))return
      if(words[i]?.startsWith('--home=')&&path.resolve(words[i].slice(7))!==home)return
    }
    return {tree,call}
  }
}
export function controllerCommand(command,syntax,home,cli,trustedCorrelation=false) {
  return !!invocation(command,syntax,home,cli,trustedCorrelation)
}
export function correlateController(command,syntax,home,cli,identity) {
  const parsed=invocation(command,syntax,home,cli,false)
  if(!parsed)throw Error('Not a single supported controller invocation')
  const quote=value=>"'"+String(value).replaceAll("'","'\\''")+"'"
  const prefix=correlationKeys.map((key,i)=>key+'='+quote([identity.agent,identity.sessionID,identity.id][i])).join(' ')
  const trusted=syntax.NewParser(syntax.Variant(syntax.LangBash)).Parse(prefix+' '+quote(cli),'trusted.sh').Stmts[0].Cmd
  parsed.call.Assigns=[...trusted.Assigns,...(parsed.call.Assigns??[])]
  parsed.call.Args=[trusted.Args[0],...parsed.call.Args.slice(1)]
  return syntax.NewPrinter().Print(parsed.tree)
}
// Output shaping around one controller call (`2>&1`, `2>/dev/null`, `| head -30`) changes only what is shown, never
// what runs. It is dropped instead of refusing the call: the receipt comes back whole, which is what it was for.
const shapingOps = new WeakMap()
function shaping(syntax) {
  if (shapingOps.has(syntax)) return shapingOps.get(syntax)
  const ops = { pipes: new Set(), dups: new Set(), out: new Set() }
  const parse = text => syntax.NewParser(syntax.Variant(syntax.LangBash)).Parse(text, 'shaping.sh')
  for (const text of ['a | b', 'a |& b']) ops.pipes.add(parse(text).Stmts[0].Cmd.Op)
  ops.and = parse('a && b').Stmts[0].Cmd.Op
  for (const text of ['a 2>&1', 'a >&2']) ops.dups.add(parse(text).Stmts[0].Redirs[0].Op)
  for (const text of ['a > /dev/null', 'a &> /dev/null', 'a >> /dev/null']) ops.out.add(parse(text).Stmts[0].Redirs[0].Op)
  shapingOps.set(syntax, ops)
  return ops
}
// Read-only text filters: none of these can write a file or run another program from these arguments.
const FILTERS = new Set(['head', 'tail', 'cat', 'grep', 'egrep', 'fgrep', 'jq', 'wc', 'cut', 'tr', 'column', 'nl'])
function harmlessRedirects(stmt, syntax, ops) {
  return (stmt.Redirs ?? []).every(r => ops.dups.has(r.Op) || (ops.out.has(r.Op) && literal(syntax, r.Word) === '/dev/null'))
}
// Read-only controller calls chained around ONE change (`opencode-files status && opencode-files new x`, or with
// `;`): the change runs alone, as a change must, and the reads are left out; they only show state the change's
// receipt reports too. Agents wrote `status && new` again and again and were told nothing ran (2026-11-09). Two
// changes, `||`, or any other command in the chain still refuse. Returns undefined for a single statement.
const READS = new Set(['status', 'inspect', 'history', 'provenance', 'doctor', 'graph'])
function changeInChain(tree, syntax, home, cli, ops) {
  const leaves = []
  const flatten = stmt => {
    if (syntax.NodeType(stmt.Cmd) === 'BinaryCmd' && stmt.Cmd.Op === ops.and && !stmt.Background && !stmt.Redirs?.length) {
      flatten(stmt.Cmd.X)
      flatten(stmt.Cmd.Y)
      return
    }
    leaves.push(stmt)
  }
  for (const stmt of tree.Stmts ?? []) flatten(stmt)
  if (leaves.length < 2) return undefined
  let change = null
  for (const stmt of leaves) {
    const words = syntax.NodeType(stmt.Cmd) === 'CallExpr' ? (stmt.Cmd.Args ?? []).map(n => literal(syntax, n)) : []
    const verb = words.slice(1).find(w => w !== undefined && !w.startsWith('-'))
    if (controllerName(words[0], cli) && READS.has(verb) && !stmt.Background && harmlessRedirects(stmt, syntax, ops)) continue
    tree.Stmts = [stmt]
    const text = syntax.NewPrinter().Print(tree).trim()
    const bare = controllerCommand(text, syntax, home, cli) ? text : normalizeControllerCommand(text, syntax, home, cli)
    if (!bare || change) return null
    change = bare
  }
  return change
}

export function normalizeControllerCommand(command, syntax, home, cli) {
  if (controllerCommand(command, syntax, home, cli)) return null
  let tree
  try { tree = syntax.NewParser(syntax.Variant(syntax.LangBash)).Parse(command, 'controller-normalize.sh') } catch { return null }
  const ops = shaping(syntax)
  const chained = changeInChain(tree, syntax, home, cli, ops)
  if (chained !== undefined) return chained
  if (tree.Stmts?.length !== 1 || tree.Stmts[0].Background || !harmlessRedirects(tree.Stmts[0], syntax, ops)) return null
  let stmt = tree.Stmts[0]
  // Walk a pipeline down its left side; every stage after the first must be a plain read-only filter.
  while (syntax.NodeType(stmt.Cmd) === 'BinaryCmd') {
    const pipe = stmt.Cmd
    if (!ops.pipes.has(pipe.Op)) return null
    const filter = pipe.Y
    const words = (filter.Cmd?.Args ?? []).map(n => literal(syntax, n))
    if (syntax.NodeType(filter.Cmd) !== 'CallExpr' || filter.Cmd.Assigns?.length || filter.Background || !harmlessRedirects(filter, syntax, ops)
        || !FILTERS.has(words[0]) || words.some(w => w === undefined)) return null
    stmt = pipe.X
  }
  if (syntax.NodeType(stmt.Cmd) !== 'CallExpr' || stmt.Background || !harmlessRedirects(stmt, syntax, ops)) return null
  stmt.Redirs = []
  tree.Stmts = [stmt]
  const bare = syntax.NewPrinter().Print(tree).trim()
  return controllerCommand(bare, syntax, home, cli) ? bare : null
}

/**
 * Which workspace store a native write/edit/patch lands in, or undefined: those writes run through the controller,
 * which records them. Raw shell writes are decided by shellRefusal.
 */
export function managedTarget(target,root) {
  const rel=path.relative(root,target).split(path.sep)
  if(STORES.includes(rel[0]))return rel[0]
  if(!target.startsWith(path.join(root,'work')+path.sep))return undefined
  let parent=path.dirname(target)
  while(parent.startsWith(path.join(root,'work')+path.sep)) {
    if(fs.existsSync(path.join(parent,'task.json')))return ['source','tmp','build'].includes(path.relative(parent,target).split(path.sep)[0])?undefined:'a work package\'s durable files'
    parent=path.dirname(parent)
  }
  return 'work'
}

// The folders of a work package whose files the ledger records (collect_package in control.py).
const RECORDED = ['ops', 'logs', 'evidence', 'backups', 'deliverables', 'plans']
const STORES = ['archive', 'quarantine', 'control', '.sessions', 'shelf', 'graph.json', 'catalog.json', '书架.html']

/**
 * Why a raw shell write must not run, as the whole refusal, or undefined. The work tree is there to keep files in
 * order and described for whoever continues, not to fence a session into one folder (2026-11-10: an agent copying
 * evidence into the project folder it was working in, inside another package, was sent to its own package):
 *  - ADDING files and folders is free in every work package. In a recorded folder of an active package they are
 *    adopted when it is finished or handed off; folders outside the recorded ones are not the ledger's at all.
 *  - what is ALREADY there in a package that is not the session's keeps its history: removing, moving or
 *    overwriting it goes through write/edit or opencode-files, or the session takes the package over (continue).
 *  - a closed package records nothing new by itself, so its recorded folders take files through continue/register.
 *  - a new entry directly in work/ would have no description; opencode-files new makes one that has.
 * `own`: the directories of the session's active packages; anything goes there, as before.
 */
export function shellRefusal(target, alter, root, own = []) {
  const refused = text => 'Refused, nothing ran: ' + target + ' ' + text
  const rel = path.relative(root, target).split(path.sep)
  if (STORES.includes(rel[0])) return refused('is in ' + rel[0] + ', which the workspace ledger owns; it changes only through opencode-files.')
  const work = path.join(root, 'work')
  if (!target.startsWith(work + path.sep)) return undefined
  if (own.some(dir => target === dir || target.startsWith(dir + path.sep))) return undefined
  let pkg
  for (let dir = target; dir.startsWith(work + path.sep) && !pkg; dir = path.dirname(dir)) if (fs.existsSync(path.join(dir, 'task.json'))) pkg = dir
  const mine = own.length ? own[0] : '$OPENCODE_WORK'
  if (!pkg) {
    const slug = rel[1].toLowerCase().replace(/^\d{4}-\d{2}-\d{2}-/, '').replace(/[^a-z0-9-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40) || 'task'
    return refused('is not inside a work package, so nothing would describe it for whoever continues. Use yours (' + mine + '), add to an existing package, or create one: opencode-files new ' + slug)
  }
  const top = path.relative(pkg, target).split(path.sep)[0]
  if (['source', 'tmp', 'build'].includes(top)) return undefined
  const rest = path.relative(pkg, target)
  if (['task.json', 'handoff.json', 'HANDOFF.md', 'handoff-context.json'].includes(rest)) return refused('is a generated view of that work package; opencode-files writes it (finish, handoff, continue).')
  const takeOver = 'take the package over: opencode-files continue ' + pkg
  const found = fs.lstatSync(target, { throwIfNoEntry: false })
  if (alter && found) return refused('is already in another work package. Adding files and folders there is free; ' + (RECORDED.includes(top)
    ? 'what exists is removed, moved or changed through opencode-files (move/archive by artifact ID) so its history stays, or after you '
    : 'removing, moving or changing what exists is for whoever holds the package: ') + takeOver)
  if (!alter && found && !found.isDirectory()) return refused('already exists in another work package. Change it with write/edit (the change is recorded), put a new file beside it, or ' + takeOver)
  let state
  try { state = JSON.parse(fs.readFileSync(path.join(pkg, 'task.json'), 'utf8')).state } catch {}
  if (!alter && RECORDED.includes(top) && state && state !== 'active')
    return refused('would be added to a closed work package (' + state + '), where nothing records it. Continue the package first: opencode-files continue ' + pkg + ' (it becomes your $OPENCODE_WORK), or record one file: opencode-files register <destination> --from <file>')
  return undefined
}

// Reject recognizable nested controller mutations before the shell starts. This
// does not expand the controller exception: opaque scripts keep the OS sandbox.
export function assertControllerShape(command, syntax, home, cli) {
  if (controllerCommand(command, syntax, home, cli)) return
  let tree
  try { tree = syntax.NewParser(syntax.Variant(syntax.LangBash)).Parse(command, 'controller-shape.sh') } catch { return }
  let mutation = false
  let call = null
  const shape = new Set()
  const verbs = new Set(['new','continue','register','move','archive','restore','quarantine','finish','handoff','native-prepare','native-finish','repair'])
  if ((tree.Stmts ?? []).length > 1) shape.add('appended commands')
  syntax.Walk(tree, node => {
    if (!node) return false
    const type = syntax.NodeType(node)
    if (type === 'ForClause' || type === 'WhileClause') shape.add('a loop')
    if (type === 'IfClause' || type === 'CaseClause') shape.add('a condition')
    if (type === 'BinaryCmd') shape.add('a pipeline or && chain')
    if (type === 'Subshell' || type === 'CmdSubst' || type === 'ProcSubst') shape.add('a subshell')
    if (type !== 'CallExpr') return true
    const words = (node.Args ?? []).map(n => literal(syntax,n))
    if (words[0] === 'cd') shape.add('a cd')
    if (controllerName(words[0],cli) && words.some(word => verbs.has(word)) && !words.includes('--help') && !words.includes('-h')) {
      mutation = true
      if (!call && words.every(w => w !== undefined)) call = words
    }
    return true
  })
  if (!mutation) return
  // Name what this command has, so a retry fixes that and not something else (a heredoc once read as the "pipeline"),
  // and hand back the one call to run instead.
  const found = shape.size ? [...shape].join(', ') : 'a relative path or an argument the controller does not take'
  const quote = w => /^[\w@%+=:,./~-]+$/.test(w) ? w : "'" + w.replaceAll("'", "'\\''") + "'"
  const next = call && !shape.has('a loop') ? ` Run it alone: ${call.map(quote).join(' ')}` + (call.slice(2).some(w => w && !w.startsWith('-') && !path.isAbsolute(w) && !w.startsWith('~') && w.includes('/')) ? ' (with absolute paths).' : '.')
    : ' Run one opencode-files call per shell call, with absolute paths.'
  throw new Error(`FILES_CONTROLLER_SHAPE: nothing ran — opencode-files changes must be the whole command (found: ${found}).${next} Its receipt is the result; check it before the next change.`)
}
