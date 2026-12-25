// The one serving authority, as hosts keep it (review 42b, findings 5 and 6; capctl "the one serving authority", plugin "the call gate").
// Two hosts of this kernel on one registry, real capctl (kernel_host.mjs): a host's trial is its own and no ordinary call reaches it; every
// call, in every host, runs on the version the record serves while it runs; a change of what is served waits for the calls that run on what it
// replaces; and the verified step checks the version again.
import './isolate.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { addVersion, host, ledger, registry, scratch } from './kernel_host.mjs'

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const until = async (check, what, ms = 60000) => {
  const t0 = Date.now()
  while (!check()) { if (Date.now() - t0 > ms) throw new Error(`timed out: ${what}`); await sleep(50) }
}
/** Whether a promise settles within `ms` (true) or is still pending then (false). */
const within = (p, ms) => Promise.race([p.then(() => true, () => true), sleep(ms).then(() => false)])
const call = (h, id) => ({ tool: 'probe_ping', sessionID: 's', id })
const before = (h, id) => h.hooks['execute.before'](call(h, id))
const after = (h, id) => h.hooks['execute.after']({ ...call(h, id), status: 'completed', result: { content: [{ type: 'text', text: 'pong' }] } })
/** The version the record serves: what every call must run on. */
const recorded = (root) => { const c = registry(root).capabilities.probe; return c.state === 'active' ? c.active : null }

const setup = async (t, env0 = {}) => {
  const saved = Object.fromEntries(Object.keys(env0).map((k) => [k, process.env[k]]))
  Object.assign(process.env, env0) // what the hosts made now give the capctl they start (OPENCODE_CAP_*)
  t.after(() => { for (const [k, v] of Object.entries(saved)) if (v === undefined) delete process.env[k]; else process.env[k] = v })
  const env = scratch('capkernel-authority-')
  t.after(() => env.dispose())
  const one = addVersion(env.root, 'probe', '0.0.1', { active: true, built: 1 })
  const two = addVersion(env.root, 'probe', '0.0.2', { built: 2 })
  const h2 = await host(env)
  const h1 = await host(env) // made last: the faults it is given are the ones its capctl reads
  return { env, one, two, h1, h2 }
}

test('review 42b, finding 6: a trial is its host\'s alone, and every host makes a call only on what the record serves', async (t) => {
  const { env, one, two, h1, h2 } = await setup(t)
  const go = path.join(env.dir, 'verify')
  h1.fault({ verified: `hold ${go}` }) // host 1 paused before its verified step: its trial is up, the record serves `one`
  const activation = h1.call('capability_activate', { id: 'probe', version: two })
  await until(() => h1.calls().some((c) => c[0] === 'verified'), 'host 1 at its verified step')
  assert.equal(h1.serving('probe'), two, 'host 1 runs its trial')
  assert.equal(recorded(env.root), one)

  await before(h2, 'c-2a') // host 2: at once, on what the record serves
  assert.equal(h2.serving('probe'), recorded(env.root))
  await after(h2, 'c-2a')
  const held = before(h1, 'c-1a') // host 1: no ordinary call reaches its trial
  assert.equal(await within(held, 2000), false, 'a call in host 1 waits while its trial runs')

  fs.writeFileSync(go, '')
  const r = (await activation).output
  assert.equal(r.ok, true, JSON.stringify(r))
  await held
  assert.deepEqual([h1.serving('probe'), recorded(env.root)], [two, two], 'then it is made, on what the record serves')
  await after(h1, 'c-1a')

  // host 2 has not looked since (it follows nothing by itself here: watchMs 0): its next call follows the record before it is made
  assert.equal(h2.serving('probe'), one)
  await before(h2, 'c-2b')
  assert.deepEqual([h2.serving('probe'), recorded(env.root)], [two, two], 'host 2 serves the call on what the record serves')
  await after(h2, 'c-2b')

  // a removal elsewhere: the next call is refused, never made on what is no longer served
  assert.equal((await h1.call('capability_control', { id: 'probe', op: 'disable' })).output.ok, true)
  await assert.rejects(before(h2, 'c-2c'), /NOT_SERVED/)
  await after(h2, 'c-2c')
  assert.equal(h2.serving('probe'), null)
})

test('review 42b, finding 6: a change of what is served waits for the calls other hosts run on what it replaces', async (t) => {
  const { env, one, two, h1, h2 } = await setup(t, { OPENCODE_CAP_DRAIN_WAIT: '3' })
  await before(h2, 'long') // a call in flight in host 2, on `one`
  const r = (await h1.call('capability_activate', { id: 'probe', version: two })).output
  assert.equal(r.ok, false, JSON.stringify(r))
  assert.equal(r.error.cause, 'BUSY', JSON.stringify(r.error))
  assert.deepEqual([recorded(env.root), h1.serving('probe'), h2.serving('probe')], [one, one, one], 'never `two` while a call runs on `one`')

  const again = h1.call('capability_activate', { id: 'probe', version: two })
  await until(() => h1.calls().filter((c) => c[0] === 'verified').length === 2, 'host 1 at its verified step again')
  await sleep(500)
  assert.equal(recorded(env.root), one, 'it waits for the call')
  const ended = Date.now() / 1000
  await after(h2, 'long')
  const done = (await again).output
  assert.equal(done.ok, true, JSON.stringify(done))
  const made = ledger(env.root).filter((e) => e.op === 'activate').at(-1)
  assert.ok(made.ts >= ended - 0.05, `the verified entry (${made.ts}) is appended after the call ended (${ended})`)
})

test('review 42b, finding 5: a version that stops meeting its preconditions during its trial is not made what is served', async (t) => {
  const { env, one, two, h1 } = await setup(t)
  let tampered = false
  h1.broken = (s) => {
    if (s.version === two && !tampered) { tampered = true; fs.appendFileSync(path.join(env.root, 'kernel', 'packages', 'probe', two, 'server.py'), '# changed during its trial\n') }
    return false
  }
  const r = (await h1.call('capability_activate', { id: 'probe', version: two })).output
  assert.equal(tampered, true)
  assert.equal(r.ok, false, JSON.stringify(r))
  assert.equal(r.error.cause, 'PACKAGE_CHANGED', JSON.stringify(r.error))
  assert.deepEqual([recorded(env.root), h1.serving('probe')], [one, one])
})
