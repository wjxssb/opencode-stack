// Review 40b, finding 1: python reads code to run at its start from the caller's environment (sitecustomize or usercustomize on PYTHONPATH,
// PYTHONSTARTUP, the user site). The host's environment may name a folder of a project an agent writes; nothing found there may run when the
// plugin starts a python program of the kernel's (capctl, the check of what a version uses before a call). Real plugin, real capctl.
import './isolate.mjs'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { addVersion, host, scratch } from './kernel_host.mjs'

const REPO = path.resolve(import.meta.dirname, '..')

test('no python program the plugin starts runs startup code from the host\'s environment', async (t) => {
  const env = scratch('capkernel-pystart-')
  t.after(env.dispose)
  const planted = path.join(env.dir, 'project-of-an-agent'), ran = path.join(env.dir, 'ran')
  fs.mkdirSync(path.join(planted, 'user'), { recursive: true })
  const sentinel = `import sys\nopen(${JSON.stringify(ran)}, "a").write(" ".join(sys.argv) + "\\n")\n`
  for (const name of ['sitecustomize.py', 'usercustomize.py', 'startup.py']) fs.writeFileSync(path.join(planted, name), sentinel)
  // a version with a record of what it uses outside itself: the plugin checks it before each call (movedUnder)
  const rows = path.join(env.dir, 'rows')
  fs.mkdirSync(rows)
  fs.writeFileSync(path.join(rows, 'a.csv'), '1\n')
  const ver = addVersion(env.root, 'ruler', '0.0.1', { active: true, record: { data: [rows] } })
  const record = path.join(env.root, 'kernel', 'packages', 'ruler', ver, '.runtime', 'as-tested.json')
  execFileSync('python3', ['-B', '-c', 'import json,sys; sys.path.insert(0, sys.argv[1]); from capkit import closure as c; open(sys.argv[2], "w").write(json.dumps(c.record_of({}, {}, [sys.argv[3]])))',
    REPO, record, rows])
  // the sentinel works: a python started as python is, with this environment, runs it
  const was = { PYTHONPATH: process.env.PYTHONPATH, PYTHONSTARTUP: process.env.PYTHONSTARTUP, PYTHONUSERBASE: process.env.PYTHONUSERBASE }
  t.after(() => { for (const [k, v] of Object.entries(was)) if (v === undefined) delete process.env[k]; else process.env[k] = v })
  Object.assign(process.env, { PYTHONPATH: planted, PYTHONSTARTUP: path.join(planted, 'startup.py'), PYTHONUSERBASE: path.join(planted, 'user') })
  execFileSync('/usr/bin/python3', ['-B', '-c', 'pass'])
  assert.match(fs.readFileSync(ran, 'utf8'), /-c/, 'the planted sitecustomize runs in a python that is not isolated')
  fs.rmSync(ran)

  const h = await host(env) // capctl: what is served
  assert.equal(h.serving('ruler'), ver)
  await h.call('capability_inspect', { id: 'ruler' }) // capctl again
  const callTo = async () => { const e = { tool: 'ruler_ping', sessionID: 's', id: `c${Math.random()}` }
    try { await h.hooks['execute.before'](e) } catch (error) { await h.hooks['execute.after']({ ...e, status: 'error', error }); return error.message }
    await h.hooks['execute.after']({ ...e, status: 'completed', result: { content: [] } }) }
  assert.equal(await callTo(), undefined) // the check of what it uses, before the call
  fs.writeFileSync(path.join(rows, 'plugin.py'), 'N = 3\n')
  assert.match(await callTo(), /^PROGRAM_CHANGED: .*plugin\.py/, 'the check ran (and saw code where it reads data)')
  const calls = h.calls().map((x) => x[0])
  assert.ok(calls.includes('desired') && calls.includes('inspect'), `capctl ran: ${calls}`)
  assert.equal(fs.existsSync(ran) ? fs.readFileSync(ran, 'utf8') : '', '', 'nothing planted ran')
})
