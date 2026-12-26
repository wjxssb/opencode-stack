// A name belongs to whoever registered it. Core drops BOTH servers when two share a namespace and BOTH tools when two
// share a name (core/src/tool/mcp.ts), and a capability registered under a configured server's name replaces it, so a
// collision must be found before anything is swapped. Real capctl, scripted host (kernel_host.mjs).
import './isolate.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import { scratch, addVersion, registry, host } from './kernel_host.mjs'

const env = (t) => { const e = scratch('capkernel-names-'); t.after(() => e.dispose()); return e }
const activate = async (h, id) => (await h.call('capability_activate', { id })).output

test('the same server name: the configured server keeps its name and its tools', async (t) => {
  const e = env(t)
  addVersion(e.root, 'web', '0.0.1', { tools: ['open'] })
  const h = await host(e, { configured: { web: ['open', 'click'] } })
  const r = await activate(h, 'web')
  assert.equal(r.ok, false, JSON.stringify(r))
  assert.equal(r.error.code, 'SERVER_NAME_COLLISION')
  assert.match(r.error.message, /web/)
  assert.equal(h.serving('web'), 'configuration')
  assert.ok(h.callable('web_open') && h.callable('web_click'))
  assert.equal(registry(e.root).capabilities.web.active, null)
})

test('a server name that becomes the same one in a tool name counts as the same', async (t) => {
  const e = env(t)
  addVersion(e.root, 'my-tool', '0.0.1')
  const h = await host(e, { configured: { 'my tool': ['ping'] } })
  // "my tool" -> my_tool, "my-tool" keeps its hyphen: two names, both allowed
  assert.equal((await activate(h, 'my-tool')).ok, true)
  assert.ok(h.callable('my_tool_ping') && h.callable('my-tool_ping'))
})

test('a tool name another server already has: refused, and that tool still works', async (t) => {
  const e = env(t)
  addVersion(e.root, 'media', '0.0.1', { tools: ['x_look', 'fresh'] })
  const h = await host(e, { configured: { media_x: ['look'] } })
  assert.ok(h.callable('media_x_look'))
  const r = await activate(h, 'media')
  assert.equal(r.ok, false, JSON.stringify(r))
  assert.equal(r.error.code, 'TOOL_NAME_COLLISION')
  assert.match(r.error.message, /media_x_look/)
  assert.match(r.error.message, /server media_x/)
  assert.ok(h.callable('media_x_look'))
})

test('a tool name Core itself has: refused', async (t) => {
  const e = env(t)
  addVersion(e.root, 'obligation', '0.0.1', { tools: ['read'] })
  const h = await host(e, { builtin: ['shell', 'obligation_read'] })
  const r = await activate(h, 'obligation')
  assert.equal(r.error?.code, 'TOOL_NAME_COLLISION')
  assert.ok(h.callable('obligation_read'))
})

test('a capability\'s own running version is no collision', async (t) => {
  const e = env(t)
  addVersion(e.root, 'probe', '0.0.1', { active: true, built: 1, tools: ['ping', 'pong'] })
  const two = addVersion(e.root, 'probe', '0.0.2', { built: 2, tools: ['ping', 'extra'] })
  const h = await host(e)
  const r = await activate(h, 'probe')
  assert.equal(r.ok, true, JSON.stringify(r))
  assert.equal(h.serving('probe'), two)
  assert.ok(h.callable('probe_extra') && !h.callable('probe_pong'))
})

test('a tool that turns up only after the check is protected by the check after the swap', async (t) => {
  const e = env(t)
  addVersion(e.root, 'media', '0.0.1', { tools: ['x_look'] })
  const configured = { media_x: [] }
  const h = await host(e, { configured })
  const reload = h.reloads
  h.reloadFails = (n) => { if (n === reload + 1) configured.media_x = ['look', 'other']; return false }
  const r = await activate(h, 'media')
  // the other server announced its tools while this one was being swapped in: its tool must survive, not this one
  assert.equal(r.ok, false, JSON.stringify(r))
  assert.ok(h.callable('media_x_look'))
})

test('at start, an active capability whose name the configuration now uses leaves the configured server alone and is named', async (t) => {
  const e = env(t)
  addVersion(e.root, 'web', '0.0.1', { active: true, tools: ['open'] })
  const h = await host(e, { configured: { web: ['open', 'click'] } })
  assert.equal(h.serving('web'), 'configuration')
  const seen = await h.call('capability_inspect', { id: 'web' })
  assert.match(seen.content[0].text, /NOT SERVED: .*another MCP server named "?web/)
})

test('the command line check without owners protects names too (capctl plan --existing-tools)', async (t) => {
  const e = env(t)
  addVersion(e.root, 'web', '0.0.1', { tools: ['open'] })
  const { execFileSync } = await import('node:child_process')
  const plan = (names) => {
    try { return JSON.parse(execFileSync('python3', ['-B', new URL('../capkit/capctl.py', import.meta.url).pathname, 'plan', '--id', 'web', '--existing-tools', JSON.stringify(names)], { env: { ...process.env, OPENCODE_CAP_ROOT: e.root } })) }
    catch (error) { return JSON.parse(String(error.stdout)) }
  }
  assert.equal(plan(['web_open']).error?.code, 'TOOL_NAME_COLLISION')
  assert.equal(plan(['web_other']).ok, true)
})
