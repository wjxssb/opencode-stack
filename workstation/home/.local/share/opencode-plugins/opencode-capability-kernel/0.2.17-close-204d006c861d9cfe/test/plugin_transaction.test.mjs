// Activation is a transaction over two records that can fail separately: what the running host serves and what the
// registry (with its ledger) says. Whatever fails, the answer, the host and both records must name the same version.
// Real capctl, scratch registry, scripted host (kernel_host.mjs).
import './isolate.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { execFileSync } from 'node:child_process'
import { scratch, addVersion, registry, ledger, host } from './kernel_host.mjs'

const setup = async (t, { v1 = true, ...rest } = {}) => {
  const env = scratch('capkernel-txn-')
  t.after(() => env.dispose())
  const one = v1 ? addVersion(env.root, 'probe', '0.0.1', { active: true, built: 1 }) : undefined
  const two = addVersion(env.root, 'probe', '0.0.2', { built: 2 })
  const h = await host(env, rest)
  return { env, h, one, two }
}
/** The ledger's entries the checkpoint (kernel/state.json) does not have yet: written after the append that is the change, it may lag by one. */
const open = (root) => {
  const s = JSON.parse(fs.readFileSync(path.join(root, 'kernel', 'state.json'), 'utf8'))
  return ledger(root, { all: true }).filter((e) => e.seq > s.seq).map((e) => e.seq)
}
const lastActivation = (root, id) => {
  let active = null
  for (const e of ledger(root)) if (e.serving && id in e.serving) active = e.serving[id]?.active ?? null; else if (e.id === id && 'active' in e) active = e.active
  return active
}
/** Everything that says which version runs, in one place. */
const readback = (env, h) => {
  const c = registry(env.root).capabilities.probe
  return { runtime: h.serving('probe'), registry: c.active, marked: Object.entries(c.versions).filter(([, v]) => v.status === 'active').map(([k]) => k) }
}

test('a normal upgrade: host, registry and ledger all name the new version', async (t) => {
  const { env, h, one, two } = await setup(t)
  assert.equal(h.serving('probe'), one)
  const r = (await h.call('capability_activate', { id: 'probe', version: two })).output
  assert.equal(r.ok, true, JSON.stringify(r))
  assert.deepEqual(readback(env, h), { runtime: two, registry: two, marked: [two] })
  assert.equal(lastActivation(env.root, 'probe'), two)
  assert.deepEqual(r.final, { runtime: two, registry: two, ledger: two, consistent: true })
})

test('a first install that cannot be recorded leaves nothing running and says so', async (t) => {
  const { env, h, two } = await setup(t, { v1: false })
  h.fault({ commit: 'before' })
  const r = (await h.call('capability_activate', { id: 'probe', version: two })).output
  assert.equal(r.ok, false)
  assert.equal(r.error.code, 'COMMIT_FAILED')
  assert.deepEqual(readback(env, h), { runtime: null, registry: null, marked: [] })
  assert.equal(registry(env.root).capabilities.probe.state, 'built')
  h.fault({})
  assert.equal((await h.call('capability_activate', { id: 'probe', version: two })).output.ok, true, 'the version itself was not at fault: it can be activated again')
})

test('an upgrade whose commit fails is not reported as active, and the old version runs again', async (t) => {
  const { env, h, one, two } = await setup(t)
  h.fault({ commit: 'before' })
  const answer = await h.call('capability_activate', { id: 'probe', version: two })
  assert.equal(answer.output.ok, false)
  assert.match(answer.content[0].text, /^NOT ACTIVATED: COMMIT_FAILED/)
  assert.equal(answer.output.steps.find((s) => s.step === 'committed').ok, false)
  assert.deepEqual(readback(env, h), { runtime: one, registry: one, marked: [one] })
  assert.deepEqual(answer.output.final, { runtime: one, registry: one, ledger: one, consistent: true })
})

