// A scripted OpenCode host for the kernel plugin, over the REAL capctl and a scratch registry. It keeps what Core keeps:
// the server list rebuilt by the transforms on reload (the configuration's own servers first, as Core's config plugin
// runs before external ones), a tool registry named <namespace>_<tool>, and Core's rule that two servers with one
// namespace, or two tools with one name, are both left out (core/src/tool/mcp.ts, "Skipping ambiguous MCP tool
// registrations"). Servers are not started: a server "connects" with the tools its package's manifest declares.
//
// Faults: host.faults.<command> = 'before' (capctl never runs), 'hold <file>' (it waits until the file is there, then runs), 'lost' (it runs, its answer is lost), 'ledger' (the
// ledger cannot be written: nothing is changed), [n, <fault>] (the first n calls of the command run, the ones after meet the fault), 'checkpoint' (the change's entry is appended, its checkpoint kernel/state.json cannot be written),
// 'killed <append|checkpoint|end>' (dies just before the ledger append that is the change, after it before the checkpoint, or after both;
// `share begin`, `share end` and `import look` are commands of their own here), or a function returning one of these per call. Every scratch root
// sets OPENCODE_CAP_ROOT and HOME to folders of its own.
import './isolate.mjs'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import plugin from '../plugin/index.js'

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const namespace = (server) => server.replace(/[^a-zA-Z0-9_-]/g, '_')

const WRAPPER = `import json, os, sys
sys.path.insert(0, ${JSON.stringify(REPO)})
fault_file = os.environ["OPENCODE_CAP_TEST_FAULTS"]
faults = json.load(open(fault_file))
command = sys.argv[1]
step = sys.argv[sys.argv.index("--step") + 1] if "--step" in sys.argv else "look" if "--look" in sys.argv else None
fault = faults.get(f"{command} {step}" if step else command)
if isinstance(fault, list):  # [n, fault]: its first n calls run as they would, the ones after them meet the fault
    try:
        before = sum(1 for line in open(fault_file + ".calls") if json.loads(line)[0] == command)
    except FileNotFoundError:
        before = 0
    fault = fault[1] if before >= fault[0] else None
with open(fault_file + ".calls", "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if fault == "before":
    sys.exit("injected: capctl did not run")
if fault and fault.startswith("hold "):  # held before it runs until the test lets it go (a file appears): a host paused at that step
    import time
    end = time.time() + 120
    while not os.path.exists(fault[5:]) and time.time() < end:
        time.sleep(0.05)
    fault = None
from capkit import capctl, store
if fault == "ledger":  # nothing can be written to it: a change is refused before anything is written
    def broken(self, *a, **k):
        raise OSError(28, "injected: No space left on device")
    store.Ledger.writable = store.Ledger.append_entry = broken
if fault == "checkpoint":  # the entry is appended (the change is made), the checkpoint after it cannot be written (a disk that filled meanwhile)
    def writing(doc):
        raise OSError(28, "injected: No space left on device")
    capctl.write_state = writing
if fault and fault.startswith("killed "):  # at a boundary of a change: before its ledger append, after it, or after its checkpoint
    at = fault.split()[1]
    def paused(where):
        if where == at:
            os._exit(9)
    capctl._paused = paused
if fault == "lost":
    sys.stdout = open(os.devnull, "w")
    capctl.main()
    sys.exit("injected: the answer was lost")
sys.exit(capctl.main())
`

export function scratch(prefix = 'capkernel-host-') {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix))
  const root = path.join(dir, 'registry')
  fs.mkdirSync(root)
  // a test never reaches the account's own root: by the plugin's default (HOME) or by capctl's (OPENCODE_CAP_ROOT)
  fs.mkdirSync(path.join(dir, 'home'))
  process.env.OPENCODE_CAP_ROOT = root
  process.env.HOME = path.join(dir, 'home')
  fs.writeFileSync(path.join(dir, 'capctl.py'), WRAPPER)
  return { dir, root, capctl: path.join(dir, 'capctl.py'), dispose() {
    try { execFileSync('chmod', ['-R', 'u+w', dir]) } catch {}
    fs.rmSync(dir, { recursive: true, force: true })
  } }
}

