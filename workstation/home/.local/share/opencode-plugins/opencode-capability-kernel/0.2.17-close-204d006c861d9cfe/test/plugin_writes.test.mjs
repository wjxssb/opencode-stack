// The plugin, made in a test, writes nothing outside the folders the test gave it (2026-12-15: node tests left host notes in the account's
// ~/.local/share/opencode-capabilities/hosts, by the plugin's default root). Every write of the process and its children (capctl) is traced.
import './isolate.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { execFileSync, spawnSync } from 'node:child_process'

const strace = ['/usr/bin/strace', '/bin/strace'].find((p) => fs.existsSync(p))
const HERE = import.meta.dirname

// a child that makes the plugin, activates a capability, looks at it, and ends it; it says which folders are its own
const CHILD = `
import { scratch, addVersion, host } from ${JSON.stringify(path.join(HERE, 'kernel_host.mjs'))}
import { isolated } from ${JSON.stringify(path.join(HERE, 'isolate.mjs'))}
const env = scratch('capkernel-writes-')
const mode = process.argv[2]
import fs from 'node:fs'
import path from 'node:path'
if (mode === 'default') { // the plugin's own default: under HOME (the test's)
  delete process.env.OPENCODE_CAP_ROOT
  env.root = path.join(process.env.HOME, '.local/share/opencode-capabilities')
  fs.mkdirSync(env.root, { recursive: true })
}
addVersion(env.root, 'probe', '0.0.1', { built: 1, active: true })
const two = addVersion(env.root, 'probe', '0.0.2', { built: 2 })
const h = await host(env, mode === 'default' ? { options: { root: undefined } } : {})
await h.call('capability_inspect', {})
await h.call('capability_activate', { id: 'probe', version: two })
await h.call('capability_control', { id: 'probe', op: 'disable' })
await h.dispose?.()
console.log(JSON.stringify({ own: [env.dir, isolated] }))
`

const WRITES = /^(\d+\s+)?(openat|open|creat|mkdir|mkdirat|rename|renameat|renameat2|unlink|unlinkat|rmdir|link|linkat|symlink|symlinkat|chmod|fchmodat|fchmodat2|truncate|utimensat|chown|fchownat|lchown)\(/

/** The paths written by a traced run: opens for writing, and every call that makes, moves, removes or changes an entry. */
function written(log, cwd) {
  const out = []
  for (const line of fs.readFileSync(log, 'utf8').split('\n')) {
    const m = line.match(WRITES)
    if (!m || / = -1 /.test(line)) continue
    const call = m[2]
    if ((call === 'openat' || call === 'open') && !/O_WRONLY|O_RDWR|O_CREAT|O_TRUNC/.test(line)) continue
    for (const [, p] of line.matchAll(/"((?:[^"\\]|\\.)*)"/g)) {
      if (call === 'symlink' || call === 'symlinkat') { if (line.indexOf(`"${p}"`) === line.indexOf('"')) continue } // the link's text is no path written
      out.push(path.resolve(cwd, p))
    }
  }
  return out
}

for (const mode of ['root', 'default']) {
  test(`the plugin writes nothing outside its test's folders (${mode === 'root' ? 'root from the test' : 'its default root, under HOME'})`, { skip: !strace && 'no strace' }, (t) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'capkernel-trace-'))
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }))
    const child = path.join(dir, 'child.mjs'), log = path.join(dir, 'trace.log')
    fs.writeFileSync(child, CHILD)
    const r = spawnSync(strace, ['-f', '-qq', '-o', log, '-e', 'trace=%file', process.execPath, child, mode],
      { cwd: dir, env: { ...process.env, HOME: process.env.HOME }, encoding: 'utf8', timeout: 240_000 })
    assert.equal(r.status, 0, `${r.stderr}`)
    const { own } = JSON.parse(r.stdout.trim().split('\n').at(-1))
    // '/newroot': bwrap's own root, a tmpfs in the private mount namespace of a sandbox (capctl looks below the project in one: view)
    const allowed = [...own, dir, '/dev/', '/proc/', '/newroot/'].map((p) => p.endsWith('/') ? p.slice(0, -1) : p).map((p) => (fs.existsSync(p) ? fs.realpathSync.native(p) : path.resolve(p)))
    const outside = [...new Set(written(log, dir))].filter((p) => !allowed.some((a) => p === a || p.startsWith(a + '/') || (a === '/dev' && p.startsWith('/dev/'))))
    assert.deepEqual(outside, [], 'written outside the test\'s folders')
    assert.ok(written(log, dir).some((p) => p.endsWith(path.join('kernel', 'state.json'))), 'capctl\'s own writes are seen (the trace follows children)')
    // and the account's own root is as it was: no host note there
    const account = path.join(os.userInfo().homedir, '.local/share/opencode-capabilities/hosts')
    assert.equal(written(log, dir).some((p) => p.startsWith(account)), false)
  })
}

test('the tracer sees a write outside (the check is not blind)', { skip: !strace && 'no strace' }, (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'capkernel-trace-'))
  const other = fs.mkdtempSync(path.join(os.tmpdir(), 'capkernel-trace-other-'))
  t.after(() => { fs.rmSync(dir, { recursive: true, force: true }); fs.rmSync(other, { recursive: true, force: true }) })
  const log = path.join(dir, 'trace.log')
  execFileSync(strace, ['-f', '-qq', '-o', log, '-e', 'trace=%file', process.execPath, '-e', `require('fs').writeFileSync(${JSON.stringify(path.join(other, 'x'))}, '1')`])
  assert.ok(written(log, dir).includes(path.join(other, 'x')))
})