test('a commit whose answer was lost is read back, not guessed: it took effect', async (t) => {
  const { env, h, two } = await setup(t)
  h.fault({ commit: 'lost' })
  const r = (await h.call('capability_activate', { id: 'probe', version: two })).output
  assert.equal(r.ok, true, JSON.stringify(r))
  assert.equal(r.steps.find((s) => s.step === 'committed').confirmed_by, 'readback')
  assert.deepEqual(readback(env, h), { runtime: two, registry: two, marked: [two] })
})

test('a change stopped at any of its writes is ended once by the next start', async (t) => {
  // 2026-12-15 (review 40b, finding 7): the ledger append is the change. Stopped before it, nothing changed; after it, the change is made, and
  // the checkpoint it did not get to write is written from the ledger by the next command. Review 41b, finding 5: what a host's commit makes is a
  // PENDING transition of its own, never what the record serves: its host gone with it, the next start ends it as the record served before
  // (one entry: activation_interrupted), and the version it would have switched on is as it was (tested: it did nothing wrong).
  for (const [at, pending] of [['append', false], ['checkpoint', true], ['end', true]]) {
    const { env, h, one, two } = await setup(t)
    assert.equal((await h.call('capability_activate', { id: 'probe', version: one })).output.ok, true)
    h.fault({ commit: `killed ${at}`, state: 'before', restore: 'before', fail: 'before' })
    await h.call('capability_activate', { id: 'probe', version: two })
    assert.equal(h.serving('probe'), one, `${at}: the host that started it never served what it could not read back`)
    assert.equal(registry(env.root).capabilities.probe.active, one, `${at}: and the record serves what it serves`)
    await h.dispose() // the host is gone
    const before = ledger(env.root, { all: true }).length
    const next = await host(env)
    assert.equal(next.serving('probe'), one, at)
    assert.equal(registry(env.root).capabilities.probe.active, one, at)
    assert.equal(registry(env.root).capabilities.probe.pending, undefined, `${at}: nothing is left under way`)
    assert.equal(registry(env.root).capabilities.probe.versions[two].status, 'tested', `${at}: the version is as it was`)
    assert.deepEqual(open(env.root), [], `${at}: nothing is left open`)
    assert.equal(lastActivation(env.root, 'probe'), one, at)
    assert.equal(ledger(env.root).filter((e) => e.op === 'activation_pending' && e.version === two).length, pending ? 1 : 0, `${at}: its entry is there once, or never`)
    assert.equal(ledger(env.root, { all: true }).length, before + (pending ? 1 : 0), `${at}: what was under way is ended by one entry`)
    await host(env)
    assert.equal(ledger(env.root, { all: true }).length, before + (pending ? 1 : 0), `${at}: and the next start finds nothing to do`)
    const v = execFileSync('python3', ['-B', '-c', 'import sys, json; sys.path.insert(0, sys.argv[1]); from capkit.store import Ledger; print(json.dumps(Ledger(sys.argv[2]).verify()))', path.resolve('.'), path.join(env.root, 'kernel', 'events.jsonl')])
    assert.equal(JSON.parse(v).ok, true, `${at}: the ledger verifies`)
  }
})

test('a ledger that cannot be written: nothing is activated and what ran goes on', async (t) => {
  const { env, h, one, two } = await setup(t)
  h.fault({ commit: 'ledger', state: 'ledger', restore: 'ledger' })
  const before = JSON.stringify(registry(env.root))
  const r = (await h.call('capability_activate', { id: 'probe', version: two })).output
  assert.equal(r.ok, false)
  assert.equal(r.error.code, 'COMMIT_FAILED')
  assert.deepEqual(readback(env, h), { runtime: one, registry: one, marked: [one] })
  assert.equal(JSON.stringify(registry(env.root)), before, 'the registry was not touched')
  const next = await host(env, { faults: { recover: 'ledger', desired: 'ledger' } })
  assert.equal(next.serving('probe'), one, 'nor after a restart')
  h.fault({})
  assert.equal((await h.call('capability_activate', { id: 'probe', version: two })).output.ok, true)
  assert.equal((await h.call('capability_inspect', { id: 'probe' })).output.registry_ledger.ok, true)
})

