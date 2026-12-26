// OpenCode capability kernel: lets the agent see what it can do, create what it lacks, test it in a sandbox, switch
// it on without restarting OpenCode, and fall back when it misbehaves.
//
// The registry, builds, sandboxed tests and records live in capctl (capkit/capctl.py); this plugin does the parts
// that need the running host: one MCP registration that publishes every active capability as a server, the
// transactional swap (drain → replace → verify connected with exactly the expected tools → commit, else revert), live
// introspection, and a per-capability circuit breaker fed by tool results.
//
// Two registries: the account's (first-party capabilities and those the user shared with every project) and the open
// project's own (<root>/projects/<key>), where whatever an agent creates goes. A session sees its project's and the
// account's, never another project's.
//
// options: { root, capctl, python, defaultRoots: [...], readRoots: [...], breaker: {failures, windowMs}, verifyTimeoutMs,
//            disclosure: 'progressive' | 'always', intent: { <capability id>: <regular expression source> } }
import { execFile, spawn, spawnSync } from 'node:child_process'

// What the user is asked to allow is typed (review 41b, finding 8): tier.asks, [{ kind, names: [exact names] }], as capctl writes it (ask, shown_ask).
// It goes as it is into the question and the approval record, and two of them are the same when each kind names the same set: names are compared as
// arrays of names, in any order, and never taken back out of a display string (the one folder "/work/b,/work/a" is not /work/a and /work/b).
const askKey = (x) => (x && typeof x.kind === 'string' && Array.isArray(x.names) && x.names.every((n) => typeof n === 'string')
  ? JSON.stringify([x.kind, [...new Set(x.names)].sort()]) : null)
export const sameAsks = (a, b) => {
  if (!Array.isArray(a) || !Array.isArray(b)) return false
  const [ka, kb] = [a.map(askKey), b.map(askKey)]
  return !ka.includes(null) && !kb.includes(null) && JSON.stringify([...new Set(ka)].sort()) === JSON.stringify([...new Set(kb)].sort())
}
import { createHash, randomBytes } from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { COVERED, DIRECT, namespace, rank, serverStanding, standing, verdict, words } from './discovery.js'

const HERE = path.dirname(fileURLToPath(import.meta.url))
// The admission protocol this host keeps (capkit/hosts.py PROTOCOL; review 42b, finding 8). Every host holds its host lock for its life, and runs
// each call of a capability on the version the record serves, under that capability's serving lease (below, "one serving authority"). What
// `capctl admission` takes for a host of this kernel is not this line (review 44b, finding 5: a file cut off after it says it too) but this
// folder's files byte for byte as capkit/host.json seals them: after ANY change of index.js, discovery.js or package.json, run
// `python3 capkit/hosts.py --seal` (test_hosts checks it), or no configuration that loads this plugin establishes or keeps an admission.
export const HOST_PROTOCOL = 1
// Fallback for servers that do not say whose fault a refusal is (capkit puts it in structuredContent.error.fault)
const CALLER_CODES = /^(INVALID_ARGUMENT|NO_AUDIO|NO_VIDEO|ARG_MISSING|PARAM_KEYFRAMES|PATH_|FILE_NOT_FOUND|DOC_|LAYER_|TRACK_|CLIP_|NO_CLIP_AT|OVERLAP|RANGE_INVALID|EFFECT_|COMPOSITION_|HUMAN_IN_CONTROL|GUI_UNSAVED|NOT_GUI|EXT|KIND_INVALID|PARAM_|SPLIT_EDGE|NOTHING_TO_DO|UNKNOWN_TOOL|CANCELLED)/

// A capability's tools are left out of a session's request until the session asks for the capability. Each one has
// 20 to 30 tool definitions, sent in full in every request of every session (2026-11-10: gimp 8,942 tokens, kdenlive
// 9,030, media-compare 3,158), and most sessions edit neither images nor video. A capability without a pattern here
// or in options.intent is always offered.
export const INTENT = {
  gimp: /\bgimp\b|\.xcf\b|photoshop|(edit|retouch|touch up|crop|resize|annotate)\w* (\w+ ){0,3}(image|photo|picture|screenshot|poster|diagram)|image[- ]edit|修图|改图|p图|抠图|图层|图像编辑|图片编辑|编辑图片|编辑图像|裁剪图|海报|加水印|\b(paint(ing|ed)?|sketch(ing)?|brush ?strokes?|watercolou?r|ink wash)\b|(draw|illustrat)\w* (\w+ ){0,3}(by hand|portrait|landscape|scene|picture)|手绘|手画|作画|画画|绘画|画(一|几)?(幅|副|张)|一笔一|笔触|画笔|用笔|水墨|山水|水彩|油画|素描|速写|国画|工笔|写意|临摹|插画/i,
  kdenlive: /kdenlive|\bmlt\b|(edit|cut|trim|splice)\w* (\w+ ){0,3}(video|footage|clip)|video[- ]edit|剪辑|剪视频|视频编辑|编辑视频|加字幕|转场|时间线/i,
  'media-compare': /media-compare|compar\w* (\w+ ){0,3}(images?|pictures?|photos?|videos?|audio|recordings?|renders?)|\b(ssim|psnr)\b|(对比|比较|比对).{0,6}(图片|图像|照片|视频|音频|画面)/i,
}
// What the host writes into a user turn is not the person asking (its environment note names tools in every session).
const HOST_TEXT = /<system-reminder>[\s\S]*?<\/system-reminder>/g
const INTENT_LOOKBACK = 3

/** Whose fault a failed call is, as the server stated it: 'caller', 'state', 'capability', or undefined. */
export function faultOf(e) {
  const error = e?.error?.metadata?.mcp?.returned?.structured?.error  // where Core puts an MCP error result (tool/mcp.ts)
  const fault = error && typeof error === 'object' ? error.fault : undefined
  return ['caller', 'state', 'capability'].includes(fault) ? fault : undefined
}

/** Whether one of the person's last few turns asks for something `pattern` describes. */
export function asksFor(messages, pattern) {
  let seen = 0
  for (let i = (messages?.length ?? 0) - 1; i >= 0 && seen < INTENT_LOOKBACK; i--) {
    const m = messages[i]
    if (m?.role !== 'user') continue
    const texts = (m.content || []).filter((part) => part?.type === 'text').map((part) => (part.text || '').replace(HOST_TEXT, ''))
    if (!texts.some((text) => text.trim())) continue
    seen++
    if (texts.some((text) => pattern.test(text))) return true
  }
  return false
}

function jsonSafe(v) {
  try { return JSON.parse(JSON.stringify(v ?? {})) } catch { return {} }
}

/**
 * Tools the answer leads to that this session may not have been sent yet. Core offers those it only left out until needed from the next step and says so; it
 * ignores the rest. The model need not call what it was not given (an engine that allows only declared names makes that impossible).
 */
const offering = (answer, tools) => (tools.length ? { ...answer, metadata: { ...answer.metadata, offer_tools: tools } } : answer)
const FAMILY = ['capability_create', 'capability_build_test', 'capability_activate', 'capability_control', 'capability_record', 'capability_escalate']
/** The capabilities with a source to work on that a need calls by their name: it is about them, not about a tool that is missing. */
const called = (query, caps) => caps.filter((c) => c.draft && ` ${String(query).toLowerCase().replace(/[^a-z0-9-]+/g, ' ')} `.includes(` ${c.id} `))
/** How a changed source becomes the version in use. A fresh session was told of a gap instead, and went looking in the registry's files (2026-12-14). */
const renewing = (c) => `To change ${c.id}, or to bring a changed source of it in: the source is ${c.draft}. Edit it there; capability_build_test {"id": "${c.id}"} makes and tests a version of it as it is now, capability_activate with that version puts it in use.`

function leadsTo(input, caps, found, tools) {
  const asked = [input.id, input.query].filter(Boolean).join(' ')
  const named = FAMILY.filter((t) => asked.includes(t))
  if (named.length) return named
  if (found && found.verdict !== 'covered') return [called(input.query, caps).length ? 'capability_build_test' : 'capability_create']
  if (input.id && caps.some((c) => c.id === input.id)) return ['capability_build_test']
  return (found?.matches || []).filter((m) => m.cover >= COVERED && m.state === 'load_first' && tools.some((t) => t.id === m.name)).map((m) => m.name).slice(0, 3)
}

function result(structured, text) {
  return { output: jsonSafe(structured), content: [{ type: 'text', text }], metadata: { capability_kernel: true, ok: structured?.ok !== false } }
}

/**
 * The project a folder belongs to, as its registry's key: Core's project id where there is one (every worktree of a
 * repository is the same project, as for its saved permissions), else the folder itself.
 */
