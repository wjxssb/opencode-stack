// A capability the registry does not let run leaves a line in the service log, and capability_inspect says why.
// 2026-11-21: gimp was gone after a restart and nothing said so (plugin/index.js loadDesired; capctl.py desired).
// The plugin runs against a scripted host and a stub capctl: no registry, no servers.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import plugin from '../plugin/index.js'

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'capkernel-not-served-'))
test.after(() => fs.rmSync(dir, { recursive: true, force: true }))
const withheld = { version: '0.1.17-272c82e028bd', needs_approval_for: ['units', 'gui'] }
const stub = (name, desired, inspect = { ok: true, capabilities: [], ledger: [] }) => {
  const file = path.join(dir, `${name}.py`)
  fs.writeFileSync(file, `import json, sys\nprint(json.dumps(${JSON.stringify(JSON.stringify(desired))} if sys.argv[1] == "desired" else ${JSON.stringify(JSON.stringify(inspect))})[1:-1].replace('\\\\"', '"'))\n`)
  return file
}

async function host(capctl) {
  const defs = [], servers = [], lines = []
  const ctx = {
    options: { capctl },
    mcp: { transform: async (fn) => { fn({ set: (id) => servers.push(id) }); return () => {} }, list: async () => ({ data: [] }) },
    tool: { transform: async (fn) => { fn({ add: (def) => defs.push(def) }); return () => {} }, hook: async () => () => {}, list: async () => [] },
    session: { hook: async () => () => {} },
  }
  const original = console.error
  console.error = (...args) => lines.push(args.join(' '))
  try { await plugin.setup(ctx) } finally { console.error = original }
  return { defs, servers, lines }
}

test('a withheld capability is not registered, and the log says which one and what it needs', async () => {
  const server = { version: 'v1', config: { type: 'local', command: ['true'], codemode: false }, expected_tools: [] }
  const h = await host(stub('withheld', { ok: true, servers: { kdenlive: server }, withheld: { gimp: withheld } }))
  assert.deepEqual(h.servers, ['kdenlive'])
  assert.deepEqual(h.lines, ['[capability-kernel] gimp 0.1.17-272c82e028bd is not served: it needs approval for units, gui'])
})

test('nothing withheld, nothing logged', async () => {
  const h = await host(stub('plain', { ok: true, servers: {}, withheld: {} }))
  assert.deepEqual(h.lines, [])
})

test('a registry that refuses to answer serves nothing and the log says why', async () => {
  const refused = { ok: false, error: { code: 'ACCOUNT_HOME_UNKNOWN', message: 'the home of uid 65534 is /nonexistent, which does not exist. Nothing was read or changed.' } }
  const h = await host(stub('refused', refused))
  assert.deepEqual(h.servers, [])
  assert.equal(h.lines.length, 1)
  assert.match(h.lines[0], /^\[capability-kernel\] no capability is served: ACCOUNT_HOME_UNKNOWN: the home of uid 65534 is \/nonexistent/)
})

test('capability_inspect shows a capability that is not served, with what it needs', async () => {
  const shown = { id: 'gimp', state: 'active', active: withheld.version, description: 'GIMP', tools: ['image_open'], permissions: { units: true, gui: true },
    versions: {}, withheld, consecutive_failures: 0, last_failures: [], fixes: [], lessons: [] }
  const h = await host(stub('inspect', { ok: true, servers: {}, withheld: { gimp: withheld } }, { ok: true, capabilities: [shown], ledger: [] }))
  const inspect = h.defs.find((def) => def.name === 'capability_inspect')
  const result = await inspect.execute({ id: 'gimp' }, { sessionID: 's1' })
  assert.match(JSON.stringify(result), /NOT SERVED: 0\.1\.17-272c82e028bd needs approval for units, gui \(capability_escalate asks the user\)/)
  // the list of all capabilities, without an id, says it too
  assert.match(JSON.stringify(await inspect.execute({}, { sessionID: 's1' })), /- gimp: active but NOT SERVED \(needs approval\), active 0\.1\.17/)
})