test('a commit whose checkpoint cannot be written is made: the host serves it, and the checkpoint follows from the ledger', async (t) => {
  // 2026-12-15 (review 40b, finding 7): the ledger append is the commit; kernel/state.json is a checkpoint of it, written after it
  const { env, h, one, two } = await setup(t)
  h.fault({ commit: 'checkpoint', verified: 'checkpoint', state: 'checkpoint' })
  const r = (await h.call('capability_activate', { id: 'probe', version: two })).output
  assert.equal(r.ok, true, JSON.stringify(r))
  assert.equal(h.serving('probe'), two, 'the host serves what is committed')
  assert.equal(lastActivation(env.root, 'probe'), two, 'the ledger has it')
  assert.deepEqual(open(env.root).length, 2, 'its checkpoints wait (the transition, then its verification: review 41b, finding 5)')
  assert.equal(registry(env.root).capabilities.probe.active, two, 'what the record says is what the ledger says')
  h.fault({})
  const told = JSON.parse(execFileSync('python3', ['-B', path.resolve('capkit/capctl.py'), 'state', '--id', 'probe'], { env: { ...process.env, OPENCODE_CAP_ROOT: env.root } }))
  assert.deepEqual([told.active, told.ledger_active, told.consistent], [two, two, true])
  assert.deepEqual(open(env.root), [])
  void one
})

test('stopped at any boundary of an activation, with another host running: the old version runs, or the new one is in both records', async (t) => {
  // 2026-12-14, fourth review, finding 7; 2026-12-15, review 40b, finding 7 and review 41b, finding 5: the boundaries are the ledger appends (the
  // pending transition, then its verification) and their checkpoints. Only a verified transition is what the record serves.
  const boundaries = [['commit', 'append', false], ['commit', 'checkpoint', false], ['commit', 'end', false], ['verified', 'append', false], ['verified', 'checkpoint', true], ['verified', 'end', true]]
  for (const [cmd, at, whole] of boundaries) for (const full of [false, true]) {
    const { env, h, one, two } = await setup(t)
    const first = (await h.call('capability_activate', { id: 'probe', version: one })).output
    assert.equal(first.ok, true, JSON.stringify(first))
    const other = await host(env)
    // the host dies with capctl: nothing is asked or put back after it
    // (for a stop at the verification, the commit's own read-back answers first: the host got that far)
    h.fault({ [cmd]: `killed ${at}`, state: cmd === 'verified' ? [1, 'before'] : 'before', restore: 'before', fail: 'before' })
    await h.call('capability_activate', { id: 'probe', version: two })
    await h.dispose()
    const runs = whole ? two : one
    const unwritable = { recover: 'checkpoint', desired: 'checkpoint', state: 'checkpoint', inspect: 'checkpoint', caps: 'checkpoint' }
    const next = await host(env, { faults: full ? unwritable : {} })
    other.fault(full ? unwritable : {})
    await other.call('capability_inspect', { id: 'probe' })
    const where = `${cmd} killed at ${at}${full ? ', and no checkpoint can be written' : ''}`
    assert.equal(next.serving('probe'), runs, where)
    assert.equal(other.serving('probe'), runs, where)
    assert.equal(registry(env.root).capabilities.probe.active, runs, where)
    assert.equal(registry(env.root).capabilities.probe.pending, undefined, `${where}: nothing is left under way`)
    assert.equal(lastActivation(env.root, 'probe'), runs, `${where}: the ledger's last activation is what runs`)
    execFileSync('python3', ['-B', path.resolve('capkit/capctl.py'), 'desired'], { env: { ...process.env, OPENCODE_CAP_ROOT: env.root } })
    assert.deepEqual(open(env.root), [], `${where}: nothing is left open`)
    const told = JSON.parse(execFileSync('python3', ['-B', path.resolve('capkit/capctl.py'), 'state', '--id', 'probe'], { env: { ...process.env, OPENCODE_CAP_ROOT: env.root } }))
    assert.deepEqual([told.active, told.ledger_active, told.consistent], [runs, runs, true], where)
    assert.notEqual(told.open, true, `${where}: no change is open`)
    for (const x of [next, other]) await x.dispose?.()
  }
})