export function projectOf(location) {
  if (!location?.directory) return undefined
  const known = location.project?.id && location.project.id !== 'global'
  const directory = known ? location.project.directory || location.directory : location.directory
  return { key: createHash('sha256').update(known ? `project:${location.project.id}` : `directory:${directory}`).digest('hex').slice(0, 24), id: known ? location.project.id : undefined, directory }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

export default {
  id: 'opencode-capability-kernel',
  async setup(ctx) {
    const o = ctx.options ?? {}
    // Every program this host starts for the kernel is started by its absolute path (2026-12-15, review 41b, finding 2): a name would be looked
    // up on the host's search path, which may lead into a folder agents write. A `python` option that is no absolute path is not used.
    if (o.python && !path.isAbsolute(o.python)) console.error(`[capability-kernel] python ${JSON.stringify(o.python)} is no absolute path: /usr/bin/python3 is used`)
    const python = o.python && path.isAbsolute(o.python) ? o.python : '/usr/bin/python3'
    const capctl = o.capctl || path.join(HERE, '..', 'capkit', 'capctl.py')
    // readRoots: more folders capabilities may take inputs from, on top of capctl's list of the other tools' output folders
    const accountRoot = o.root || process.env.OPENCODE_CAP_ROOT || path.join(process.env.HOME || '', '.local/share/opencode-capabilities')
    const project = projectOf(ctx.location)
    const projectRoot = project && path.join(accountRoot, 'projects', project.key)
    // The host protects the store (what is in it is started later, outside its agents' fence). A draft is only ever run in
    // the sandbox, so drafts live beside the store, where an agent writes them like any file.
    const draftsOf = (root) => path.join(`${accountRoot}-drafts`, path.relative(accountRoot, root))
    // THE environment of every python program this host starts (capctl, the check of what a version uses): named here, never the host's own
    // passed on, and the python isolated (-I: no PYTHONPATH, PYTHONHOME, PYTHONSTARTUP, user site or script folder), so that nothing on a path the
    // host's environment names runs before the kernel's code (review 40b, finding 1). What capctl reads of it is data: where programs are found
    // (PATH), where the person's own python packages are (PYTHONUSERBASE), the user manager (XDG_RUNTIME_DIR, DBUS_SESSION_BUS_ADDRESS), and the
    // kernel's own settings (OPENCODE_CAP_*).
    const HELPER_ENV = ['PATH', 'HOME', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ', 'TMPDIR', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_CACHE_HOME', 'PYTHONUSERBASE']
    const env = { ...Object.fromEntries(Object.entries(process.env).filter(([k]) => HELPER_ENV.includes(k) || k.startsWith('OPENCODE_CAP_'))),
      ...(o.root ? { OPENCODE_CAP_ROOT: o.root } : {}), ...(Array.isArray(o.readRoots) ? { OPENCODE_CAP_EXTRA_READ_ROOTS: JSON.stringify(o.readRoots) } : {}) }
    /** A python program of the kernel's, started as every one is: the isolated python, the environment above and `more`. */
    const helper = (script, args, more, options, done) => execFile(python, ['-I', '-B', script, ...args], { ...options, env: { ...env, ...more } }, done)
    const breakerLimit = o.breaker?.failures ?? 3
    const verifyTimeoutMs = o.verifyTimeoutMs ?? 60000
    const disposables = []
    const inflight = new Map() // server -> count
    const consecutive = new Map() // capability -> consecutive capability failures
    const tripped = new Map() // capability -> note for the next result
    const lastAutoRollback = new Map() // capability -> time of the breaker's last rollback
    const tripping = new Set() // capabilities whose breaker is acting now (parallel failures must trip it once)
    const callVersion = new Map() // tool call id -> capability version that served it
    const switching = new Set() // capabilities this host is switching now (an activation's trial, a removal): no ordinary call reaches them meanwhile
    const leases = new Map() // tool call -> its serving lease (the descriptor of <root>/kernel/serving/<id>.lock, held shared)
    const gated = new Set() // tool calls that passed the gate (and are counted in flight) until their execute.after
    const loadedTools = new Map() // capability id -> the tools of the version the host's server list was last built with
    let desired = {} // capability id -> { version, config, expected_tools, scope }
    const applied = new Map() // capability id -> the version the host's server list was last built with
    const blocked = new Map() // capability id -> why the host's server list could not take it
    const doubtful = new Map() // capability id -> an activation nobody could confirm, to be settled
    const settled = [] // what settling did, for the next inspect to say
    let seen = null // the registries' files as last loaded (null: not read since they may have changed)
    // THE EFFECTIVE CONFIGURATION the admission rests on (review 43b, finding 4): what capctl `desired` read to decide it (admission_watch: the
    // governed configuration files, the plugin directory, entry and capctl each loads), with each file's identity as capctl found it BEFORE it read
    // it. The record's files are not all it is decided from: an entry removed or replaced in a configuration changes no registry file, and what
    // was admitted at load must not stay admitted for it. So a host whose look at these files differs from what capctl saw asks again (follow)
    // before its next call (the gate) and by itself (the watcher): a stat of each, no program started.
    // What is watched is what each answer LOOKED AT for itself (capctl admission_answer: the entry, index, host files and kernel folder resolved for
    // that answer, never the establishment's; review 44b, finding 6). Two answers that saw one file differently were decided from different states
    // of it: that file is kept as never matching, and the next call asks again.
    let watched = '' // "<file>=<identity>|..." as capctl saw them for the answers last loaded
    let watchedFiles = []
    // capkit/hosts.py identity(): device, inode, size, mtime and ctime (a write in place changes ctime whatever mtime is set back to)
    const identityOf = (file) => { try { const f = fs.statSync(file, { bigint: true }); return `${f.dev}:${f.ino}:${f.size}:${f.mtimeNs}:${f.ctimeNs}` } catch { return '-' } }
    const watchNow = () => watchedFiles.map((file) => `${file}=${identityOf(file)}`).join('|')
    /** What this host loaded is still what the record and the configuration say: their files are as they were when they were read. */
    const fresh = () => seen !== null && stamp() === seen && watchNow() === watched
    let looked = 0 // when they were last asked about: an older host that starts changes no file, so they are asked again after RECHECK_MS
    const RECHECK_MS = o.recheckMs ?? 60000
    const toldDrift = new Map() // scope -> what was said of the older kernel's registry (said once)
    const legacyLine = (x) => x.gone_there ? `${x.id} is no longer there (it was ${x.was_there?.active ?? 'no version'}, ${x.was_there?.state}); here it stays ${x.here?.active ?? 'no version'} (${x.here?.state}): a deletion there deletes nothing here`
      : x.only_there ? `${x.id} is only there (${x.there?.active ?? 'no version'}, ${x.there?.state}; \`${x.import}\` takes it in)`
      : `${x.id} is ${x.there?.active ?? 'no version'} (${x.there?.state}) there and ${x.here?.active ?? 'no version'} (${x.here?.state}) here${x.versions_only_there?.length ? `, versions only there: ${x.versions_only_there.join(', ')}` : ''} (\`${x.import}\` takes it as it is there)`
    const disclosure = o.disclosure || 'progressive'
    const asked = new Map() // session -> capabilities whose tools it has asked for
    const ask = (sessionID, id) => { if (sessionID) (asked.get(sessionID) ?? asked.set(sessionID, new Set()).get(sessionID)).add(id) }
    // a tool named in a turn asks for its capability too (a delegated task that says "use gimp_image_open")
    const intentOf = (id) => {
      const source = o.intent?.[id] ?? INTENT[id]?.source
      return source ? new RegExp(`${source}|\\b${id.replace(/[^a-zA-Z0-9]/g, '.')}_[a-z]`, 'i') : undefined
    }
    let serializer = Promise.resolve()
    // This process runs this kernel, and says so for as long as it lives: a shared flock on <account root>/kernel/hosts/<pid>.lock, through a
    // descriptor it keeps open (capkit/hosts.py). The system lets go of it when the process ends, however it ends; a process without one that
    // serves from this root is an older host, and while one runs nothing of what is served changes (2026-12-15, review 40b, finding 8).
    // This load of the plugin says so too, by <pid>.<token>.lock: an activation it begins is its own (capctl "one activation protocol"), and is
    // ended as nobody's once it is unloaded, also where the process goes on and loads the plugin again (review 41b, finding 5).
    const token = randomBytes(8).toString('hex')
    const holdLock = (name) => {
      try {
        const dir = path.join(accountRoot, 'kernel', 'hosts')
        fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
        const stat = fs.readFileSync('/proc/self/stat', 'utf8')
        const want = `${process.pid} ${stat.slice(stat.lastIndexOf(')') + 2).split(' ')[19]}\n`
        const file = path.join(dir, name)
        const fd = fs.openSync(file, fs.constants.O_RDWR | fs.constants.O_CREAT | fs.constants.O_NOFOLLOW, 0o600) // not truncated: another load of this plugin may hold it
        if (fs.readFileSync(file, 'utf8') !== want) { fs.ftruncateSync(fd, 0); fs.writeSync(fd, want, 0) }
        // the lock is taken on this open file by a helper given it as its fd 3; it stays while this process keeps fd open
        const r = spawnSync(python, ['-I', '-B', '-c', 'import fcntl; fcntl.flock(3, fcntl.LOCK_SH | fcntl.LOCK_NB)'], { stdio: ['ignore', 'ignore', 'pipe', fd], timeout: 10000, env })  // started as every kernel python is (helper)
        if (r.status !== 0) console.error(`[capability-kernel] this host could not say it runs this kernel (${String(r.stderr || r.error || '').slice(-200)}); it is taken for an older one`)
        return { fd, file }
      } catch (e) { console.error(`[capability-kernel] this host could not say it runs this kernel: ${e?.message || e}; it is taken for an older one`); return undefined }
    }
    const hostLock = holdLock(`${process.pid}.lock`)
    const instanceLock = holdLock(`${process.pid}.${token}.lock`)

    const rootOf = (scope) => (scope === 'project' ? projectRoot : accountRoot)
    // What this kernel keeps lies in <root>/kernel (capctl: "the kernel's own state"): THE LEDGER is the record, kernel/state.json a checkpoint of
    // it that may be missing or lag (review 41b, finding 7: a project whose first entry was appended and whose checkpoint was not written was
    // overlooked, and its capability routed to the account's of the same id). A root is one of this host's by the presence of its ledger, its
    // checkpoint or an older kernel's registry; what it holds is what capctl reads of the ledger, checked whole (`caps`), never a file read here.
    const recordFiles = (root) => [path.join(root, 'kernel', 'events.jsonl'), path.join(root, 'kernel', 'state.json'), path.join(root, 'registry.json')]
    const hasRecord = (root) => Boolean(root) && recordFiles(root).some((file) => fs.existsSync(file))
    /** The capabilities of an older kernel's registry not taken over yet ("capabilities", with what 0.2.x kept beside it): for a look only. */
    const together = ({ caps, capabilities = {}, capabilities_closed: apart = {} }) => caps ?? ({ ...capabilities, ...Object.fromEntries(Object.entries(apart).map(([id, { shown, ...c }]) => {
      const there = capabilities[id]
      return [id, there ? { ...c, versions: { ...there.versions, ...c.versions }, ...Object.fromEntries(['active', 'state'].filter((k) => there[k] !== shown?.[k]).map((k) => [k, there[k]])) } : c]
    })) })
    const exists = (scope) => hasRecord(rootOf(scope))
    const scopes = () => ['account', ...(projectRoot ? ['project'] : [])].filter(exists)
    const stampOf = (root) => recordFiles(root).map((file) => { try { const f = fs.statSync(file, { bigint: true }); return `${f.ino}:${f.mtimeNs}:${f.size}` } catch { return '-' } }).join('|')
    const readOf = new Map() // scope -> { key, caps }: what capctl read of its ledger, while its files are as they were then
    const registered = (scope) => {
      const root = rootOf(scope)
      if (!hasRecord(root)) return {}
      const key = stampOf(root), was = readOf.get(scope)
      if (was?.key === key) return was.caps
      const r = spawnSync(python, ['-I', '-B', capctl, 'caps'], { env: { ...env, OPENCODE_CAP_ROOT: root, OPENCODE_CAP_DRAFTS: draftsOf(root) }, timeout: 120000, maxBuffer: 64 * 1024 * 1024 })
      let caps
      try { const said = JSON.parse(String(r.stdout).trim().split('\n').pop()); if (said.ok) caps = said.caps } catch {}
      if (caps === undefined && !fs.existsSync(path.join(root, 'kernel'))) { try { caps = together(JSON.parse(fs.readFileSync(path.join(root, 'registry.json'), 'utf8'))) } catch {} }
      readOf.set(scope, { key, caps: caps ?? {} })
      return caps ?? {}
    }
    // An id in both registries was shared (its project entry is disabled) or is an older one of the account's: the one that
    // is switched on answers for it, the project's first.
    const scopeOf = (id) => {
      const has = ['project', 'account'].filter((scope) => exists(scope) && registered(scope)[id])
      return has.find((scope) => registered(scope)[id].state === 'active') ?? has[0] ?? 'account'
    }
    // what a change of a record changes on disk: its ledger (the commit), its checkpoint, and the older kernel's registry (what legacy_drift tells)
    const stamp = () => scopes().map((scope) => stampOf(rootOf(scope))).join('|')

    // "/" and the home folder hold everybody's work: being opened there makes neither of them a project's to write, or to show to what it runs
    const folderOf = () => {
      try {
        const home = path.resolve(process.env.HOME || '/'), folder = fs.realpathSync(project.directory)
        return folder !== path.parse(folder).root && folder !== home && !home.startsWith(folder + path.sep) ? folder : undefined
      } catch { return undefined }
    }
    const run = (args, scope, timeout = 900000) => new Promise((resolve) => {
      const id = args[args.indexOf('--id') + 1]
      const at = scope ?? (args.includes('--id') ? scopeOf(id) : 'account')
      helper(capctl, args, { OPENCODE_CAP_ROOT: rootOf(at), OPENCODE_CAP_DRAFTS: draftsOf(rootOf(at)),
        // a capability of the account sees the project it is started for, and no other
        OPENCODE_CAP_VIEW: JSON.stringify(at === 'account' && folderOf() ? [folderOf()] : []) }, { timeout, maxBuffer: 32 * 1024 * 1024 }, (err, stdout, stderr) => {
        try { resolve(JSON.parse(String(stdout).trim().split('\n').pop())) } catch {
          resolve({ ok: false, error: { code: 'CAPCTL_FAILED', message: `${err?.message || ''} ${String(stderr).slice(-800)}`.trim() } })
        }
      })
    })
    // One registry change at a time (activation, rollback, quarantine): they replace servers.
    const exclusive = (fn) => { const p = serializer.then(fn, fn); serializer = p.catch(() => {}); return p }

    const sameStill = new Map() // record -> { path: stat } of what was read through and found to be the same bytes
    /**
     * What of a version's dependencies outside it is not what it was tested with: the same record and the same comparison as at its start
     * (closure.py), so that what it loads only now is covered too. What cannot be checked is not run.
     */
    const movedUnder = (s) => new Promise((resolve) => {
      if (!s?.record) return resolve([])
      helper(s.check, [s.record, JSON.stringify(sameStill.get(s.record) || {})], {}, { timeout: 60000, maxBuffer: 8 * 1024 * 1024 }, (err, stdout) => {
        try {
          const r = JSON.parse(String(stdout))
          if (Object.keys(r.same).length) sameStill.set(s.record, { ...sameStill.get(s.record), ...r.same })
          resolve(r.moved.map((p) => `${s.names?.[p] ?? p}${fs.existsSync(p) ? '' : ' (gone)'}`))
        } catch { resolve([`what it uses outside itself could not be checked (${one(err?.message, 120)}); something there`]) }
      })
    })
    const one = (x, n) => String(x ?? '').replace(/\s+/g, ' ').trim().slice(0, n)
    const secretNames = (p) => Array.isArray(p?.secrets) ? p.secrets : p?.secrets && typeof p.secrets === 'object' ? Object.keys(p.secrets) : []
    const when = (t) => (t ? new Date(t * 1000).toISOString().slice(0, 16).replace('T', ' ') + 'Z' : '—')
    /** Why an active version is not served, and what helps. */
    const held = (w) => (w.changed ? `${w.version} cannot run as it was tested: ${w.changed} (capability_build_test makes and tests a version with what is there now)`
      : `${w.version} needs the user's approval for ${(w.needs_approval_for || []).join(', ')} (capability_escalate asks them)`)
    const detail = (c) => {
      const out = [`  description: ${one(c.description, 300)}`]
      const p = c.permissions || {}
      out.push(`  permissions: profile ${p.profile || 'generated'}, roots ${(p.roots || []).join(', ') || '—'}${p.network ? ', network' : ''}${p.units ? ', units' : ''}${p.gui ? ', gui' : ''}${secretNames(p).length ? `, keyring entries of its own: ${secretNames(p).join(', ')}` : ''}`)
      if (c.quarantine_reason) out.push(`  quarantined: ${one(c.quarantine_reason, 400)}`)
      if (blocked.has(c.id)) out.push(`  NOT SERVED: ${blocked.get(c.id)}`)
      if (c.legacy) out.push(`  ${c.active}: ${one(c.legacy, 400)}`)
      out.push(`  origin: ${c.origin || '—'}${c.scope ? `, ${c.scope === 'project' ? 'this project only' : 'every project'}` : ''}${c.program ? `, runs ${one(c.program.join(' '), 200)}` : ''}${c.draft ? `; draft ${c.draft}` : ''}`)
      if (c.draft) out.push(`  ${renewing(c)}`)
      if (c.outside?.length) out.push(`  uses, kept as copies with its version: ${c.outside.map((x) => x.name).join(', ')}`)
      if (c.drift?.length) out.push(`  CHANGED since it was tested: ${c.drift.join(', ')}. ${c.active} does not run with it; capability_build_test makes and tests a version of it as it is now`)
      if (c.source_moved?.length) out.push(`  its source has changed since: ${c.source_moved.slice(0, 8).join(', ')}. ${c.active} goes on running the code it was tested with; capability_build_test makes a version of it as it is now`)
      if (c.tests?.length) out.push(`  smoke cases: ${c.tests.map((t) => one(t, 60)).join(', ')}`)
      if (c.approvals?.length) out.push(`  approvals: ${c.approvals.map((a) => `${a.version} ${(a.escalations || []).join(', ')} by ${a.approved_via || '—'}`).join('; ')}`)
      if (c.rollback_to) out.push(`  rollback goes to: ${c.rollback_to}`)
      if (c.withheld) out.push(`  NOT SERVED: ${held(c.withheld)}`)
      const vers = Object.entries(c.versions || {}).sort((a, b) => (b[1].built || 0) - (a[1].built || 0))
      out.push(`  versions (newest first, ${vers.length}):`)
      for (const [v, x] of vers.slice(0, 8)) out.push(`    ${v}${v === c.active ? ' [ACTIVE]' : ''} ${x.status}, built ${when(x.built)}${x.activated ? `, activated ${when(x.activated)}` : ''}`
        + `${x.test ? `, tests ${x.test.ok === false ? 'FAILED' : 'passed'}` : ''}${x.tripped ? `, TRIPPED ${when(x.tripped.at)}: ${one(x.tripped.reason, 160)}` : ''}${x.git ? `, git ${String(x.git).slice(0, 7)}` : ''}`)
      if (vers.length > 8) out.push(`    … ${vers.length - 8} older`)
      if (c.last_failures?.length) out.push(`  last failures:`, ...c.last_failures.map((f) => `    ${when(f.at)} ${f.version || ''} ${one(failureText(f), 220)}${f.counted === false ? ' (not counted: served by a replaced version)' : ''}`))
      if (c.fixes?.length) out.push(`  fixes:`, ...c.fixes.map((f) => `    ${when(f.at)} ${f.version || f.commit || ''}: ${one(f.text, 600)}${f.test ? ` | test: ${one(f.test, 200)}` : ''}`))
      if (c.lessons?.length) out.push(`  lessons:`, ...c.lessons.map((l) => `    ${when(l.at)}: ${one(l.text, 500)}`))
      return out
    }
    // build/test/activation failures carry a summary, tool-call failures a code and message
    const failureText = (f) => f?.summary || (f?.message && f?.code && String(f.message).startsWith(f.code) ? f.message : [f?.code, f?.message].filter(Boolean).join(': ')) || JSON.stringify(f ?? null)
    // `strict`: at start nothing runs yet, so an unreadable registry means nothing is served. Later it means nothing
    // changes: a capability must not vanish because a file could not be read for a moment.
    const loadDesired = async (strict = false) => {
      const before = stamp()
      const answers = await Promise.all((scopes().length ? scopes() : ['account']).map(async (scope) => [scope, await run(['desired'], scope)]))
      const next = {}
      for (const [scope, d] of answers) {
        // A capability that is not served leaves a line in the service log: on 2026-11-21 gimp was gone after a restart
        // and nothing said why.
        if (!d.ok) {
          // A record that is not what the kernel wrote (d.invalid: STATE_UNREADABLE, LEDGER_BROKEN) serves nothing, also what runs from it now: it
          // no longer says that is what is recorded (2026-12-15, review 40b, finding 12). Anything else (a busy lock, a capctl that did not answer)
          // changes nothing of what runs: what was recorded still is.
          const keep = !strict && !d.invalid
          console.error(`[capability-kernel] ${keep ? `the ${scope} registry could not be read, what runs stays` : `no ${scope === 'project' ? 'project ' : ''}capability is served`}: ${d.error?.code || 'CAPCTL_FAILED'}: ${one(d.error?.message, 300)}`)
          if (keep) for (const [id, s] of Object.entries(desired)) if (s.scope === scope) next[id] = s
          continue
        }
        for (const [id, w] of Object.entries(d.withheld || {}))
          console.error(`[capability-kernel] ${id} is not served: ${held(w)}`)
        // After a rollback to the older kernel and forward again: what it changed meanwhile is not served (this kernel's state wins), and is said once
        const drift = JSON.stringify(d.legacy_drift || [])
        if (d.legacy_drift?.length && toldDrift.get(scope) !== drift) {
          toldDrift.set(scope, drift)
          const line = `the older capability kernel's registry changed after this kernel took it over; this kernel's state is what is served: ${d.legacy_drift.map(legacyLine).join('; ')}`
          console.error(`[capability-kernel] ${line}`)
          settled.push(line)
        }
        for (const [id, s] of Object.entries(d.servers)) next[id] = { ...s, scope }
      }
      desired = next
      seen = answers.every(([, d]) => d.ok) ? before : null
      const saw = {}
      for (const [, d] of answers) for (const [file, id] of Object.entries((d.ok && d.admission_watch) || {}))
        saw[file] = saw[file] === undefined || saw[file] === id ? id : '?disagreeing' // never an identity: not fresh until asked again
      watchedFiles = Object.keys(saw).sort()
      watched = watchedFiles.map((file) => `${file}=${saw[file]}`).join('|')
      looked = Date.now()
      return { ok: answers.every(([, d]) => d.ok), invalid: answers.some(([, d]) => d.invalid) }
    }
    /** What a stop in the middle left open is closed before anything is served (capctl recover). */
    const recover = async () => {
      for (const scope of scopes()) {
        const r = await run(['recover', ...(scope === 'project' ? ['--account', accountRoot] : [])], scope)
        for (const s of r.settled || []) { settled.push(s); console.error(`[capability-kernel] ${s}`) }
        if (!r.ok) console.error(`[capability-kernel] the ${scope} registry could not be settled: ${one(`${r.error?.code}: ${r.error?.message}`, 300)}`)
      }
    }
    await recover()
    await loadDesired(true)
    const reg = async (fn) => { try { disposables.push(await fn()) } catch (e) { console.error(`[capability-kernel] ${e?.message || e}`) } }
    await reg(() => ctx.mcp.transform((editor) => {
      applied.clear()
      blocked.clear()
      const there = (editor.list?.() ?? []).map(([name]) => String(name))
      for (const [id, s] of Object.entries(desired)) {
        // The configuration's servers are in the list before this runs. A name in use stays its owner's: replacing the
        // server would take its tools away, and a second one in its namespace makes Core drop both.
        const owner = there.find((name) => namespace(name) === namespace(id))
        if (owner !== undefined) { blocked.set(id, `another MCP server named ${JSON.stringify(owner)} already has this name`); continue }
        editor.set(id, s.config)
        applied.set(id, s.version)
      }
      loadedTools.clear()
      for (const id of applied.keys()) loadedTools.set(id, desired[id]?.expected_tools ?? [])
    }))

    const mcpStatus = async (name) => {
      try {
        const l = await ctx.mcp.list()
        return (l?.data || []).find((s) => s.name === name)?.status ?? null
      } catch (e) { return { status: 'unknown', error: String(e?.message || e) } }
    }
    const registeredTools = async () => { try { return [...await ctx.tool.list()] } catch { return [] } }
    const servers = async () => { try { return (await ctx.mcp.list())?.data || [] } catch { return [] } }
    /** The server a registered tool comes from; undefined for a tool of Core or of a plugin. */
    const serverOf = (tool, list) => {
      const space = tool.options?.namespace
      return space === undefined ? undefined : list.find((s) => namespace(s.name) === space)?.name
    }
    const served = (id) => Boolean(desired[id]) && applied.has(id)
    const ownTools = (id, tools, list) => tools.filter((t) => serverOf(t, list) === id).map((t) => t.id).sort()
    /** Who owns every server and tool name the host has now, as seen from capability `id`. */
    const owners = async (id) => {
      const [tools, list] = [await registeredTools(), await servers()]
      const of = (name) => (name === undefined ? 'OpenCode or a plugin' : name === id && served(id) ? 'self' : served(name) ? `capability ${name}` : `server ${name}`)
      return { tools, list, names: {
        servers: list.map((s) => ({ name: s.name, owner: of(s.name) })), tools: tools.map((t) => ({ id: t.id, owner: of(serverOf(t, list)) })) } }
    }
    const verify = async (id, expected, others) => {
      const t0 = Date.now()
      const want = JSON.stringify([...expected].sort())
      let status = null, have = []
      while (Date.now() - t0 < verifyTimeoutMs) {
        status = await mcpStatus(id)
        if (blocked.has(id)) return { ok: false, status, tools: [], expected, reason: blocked.get(id), ms: Date.now() - t0 }
        if (status?.status === 'connected') {
          const [tools, list] = [await registeredTools(), await servers()]
          have = ownTools(id, tools, list)
          if (JSON.stringify(have) === want) {
            // Nobody else may have lost a tool to this: a name that met another's is dropped on both sides.
            const now = new Set(tools.map((t) => t.id))
            const up = new Set(list.filter((s) => s.status?.status === 'connected').map((s) => s.name))
            const lost = (others ?? []).filter((t) => !now.has(t.id) && (t.server === undefined || up.has(t.server))).map((t) => t.id)
            if (lost.length) return { ok: false, status, tools: have, expected, lost, ms: Date.now() - t0 }
            return { ok: true, status, tools: have, version: applied.get(id), ms: Date.now() - t0 }
          }
        }
        if (status?.status === 'failed') break
        await sleep(Math.min(400, verifyTimeoutMs / 10))
      }
      return { ok: false, status, tools: have, expected, ms: Date.now() - t0 }
    }
    const drain = async (id, ms = 60000) => {
      const t0 = Date.now()
      while ((inflight.get(id) || 0) > 0 && Date.now() - t0 < ms) await sleep(250)
      return (inflight.get(id) || 0) === 0
    }

    const reload = async () => { try { await ctx.mcp.reload(); return undefined } catch (e) { return String(e?.message || e) } }
    /** Reads what the two records say, a few times: what keeps an answer away once (a busy lock) is often gone. */
    const recorded = async (id, scope) => {
      let s
      for (let i = 0; i < 3; i++) {
        s = await run(['state', '--id', id], scope)
        if (s.ok && s.consistent) return s
        await sleep(100 * (i + 1))
      }
      return s
    }
    /** Which version runs, from the host and from both records, read now. */
    const finalState = async (id, scope) => {
      const [status, s] = [await mcpStatus(id), await recorded(id, scope)]
      const runtime = status?.status === 'connected' && applied.has(id) ? applied.get(id) : null
      return s.ok ? { runtime, registry: s.active, ledger: s.ledger_active, consistent: s.consistent && runtime === (s.state === 'active' ? s.active : null) }
        : { runtime, registry: 'unknown', ledger: 'unknown', consistent: false }
    }

    // Prepared → Validated → Staged (capctl test, already done) → Pending (durable) → Trial served here → Health verified → Verified (durable) → Served.
    // ONE ACTIVATION PROTOCOL, shared with the ledger and every other host (capctl "one activation protocol"; review 41b, findings 5 and 11):
    // - the transition is appended as PENDING, naming this load of the plugin (its token) and the version served before, before anything serves it;
    //   the record goes on serving that previous version, so does every other host, and so does this one wherever it is not sure of more;
    // - only this host serves the new version, as a trial; once it came up healthy, `verified` makes it what the record serves (admitted again);
    // - did it not come up, it is taken out of this host first, the transition ended (restore --failed: a restart of the version served keeps its
    //   record), and the previous version served again; a record that cannot be written or read now changes nothing of that: the record still
    //   serves the previous version, so does this host, and the transition is ended at the next look (settle), or by any host once this one is gone.
    // `resume`: the version is also what ends a disabled or quarantined state, when it is verified.
    const activate = (id, version, why = 'activate', options = {}) => exclusive(async () => {
      // its trial is this host's alone, and nobody's call reaches it: calls of it wait at the gate until the record serves one version again
      switching.add(id)
      try { return await activating(id, version, why, options) } finally { switching.delete(id) }
    })
    const activating = async (id, version, why, { at, resume } = {}) => {
      const steps = []
      await settle(id)
      const scope = at ?? scopeOf(id)
      const { tools: before, list, names } = await owners(id)
      const others = before.map((t) => ({ id: t.id, server: serverOf(t, list) })).filter((t) => t.server !== id)
      const plan = await run(['plan', '--id', id, ...(version ? ['--version', version] : []), ...(resume ? ['--resume'] : []), '--existing', JSON.stringify(names)], scope)
      steps.push({ step: 'validated', ok: plan.ok, detail: plan.ok ? { version: plan.version, tier: plan.tier, scope, ...(plan.warning ? { warning: plan.warning } : {}) } : plan.error })
      if (!plan.ok) return { ok: false, id, steps, error: plan.error, next_action: plan.next_action }
      if (!(await drain(id))) {
        steps.push({ step: 'drain', ok: false })
        return { ok: false, id, steps, error: { code: 'BUSY', message: `${id} still has calls in flight; try again when they finish` } }
      }
      const previous = desired[id]
      const base = plan.base ?? { active: previous?.version ?? null, state: previous ? 'active' : 'built' }
      const c = await run(['commit', '--id', id, '--version', plan.version, '--expect', base.active ?? '-', ...(base.state ? ['--expect-state', base.state] : []),
        '--owner', String(process.pid), '--token', token, ...(resume ? ['--resume'] : []), '--evidence', JSON.stringify({ why })], scope)
      // The answer is not the record: a commit can be appended and its answer lost. What the record says decides.
      const s = await recorded(id, scope)
      const holds = s.ok && s.pending === plan.version && s.pending_token === token
      steps.push({ step: 'committed', ok: holds, pending: true, ...(holds && !c.ok ? { confirmed_by: 'readback' } : {}), ...(c.ok ? {} : { error: c.error }) })
      if (!holds) {
        const final = await finalState(id, scope)
        if (s.ok) {
          // not recorded: nothing changed, here or there; what ran goes on
          return { ok: false, id, scope, version: plan.version, steps, final, error: { code: 'COMMIT_FAILED', message: `${id} ${plan.version} could not be recorded: ${c.error?.code || ''} ${one(c.error?.message, 300)}`.trim() + `; ${previous ? `${previous.version} goes on running` : 'nothing runs'}`, ...(c.error?.code ? { cause: c.error.code } : {}) }, ...(c.next_action ? { next_action: c.next_action } : {}) }
        }
        // nobody can tell whether it was recorded: what ran goes on (were it recorded, it is pending, and the record serves what ran too); the next
        // look ends it if it was (settle)
        doubtful.set(id, { id, scope, version: plan.version, base, reason: `the commit of ${plan.version} could not be read back` })
        return { ok: false, id, scope, version: plan.version, steps, final, error: { code: 'STATE_UNKNOWN', message: `${id} ${plan.version}: whether it was recorded cannot be read (${one(s.error?.message || c.error?.message, 200)}); ${previous ? `${previous.version} goes on running` : 'nothing runs'}, as the record serves it. capability_inspect settles it` } }
      }
      desired = { ...desired, [id]: { version: plan.version, config: plan.config, expected_tools: plan.expected_tools, mcp: plan.mcp, record: plan.record, check: plan.check, names: plan.names, scope } }
      const broke = await reload()
      steps.push({ step: 'activated', ok: !broke, trial: true, previous: previous?.version ?? null, ...(broke ? { error: broke } : {}) })
      const v = broke ? { ok: false, status: await mcpStatus(id), error: broke } : await verify(id, plan.expected_tools, others)
      steps.push({ step: 'health_verified', ...v })
      let lost = v.lost?.length ? `it took away tools of others: ${v.lost.join(', ')}` : v.reason
      let y
      if (v.ok) {
        y = await run(['verified', '--id', id, '--version', plan.version, '--token', token], scope)
        const r = await recorded(id, scope)
        const done = r.ok && r.active === plan.version && r.state === 'active' && r.pending !== plan.version
        steps.push({ step: 'verified', ok: done, ...(done && !y.ok ? { confirmed_by: 'readback' } : {}), ...(y.ok ? {} : { error: y.error }) })
        if (done) {
          const final = await finalState(id, scope)
          steps.push({ step: 'read_back', ok: final.consistent, ...final })
          consecutive.set(id, 0)
          seen = null // the next call reads the record before it is made (the gate): what changed meanwhile, here or elsewhere, is in it
          if (final.consistent) return { ok: true, id, scope, version: plan.version, previous: previous?.version ?? null, steps, tools: v.tools, final }
          return { ok: false, id, scope, version: plan.version, steps, tools: v.tools, final, error: { code: 'NOT_CONFIRMED', message: `${id} ${plan.version} is recorded and came up, and reading it back now says otherwise (${JSON.stringify(final)})` } }
        }
        // came up, and the record does not serve it (refused: an older host, the admission; or not readable): the record serves the previous version
        lost = `it came up, and could not be recorded as served: ${y.error?.code || ''} ${one(y.error?.message || r.error?.message, 300)}`.trim()
      }
      // not served by the record: out of this host first, then the transition ended, then what the record serves
      const reason = v.ok ? lost : `not healthy after swap: ${lost || JSON.stringify(v).slice(0, 600)}`
      desired = { ...desired }
      delete desired[id]
      await reload()
      const known = await restore({ id, scope, version: plan.version, base, reason, failed: !v.ok })
      steps.push({ step: 'record_restored', ok: known })
      // Never verified, the transition leaves the record serving the previous version whether or not its end could be written: this host serves it
      // too. Verified and not read back (its answer lost, the record unreadable since), the record may serve either: this host serves neither until
      // it can read which (settle), rather than one the record may not serve.
      const held = !known && v.ok
      if (!known) doubtful.set(id, { id, scope, version: plan.version, base, reason, failed: !v.ok, held })
      if (previous && !held) desired = { ...desired, [id]: previous }
      const stuck = await reload()
      const back = held ? { ok: false, held: true } : previous ? await verify(id, previous.expected_tools) : { ok: !stuck && !(await mcpStatus(id)), removed: true }
      steps.push({ step: 'reverted', ...back, ...(stuck ? { error: stuck } : {}) })
      const final = await finalState(id, scope)
      seen = null
      const refusedMsg = v.ok ? `${id} ${plan.version} ${lost}` : `${id} ${plan.version} did not come up healthy${lost ? ` (${lost})` : ''}`
      const now = held ? `whether the record serves ${plan.version} or ${previous?.version ?? 'nothing'} cannot be read: this host serves no version of ${id} until it can (capability_inspect settles it)`
        : !back.ok ? (previous ? `the previous ${previous.version} did not come back either: ${id} is not running` : `${id} could not be removed`)
          : previous ? `previous ${previous.version} restored` : 'removed'
      const code = held ? 'STATE_UNKNOWN' : !back.ok ? 'RECOVERY_FAILED' : 'ACTIVATION_FAILED'
      const unsettled = known ? '' : `; the record still names the transition and is ended at the next look (capability_inspect settles it)`
      return { ok: false, id, scope, version: plan.version, steps, final, error: { code, message: `${code === 'ACTIVATION_FAILED' ? '' : 'ACTIVATION_FAILED: '}${refusedMsg}; ${now}${unsettled}`, ...(v.ok && y?.error?.code ? { cause: y.error.code } : {}) } }
    }

    /** The transition of `version` this host began is ended (the record serves what it served). False when that could not be confirmed. */
    const restore = async ({ id, scope, version, reason, failed }) => {
      const s = await recorded(id, scope)
      if (s.ok && s.pending !== version) return true
      const r = await run(['restore', '--id', id, '--version', version, '--token', token, '--reason', reason, ...(failed ? ['--failed'] : [])], scope)
      const after = r.ok ? r : await recorded(id, scope)
      // a change whose ledger entry cannot be appended is not made: then the record says what it said, and the next look settles it
      return Boolean(after.ok) && after.pending !== version
    }
    const settle = async (id) => {
      const d = doubtful.get(id)
      if (!d || !(await restore(d))) return
      doubtful.delete(id)
      seen = null // what is served follows the record again: the next look loads it
      settled.push(`${id}: the activation of ${d.version} that could not be confirmed is settled: the record serves what it served`)
    }
    /** Follow a registry changed by somebody else: every open folder has its own host, and all of them share these files. */
    const follow = () => exclusive(async () => {
      for (const id of [...doubtful.keys()]) await settle(id)
      if (doubtful.size) return
      // what another host began and did not finish (it is gone: its going changes no file of the record), or a sharing nobody is at: ended before
      // anything is loaded
      const open = scopes().some((scope) => Object.values(registered(scope)).some((c) => c.sharing || c.pending))
      if (!open && fresh() && Date.now() - looked < RECHECK_MS) return
      if (open) await recover()
      const shape = () => JSON.stringify(Object.entries(desired).map(([id, s]) => [id, s.version, s.scope]).sort())
      const was = shape()
      await loadDesired()
      if (shape() !== was || Object.entries(desired).some(([id, s]) => !blocked.has(id) && applied.get(id) !== s.version)) await reload()
    })

    const deactivate = (id, op, reason, at) => exclusive(async () => {
      switching.add(id)
      try {
        const r = await run(['control', '--id', id, '--op', op, ...(reason ? ['--reason', reason] : [])], at)
        if (!r.ok) return r
        await loadDesired()
        await reload()
        const st = await mcpStatus(id)
        return { ...r, live_status: st, tools_left: ownTools(id, await registeredTools(), await servers()) }
      } finally { switching.delete(id) }
    })

    // What opens the sandbox or crosses projects is a person's to allow. Core asks them; an OpenCode that cannot ask
    // refuses, because until 0.1.9 the tool's "ask" rule only hid it and the call approved itself.
    const confirm = async (host, input) => {
      if (typeof ctx.permission?.confirm !== 'function') return { allowed: false, reason: 'this OpenCode cannot put the question to the user; a maintainer records approvals with capctl' }
      try {
        return await ctx.permission.confirm({ sessionID: host.sessionID, agent: host.agent, messageID: host.messageID, callID: host.id, ...input }, { signal: host.signal })
      } catch (e) { return { allowed: false, reason: String(e?.message || e) } }
    }

    // By the exact names a capability serves: "media_x_look" may be another server's (media_x), whatever it starts with.
    const ownerOf = (tool) => Object.keys(desired).find((id) => !blocked.has(id) && (desired[id].expected_tools?.length ? desired[id].expected_tools.includes(tool) : tool.startsWith(`${id}_`)))

    /** Every capability this session can see: the project's own and the account's. */
    const inspectAll = async (id) => {
      const answers = []
      for (const scope of scopes().length ? scopes() : ['account']) {
        if (id && scopes().length && !registered(scope)[id]) continue
        answers.push([scope, await run(['inspect', ...(id ? ['--id', id] : [])], scope)])
      }
      const good = answers.filter(([, r]) => r.ok)
      return {
        capabilities: good.flatMap(([scope, r]) => r.capabilities.map((c) => ({ ...c, scope }))),
        ledger: good.find(([scope]) => scope === 'account')?.[1].ledger ?? good[0]?.[1].ledger,
        ...(projectRoot ? { project: { directory: project.directory, registry: projectRoot, ledger: good.find(([scope]) => scope === 'project')?.[1].ledger } } : {}),
        error: answers.find(([, r]) => !r.ok)?.[1].error,
      }
    }
    /** A capability that is registered and cannot be called now: what stands in the way. */
    const idle = (c) => {
      if (blocked.has(c.id)) return { state: 'restricted', why: blocked.get(c.id) }
      if (c.withheld) return { state: 'restricted', why: held(c.withheld) }
      if (c.state === 'disabled') return { state: 'restricted', why: 'it was turned off (capability_control enable turns it on)' }
      if (c.state === 'quarantined') return { state: 'restricted', why: `it was taken out after failures: ${one(c.quarantine_reason, 160)} (fix it, then capability_build_test and capability_activate)` }
      return { state: 'load_first', how: Object.values(c.versions).some((v) => v.status === 'tested') ? 'a tested version waits for capability_activate' : `it is a draft in ${c.draft}: finish it, then capability_build_test` }
    }
    const discover = (query, { tools, list, caps, host }) => {
      const own = new Set(TOOLS.map((t) => t.name))
      const held = (tool) => {
        const id = ownerOf(tool.id)
        return id && disclosure === 'progressive' && intentOf(id) && !asked.get(host?.sessionID)?.has(id) ? id : undefined
      }
      const entries = tools.filter((t) => !own.has(t.id)).map((t) => ({ name: t.id, description: t.description, server: serverOf(t, list), ...standing(t, host?.catalog, held(t)) }))
      for (const c of caps) if (!served(c.id)) entries.push({ name: c.id, capability: true, description: `${c.description || ''} ${c.tools.join(' ')}`, ...idle(c) })
      const away = list.flatMap((s) => { const at = serverStanding(s.status); return at ? [{ server: s.name, ...at }] : [] })
      const { asked: need, matches } = rank(query, entries)
      const covered = new Set(matches.flatMap((m) => m.words))
      return { verdict: verdict(matches, away), matches: matches.map((m) => ({ ...m, description: one(m.description, 160), cover: Math.round(m.cover * 100) / 100, score: Math.round(m.score * 100) / 100 })),
        unmatched_words: need.filter((w) => !covered.has(w)), unseen_servers: away }
    }
    // 2026-12-14: a connector that worked was listed as "last failure: unit tests failed", of the version before it.
    const failing = (c) => { const f = c.last_failures?.at(-1); return f && (!c.active || !f.version || f.version === c.active) ? f : undefined }
    // 2026-12-14: its tool just activated, a model meant seven times to call it and asked here about it instead, and each answer said as much as
    // the one before. What breaks such a circle is to be told that it is one, and which call to make.
    const looks = new Map() // session -> { about, times } of looks with no other call between them
    const circling = (host, names, state) => {
      const about = JSON.stringify([names.length ? ownerOf(names[0]) ?? names[0] : '', state]), was = looks.get(host?.sessionID)
      const times = was?.about === about ? was.times + 1 : 1
      if (looks.size > 500) looks.clear()
      looks.set(host?.sessionID, { about, times })
      if (times < 2 || !names.length) return []
      const name = names.length === 1 ? names[0] : '<tool>'
      return [`Nothing has changed since you looked a moment ago, and looking again will not change it (${times} times in a row now). Make the call itself: ${names.slice(0, 12).join(', ')}.`
        + ` If you meant to and this came out instead, make it from a program, which works as well: execute with code: return await tools[${JSON.stringify(name)}]({ … })`]
    }
    const STATE = { available: 'available', load_first: 'load first', restricted: 'restricted', not_connected: 'not connected', starting: 'starting' }
    const findings = (query, found, caps) => {
      const fits = found.matches.filter((m) => m.cover >= COVERED)
      const line = (m) => `  ${m.name} [${STATE[m.state]}] ${m.how ?? m.why} — ${m.description}`
      const lines = [`For "${one(query, 120)}":`, ...(fits.length ? fits : found.matches.slice(0, 3)).map(line)]
      if (!fits.length && found.matches.length) lines.push(`  These only share words with the need${found.unmatched_words.length ? ` (nothing mentions: ${found.unmatched_words.slice(0, 10).join(', ')})` : ''}; read their descriptions before relying on one.`)
      for (const s of found.unseen_servers) lines.push(`  server ${s.server} [${STATE[s.state]}] ${one(s.why, 200)}; its tools cannot be seen`)
      const about = called(query, caps)
      if (found.verdict !== 'covered' && about.length) lines.push(...about.map(renewing))
      else lines.push(found.verdict === 'covered' ? fits[0]?.how === DIRECT ? `This is there: your next call is ${fits[0].name} itself. Build no other.` : 'Something here does this: use it as it says instead of building another.'
        : found.verdict === 'unsure' ? 'Nothing visible does this, but a server above might: if its name fits, get it running first.'
          : 'No tool here does this: this looks like a capability gap. For something to be used again, capability_create: with mcp for an MCP server that already exists as a program here, with tools for an adapter you write around a CLI or API. For a one-off, the tools you have may do.')
      return lines
    }
    /** What the user is shown of a version: what it runs, reaches and is asked for. (What each keyring entry is for is in tier.means.) */
    const asksOf = (id, version, m, tier) => {
      const p = m.permissions || {}
      return [`${id} ${version} asks for: ${tier.escalations.join(', ') || 'nothing beyond the sandbox'}`, `runs: ${(m.runtime?.command || []).join(' ')}`, ...(p.roots?.length ? [`may write: ${p.roots.join(', ')}`] : []),
        ...(tier.means || []),
        ...(secretNames(p).length ? [`keeps in the system keyring, for itself alone (what you type into its page, keys of its own): ${secretNames(p).join(', ')}`,
          `what it says is searched for these: they are struck out, and a picture, sound or file that holds one as it is is not handed out; a program that has a secret could still pass it on in another form (encoded, compressed, in pieces) or write it into ${p.roots?.length ? 'the folders it may write' : 'its own folder'}${p.network ? ', or send it over the network' : ''}`] : []),
        ...(tier.code_exec_findings?.length ? [`starts programs: ${tier.code_exec_findings.slice(0, 5).join('; ')}`] : [])]
    }
    /**
     * This project's active capability for every project: the tested bytes themselves go to the account's registry, are tested and switched on there,
     * and the project's own entry steps back last. The person says yes first, to what that version may do there. Until the end the project's entry
     * serves it, and what is under way is written down (capctl share): a stop at any point is settled at the next start, one way or the other.
     */
    const share = async (input, host) => {
      const id = input.id, c = projectRoot && exists('project') && registered('project')[id]
      const v = c?.versions[c.active]
      if (!v || c.state !== 'active') return refused('NOT_SHARABLE', `${id} is not an active capability of this project`)
      const known = exists('account') && registered('account')[id]
      if (known && !(known.shared_from?.root === projectRoot && known.state !== 'active')) return refused('ID_TAKEN', `the account already has a capability ${id}`)
      const take = ['import', '--id', id, '--from-root', projectRoot, '--version', c.active]
      const look = await run([...take, '--look'], 'account')
      if (!look.ok) return refused(look.error.code, `${id} stays this project's: ${one(look.error.message, 400)}`, look.next_action)
      const needs = look.tier.escalations, asks = look.tier.asks
      const a = await confirm(host, { action: 'capability_share', resources: [id], title: `Let every project use ${id} ${c.active}${needs.length ? `: ${needs.join(', ')}` : ''}`.slice(0, 300),
        metadata: { capability: id, operation: 'share', version: c.active, tools: v.manifest.tools.map((t) => t.name), permissions: v.manifest.permissions, escalations: needs, asks, reason: input.reason,
          details: [...asksOf(id, c.active, v.manifest, look.tier), 'in each project it sees that project\'s files (read only)'] } })
      if (!a.allowed) return refused('NOT_ALLOWED', `${id} stays this project's: ${one(a.reason, 300) || 'declined'}`)
      const steps = []
      const step = async (name, args, scope = 'account') => { const r = await run(args, scope); steps.push({ step: name, ok: r.ok, ...(r.error ? { error: r.error } : {}) }); return r }
      const began = await step('begun', ['share', '--id', id, '--step', 'begin', '--version', c.active, '--account', accountRoot, '--owner', String(process.pid)], 'project')
      let on
      if (began.ok) {
        try {
          const b = await step('registered', take)
          if (b.ok && !sameAsks(b.tier.asks, asks)) steps.push({ step: 'as asked', ok: false, error: { code: 'CHANGED_MEANWHILE', message: `it needs ${b.tier.escalations.join(', ')} now, which is not what the user was asked` } })
          else if (b.ok && (!needs.length || (await step('approved', ['record', '--id', id, '--record', JSON.stringify({ kind: 'approval', version: c.active, escalations: needs, asks,
            reason: input.reason, session: host?.sessionID, call: host?.id, approved_via: 'the user' })])).ok)
            && (await step('tested', ['test', '--id', id, '--version', c.active, '--approved-only'])).ok) {
            on = await activate(id, c.active, 'shared', { at: 'account' })
            steps.push(...on.steps)
          }
        } finally {
          for (let i = 0; i < 3; i++) if ((await step('project entry settled', ['share', '--id', id, '--step', 'end', '--account', accountRoot], 'project')).ok) break
          await exclusive(async () => { await loadDesired(); await reload() })
        }
      }
      const [mine, theirs] = [registered('project')[id], exists('account') && registered('account')[id]]
      if (theirs && theirs.state === 'active' && theirs.active === c.active) return result({ ok: true, id, scope: 'account', version: c.active, steps, tools: on?.tools },
        `${id} ${c.active} is every project's now${on?.tools ? ` (${on.tools.join(', ')})` : ''}${mine?.sharing ? '; this project\'s own entry steps back at the next start' : ''}`)
      const error = on?.error ?? steps.find((s) => s.ok === false)?.error
      return result({ ok: false, steps, error }, `not shared, still this project's: ${error?.code || 'FAILED'}: ${one(error?.message, 400)}`)
    }
    /** The project's registry, made with the first capability this project gets. It names the project's folders: see capctl. */
    const openProject = () => {
      const file = path.join(projectRoot, 'project.json')
      const folder = folderOf()
      let was = {}
      try { was = JSON.parse(fs.readFileSync(file, 'utf8')) } catch {}
      const directories = [...new Set([...(was.directories || []).filter((d) => fs.existsSync(d)), ...(folder ? [folder] : [])])]
      if (was.id === project.id && JSON.stringify(was.directories) === JSON.stringify(directories)) return
      fs.mkdirSync(projectRoot, { recursive: true, mode: 0o700 })
      const tmp = `${file}.${process.pid}.tmp`
      fs.writeFileSync(tmp, JSON.stringify({ schema: 'opencode.capability-project/v1', id: project.id, directories }, null, 1))
      fs.renameSync(tmp, file)
    }
    const refused = (code, message, next_action) => result({ ok: false, error: { code, message }, next_action }, `${code}: ${message}${next_action ? `\nNext: ${next_action}` : ''}`)
    /**
     * The one gate before any change to what every project runs, whichever tool or operation makes it. The question names the operation and the
     * version it ends at, worked out first; undefined means go on. (The breaker acts on its own: taking out what fails is what it is for.)
     */
    const account = async (host, id, at, operation, version) => {
      if (at !== 'account' || !exists('account') || !registered('account')[id]) return undefined
      const now = registered('account')[id], what = `${operation} ${id}${version ? ` ${version}` : ''}`
      const c = await confirm(host, { action: 'capability_share', resources: [id], title: `${what}, for every project`.replace(/^./, (x) => x.toUpperCase()),
        metadata: { capability: id, operation, ...(version ? { version } : {}), now: `${now.active ?? 'no version'}, ${now.state}`, details: [`${what}: it is ${now.state} now${now.active ? ` with ${now.active}` : ''}`] } })
      return c.allowed ? undefined : refused('NOT_ALLOWED', `${id} belongs to the account, and to ${what} changes every project: ${one(c.reason, 300) || 'not allowed'}`, 'Make a capability of this project\'s own under another id, or leave it.')
    }
    const failed = (r, what = '') => result(r, `${what}${r.error.code}: ${r.error.message}${r.next_action ? `\nNext: ${r.next_action}` : ''}`)

    /**
     * The user's word on what a version may do beyond the sandbox. It is for that version: the bytes they were asked about, which is what the record
     * names (until 0.2.1 one yes could cover the versions after it, whose code nobody had seen).
     */
    // `tier`: what the version needs now, as capctl answers it (requirements; review 48b, finding 2: the tier its build recorded was asked about,
    // and an interpreter that an OpenCode update had moved was asked about where it no longer is). The yes recorded is for exactly that.
    const approval = async (host, id, version, v, reason, tier) => {
      const needs = tier.escalations || []
      // a tier written before 0.2.13 has no asks: its display strings go to capctl, which reads them against the version (legacy_ask)
      const asks = Array.isArray(tier.asks) ? tier.asks : undefined
      const a = await confirm(host, { action: 'capability_escalate', resources: needs.map((e) => `${id}:${e}`), title: `Allow ${id} ${version}: ${needs.join(', ')}`.slice(0, 300),
        metadata: { capability: id, version, escalations: needs, ...(asks ? { asks } : {}), reason, details: asksOf(id, version, v.manifest, tier) } })
      if (!a.allowed) return a
      const r = await run(['record', '--id', id, '--record', JSON.stringify({ kind: 'approval', version, escalations: needs, ...(asks ? { asks } : {}), reason, session: host?.sessionID, call: host?.id, approved_via: 'the user' })])
      if (r.ok) await exclusive(async () => { await loadDesired() })
      return r.ok ? { ...r, allowed: true } : { allowed: false, error: r.error }
    }

    const TOOLS = [
      {
        name: 'capability_inspect',
        description: 'What OpenCode can do right now, from the live runtime (not from memory): every MCP server and its status, which tools each provides, '
          + 'every capability in the capability registry with versions, permissions, side effects, test results, last failures, fixes and lessons, '
          + 'and whether a change reloads live or needs a restart. With query (what you need to do, in words), says for that need which tools '
          + 'you can call now and how, which must be loaded first, which exist but are not connected or not allowed, or that nothing here does it. '
          + 'Use it when a task needs something you have no tool for, or something this project may have built before; a gap can be closed with '
          + 'capability_create (an existing local MCP server, or an adapter you write for a CLI or API).'
          + (disclosure === 'progressive' && Object.keys(desired).some((id) => intentOf(id))
            ? ` The tools of these capabilities are sent only once a session asks for them: ${Object.keys(desired).filter((id) => intentOf(id)).join(', ')}. `
              + 'Calling this with id loads that capability\'s tools from your next step.'
            : ''),
        input: { type: 'object', additionalProperties: false, properties: { id: { type: 'string' }, query: { type: 'string', maxLength: 200 }, live: { type: 'boolean' } } },
        async execute(input, host) {
          await follow()
          const loads = disclosure === 'progressive' && input.id && desired[input.id] && intentOf(input.id) && !asked.get(host?.sessionID)?.has(input.id)
          if (loads) ask(host?.sessionID, input.id)
          const reg = await inspectAll(input.id)
          const [list, tools] = [await servers(), await registeredTools()]
          const byServer = {}
          for (const t of tools) (byServer[serverOf(t, list) ?? 'builtin/plugin'] ||= []).push(t.id)
          const live = list.map((s) => ({ server: s.name, status: s.status?.status, error: s.status?.error, tools: (byServer[s.name] || []).length,
            capability: served(s.name) ? { version: applied.get(s.name), scope: desired[s.name].scope } : undefined }))
          const caps = reg.capabilities || []
          const found = input.query ? discover(input.query, { tools, list, caps, host }) : undefined
          const out = {
            ok: true, capabilities: caps, registry_ledger: reg.ledger, ...(reg.project ? { project: reg.project } : {}),
            live_servers: input.live === false ? undefined : live, tool_count: tools.length,
            builtin_or_plugin_tools: (byServer['builtin/plugin'] || []).length,
            breaker: Object.fromEntries([...consecutive].map(([k, v]) => [k, { consecutive_failures: v, limit: breakerLimit, tripped: tripped.get(k) }])),
            reload_classes: { capability: 'hot: MCP server swap, no restart', plugin_config: 'hot: config file reload re-activates changed plugins', core_binary: 'restart: ocsvc update with the user\'s authorization' },
            ...(found ? { query: input.query, ...found, gap: found.verdict === 'gap' } : {}),
          }
          const byState = live.reduce((a, s) => ((a[s.status || 'unknown'] ||= []).push(s.server), a), {})
          const lines = [`${tools.length} tools; MCP servers in this workspace: ${Object.entries(byState).map(([k, v]) => `${k}: ${v.join(', ')}`).join('; ') || 'none'}; `
            + (input.id ? `showing capability ${input.id} (of all registered capabilities; omit id to list them all)` : `${caps.length} registered capabilities`)]
          if (byState.pending?.length) lines.push('pending = starting in this workspace (OpenCode starts servers per workspace); look again in a few seconds')
          for (const s of live.filter((x) => x.status === 'failed')) lines.push(`FAILED ${s.server}: ${s.error}`)
          for (const s of settled.splice(0)) lines.push(`SETTLED ${s}`)
          for (const d of doubtful.values()) lines.push(`UNSETTLED ${d.id}: whether the activation of ${d.version} was recorded cannot be read yet (${one(d.reason, 200)})`)
          if (found) lines.push(...findings(input.query, found, caps))
          // the model reads only this text: the id view must carry what the registry knows (versions, failures, fixes,
          // lessons), and a query must narrow the list (2026-11-08: the model fell back to reading registry.json by shell)
          const wanted = words(input.query)
          const hay = (c) => words([c.id, c.description, c.tools.join(' ').replace(/_/g, ' '), ...(c.fixes || []).map((f) => f.text), ...(c.lessons || []).map((l) => l.text)].join(' '))
          const shown = input.id || !wanted.size ? caps : caps.filter((c) => { const h = hay(c); return [...wanted].some((w) => h.has(w)) })
          for (const c of shown) lines.push(`- ${c.id}: ${c.state}${c.withheld ? ` but NOT SERVED (${c.withheld.changed ? 'changed since it was tested' : 'needs approval'})` : blocked.has(c.id) ? ' but NOT SERVED (name taken)' : ''}${c.scope === 'project' ? ', this project\'s' : ''}, active ${c.active || '—'}, tools ${(served(c.id) ? ownTools(c.id, tools, list) : c.tools).join(', ') || '—'}${failing(c) ? `; last failure: ${one(failureText(failing(c)), 160)}` : ''}`
            + `${c.fixes?.length ? `; ${c.fixes.length} fix record(s)` : ''}${c.lessons?.length ? `; ${c.lessons.length} lesson(s)` : ''}`)
          if (wanted.size && !input.id && shown.length < caps.length) lines.push(`(other capabilities: ${caps.filter((c) => !shown.includes(c)).map((c) => c.id).join(', ') || '—'})`)
          if (input.id) for (const c of shown) lines.push(...detail(c))
          if (input.id && !shown.length) lines.push(reg.error ? `${reg.error.code}: ${one(reg.error.message, 300)}` : `no capability ${input.id} in this project or the account`)
          for (const [k, v] of tripped) lines.push(`BREAKER ${k}: ${v}`)
          if (loads) lines.push(`The ${input.id}_* tools are in your tool list from your next step.`)
          const direct = host?.catalog?.offered ?? []
          const ready = (found ? found.matches.filter((m) => m.cover >= COVERED).map((m) => m.name) : input.id && served(input.id) ? ownTools(input.id, tools, list) : caps.flatMap((c) => served(c.id) ? ownTools(c.id, tools, list) : []))
            .filter((name) => direct.includes(name))
          lines.push(...circling(host, found ? ready.slice(0, 1) : ready, [caps.map((c) => [c.id, c.active]), tools.length]))
          return offering(result({ ...out, ...(loads ? { tools_loaded: input.id } : {}) }, lines.join('\n')), leadsTo(input, caps, found, tools))
        },
      },
      {
        name: 'capability_create',
        description: 'Start a capability this project keeps: tools that stay available in this and later sessions. Three ways, by the field you give. '
          + '(1) mcp: an MCP server that already exists as a program here (command as a list, cwd, env without secrets): it is started once in the sandbox to '
          + 'read its tools. A remote server, or one that signs in, belongs in the project\'s opencode.json instead. '
          + '(2) tools: a server you write (Python, standard library) as an adapter for a CLI or API, with the tools\' JSON input schemas. '
          + '(3) from: a folder of this project that is such a server already (it has a capability.json): taken in as it is. '
          + 'All need smoke cases that really call a tool [{name, tool, arguments, expect: {isError, text_contains, structured, files_exist}}] ("{rand}" in '
          + 'arguments becomes a random hex). It runs in a sandbox: no network unless the user approves, writable only its roots (folders inside this '
          + 'project need no approval). Creates an editable draft (git); implement it with your file tools, then capability_build_test, then '
          + 'capability_activate. Look with capability_inspect query first: an existing tool is better than a second one.',
        input: { type: 'object', additionalProperties: false, required: ['id', 'description'], properties: {
          id: { type: 'string', pattern: '^[a-z][a-z0-9-]{1,40}$' }, description: { type: 'string', maxLength: 2000 },
          mcp: { type: 'object', additionalProperties: false, required: ['command'], properties: {
            command: { type: 'array', minItems: 1, items: { type: 'string' } }, cwd: { type: 'string' },
            env: { type: 'object', additionalProperties: { type: 'string' } }, network: { type: 'boolean' },
            programs: { type: 'array', items: { type: 'string' }, description: 'programs it starts that are not the system\'s, when which one is chosen only while it runs' } } },
          tools: { type: 'array', minItems: 1, maxItems: 30, items: { type: 'object', required: ['name', 'description'], properties: {
            name: { type: 'string', pattern: '^[A-Za-z0-9_.-]{1,64}$' }, description: { type: 'string' }, input_schema: { type: 'object' } } } },
          from: { type: 'string', description: 'a folder of this project with a capability.json' },
          smoke: { type: 'array', items: { type: 'object' } }, roots: { type: 'array', items: { type: 'string' } },
          version: { type: 'string', pattern: '^\\d+\\.\\d+\\.\\d+$' }, side_effects: { type: 'array', items: { type: 'string' } }, force: { type: 'boolean' } } },
        async execute(input) {
          const scope = projectRoot ? 'project' : 'account'
          if (!input.mcp && !input.tools?.length && !input.from) return refused('SPEC', 'give tools (an adapter you write), mcp (an existing server\'s command) or from (a folder with a capability.json)')
          const mine = exists(scope) && registered(scope)[input.id]
          if (!mine) {
            const other = scope === 'project' && exists('account') && registered('account')[input.id]
            const server = (await servers()).find((s) => namespace(s.name) === namespace(input.id))
            if (other || server) return refused('ID_TAKEN', `${input.id} is ${other ? 'a capability of the account' : `the configured MCP server ${JSON.stringify(server.name)}`}`, 'Use what is there (capability_inspect shows it), or choose another id.')
          }
          if (scope === 'project') openProject()
          const spec = { description: input.description, tools: input.tools, smoke: input.smoke || [], roots: input.roots, version: input.version, side_effects: input.side_effects,
            ...(input.mcp ? { mcp: { cwd: project?.directory, ...input.mcp } } : {}), ...(input.from ? { from: path.resolve(project?.directory ?? '/', input.from) } : {}) }
          const r = await run(['scaffold', '--id', input.id, '--spec', JSON.stringify(spec), ...(input.force ? ['--force'] : [])], scope)
          if (!r.ok) return result(r, `${r.error.code}: ${r.error.message}${r.next_action ? `\nNext: ${r.next_action}` : ''}`)
          const lines = [`draft ${r.draft}: ${r.files.join(', ')}`, `scope: ${scope === 'project' ? `this project (${project.directory}); other projects do not see it` : 'account'}`]
          for (const t of r.tools || []) lines.push(`- ${t.name}: ${one(t.description, 200)} | input ${JSON.stringify(t.input_schema ?? {}).slice(0, 600)}`)
          return result({ ...r, scope }, [...lines, ...(r.beyond ? [`What it can have beyond its answers:\n${r.beyond.trim()}`] : []), r.next].join('\n'))
        },
      },
      {
        name: 'capability_build_test',
        description: 'Build the draft into an immutable, hashed version and test it in its sandbox: syntax, unit tests, server start, the tool list '
          + 'against capability.json, every smoke case and the health check. Only a version whose exact bytes passed can be activated.',
        input: { type: 'object', additionalProperties: false, required: ['id'], properties: { id: { type: 'string' } } },
        async execute(input, host) {
          let b = await run(['build', '--id', input.id])
          for (let round = 0; round < 6 && b.error?.code === 'SOURCE_APPROVAL_REQUIRED'; round++) {
            // Outside its project nothing is opened before the person says so: asked here, by name, then built. What a yes shows may lead further
            // (a program's folder, what an approved folder links to): that is the next question.
            const paths = b.error.source_reads || b.source_reads || []
            const select = b.error.source_select || b.source_select || {}
            const named = paths.map((x) => (select[x] ? `${x} (your python packages, for: ${select[x].join(', ')})` : x))
            const a = await confirm(host, { action: 'capability_escalate', resources: paths.map((x) => `${input.id}:reads:${x}`),
              title: `Let ${input.id} copy into its version: ${named.join(', ')}`.slice(0, 300),
              metadata: { capability: input.id, reads: paths, ...(Object.keys(select).length ? { select } : {}), details: [`${input.id}: ${one(b.error.message, 600)}.`,
                'With your yes, a private copy of what lies there then is taken, and the version uses only that copy; you are asked about the version itself next.',
                'The yes is for that copy: if what lies there changes, the next build does not use it before you are asked again.',
                'With no, nothing there is opened.'] } })
            if (!a.allowed) return refused('NOT_APPROVED', `${input.id} may not copy ${paths.join(', ')}: ${one(a.reason, 300) || 'declined'}`, 'Build it without those (take them out of permissions.read_roots, or put the code it needs into the draft), or leave it.')
            // the kernel copies what lies there now, under this yes, and keeps the hash of that copy with the record
            const r = await run(['record', '--id', input.id, '--record', JSON.stringify({ kind: 'source', paths, ...(Object.keys(select).length ? { select } : {}), session: host?.sessionID, call: host?.id, approved_via: 'the user' })])
            if (!r.ok) return failed(r)
            b = await run(['build', '--id', input.id])
          }
          if (!b.ok) return result(b, `build refused: ${b.error.code}: ${b.error.message}${b.next_action ? `\nNext: ${b.next_action}` : ''}`)
          const t = await run(['test', '--id', input.id, '--version', b.version, '--approved-only'])
          if (t.error?.code === 'APPROVAL_REQUIRED') return result({ ok: false, build: b, ...t }, `built ${b.version}, not tested: ${t.error.message}\nNext: ${t.next_action}`)
          const lines = [`built ${b.version} (${b.files ?? '?'} files, tier ${b.tier?.tier ?? '?'}${b.tier?.escalations?.length ? ' ' + b.tier.escalations.join(',') : ''}); tests ${t.ok ? 'PASSED' : 'FAILED'}`]
          if (b.outside?.length) {
            const fresh = b.outside.filter((x) => x.new).map((x) => x.name)
            lines.push(`Not its own code, kept with this version as copies of what they are now: ${b.outside.map((x) => x.name).join(', ')}. A later change to them takes effect with the next capability_build_test and capability_activate.`
              + (fresh.length ? ` ${fresh.join(', ')} ${fresh.length > 1 ? 'are' : 'is'} not in the project's git: if it was written for this tool, put it into the draft (${b.draft ?? 'beside server.py'}), use it from there, remove it from the project and build again, before you activate.` : ''))
          }
          if (b.copied) lines.push(`The server's code (${b.copied} files) is in this version as it is now: a later change to it takes effect with the next capability_build_test and capability_activate. Its data files are used where they are.`)
          if (t.unit && typeof t.unit === 'object') lines.push(`unit: ${t.unit.ok ? 'ok' : 'FAILED rc ' + t.unit.rc + ': ' + String(t.unit.tail).slice(-600)}`)
          if (t.tools_match === false) lines.push(`tool list differs: ${JSON.stringify(t.tools_diff)}`)
          for (const s of t.smoke || []) lines.push(`smoke ${s.name} (${s.tool}): ${s.ok ? 'ok' : 'FAILED ' + s.errors.join('; ')} — ${String(s.text).slice(0, 300)}`)
          if (t.dropped_smoke?.length) lines.push(`WARNING the active version's smoke case(s) ${t.dropped_smoke.join(', ')} are gone from this one: what they proved is no longer checked. Keep them unless the behaviour was meant to change.`)
          if (t.tools_removed?.length) lines.push(`WARNING tools the active version has and this one lacks: ${t.tools_removed.join(', ')}`)
          if (t.error) lines.push(`error ${t.error.code}: ${t.error.message}`)
          lines.push(`report ${t.report}`)
          return result({ ok: t.ok, build: b, test: t }, lines.join('\n'))
        },
      },
      {
        name: 'capability_activate',
        description: 'Switch a tested version on without restarting OpenCode: waits for its calls in flight, swaps the server, verifies it connects '
          + 'with exactly the expected tools, records it and reads the record back; otherwise the previous version is restored. Its tools appear as <id>_<tool> from the next step.',
        input: { type: 'object', additionalProperties: false, required: ['id'], properties: { id: { type: 'string' }, version: { type: 'string' } } },
        async execute(input, host) {
          const at = scopeOf(input.id), p = await run(['plan', '--id', input.id, ...(input.version ? ['--version', input.version] : [])], at)
          const denied = p.ok && await account(host, input.id, at, 'switch on', p.version)
          if (denied) return denied
          // what is switched on is what was worked out and asked about, or nothing
          const r = p.ok ? await activate(input.id, p.version, 'activate', { at }) : { ok: false, id: input.id, steps: [{ step: 'validated', ok: false, detail: p.error }], error: p.error, next_action: p.next_action }
          const lines = [r.ok ? `ACTIVE ${input.id} ${r.version} (previous ${r.previous || 'none'}); tools: ${r.tools.join(', ')}` : `NOT ACTIVATED: ${r.error?.code}: ${r.error?.message}`]
          for (const s of r.steps || []) lines.push(`- ${s.step}: ${s.ok === false ? 'FAILED' : 'ok'}${s.ms ? ` ${s.ms} ms` : ''}${s.status?.error ? ' ' + s.status.error : ''}${s.detail?.warning ? ' WARNING ' + s.detail.warning : ''}`)
          if (r.final) lines.push(`Now: running ${r.final.runtime ?? 'nothing'}; registry ${r.final.registry ?? 'nothing'}; ledger ${r.final.ledger ?? 'nothing'}${r.final.consistent ? '' : ' (THESE DISAGREE)'}`)
          if (r.next_action) lines.push(`Next: ${r.next_action}`)
          // 2026-12-13: a tool for the user's watch had only ever met an emulator, and the user was told it was verified on their watch.
          if (r.ok) lines.push(`Your tool list has grown within this turn: from your next step it has ${r.tools.join(', ')}. Call ${r.tools.length > 1 ? 'them' : 'it'} like any other tool.`)
          if (r.ok) lines.push('Its tests ran in the sandbox, which says nothing yet about the user\'s own device, account or service. Call it once on the real one now; if you can only reach a stand-in (an emulator, a mock, sample data), tell the user exactly that first.')
          return result(r, lines.join('\n'))
        },
      },
      {
        name: 'capability_control',
        description: 'disable / enable / rollback (to the last version that was active, or version) / quarantine / unquarantine / pin / unpin a capability, or '
          + 'share this project\'s capability with every project (the user is asked). '
          + 'Disable and quarantine remove its server and tools live; rollback re-verifies the older version.',
        input: { type: 'object', additionalProperties: false, required: ['id', 'op'], properties: {
          id: { type: 'string' }, op: { type: 'string', enum: ['disable', 'enable', 'rollback', 'quarantine', 'unquarantine', 'pin', 'unpin', 'share'] },
          version: { type: 'string' }, reason: { type: 'string', maxLength: 500 } } },
        async execute(input, host) {
          if (input.op === 'share') return share(input, host)
          const { id, op } = input, at = scopeOf(id)
          // first which version it ends at, then the question that names it, then that and nothing else
          const control = (o, ...more) => run(['control', '--id', id, '--op', o, ...more], at)
          const named = input.version ? ['--version', input.version] : []
          const t = op === 'rollback' ? await control('rollback_target', ...named) : op === 'enable' || op === 'unquarantine' ? await control('resume_target', ...named)
            : { ok: true, target: op === 'pin' ? input.version : undefined }
          if (!t.ok) return failed(t, `${op} not done: `)
          const denied = await account(host, id, at, { rollback: 'roll back', enable: 'switch back on', unquarantine: 'take out of quarantine' }[op] ?? op, t.target)
          if (denied) return denied
          if (op === 'rollback') {
            const r = await activate(id, t.target, 'rollback', { at })
            return r.ok ? result(r, `rolled back ${id} to ${r.version} (running, registry and ledger agree)`) : failed(r, 'rollback failed: ')
          }
          if (op === 'pin' || op === 'unpin') {
            const r = await control(op, ...named)
            return r.ok ? result(r, `${op} ${id}`) : failed(r)
          }
          if (op === 'enable' || op === 'unquarantine') {
            const a = await activate(id, t.target, op, { at, resume: true })
            return a.ok ? result(a, `${op}: ${id} ${a.version} active${t.warning ? ` (WARNING ${t.warning})` : ''}`) : failed(a, `${op} failed, state left ${t.state}: `)
          }
          const r = await deactivate(id, op, input.reason, at)
          return result(r, r.ok ? `${op} ${id}: server ${r.live_status ? r.live_status.status : 'removed'}, tools left ${r.tools_left.length}` : `${r.error.code}: ${r.error.message}`)
        },
      },
      {
        name: 'capability_record',
        description: 'Keep what was learned with the capability it concerns: kind lesson (a verified behaviour of an application or API), fix '
          + '(what was wrong, the commit or version that fixed it, the test that proves it) or failure. Shown by capability_inspect next time.',
        input: { type: 'object', additionalProperties: false, required: ['id', 'kind', 'text'], properties: {
          id: { type: 'string' }, kind: { type: 'string', enum: ['lesson', 'fix', 'failure'] }, text: { type: 'string', maxLength: 4000 },
          version: { type: 'string' }, commit: { type: 'string' }, test: { type: 'string' }, evidence: { type: 'array', items: { type: 'string' } } } },
        async execute(input, host) {
          const rec = { kind: input.kind, text: input.text, version: input.version, commit: input.commit, test: input.test, evidence: input.evidence,
            session: host?.sessionID, call: host?.id }
          const r = await run(['record', '--id', input.id, '--record', JSON.stringify(rec)])
          return result(r, r.ok ? `recorded ${input.kind} for ${input.id}` : `${r.error.code}: ${r.error.message}`)
        },
      },
      {
        name: 'capability_escalate',
        description: 'Ask the user to approve a capability version that needs more than the automatic tier (network, starting services or GUI '
          + 'windows, roots outside the project, a program that is not the project\'s). The user sees what the version asks for and your reason; '
          + 'testing and activating such a version is refused without this approval. A yes is for that version; a changed one is asked about again, so finish and check what you can before you ask.',
        permission: 'capability_escalate',
        input: { type: 'object', additionalProperties: false, required: ['id', 'version', 'reason'], properties: {
          id: { type: 'string' }, version: { type: 'string' }, escalations: { type: 'array', items: { type: 'string' } }, reason: { type: 'string', maxLength: 1000 } } },
        async execute(input, host) {
          // What is asked for is what the version needs NOW, as the kernel decides it for its tests, its start and its serving (capctl
          // requirements): not what the caller says it needs, and not what its build found (review 48b, finding 2).
          const c = registered(scopeOf(input.id))[input.id]
          const v = c?.versions?.[input.version]
          if (!v) return refused('VERSION_UNKNOWN', `${input.id} has no version ${input.version}`, c ? `Build it first: capability_build_test names the version it built${Object.keys(c.versions || {}).length ? ` (there ${Object.keys(c.versions).length > 1 ? 'are' : 'is'} ${Object.keys(c.versions).slice(-3).join(', ')})` : ''}.` : undefined)
          const now = await run(['requirements', '--id', input.id, '--version', input.version])
          if (!now.ok) return failed(now)
          const needs = now.tier.escalations || []
          if (!needs.length) return refused('NOTHING_TO_APPROVE', `${input.version} needs no approval`, 'capability_build_test, then capability_activate.')
          const a = await approval(host, input.id, input.version, v, input.reason, now.tier)
          if (a.error) return result({ ok: false, error: a.error }, `${a.error.code}: ${a.error.message}`)
          if (!a.allowed) return refused('NOT_APPROVED', `${input.id} ${input.version} was not approved: ${one(a.reason, 400) || 'declined'}`, 'Do without it, or make a version that needs less.')
          return result({ ...a, escalations: needs }, `approved by the user for ${input.id} ${input.version}: ${needs.join(', ')}`)
        },
      },
    ]

    await reg(() => ctx.tool.transform((editor) => {
      for (const t of TOOLS) {
        editor.add({ name: t.name, description: t.description, input: t.input, output: { type: 'object', additionalProperties: true },
          options: { codemode: false, permission: t.permission || t.name }, execute: (input, host) => t.execute(input ?? {}, host) })
      }
    }))

    // A capability being switched here (its trial, its removal) is in no request: nobody's call is to reach what is not served yet.
    // Until a session asks for a capability, its tools are not in that session's request. A session that has used
    // one keeps it: taking tools away mid-session would only rewrite the model's cached prompt again.
    await reg(() => ctx.session.hook('context', async (e) => {
      if (!e?.tools) return
      follow().catch(() => {}) // a change made in another window is in the next request
      for (const id of switching) {
        const why = `${id} is being switched in this OpenCode; it is back in a moment`
        for (const name of Object.keys(e.tools)) if (gateOwner(name) === id) { delete e.tools[name]; e.withheld?.set?.(name, why) }
      }
      if (disclosure !== 'progressive') return
      for (const id of Object.keys(desired)) {
        if (asked.get(e.sessionID)?.has(id)) continue
        const pattern = intentOf(id)
        if (!pattern) continue
        if (asksFor(e.messages, pattern)) { ask(e.sessionID, id); continue }
        const why = `left out until asked for: capability_inspect with id ${id} loads it`
        for (const name of Object.keys(e.tools)) if (ownerOf(name) === id) { delete e.tools[name]; e.withheld?.set?.(name, why) }
      }
    }))

    // THE CALL GATE (review 42b, finding 6; capctl "the one serving authority"). Each call of a capability's tool, in every host, is made only
    // (1) when this host is not switching it (its trial is this host's alone: calls wait here until it ends), (2) holding its serving lease,
    // <root>/kernel/serving/<id>.lock shared, which a change of what is served takes exclusively around its ledger append (so none is appended
    // while a call runs on what it replaces, and none starts while it is appended), and (3) when, holding it, what this host loaded is what the
    // record serves: the record's files, and the configuration files its admission rests on (fresh: review 43b, finding 4), are as they were when
    // they were last read, and that reading is what the server list was built with.
    // Otherwise the host follows the record first (its follow is awaited here) and looks again; a capability it no longer serves, or a gate that
    // cannot be passed in time, refuses the call: it is never made on a version the record does not serve.
    const gateMs = o.gateMs ?? verifyTimeoutMs * 2 + 60000
    const LEASE = 'import fcntl, sys, time\nend = time.monotonic() + float(sys.argv[1])\nwhile True:\n    try:\n        fcntl.flock(3, fcntl.LOCK_SH | fcntl.LOCK_NB)\n        break\n    except BlockingIOError:\n        if time.monotonic() > end:\n            sys.exit(3)\n        time.sleep(0.02)\n'
    const takeLease = (id) => new Promise((resolve) => {
      let fd
      try {
        const dir = path.join(rootOf(desired[id]?.scope ?? scopeOf(id)), 'kernel', 'serving')
        fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
        fd = fs.openSync(path.join(dir, `${id}.lock`), fs.constants.O_RDWR | fs.constants.O_CREAT | fs.constants.O_NOFOLLOW, 0o600)
      } catch (err) { return resolve({ error: String(err?.message || err) }) }
      // the lock is taken on this open file by a helper given it as its fd 3 (as the host lock is): it stays while this process keeps fd open
      const child = spawn(python, ['-I', '-S', '-B', '-c', LEASE, String(Math.max(1, gateMs / 1000))], { stdio: ['ignore', 'ignore', 'pipe', fd], env })
      let err = ''
      child.stderr.on('data', (d) => { err += d })
      child.on('error', (x) => { try { fs.closeSync(fd) } catch {} resolve({ error: String(x?.message || x) }) })
      child.on('exit', (code) => {
        if (code === 0) return resolve({ fd, at: Date.now() })
        try { fs.closeSync(fd) } catch {}
        resolve({ error: code === 3 ? 'a change of what it serves holds it' : `exit ${code} ${err.slice(-200)}` })
      })
    })
    const dropLease = (key) => { const l = leases.get(key); leases.delete(key); if (l?.fd !== undefined) try { fs.closeSync(l.fd) } catch {} }
    const current = (id) => !switching.has(id) && fresh() && desired[id] !== undefined && !blocked.has(id) && applied.get(id) === desired[id].version
    /** The capability a tool belongs to: of what is to be served, else of what the server list was last built with (a server still there). */
    const gateOwner = (tool) => ownerOf(tool) ?? [...loadedTools].find(([, tools]) => tools.includes(tool))?.[0]
    const gate = async (id, key) => {
      const t0 = Date.now()
      for (let round = 0; ; round++) {
        while (switching.has(id) && Date.now() - t0 < gateMs) await sleep(100)
        if (!switching.has(id)) {
          const lease = await takeLease(id)
          if (lease.error) throw new Error(`NOT_SERVED: ${id} cannot be called: its serving lease could not be taken (${one(lease.error, 200)}), so this call was not made`)
          if (current(id)) { leases.set(key, lease); return }
          try { fs.closeSync(lease.fd) } catch {}
        }
        if (Date.now() - t0 >= gateMs || round > 20) break
        await follow()
        if (!desired[id] && !switching.has(id) && seen !== null) break
      }
      const why = !desired[id] ? `${id} is not served by this OpenCode now (what the record serves was read again)` : switching.has(id) ? `${id} is still being switched` : `what this OpenCode serves of ${id} could not be brought level with the record`
      throw new Error(`NOT_SERVED: ${why}, so this call was not made. capability_inspect says what is served.`)
    }
    // A host also follows the record by itself: a server the record no longer serves is not kept loaded until somebody calls (2 s, a stat each).
    const watchMs = o.watchMs ?? 2000
    if (watchMs > 0) {
      let watching = false // one look at a time: ticks while an activation holds this host's changes add none
      const timer = setInterval(() => {
        if (watching || fresh()) return
        watching = true
        follow().catch(() => {}).finally(() => { watching = false })
      }, watchMs)
      timer.unref?.()
      disposables.push(() => clearInterval(timer))
    }

    const turnedAway = new Set() // calls refused here: they say nothing about the capability
    await reg(() => ctx.tool.hook('execute.before', async (e) => {
      if (e?.tool !== 'capability_inspect') looks.delete(e?.sessionID)
      const id = gateOwner(e?.tool || '')
      if (!id) return
      ask(e.sessionID, id)
      const key = e.executionID ?? e.id
      try { await gate(id, key) } catch (err) { turnedAway.add(key); throw err } // refused here: it says nothing about the capability
      gated.add(key)
      // the lease is let go by execute.after; one never paired (a host that lost the call) goes with the call's own time limit
      const limit = (desired[id]?.config?.timeout?.execution ?? 1800000) + 120000
      setTimeout(() => dropLease(key), limit).unref?.()
      inflight.set(id, (inflight.get(id) || 0) + 1)
      if (e.id) callVersion.set(e.id, desired[id]?.version)
      // 2026-12-13: a vendor's tool changed its columns, and the adapter around it answered 0.0 kWh for every site, as a success. What was tested
      // and allowed is the version with the programs it uses; with others it is something else.
      const changed = await movedUnder(desired[id])
      if (!changed.length) return
      turnedAway.add(e.executionID ?? e.id)
      throw new Error(`PROGRAM_CHANGED: ${changed.join(', ')} changed after ${id} ${desired[id]?.version} was tested, so this call was not made. capability_build_test {"id": "${id}"} makes and tests a version with it as it is now; capability_activate puts that in use.`)
    }))
    await reg(() => ctx.tool.hook('execute.after', async (e) => {
      const passed = gated.delete(e?.executionID ?? e?.id)
      dropLease(e?.executionID ?? e?.id) // first: what follows (a record of the failure, the breaker) changes the record, and waits for no call
      const id = gateOwner(e?.tool || '')
      if (!id) return
      if (passed) inflight.set(id, Math.max(0, (inflight.get(id) || 1) - 1))
      const servedBy = e.id && callVersion.has(e.id) ? callVersion.get(e.id) : desired[id]?.version
      if (e.id) callVersion.delete(e.id)
      if (turnedAway.delete(e.executionID ?? e.id)) return
      if (e.status === 'completed' && !e.result?.metadata?.mcp?.isError) {
        consecutive.set(id, 0)
        return
      }
      const message = String(e.error?.message ?? (e.result?.content || []).map((c) => c.text || '').join(' ')).slice(0, 600)
      // Core rejects malformed arguments before the server sees the call: the caller's mistake, not the capability's
      const code = (message.match(/^([A-Z][A-Z0-9_]{2,})\b/) || [])[1] || (/^Invalid arguments for tool/i.test(message) ? 'INVALID_ARGUMENT'
        : e.error?.metadata?.mcp?.lost ? 'TRANSPORT_LOST' : 'UNCLASSIFIED')
      // Every error counts except the caller's own mistakes and refusals working as designed: a generated capability
      // names its own error codes, so a fixed list of "failure" codes would never trip the breaker for it. A capkit
      // server states the fault itself; the code list only covers servers that do not.
      const fault = faultOf(e)
      if (fault === 'caller' || fault === 'state') return
      // A declared server answers in its own words; an error it returns is an answer, and only no answer says it is broken.
      if (desired[id]?.mcp && !fault && e.error?.metadata?.mcp && !e.error.metadata.mcp.lost) return
      if (!fault && CALLER_CODES.test(code)) return
      // a call that started on a version the breaker (or anyone) has since replaced says nothing about the current one
      const current = servedBy === desired[id]?.version && !tripping.has(id)
      const n = current ? (consecutive.get(id) || 0) + 1 : 0
      if (current) consecutive.set(id, n)
      const noted = await run(['record', '--id', id, '--record', JSON.stringify({ kind: 'failure', tool: e.tool, code, message, version: servedBy,
        session: e.sessionID, call: e.id, execution: e.executionID, ...(current ? {} : { counted: false }) })])
      // Where a repair belongs, said with the failure: the model otherwise repairs whatever file it finds first, and the version that runs stays as it was.
      if (noted.draft && e.error) e.error = new e.error.constructor({ error: e.error.error, message: `${e.error.message}\n[${e.tool} is the capability ${id} ${servedBy}.`
        + (noted.moved?.length ? ` Changed since it was tested: ${noted.moved.join(', ')}.` : '')
        + (noted.undeclared ? ` ${noted.undeclared}` : '')
        + ` If the tool itself needs repair: change its draft ${noted.draft}, add a smoke case for what broke, then capability_build_test and capability_activate. Version ${servedBy} stays to go back to.]`,
        metadata: { ...e.error.metadata, offer_tools: ['capability_build_test'] } })
      if (current && n >= breakerLimit && !tripping.has(id)) {
        tripping.add(id)
        try {
        // circuit opens: go back to the last verified version, at most once an hour (if the cause is outside the code,
        // the older version fails the same way and the two must not swap back and forth), else quarantine
        const recent = Date.now() - (lastAutoRollback.get(id) || 0) < 3600_000
        await run(['control', '--id', id, '--op', 'trip', '--version', servedBy, '--reason', `${n} consecutive failures, last ${code}: ${message.slice(0, 300)}`])
        const t = recent ? { ok: false } : await run(['control', '--id', id, '--op', 'rollback_target'])
        let r, rollback
        if (t.ok) {
          lastAutoRollback.set(id, Date.now())
          r = await activate(id, t.target, `breaker: ${n} consecutive failures, last ${code}`)
          rollback = r.ok ? `rolled back to ${t.target}` : `rollback to ${t.target} refused: ${r.error?.code || 'FAILED'} ${r.error?.message || ''}`.trim()
        } else {
          rollback = recent ? 'an automatic rollback already happened within the hour' : `no rollback: ${t.error?.code || ''} ${t.error?.message || ''}`.trim()
        }
        if (!r?.ok) r = await deactivate(id, 'quarantine', `${n} consecutive failures, last ${code}: ${message.slice(0, 200)} (${rollback.slice(0, 300)})`)
        tripped.set(id, t.ok && r.ok && r.version ? `${rollback} after ${n} failures (last ${code})` : `quarantined after ${n} failures (last ${code}; ${rollback.slice(0, 300)})`)
        consecutive.set(id, 0)
        // Said with the call that caused it: the tools the model has from here on are another version's, or gone (2026-12-23: GIMP went
        // back to a version without a window; neither the model nor the person was told, and the person saw no painting at all).
        if (e.error) e.error = new e.error.constructor({ error: e.error.error, message: `${e.error.message}\n[After ${n} failures in a row ${id} ${servedBy} was `
          + (r.ok && t.ok && r.version ? `replaced by the earlier version ${t.target}, whose tools may do less; look at what you made with it before you go on.` : `put out of use (${rollback.slice(0, 200)}). capability_status shows it; it does not come back by itself.`)
          + ` Tell the user this in a sentence, with the cause.]`, metadata: e.error.metadata })
        } finally { tripping.delete(id) }
      }
    }))

    return async () => {
      for (const d of disposables.reverse()) {
        try { if (typeof d === 'function') await d(); else await d?.dispose?.() } catch {}
      }
      // unloaded: this process no longer serves with this kernel (loaded again with an older one, it is an older host at once)
      if (instanceLock !== undefined) try { fs.unlinkSync(instanceLock.file); fs.closeSync(instanceLock.fd) } catch {}
      if (hostLock !== undefined) try { fs.closeSync(hostLock.fd) } catch {}
    }
  },
}