const stateFile = (root) => path.join(root, 'kernel', 'state.json')
const legacy = (root) => fs.existsSync(path.join(root, 'registry.json')) && !fs.existsSync(stateFile(root))

/**
 * Puts a version that passed its tests into a registry, without running a sandbox (its tests are someone else's matter): into an older kernel's
 * registry (registry.json, packages/) where that is what the root has and nothing was taken over yet (`legacy: true` makes one), else into the
 * kernel's own state, as a change of it (capctl save).
 */
export function addVersion(root, id, version, { tools = ['ping'], active = false, built = Date.now() / 1000, status, manifest = {}, record = {}, legacy: old = legacy(root) } = {}) {
  const ver = `${version}-${Buffer.from(`${id}${version}`).toString('hex').padEnd(12, '0').slice(0, 12)}`
  const pkg = old ? path.join(root, 'packages', id, ver) : path.join(root, 'kernel', 'packages', id, ver)
  fs.mkdirSync(path.join(pkg, '.runtime', 'capkit'), { recursive: true })
  fs.writeFileSync(path.join(pkg, 'server.py'), `# ${id} ${version}\n`)
  const v = {
    dir: pkg, files: { 'server.py': createHash('sha256').update(`# ${id} ${version}\n`).digest('hex') }, built, status: status || (active ? 'active' : 'tested'), source_sha256: ver, test: { ok: true, source_sha256: ver }, tier: { tier: 'auto', escalations: [] },
    manifest: { id, version, description: `${id} test capability`, tools: tools.map((name) => ({ name, summary: name })),
      permissions: { profile: 'generated', roots: [], network: false }, runtime: { command: ['python3', 'server.py'] }, ...manifest },
    ...(manifest.runtime?.type === 'mcp' ? { runs: {} } : {}), ...record,
  }
  if (old) {
    const file = path.join(root, 'registry.json')
    const reg = fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, 'utf8')) : { schema: 'opencode.capability-registry/v1', capabilities: {} }
    const c = (reg.capabilities[id] ||= { id, active: null, pinned: null, state: 'draft', versions: {}, failures: [], fixes: [], lessons: [], approvals: [] })
    c.versions[ver] = v
    if (active) { c.active = ver; c.state = 'active'; v.activated = built } else if (c.state === 'draft') c.state = 'built'
    fs.writeFileSync(file, JSON.stringify(reg, null, 1))
    return ver
  }
  execFileSync('/usr/bin/python3', ['-I', '-B', '-c', `import json, sys
sys.path.insert(0, sys.argv[1])
from capkit import capctl
capctl.authorized = lambda *a, **k: None  # a fixture puts a state in place: no transition made it
capctl.take_over()
cid, ver, v, active = sys.argv[2], sys.argv[3], json.loads(sys.argv[4]), sys.argv[5] == "1"
with capctl.locked():
    reg = capctl.load()
    c = reg["caps"].setdefault(cid, {"id": cid, "active": None, "pinned": None, "state": "draft", "versions": {}, "failures": [], "fixes": [], "lessons": [], "approvals": []})
    c["versions"][ver] = v
    if active:
        c["active"], c["state"], v["activated"] = ver, "active", v["built"]
    elif c["state"] == "draft":
        c["state"] = "built"
    capctl.save(reg, {"op": "fixture", "id": cid, "version": ver})
`, REPO, id, ver, JSON.stringify(v), active ? '1' : '0'], { env: { ...process.env, OPENCODE_CAP_ROOT: root } })
  return ver
}

const ledgerFile = (root) => path.join(root, 'kernel', 'events.jsonl')
/** The registry with its capabilities under `capabilities`: the kernel's state as its ledger records it (folded, read only: what every command
 * reads, whatever its checkpoint kernel/state.json says), or an older kernel's registry not taken over. */