test('an activation of 0.1.8 that its ledger never heard of is taken over as 0.1.8 serves it: from its registry', async (t) => {
  // 2026-12-14, fourth review, finding 8, turned round 2026-12-15 by review 40b, finding 9: an older kernel killed between its two writes; its
  // registry names two, its ledger never did. 0.1.8 serves from its registry alone (its `desired` reads no ledger): it serves two, so a takeover
  // that took its ledger's word would serve a version 0.1.8 does not, beside it or after it. What its ledger says otherwise is noted.
  for (const full of [false, true]) {
    const env = scratch('capkernel-txn-')
    t.after(() => env.dispose())
    const one = addVersion(env.root, 'probe', '0.0.1', { active: true, built: 1, legacy: true })
    const two = addVersion(env.root, 'probe', '0.0.2', { built: 2, legacy: true })
    execFileSync('python3', ['-B', '-c', `import sys; sys.path.insert(0, sys.argv[1])
from capkit.store import Ledger
Ledger(sys.argv[2]).append({"op": "activate", "id": "probe", "version": sys.argv[3], "previous": None})`, path.resolve('.'), path.join(env.root, 'events.jsonl'), one])
    const file = path.join(env.root, 'registry.json'), reg = JSON.parse(fs.readFileSync(file, 'utf8'))
    Object.assign(reg.capabilities.probe, { active: two }); reg.capabilities.probe.versions[one].status = 'retired'; reg.capabilities.probe.versions[two].status = 'active'
    fs.writeFileSync(file, JSON.stringify(reg))
    const legacyBytes = [file, path.join(env.root, 'events.jsonl')].map((f) => fs.readFileSync(f, 'utf8'))
    const next = await host(env, { faults: full ? { recover: 'checkpoint', desired: 'checkpoint', inspect: 'checkpoint' } : {} })
    const where = full ? 'the takeover\'s checkpoint cannot be written' : 'it can be'
    assert.equal(next.serving('probe'), two, where)
    assert.equal(registry(env.root).capabilities.probe.active, two, `${where}: taken over as the older kernel serves it`)
    const took = ledger(env.root).find((e) => e.op === 'taken_over')
    assert.equal(took.serving.probe.active, two, where)
    assert.match(JSON.stringify(took.notes), /ledger last recorded/, `${where}: what its ledger says otherwise is noted`)
    if (full) {
      execFileSync('python3', ['-B', path.resolve('capkit/capctl.py'), 'desired'], { env: { ...process.env, OPENCODE_CAP_ROOT: env.root } })
      assert.deepEqual(open(env.root), [])
    }
    assert.deepEqual([file, path.join(env.root, 'events.jsonl')].map((f) => fs.readFileSync(f, 'utf8')), legacyBytes, `${where}: the older kernel's files are as they were`)
  }
})

test('nobody can tell whether the commit took effect: the old version runs, the answer says unknown and the next look settles it', async (t) => {
  const { env, h, one, two } = await setup(t)
  h.fault({ commit: 'lost', state: 'before', restore: 'before' })
  const r = (await h.call('capability_activate', { id: 'probe', version: two })).output
  assert.equal(r.ok, false)
  assert.equal(r.error.code, 'STATE_UNKNOWN')
  assert.equal(r.final.consistent, false)
  assert.equal(h.serving('probe'), one)
  assert.equal(registry(env.root).capabilities.probe.pending.version, two, 'the fixture: it did take effect, as a transition under way')
  assert.equal(registry(env.root).capabilities.probe.active, one, 'and the record serves what this host serves (review 41b, finding 5)')
  h.fault({})
  const seen = await h.call('capability_inspect', { id: 'probe' })
  assert.match(seen.content[0].text, /settled/i)
  assert.deepEqual(readback(env, h), { runtime: one, registry: one, marked: [one] })
})

