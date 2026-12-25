// A loaded host and the configuration its admission rests on (review 43b, finding 4; review 42b, finding 8). The account's admission holds only
// while a governed configuration loads this kernel and none starts an older one (capctl admission_problem); a host that loaded while it held must
// not go on making calls on it once an entry is removed or replaced, though no registry file changed. Real capctl (kernel_host.mjs), a root the
// older kernel had a registry in (taken over, admission established), and a COPY of the real 0.1.8 plugin for the replacement entry.
import './isolate.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { addVersion, host, scratch } from './kernel_host.mjs'

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const OLD = path.join(os.userInfo().homedir, '.local/share/opencode-capability-kernel/releases/0.1.8-3b80ef73dcbc')
const call = (id) => ({ tool: 'probe_ping', sessionID: 's', id })
const before = (h, id) => h.hooks['execute.before'](call(id))
const after = (h, id) => h.hooks['execute.after']({ ...call(id), status: 'completed', result: { content: [{ type: 'text', text: 'pong' }] } })
const capctl = (root, ...args) => JSON.parse(execFileSync('/usr/bin/python3', ['-I', '-B', path.join(REPO, 'capkit', 'capctl.py'), ...args],
  { env: { ...process.env, OPENCODE_CAP_ROOT: root }, encoding: 'utf8' }).trim().split('\n').pop())

/** A root the older kernel served `one` from, taken over, the admission established at `governed`, and this kernel's own `two` served.
 * `plugin(env)`: the plugin folder the governed configuration names (this repository's, or a copy of this kernel made in the scratch folder). */
const admitted = (t, plugin = () => path.join(REPO, 'plugin')) => {
  const env = scratch('capkernel-admission-')
  t.after(() => env.dispose())
  const old = path.join(env.dir, 'old-0.1.8')
  fs.cpSync(OLD, old, { recursive: true, verbatimSymlinks: true })
  const one = addVersion(env.root, 'probe', '0.0.1', { active: true, built: 1, legacy: true }) // what the older kernel serves
  assert.equal(capctl(env.root, 'desired').servers.probe.version, one, 'taken over')
  const governed = path.join(env.dir, 'config', 'opencode', 'opencode.jsonc')
  fs.mkdirSync(path.dirname(governed), { recursive: true })
  const good = JSON.stringify({ plugin: [{ package: plugin(env), options: { root: env.root } }] })
  fs.writeFileSync(governed, good)
  const est = capctl(env.root, 'admission', '--establish', '--config', governed)
  assert.equal(est.ok, true, JSON.stringify(est))
  const two = addVersion(env.root, 'probe', '0.0.2', { active: true, built: 2 }) // this kernel's own: served only under the admission
  return { env, old, one, two, governed, good }
}

test('review 43b, finding 4: a host that watches stops serving by itself once the entry is removed', { skip: !fs.existsSync(OLD) && 'no 0.1.8 here' }, async (t) => {
  const { env, two, governed, good } = admitted(t)
  const h = await host(env, { options: { watchMs: 200 } })
  t.after(() => h.dispose?.())
  assert.equal(h.serving('probe'), two)
  fs.writeFileSync(governed, JSON.stringify({ plugin: [] }))
  const t0 = Date.now()
  while (h.serving('probe') !== null && Date.now() - t0 < 30000) await new Promise((r) => setTimeout(r, 100))
  assert.equal(h.serving('probe'), null, 'the watcher saw the configuration change and the record no longer admits `two`')
  fs.writeFileSync(governed, good)
  while (h.serving('probe') !== two && Date.now() - t0 < 60000) await new Promise((r) => setTimeout(r, 100))
  assert.equal(h.serving('probe'), two, 'and serves it again once the entry is back')
})

test('review 43b, finding 4: an entry removed or replaced in the governed configuration stops the next call of a loaded host', { skip: !fs.existsSync(OLD) && 'no 0.1.8 here' }, async (t) => {
  const { env, old, two, governed, good } = admitted(t)
  const h = await host(env) // watchMs 0: only the call gate looks
  assert.equal(h.serving('probe'), two)
  await before(h, 'c-1')
  await after(h, 'c-1')

  const recordFiles = ['kernel/events.jsonl', 'kernel/state.json', 'registry.json.fenced'].map((f) => path.join(env.root, f))
  const stamp = () => recordFiles.map((f) => { const s = fs.statSync(f, { bigint: true }); return `${s.ino}:${s.mtimeNs}:${s.size}` }).join('|')
  const records = stamp()
  const cases = {
    'the entry removed': JSON.stringify({ plugin: [] }),
    'the entry replaced by the real 0.1.8': JSON.stringify({ plugin: [{ package: path.join(old, 'plugin'), options: { root: env.root } }] }),
    'the entry replaced by a folder that loads nothing': JSON.stringify({ plugin: [{ package: path.join(env.dir, 'nothing'), options: { root: env.root } }] }),
  }
  let n = 0
  for (const [what, text] of Object.entries(cases)) {
    fs.writeFileSync(governed, text)
    await assert.rejects(before(h, `c-gone-${n}`), /NOT_SERVED/, `${what}: the next call is not made on the admission the host loaded with`)
    await after(h, `c-gone-${n++}`)
    assert.equal(h.serving('probe'), null, `${what}: and the host no longer serves it`)
    fs.writeFileSync(governed, good)
    await h.call('capability_inspect', {}) // the entry back: the next look (here the agent's; the watcher's in a host that runs one) serves it again
    await before(h, `c-back-${n}`)
    assert.equal(h.serving('probe'), two, `${what}, then back: served again`)
    await after(h, `c-back-${n++}`)
  }
  assert.equal(stamp(), records, 'no registry file changed: only the configuration did')
})