export const registry = (root) => {
  if (!fs.existsSync(ledgerFile(root))) return JSON.parse(fs.readFileSync(path.join(root, 'registry.json'), 'utf8'))
  const { caps, ...reg } = JSON.parse(execFileSync('/usr/bin/python3', ['-I', '-B', '-c', `import json, sys
sys.path.insert(0, sys.argv[1])
try:
    from capkit import journal
    from capkit.store import Ledger
    print(json.dumps(journal.fold(Ledger(sys.argv[2], make=False).lines())[0]))
except ImportError:  # a kernel from before the ledger was its record (these tests run on it too, to show what they find there)
    print(open(sys.argv[3]).read())`, REPO, ledgerFile(root), stateFile(root)], { encoding: 'utf8' }))
  return { ...reg, capabilities: caps }
}
/** Whether a root has a registry: the kernel's, or an older kernel's. */
export const hasRegistry = (root) => fs.existsSync(ledgerFile(root)) || fs.existsSync(path.join(root, 'registry.json'))
/** The kernel's state file's bytes (what a refused change must leave as it was). */
export const stateBytes = (root) => fs.readFileSync(stateFile(root), 'utf8')
/** Puts what `registry` gave back in place, as a test's own change: into the older kernel's registry where nothing was taken over, else as an
 * entry of the kernel's ledger (op "fixture"). 2026-12-15: a hand edit of kernel/state.json is no longer a change of anything; it is refused. */