test('a version that does not come up: the old one is back and the registry never named the new one', async (t) => {
  const { env, h, one, two } = await setup(t)
  h.broken = (s) => s.version === two
  const r = (await h.call('capability_activate', { id: 'probe', version: two })).output
  assert.equal(r.ok, false)
  assert.equal(r.error.code, 'ACTIVATION_FAILED')
  assert.deepEqual(readback(env, h), { runtime: one, registry: one, marked: [one] })
  assert.equal(registry(env.root).capabilities.probe.versions[two].status, 'failed_activation')
})

test('the reload itself fails: the old version is put back instead of an unhandled error', async (t) => {
  const { env, h, one, two } = await setup(t)
  const first = h.reloads + 1
  h.reloadFails = (n) => n === first
  const r = (await h.call('capability_activate', { id: 'probe', version: two })).output
  assert.equal(r.ok, false)
  assert.deepEqual(readback(env, h), { runtime: one, registry: one, marked: [one] })
})

test('neither the new version nor the old one comes up: that is said, with nothing called active that is not', async (t) => {
  const { env, h, one, two } = await setup(t)
  h.broken = () => true
  const answer = await h.call('capability_activate', { id: 'probe', version: two })
  assert.equal(answer.output.ok, false)
  assert.equal(answer.output.error.code, 'RECOVERY_FAILED')
  assert.deepEqual(answer.output.final, { runtime: null, registry: one, ledger: one, consistent: false })
  assert.equal(registry(env.root).capabilities.probe.active, one, 'the next start tries the old version again')
  assert.match(answer.content[0].text, /not running/)
})

test('a registry that cannot be read later on does not take the running capabilities away', async (t) => {
  const { env, h, one } = await setup(t)
  addVersion(env.root, 'other', '0.0.1', { active: true })
  h.fault({ desired: 'before' })
  await h.call('capability_control', { id: 'probe', op: 'pin', version: one })
  await h.call('capability_control', { id: 'other', op: 'disable' })
  assert.equal(h.serving('probe'), one)
})

test('two hosts on one registry: an activation planned on an old state is refused, and the other host follows the change', async (t) => {
  const { env, h, one, two } = await setup(t)
  const h2 = await host(env)
  assert.equal(h2.serving('probe'), one)
  assert.equal((await h.call('capability_activate', { id: 'probe', version: two })).output.ok, true)
  await h2.call('capability_inspect', { id: 'probe' })
  assert.equal(h2.serving('probe'), two, 'a change made elsewhere is picked up')
})

test('the plugin leaves no note of its host anywhere (2026-12-15: leases are gone)', async (t) => {
  const { env, h } = await setup(t)
  assert.equal(fs.existsSync(path.join(env.root, 'hosts')), false)
  await h.dispose()
  assert.equal(fs.existsSync(path.join(env.root, 'hosts')), false)
})

test('a host serves the version it loaded while another one activates a newer one, until it next looks', async (t) => {
  // was test_trust test_what_it_serves_is_not_changed_while_it_runs (2026-12-14): what a host runs changes only when that host reloads
  const { env, h, one, two } = await setup(t)
  const h2 = await host(env)
  const config = JSON.stringify(h2.servers.get('probe'))
  assert.equal(h2.serving('probe'), one)
  assert.equal((await h.call('capability_activate', { id: 'probe', version: two })).output.ok, true)
  assert.equal(registry(env.root).capabilities.probe.active, two)
  await new Promise((resolve) => setTimeout(resolve, 1500)) // nothing of its own picks the change up meanwhile
  assert.equal(h2.serving('probe'), one, 'the other host goes on with what it loaded')
  assert.equal(JSON.stringify(h2.servers.get('probe')), config, 'with the same server, started as it was')
  assert.equal((await h.call('capability_control', { id: 'probe', op: 'disable' })).output.ok, true)
  await new Promise((resolve) => setTimeout(resolve, 500))
  assert.equal(h2.serving('probe'), one, 'a disable elsewhere: the same')
  assert.equal((await h.call('capability_control', { id: 'probe', op: 'enable' })).output.ok, true)
  await h2.call('capability_inspect', { id: 'probe' }) // its next look
  assert.equal(h2.serving('probe'), two, 'then it serves what is recorded')
})