// --- review 44b, finding 6: the watch is what the CURRENT answer resolved --------------------------------------------------------------------------
const VALID = '// OpenCode V2 local-directory discovery resolves server.js before index.js.\nexport { default } from "./index.js"\n'
/** A copy of this kernel (capkit/ and plugin/) at `at`, its plugin folder returned. */
const kernelCopy = (at) => {
  for (const d of ['capkit', 'plugin']) fs.cpSync(path.join(REPO, d), path.join(at, d), { recursive: true, filter: (f) => !f.includes('__pycache__') })
  return path.join(at, 'plugin')
}
const recordStamp = (env) => ['kernel/events.jsonl', 'kernel/state.json', 'registry.json.fenced'].map((f) => path.join(env.root, f))
  .map((f) => { const s = fs.statSync(f, { bigint: true }); return `${s.ino}:${s.mtimeNs}:${s.size}` }).join('|')
/** Rewrites a file IN PLACE (same inode; its folder's mtime does not change). */
const inPlace = (file, text) => { const fd = fs.openSync(file, 'r+'); try { fs.ftruncateSync(fd, 0); fs.writeSync(fd, text, 0) } finally { fs.closeSync(fd) } }

test('review 44b, finding 6: index-only, a valid server.js added, then emptied in place: the next call asks again and is refused', { skip: !fs.existsSync(OLD) && 'no 0.1.8 here' }, async (t) => {
  let plugin
  const { env, two } = admitted(t, (e) => { plugin = kernelCopy(path.join(e.dir, 'kernel-a')); fs.rmSync(path.join(plugin, 'server.js')); return plugin })
  const records = recordStamp(env)
  const h = await host(env) // watchMs 0: only the call gate looks
  assert.equal(h.serving('probe'), two, 'established with the index-only plugin')
  await before(h, 'c-1'); await after(h, 'c-1')
  const server = path.join(plugin, 'server.js')
  fs.writeFileSync(server, VALID) // a new name in the folder: the folder changed, the next call asks, and the answer resolves server.js now
  await before(h, 'c-2'); await after(h, 'c-2')
  assert.equal(h.serving('probe'), two, 'the valid re-export added: still served')
  const ino = fs.statSync(server).ino, folder = fs.statSync(plugin).mtimeMs
  inPlace(server, '')
  assert.equal(fs.statSync(server).ino, ino, 'the same file')
  assert.equal(fs.statSync(plugin).mtimeMs, folder, 'its folder unchanged')
  await assert.rejects(before(h, 'c-3'), /NOT_SERVED/, 'the server.js the current answer resolved was emptied: that answer no longer stands')
  await after(h, 'c-3')
  assert.equal(h.serving('probe'), null, 'and the host no longer serves it')
  inPlace(server, VALID)
  await h.call('capability_inspect', {}) // a call of a capability no longer served passes no gate: the next look (the agent's here) serves it again
  await before(h, 'c-4'); await after(h, 'c-4')
  assert.equal(h.serving('probe'), two, 'the re-export back: served again')
  assert.equal(recordStamp(env), records, 'no registry file changed: only the plugin folder did')
})

test('review 44b, finding 6: the configuration switched from kernel A to a valid B, then B altered: the next call asks again and is refused', { skip: !fs.existsSync(OLD) && 'no 0.1.8 here' }, async (t) => {
  const { env, two, governed } = admitted(t, (e) => kernelCopy(path.join(e.dir, 'kernel-a')))
  const b = kernelCopy(path.join(env.dir, 'kernel-b'))
  const records = recordStamp(env)
  const h = await host(env)
  assert.equal(h.serving('probe'), two)
  await before(h, 'c-1'); await after(h, 'c-1')
  fs.writeFileSync(governed, JSON.stringify({ plugin: [{ package: b, options: { root: env.root } }] }))
  await before(h, 'c-2'); await after(h, 'c-2')
  assert.equal(h.serving('probe'), two, 'B is a complete host of this kernel: served')
  const asked = () => h.calls().filter((c) => c[0] === 'desired').length, was = asked()
  await before(h, 'c-2b'); await after(h, 'c-2b')
  assert.equal(asked(), was, "nothing changed: the watch (B's files as this host sees them) matches, and the call asks nothing again")
  const alterations = {
    "B's server.js emptied in place": [path.join(b, 'server.js'), ''],
    "B's index.js cut off after its declaration, in place": [path.join(b, 'index.js'), (x) => x.slice(0, x.indexOf('export const HOST_PROTOCOL = 1') + 'export const HOST_PROTOCOL = 1\n'.length)],
    "B's discovery.js emptied in place": [path.join(b, 'discovery.js'), ''],
  }
  let n = 3
  for (const [what, [file, change]] of Object.entries(alterations)) {
    const was = fs.readFileSync(file, 'utf8')
    inPlace(file, typeof change === 'function' ? change(was) : change)
    await assert.rejects(before(h, `c-${n}`), /NOT_SERVED/, `${what}: the next call is not made on the answer that resolved B`)
    await after(h, `c-${n++}`)
    assert.equal(h.serving('probe'), null, `${what}: no longer served`)
    inPlace(file, was)
    await h.call('capability_inspect', {})
    await before(h, `c-${n}`); await after(h, `c-${n++}`)
    assert.equal(h.serving('probe'), two, `${what}, then put back: served again`)
  }
  assert.equal(recordStamp(env), records, 'no registry file changed')
})