export const putRegistry = (root, reg) => {
  if (!fs.existsSync(ledgerFile(root))) return fs.writeFileSync(path.join(root, 'registry.json'), JSON.stringify(reg))
  const { capabilities } = reg
  execFileSync('/usr/bin/python3', ['-I', '-B', '-c', `import json, sys
sys.path.insert(0, sys.argv[1])
from capkit import capctl
capctl.authorized = lambda *a, **k: None  # a fixture puts a state in place: no transition made it
with capctl.locked():
    reg = capctl.load()
    reg["caps"] = json.loads(sys.argv[2])
    capctl.save(reg, {"op": "fixture"})
`, REPO, JSON.stringify(capabilities)], { env: { ...process.env, OPENCODE_CAP_ROOT: root } })
}
/** The kernel's ledger's events (the older kernel's where nothing was taken over yet); `all` keeps the lines addVersion wrote (op "fixture"). */
export const ledger = (root, { all = false } = {}) => {
  const own = path.join(root, 'kernel', 'events.jsonl')
  const file = fs.existsSync(path.join(root, 'kernel')) ? own : path.join(root, 'events.jsonl')
  const lines = fs.existsSync(file) ? fs.readFileSync(file, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []
  return all ? lines : lines.filter((e) => e.op !== 'fixture')
}

/**
 * options.permission: who answers for the person (says yes); null is a host that cannot ask.
 * options.configured: { <server>: [tool, ...] } servers of the user's configuration; options.builtin: tool names of Core.
 * host.broken(version) decides which versions fail to connect; host.reloadFails(n) which reload throws.
 */
export async function host(env, { configured = {}, builtin = ['shell', 'read'], location, options = {}, faults: given = {}, permission = { confirm: async () => ({ allowed: true }) } } = {}) {
  const faults = path.join(env.dir, `faults-${Math.random().toString(16).slice(2)}.json`)
  const state = { faults: given, servers: new Map(), hooks: {}, tools: [], defs: new Map(), reloads: 0, broken: () => false, reloadFails: () => false }
  const flush = () => fs.writeFileSync(faults, JSON.stringify(state.faults))
  flush()
  process.env.OPENCODE_CAP_TEST_FAULTS = faults // of the host that was made last, unless one says what is to fail
  // (named OPENCODE_CAP_*: the plugin gives the python programs it starts only the kernel's own variables and a few named ones, review 40b)
  const transforms = []
  const rebuild = () => {
    const next = new Map(Object.entries(configured).map(([name, tools]) => [name, { name, config: { type: 'configured' }, tools, owner: 'configuration' }]))
    const editor = { list: () => [...next].map(([k, v]) => [k, v.config]), get: (name) => next.get(name)?.config, remove: (name) => next.delete(name), update() {},
      set: (name, config) => next.set(name, { name, config, owner: 'kernel' }) }
    for (const fn of transforms) fn(editor)
    for (const s of next.values()) if (s.owner === 'kernel') {
      const ver = s.config.command.map((a) => /^--setenv=OPENCODE_CAP_VERSION=(.*)$/.exec(a)?.[1]).find(Boolean)
      // an adapter runs in its package; a declared server runs where it lives, under the launcher of its package
      const pkg = s.config.command[s.config.command.indexOf('--chdir') + 1]
      s.version = s.config.command.map((x) => new RegExp(`/packages/${s.name}/([^/]+)`).exec(x)?.[1]).find(Boolean) ?? path.basename(pkg)
      s.semver = ver
      s.failed = state.broken(s)
      s.tools = s.failed ? [] : manifestOf(env, s.name, s.version).tools.map((t) => t.name)
    }
    state.servers = next
    const spaces = Map.groupBy([...next.values()], (s) => namespace(s.name))
    const mcp = [...next.values()].filter((s) => spaces.get(namespace(s.name)).length === 1 || !s.tools.length)
      .flatMap((s) => s.tools.map((t) => ({ id: `${namespace(s.name)}_${t}`, name: t, server: s.name, description: `${t} of ${s.name}`, options: { namespace: namespace(s.name), codemode: s.owner !== 'kernel' } })))
    const names = Map.groupBy(mcp, (t) => t.id)
    state.tools = [...builtin.map((id) => ({ id, name: id, description: `${id} (built in)`, options: { codemode: false } })), ...mcp.filter((t) => names.get(t.id).length === 1)]
  }
  const ctx = {
    options: { capctl: env.capctl, root: env.root, verifyTimeoutMs: 1500, watchMs: 0, ...options },
    ...(location ? { location } : {}),
    ...(permission ? { permission } : {}),
    mcp: {
      transform: async (fn) => { transforms.push(fn); rebuild(); return { dispose: async () => {} } },
      list: async () => ({ data: [...state.servers.values()].map((s) => ({ name: s.name, status: s.failed ? { status: 'failed', error: 'injected: did not start' } : { status: 'connected' } })) }),
      reload: async () => { state.reloads++; if (state.reloadFails(state.reloads)) throw new Error('injected: reload failed'); rebuild() },
    },
    tool: {
      transform: async (fn) => { fn({ add: (def) => state.defs.set(def.name, def) }); return { dispose: async () => {} } },
      hook: async (name, fn) => { state.hooks[name] = fn; return { dispose: async () => {} } },
      list: async () => state.tools,
    },
    session: { hook: async (name, fn) => { state.hooks[`session.${name}`] = fn; return { dispose: async () => {} } } },
  }
  state.dispose = await plugin.setup(ctx)
  // [n, fault] counts from now: the calls made before it was set are not among its first n
  state.fault = (value) => {
    const made = (command) => state.calls().filter((c) => c[0] === command).length
    state.faults = Object.fromEntries(Object.entries(value).map(([k, f]) => [k, Array.isArray(f) ? [f[0] + made(k), f[1]] : f]))
    flush(); process.env.OPENCODE_CAP_TEST_FAULTS = faults
  }
  state.call = (name, input = {}, context = {}) => state.defs.get(name).execute(input, { sessionID: 'ses_test', agent: 'build', messageID: 'msg_test', id: `call_${Math.random()}`, ...context })
  state.serving = (id) => { const s = state.servers.get(id); return s && !s.failed ? (s.version ?? s.owner) : null }
  state.callable = (tool) => state.tools.some((t) => t.id === tool)
  state.calls = () => (fs.existsSync(`${faults}.calls`) ? fs.readFileSync(`${faults}.calls`, 'utf8').trim().split('\n').map((l) => JSON.parse(l)) : [])
  return state
}

function manifestOf(env, id, version) {
  const found = [env.root, ...(fs.existsSync(path.join(env.root, 'projects')) ? fs.readdirSync(path.join(env.root, 'projects')).map((p) => path.join(env.root, 'projects', p)) : [])]
    .map((r) => { try { return registry(r).capabilities[id]?.versions[version]?.manifest } catch { return undefined } }).find(Boolean)
  return found ?? { tools: [] }
}