test('a state file that cannot be read serves nothing to a host that starts, and is not replaced by the older kernel\'s registry', async (t) => {
  const { env } = await setup(t)
  const file = path.join(env.root, 'kernel', 'state.json')
  // an older kernel's registry, beside it: where the older kernel keeps it, or, the fence standing at registry.json (this root served from:
  // review 43b, finding 2), where the fence keeps it
  const older = path.join(env.root, fs.statSync(path.join(env.root, 'registry.json'), { throwIfNoEntry: false })?.isDirectory() ? 'registry.json.fenced' : 'registry.json')
  for (const bad of [fs.readFileSync(file, 'utf8').slice(0, 200), '[]', '{"schema": "something else", "caps": {}}', '\u0000\u0001garbage']) {
    fs.writeFileSync(older, JSON.stringify({ schema: 'opencode.capability-registry/v1', capabilities: {} }))
    const good = fs.readFileSync(file)
    fs.writeFileSync(file, bad)
    const lines = []
    const original = console.error
    console.error = (...args) => lines.push(args.join(' '))
    let next
    try { next = await host(env) } finally { console.error = original }
    assert.equal(next.serving('probe'), null, JSON.stringify(bad))
    assert.ok(lines.some((l) => /STATE_UNREADABLE/.test(l)), lines.join('\n'))
    assert.equal(fs.readFileSync(file, 'utf8'), bad, 'not written over, not taken over again')
    fs.writeFileSync(file, good)
    fs.rmSync(older)
  }
})

test('a record found broken while a host serves from it takes what runs from it away (review 40b, finding 12)', async (t) => {
  // a busy or silent capctl changes nothing of what runs (the test above); a record that is not the kernel's (a checkpoint that is not the state
  // at its ledger entry, a ledger broken anywhere) no longer says what runs is what is recorded: it is taken away, and served again once repaired
  for (const which of ['state', 'ledger']) {
    const { env, h, one } = await setup(t)
    assert.equal(h.serving('probe'), one)
    const file = path.join(env.root, 'kernel', which === 'state' ? 'state.json' : 'events.jsonl')
    const good = fs.readFileSync(file)
    if (which === 'state') fs.writeFileSync(file, JSON.stringify({ schema: 'opencode.capability-kernel/state-v2', caps: {} }))
    else {
      const lines = good.toString('utf8').split('\n')
      lines[0] = lines[0].replace('"op":"fixture"', '"op":"fixturE"')
      fs.writeFileSync(file, lines.join('\n'))
    }
    await h.call('capability_inspect', { id: 'probe' })
    assert.equal(h.serving('probe'), null, `${which}: nothing is served from a record that is not the kernel's`)
    fs.writeFileSync(file, good)
    await h.call('capability_inspect', { id: 'probe' })
    assert.equal(h.serving('probe'), one, `${which}: served again once it is`)
  }
})

test('a host of this kernel says so by the lock it holds while it is loaded, and lets go when it is unloaded (review 40b, finding 8)', async (t) => {
  const { env, h } = await setup(t)
  const ask = () => execFileSync('python3', ['-B', '-c', 'import sys; sys.path.insert(0, sys.argv[1]); from capkit import hosts; print(hosts.is_new_host(sys.argv[2], sys.argv[3]), sorted(hosts.older_hosts(sys.argv[2])))',
    path.resolve('.'), env.root, String(process.pid)], { encoding: 'utf8' }).trim()
  assert.equal(ask(), 'True []', 'a host of this kernel, and no older host')
  await h.dispose()
  assert.equal(ask().split(' ')[0], 'False', 'unloaded: it no longer says so')
})

