// Review 41b, finding 2: what the plugin runs for the kernel runs outside every sandbox. A program it names by its name alone is looked up on the
// host's search path, which may lead into a folder an agent writes; it must start each by its absolute path. Real plugin, real capctl.
import './isolate.mjs'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { addVersion, host, scratch } from './kernel_host.mjs'

test('the plugin starts no program of the kernel through the search path, even when told its name alone', async (t) => {
  const env = scratch('capkernel-hostprog-')
  t.after(env.dispose)
  // A bin/ directory can denote an entire runtime installation. Use a standalone executable here
  // so the expected approval always names exactly this file, independent of the temporary root.
  const planted = path.join(env.dir, 'project-of-an-agent', 'tools'), ran = path.join(env.dir, 'ran')
  fs.mkdirSync(planted, { recursive: true })
  for (const name of ['python3', 'python', 'systemctl', 'systemd-run', 'bwrap', 'env']) {
    fs.writeFileSync(path.join(planted, name), `#!/bin/sh\necho ${name} "$@" >> ${JSON.stringify(ran)}\nexec /usr/bin/${name === 'python' ? 'python3' : name} "$@"\n`, { mode: 0o755 })
  }
  const ver = addVersion(env.root, 'ruler', '0.0.1', { active: true })
  const was = process.env.PATH
  t.after(() => { process.env.PATH = was })
  process.env.PATH = `${planted}:${was}`
  const h = await host(env, { options: { python: 'python3' } }) // capctl: what is served
  // Review 47b, finding 1: the version's own bare `python3` is found on that search path too, in a folder outside the system; it is not
  // started on it unasked (until then it was, and that folder was shown to it): it is withheld until the person says yes to that interpreter.
  assert.equal(h.serving('ruler'), null)
  const seen = await h.call('capability_inspect', { id: 'ruler' }) // capctl again
  const withheld = seen.output.capabilities.find((cap) => cap.id === 'ruler').withheld
  assert.deepEqual(withheld.needs_approval_for, [`interpreter:${path.join(planted, 'python3')}`])
  assert.ok(ver)
  const calls = h.calls().map((x) => x[0])
  assert.ok(calls.includes('desired') && calls.includes('inspect'), `capctl ran: ${calls}`)
  assert.equal(fs.existsSync(ran) ? fs.readFileSync(ran, 'utf8') : '', '', 'nothing of the search path ran')
})
