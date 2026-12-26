// A capability the registry does not let run leaves a line in the service log, and capability_inspect says why.
// 2026-11-21: gimp was gone after a restart and nothing said so (plugin/index.js loadDesired; capctl.py desired).
// The plugin runs against a scripted host and a stub capctl: no registry, no servers.
import './isolate.mjs'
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
  assert.deepEqual(h.lines, ['[capability-kernel] gimp is not served: 0.1.17-272c82e028bd needs the user\'s approval for units, gui (capability_escalate asks them)'])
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
  assert.match(JSON.stringify(result), /NOT SERVED: 0\.1\.17-272c82e028bd needs the user's approval for units, gui \(capability_escalate asks them\)/)
  // the list of all capabilities, without an id, says it too
  assert.match(JSON.stringify(await inspect.execute({}, { sessionID: 's1' })), /- gimp: active but NOT SERVED \(needs approval\), active 0\.1\.17/)
})

test('what the older kernel changed after a rollback is said once, with how to take it in; this kernel\'s state is what is served', async () => {
  // 2026-12-15: after a rollback to 0.1.8 and an upgrade again there is no second takeover (capctl take_over): the state wins, and the person is told
  const server = { version: 'v2', config: { type: 'local', command: ['true'], codemode: false }, expected_tools: [] }
  const drift = [{ id: 'kdenlive', there: { active: 'v1', state: 'active', pinned: null }, here: { active: 'v2', state: 'active', pinned: null }, versions_only_there: ['v3'], import: 'capctl takeover --again --id kdenlive' },
    { id: 'maker', only_there: true, there: { active: 'm1', state: 'active', pinned: null }, import: 'capctl takeover --again' }]
  const file = stub('drift', { ok: true, servers: { kdenlive: server }, withheld: {}, legacy_drift: drift })
  const h = await host(file)
  assert.deepEqual(h.servers, ['kdenlive'])
  assert.equal(h.lines.length, 1, h.lines.join('\n'))
  assert.match(h.lines[0], /kdenlive is v1 \(active\) there and v2 \(active\) here, versions only there: v3 \(`capctl takeover --again --id kdenlive` takes it as it is there\)/)
  assert.match(h.lines[0], /maker is only there \(m1, active; `capctl takeover --again` takes it in\)/)
  // asked again (the next look at the registry): not said again
  const inspect = h.defs.find((def) => def.name === 'capability_inspect')
  const first = JSON.stringify(await inspect.execute({}, { sessionID: 's1' }))
  assert.match(first, /SETTLED the older capability kernel's registry changed/)
  assert.doesNotMatch(JSON.stringify(await inspect.execute({}, { sessionID: 's1' })), /older capability kernel/)
})