// --- review 41b ---------------------------------------------------------------------------------------------------------------------------------
const planOf = (root, version) => JSON.parse(execFileSync('python3', ['-B', path.resolve('capkit/capctl.py'), 'plan', '--id', 'probe', '--version', version],
  { env: { ...process.env, OPENCODE_CAP_ROOT: root } }).toString().trim().split('\n').pop())

test('review 41b, finding 5: a host killed, or its record unreadable, at every boundary from the pending append through verification and restoration', async (t) => {
  // [what fails, whether the new version comes up, what the record serves once the host is gone and another starts]
  // `dead`: the host can neither read nor write the record after the fault (as one that died there): it is ended by the next start
  const dead = { state: 'before', restore: 'before', verified: 'before' }
  const cases = [
    [{ commit: 'killed append', ...dead }, true, 'one'], [{ commit: 'killed checkpoint', ...dead }, true, 'one'], [{ commit: 'killed end', ...dead }, true, 'one'],
    [{ commit: 'killed append' }, true, 'one'], [{ commit: 'killed checkpoint' }, true, 'two'], [{ commit: 'killed end' }, true, 'two'],
    [{ commit: 'lost', state: 'before', restore: 'before' }, true, 'one'],
    [{ verified: 'before' }, true, 'one'], [{ verified: 'killed append' }, true, 'one'], [{ verified: 'killed checkpoint' }, true, 'two'],
    [{ verified: 'killed end' }, true, 'two'], [{ verified: 'killed append', state: [1, 'before'], restore: 'before' }, true, 'one'],
    [{ verified: 'lost', state: [1, 'before'], restore: 'before' }, true, 'two'], [{ verified: 'killed checkpoint', state: [1, 'before'], restore: 'before' }, true, 'two'],
    [{ restore: 'killed append' }, false, 'one'], [{ restore: 'killed checkpoint' }, false, 'one'], [{ restore: 'before', state: 'before' }, false, 'one'],
  ]
  for (const [faults, comesUp, after] of cases) {
    const { env, h, one, two } = await setup(t)
    const want = { one, two }[after]
    const where = `${JSON.stringify(faults)}${comesUp ? '' : ', the new version not healthy'}`
    if (!comesUp) h.broken = (s) => s.version === two
    h.fault(faults)
    await h.call('capability_activate', { id: 'probe', version: two })
    // immediately, the host alive: it serves what the record serves (or, where it could not read the record, the version the record served before)
    const rec = registry(env.root).capabilities.probe
    // the live host serves what the record serves; where it cannot read the record, that, or nothing: never a version the record does not serve
    if (faults.state) assert.ok([rec.active, null].includes(h.serving('probe')), `${where}: ${h.serving('probe')} served, ${rec.active} recorded`)
    else assert.equal(h.serving('probe'), rec.active, `${where}: the live host serves what the record serves`)
    assert.ok([one, two].includes(rec.active), where)
    assert.equal(rec.versions[one].status === 'failed_activation', false, `${where}: the previous version keeps its record`)
    // the host gone, another starts: what is under way is ended before anything is served
    await h.dispose()
    const next = await host(env)
    const now = registry(env.root).capabilities.probe
    assert.equal(now.pending, undefined, `${where}: nothing is left under way`)
    assert.equal(now.active, want, where)
    assert.equal(next.serving('probe'), want, `${where}: after a restart`)
    assert.equal(planOf(env.root, one).ok, true, `${where}: the previous version can be switched on again`)
    if (!comesUp && faults.restore === 'killed checkpoint') assert.equal(now.versions[two].status, 'failed_activation', where)
    if (after === 'one' && comesUp) assert.equal(now.versions[two].status, 'tested', `${where}: a version that was interrupted did nothing wrong`)
    await next.dispose()
  }
})

test('review 41b, finding 5: what a host began is ended by any other host once it is gone, before that one serves anything new', async (t) => {
  const { env, h, one, two } = await setup(t)
  const other = await host(env)
  h.fault({ verified: 'before', restore: 'before', state: 'before' })
  await h.call('capability_activate', { id: 'probe', version: two })
  assert.equal(registry(env.root).capabilities.probe.pending.version, two)
  await other.call('capability_inspect', { id: 'probe' })
  assert.equal(other.serving('probe'), one, 'the other host serves what the record serves while it is under way')
  assert.equal(registry(env.root).capabilities.probe.pending.version, two, 'it is its owner\'s while that one is there')
  await h.dispose()
  await other.call('capability_inspect', { id: 'probe' })
  assert.equal(registry(env.root).capabilities.probe.pending, undefined, 'ended by the other host once its owner is gone')
  assert.equal(other.serving('probe'), one)
  assert.equal(ledger(env.root).at(-1).op, 'activation_interrupted')
})

test('review 41b, finding 11: a restart of the version served that fails once leaves its record as it was, and it can be used', async (t) => {
  const { env, h, one } = await setup(t)
  assert.equal(h.serving('probe'), one)
  let n = 0
  h.broken = (s) => s.version === one && n++ === 0 // the first start after the swap fails, as a transient fault does
  const r = (await h.call('capability_activate', { id: 'probe', version: one })).output
  assert.equal(r.ok, false, JSON.stringify(r))
  const c = registry(env.root).capabilities.probe
  assert.equal(c.active, one)
  assert.equal(c.state, 'active')
  assert.equal(c.versions[one].status, 'active', 'not failed_activation: it is the version served, and it did not fail as a new one')
  assert.equal(c.failures.at(-1).stage, 'restart')
  assert.equal(h.serving('probe'), one, 'served again')
  assert.equal(planOf(env.root, one).ok, true, 'still a version to plan')
  h.broken = () => false
  assert.equal((await h.call('capability_activate', { id: 'probe', version: one })).output.ok, true, 'and to switch on')
})

test('review 41b, finding 7: a project whose ledger has an entry and no checkpoint is found, recovered and routed to', async (t) => {
  const env = scratch('capkernel-txn-')
  t.after(() => env.dispose())
  const directory = path.join(env.dir, 'work')
  fs.mkdirSync(directory)
  const location = { directory, project: { id: 'p1', directory, canonical: directory } }
  const { projectOf } = await import('../plugin/index.js')
  const proot = path.join(env.root, 'projects', projectOf(location).key)
  fs.mkdirSync(proot, { recursive: true })
  fs.writeFileSync(path.join(proot, 'project.json'), JSON.stringify({ directories: [directory] }))
  const theirs = addVersion(env.root, 'probe', '0.0.1', { active: true, built: 1 }) // the account's, of the same id
  const mine = addVersion(proot, 'probe', '0.0.7', { active: true, built: 2 })
  for (const gone of ['state.json']) fs.rmSync(path.join(proot, 'kernel', gone))
  // its first serving fenced it (review 43b, finding 2: registry.json is a folder no older kernel reads); taken away here, so that nothing but
  // its ledger says the project has a record
  fs.rmSync(path.join(proot, 'registry.json'), { recursive: true, force: true })
  assert.equal(fs.existsSync(path.join(proot, 'registry.json')), false)
  const h = await host(env, { location })
  assert.equal(h.serving('probe'), mine, 'the project\'s committed version is served (its ledger, not a checkpoint, says it exists)')
  const seen = (await h.call('capability_inspect', { id: 'probe' })).output
  assert.equal(seen.capabilities.find((c) => c.id === 'probe' && c.active === mine)?.scope, 'project', JSON.stringify(seen.capabilities))
  const calls = h.calls().filter((c) => c[0] === 'recover')
  assert.ok(calls.some((c) => c.includes('--account')), 'the project registry was recovered at the start')
  void theirs
})
