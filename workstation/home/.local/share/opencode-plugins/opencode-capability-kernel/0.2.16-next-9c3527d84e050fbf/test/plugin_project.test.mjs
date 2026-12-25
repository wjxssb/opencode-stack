// What an ordinary session can do with the kernel: find out whether something does a job, take in an existing MCP server
// or an adapter it wrote, and have it in this project only. Real capctl, real sandbox (systemd-run and bwrap); the host is
// scripted (kernel_host.mjs), so "the tool ran" here means the server ran it in capctl's smoke test.
import './isolate.mjs'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { rank, serverStanding, standing, verdict, words } from '../plugin/discovery.js'
import { projectOf, sameAsks } from '../plugin/index.js'
import { addVersion, hasRegistry, host, ledger, putRegistry, registry, scratch, stateBytes } from './kernel_host.mjs'

const FIXTURES = path.join(path.dirname(fileURLToPath(import.meta.url)), 'fixtures')
const text = (r) => r.content[0].text

function workspace(t) {
  const env = scratch('capkernel-project-')
  t.after(env.dispose)
  const project = (name, id = name) => {
    const directory = path.join(env.dir, name)
    fs.mkdirSync(directory, { recursive: true })
    const location = { directory, project: { id, directory, canonical: directory } }
    return { directory, location, root: path.join(env.root, 'projects', projectOf(location).key) }
  }
  return { env, project }
}
const person = (answer) => {
  // as Core does it: an answer can be given for good only where the question offers that
  const asked = []
  return { asked, confirm: async (input) => {
    assert.equal(input.standing, undefined, 'a question that offers a yes to what nobody has seen yet')
    asked.push(input)
    return typeof answer === 'function' ? answer(input) : answer
  } }
}
const ADAPTER = { id: 'wordcount', description: 'Counts the words of a text with wc', tools: [{ name: 'count', description: 'Count words', input_schema: { type: 'object', properties: { text: { type: 'string' } }, required: ['text'] } }],
  smoke: [{ name: 'three words', tool: 'count', arguments: { text: 'a b c' }, expect: { text_contains: ['3'] } }] }
function implement(draft, body = 'return Result(str(len(args["text"].split())), {"words": len(args["text"].split())})') {
  const file = path.join(draft, 'server.py')
  const s = fs.readFileSync(file, 'utf8')
  const next = s.replace(/raise ToolError\("NOT_IMPLEMENTED"[^\n]*\)/, body)
  assert.notEqual(next, s, `the template changed:\n${s}`)
  fs.writeFileSync(file, next)
}

test('an adapter made in a project is that project\'s: active there, in its next session, and nowhere else', async (t) => {
  const { env, project } = workspace(t)
  const [a, b] = [project('alpha'), project('beta')]
  const h = await host(env, { location: a.location })
  const made = await h.call('capability_create', ADAPTER)
  assert.equal(made.output.ok, true, text(made))
  assert.match(text(made), /this project/)
  implement(made.output.draft)
  const built = await h.call('capability_build_test', { id: 'wordcount' })
  assert.equal(built.output.ok, true, text(built))
  const on = await h.call('capability_activate', { id: 'wordcount' })
  assert.equal(on.output.ok, true, text(on))
  assert.deepEqual([on.output.final.runtime, on.output.final.registry, on.output.final.ledger], Array(3).fill(on.output.version))
  assert.ok(h.callable('wordcount_count'))

  assert.equal(hasRegistry(env.root), false, 'nothing went to the account')
  assert.equal(registry(a.root).capabilities.wordcount.active, on.output.version)
  // (review 41b, finding 5: an activation is pending, durable, before it is served; verified after it came up)
  assert.deepEqual(ledger(a.root).map((e) => e.op), ['scaffold', 'build', 'git_published', 'test', 'activation_pending', 'activate'])

  const later = await host(env, { location: a.location })
  assert.ok(later.callable('wordcount_count'), 'a new session of the project has it')
  const other = await host(env, { location: b.location })
  assert.equal(other.callable('wordcount_count'), false)
  assert.doesNotMatch(text(await other.call('capability_inspect', { query: 'count the words of a text' })), /wordcount/)
  assert.equal(fs.existsSync(b.root), false, 'looking makes no registry')
})

test('an existing MCP server is taken in by declaration: its tools are read from it, tested by a real call, then active', async (t) => {
  const { env, project } = workspace(t)
  const a = project('alpha')
  for (const f of ['notes_server.py', 'notes.json']) fs.copyFileSync(path.join(FIXTURES, f), path.join(a.directory, f))
  const h = await host(env, { location: a.location })
  const made = await h.call('capability_create', { id: 'notes', description: 'Release notes', mcp: { command: ['python3', 'notes_server.py'] },
    smoke: [{ name: 'read one', tool: 'get-notes', arguments: { release: '2.1.0' }, expect: { text_contains: ['CSV'] } }] })
  assert.equal(made.output.ok, true, text(made))
  assert.match(text(made), /list-releases/)
  assert.equal((await h.call('capability_build_test', { id: 'notes' })).output.ok, true)
  const on = await h.call('capability_activate', { id: 'notes' })
  assert.equal(on.output.ok, true, text(on))
  assert.deepEqual(on.output.tools, ['notes_get-notes', 'notes_list-releases'])

  // The version holds the program: worked on, it goes on as tested and can still be gone back to; the new one is another version.
  const server = path.join(a.directory, 'notes_server.py')
  fs.writeFileSync(server, 'raise SystemExit("half-way through a change")\n')
  assert.match(text(await h.call('capability_inspect', { id: 'notes' })), /its source has changed since: notes_server\.py.*goes on running the code it was tested with/)
  assert.equal((await h.call('capability_activate', { id: 'notes', version: on.output.version })).output.ok, true)
  assert.equal((await h.call('capability_build_test', { id: 'notes' })).output.ok, false)
  fs.copyFileSync(path.join(FIXTURES, 'notes_server.py'), server)
  fs.appendFileSync(server, '\n# changed\n')
  const next = await h.call('capability_build_test', { id: 'notes' })
  assert.equal(next.output.ok, true, text(next))
  assert.notEqual(next.output.build.version, on.output.version)
})

test('a declared server\'s own error answers do not open its breaker; losing it does count', async (t) => {
  const { env } = workspace(t)
  addVersion(env.root, 'notes', '0.0.1', { active: true, tools: ['get'], manifest: { runtime: { type: 'mcp', command: ['python3', 'x.py'], cwd: '/tmp' }, provenance: 'first-party' }, record: { first_party: true } })
  const h = await host(env)
  const failed = (mcp) => h.hooks['execute.after']({ tool: 'notes_get', sessionID: 's', id: `c${Math.random()}`, status: 'error', error: { message: 'no release 9', metadata: { mcp } } })
  for (let i = 0; i < 4; i++) await failed({ returned: {} })
  assert.equal(registry(env.root).capabilities.notes.state, 'active')
  for (let i = 0; i < 3; i++) await failed({ lost: true })
  assert.equal(registry(env.root).capabilities.notes.state, 'quarantined')
})

test('an id of the account or of a configured server cannot be taken by a project', async (t) => {
  const { env, project } = workspace(t)
  addVersion(env.root, 'gimp', '0.0.1', { active: true })
  const a = project('alpha')
  const h = await host(env, { location: a.location, configured: { 'web.search': ['find'] } })
  assert.equal((await h.call('capability_create', { ...ADAPTER, id: 'gimp' })).output.error.code, 'ID_TAKEN')
  assert.equal((await h.call('capability_create', { ...ADAPTER, id: 'wordcount' })).output.ok, true)
  const b = await host(env, { location: a.location, configured: { wordsearch: ['find'] } })
  assert.equal((await b.call('capability_create', { ...ADAPTER, id: 'wordsearch' })).output.error.code, 'ID_TAKEN')
})

test('network needs the user before anything runs with it, and the question says what the version needs', async (t) => {
  const { env, project } = workspace(t)
  const a = project('alpha')
  const no = person({ allowed: false, reason: 'declined' })
  const h = await host(env, { location: a.location, permission: no })
  const made = await h.call('capability_create', ADAPTER)
  implement(made.output.draft)
  const file = path.join(made.output.draft, 'capability.json')
  const m = JSON.parse(fs.readFileSync(file, 'utf8'))
  m.permissions.network = true
  fs.writeFileSync(file, JSON.stringify(m))
  const built = await h.call('capability_build_test', { id: 'wordcount' })
  assert.equal(built.output.error.code, 'APPROVAL_REQUIRED')
  const version = built.output.build.version
  // the caller understates what it wants: the question still carries what the version needs
  const refused = await h.call('capability_escalate', { id: 'wordcount', version, escalations: [], reason: 'a small thing' })
  assert.equal(refused.output.error.code, 'NOT_APPROVED')
  assert.deepEqual(no.asked[0].metadata.escalations, ['network'])
  assert.equal(registry(a.root).capabilities.wordcount.approvals.length, 0)
  assert.equal((await h.call('capability_activate', { id: 'wordcount', version })).output.ok, false)

  const without = await host(env, { location: a.location, permission: null })
  assert.equal((await without.call('capability_escalate', { id: 'wordcount', version, reason: 'x' })).output.error.code, 'NOT_APPROVED', 'a host that cannot ask refuses')

  const yes = person({ allowed: true })
  const h2 = await host(env, { location: a.location, permission: yes })
  assert.equal((await h2.call('capability_escalate', { id: 'wordcount', version, reason: 'reads an API' })).output.ok, true)
  assert.deepEqual(yes.asked[0].metadata.asks, [{ kind: 'network', names: [] }], 'the question carries the typed escalations (review 41b, finding 8)')
  assert.deepEqual(registry(a.root).capabilities.wordcount.approvals.map((x) => x.asks), [[{ kind: 'network', names: [] }]], 'and so does the record')
  assert.equal((await h2.call('capability_build_test', { id: 'wordcount' })).output.ok, true)
  assert.equal((await h2.call('capability_activate', { id: 'wordcount' })).output.ok, true)
  assert.equal(yes.asked.length, 1)
})

test('escalations are compared as kinds and sets of exact names, never as display strings split at commas (review 41b, finding 8)', () => {
  const one = [{ kind: 'roots', names: ['/w/b,/w/a'] }], two = [{ kind: 'roots', names: ['/w/a', '/w/b'] }]
  assert.equal(sameAsks(one, two), false, 'the one folder "/w/b,/w/a" is not the two folders /w/a and /w/b')
  assert.equal(sameAsks(two, [{ kind: 'roots', names: ['/w/b', '/w/a'] }]), true, 'the same set in another order')
  assert.equal(sameAsks([{ kind: 'network', names: [] }, ...two], [...two, { kind: 'network', names: [] }]), true)
  assert.equal(sameAsks(two, [{ kind: 'reads', names: ['/w/a', '/w/b'] }]), false, 'another kind')
  assert.equal(sameAsks(two, [{ kind: 'roots', names: ['/w/a'] }]), false, 'a part of the set')
  assert.equal(sameAsks(undefined, two), false, 'what has no typed escalations is never the same')
  assert.equal(sameAsks([{ kind: 'roots', names: null, unread: 'roots:/w/b,/w/a' }], [{ kind: 'roots', names: null, unread: 'roots:/w/b,/w/a' }]), false)
})

test('a yes is for the version it was asked about: the next one, with other code, is asked about again', async (t) => {
  const { env, project } = workspace(t)
  const a = project('alpha')
  const user = person({ allowed: true, standing: true })
  const h = await host(env, { location: a.location, permission: user })
  const made = await h.call('capability_create', ADAPTER)
  implement(made.output.draft)
  const manifest = path.join(made.output.draft, 'capability.json'), code = path.join(made.output.draft, 'server.py')
  const m = JSON.parse(fs.readFileSync(manifest, 'utf8'))
  m.permissions.network = true
  fs.writeFileSync(manifest, JSON.stringify(m))
  const unbuilt = await h.call('capability_escalate', { id: 'wordcount', version: '0.1.0', reason: 'x' })
  assert.match(text(unbuilt), /capability_build_test/, 'asked before there is a version: told what makes one')
  const first = (await h.call('capability_build_test', { id: 'wordcount' })).output.build.version
  assert.doesNotMatch(text(await h.call('capability_escalate', { id: 'wordcount', version: first, reason: 'reads an API' })), /later versions/)
  fs.appendFileSync(code, '\n# another line\n')
  const second = await h.call('capability_build_test', { id: 'wordcount' })
  assert.equal(second.output.error.code, 'APPROVAL_REQUIRED', text(second))
  assert.equal(user.asked.length, 1)
  const held = registry(a.root).capabilities.wordcount
  assert.deepEqual(held.approvals.map((x) => [x.version, x.source_sha256]), [[first, held.versions[first].source_sha256]], 'the record names the bytes')
})

test('an answer about a tool that is there names the call to make, and says so when it is asked again and again', async (t) => {
  const { env, project } = workspace(t)
  const a = project('alpha')
  fs.mkdirSync(a.root, { recursive: true })
  addVersion(a.root, 'watch', '1.0.0', { tools: ['look', 'tap'], active: true })
  fs.writeFileSync(path.join(a.root, 'project.json'), JSON.stringify({ directories: [a.directory] }))
  const h = await host(env, { location: a.location })
  const offered = { offered: ['watch_look', 'watch_tap', 'execute'], codemode: [] }
  const look = async (input) => { await h.hooks['execute.before']({ tool: 'capability_inspect', sessionID: 'ses_test' }); return text(await h.call('capability_inspect', input, { catalog: offered })) }
  const one = await look({ query: 'watch_look' })
  assert.match(one, /watch_look \[available\] in your tool list/)
  assert.doesNotMatch(one, /watch_tap \[available\]/, 'asked for by its name, it is the one answer')
  assert.match(one, /your next call is watch_look itself/)
  assert.doesNotMatch(one, /Nothing has changed/)
  const two = await look({ id: 'watch' })
  assert.match(two, /tools watch_look, watch_tap/, 'the names that can be called')
  assert.match(two, /2 times in a row/)
  assert.match(await look({ query: 'watch_look' }), /3 times in a row.*Make the call itself: watch_look\. .*tools\["watch_look"\]/s)
  await h.hooks['execute.before']({ tool: 'shell', sessionID: 'ses_test' })
  assert.doesNotMatch(await look({ query: 'watch_look' }), /in a row/, 'another call between them, and it is a look like any other')
})

test('every project gets a capability only when the user says so; then it runs from the account, once', async (t) => {
  const { env, project } = workspace(t)
  const [a, b] = [project('alpha'), project('beta')]
  let answer = { allowed: false, reason: 'declined' }
  const user = person(() => answer)
  const h = await host(env, { location: a.location, permission: user })
  implement((await h.call('capability_create', ADAPTER)).output.draft)
  await h.call('capability_build_test', { id: 'wordcount' })
  assert.equal((await h.call('capability_activate', { id: 'wordcount' })).output.ok, true)
  assert.equal(user.asked.length, 0, 'nothing in the project itself needed a question')
  assert.equal((await h.call('capability_control', { id: 'wordcount', op: 'share' })).output.error.code, 'NOT_ALLOWED')
  assert.equal(hasRegistry(env.root), false)
  answer = { allowed: true }
  const shared = await h.call('capability_control', { id: 'wordcount', op: 'share' })
  assert.equal(shared.output.ok, true, text(shared))
  assert.equal(registry(a.root).capabilities.wordcount.state, 'disabled')
  assert.equal(registry(env.root).capabilities.wordcount.state, 'active')
  assert.ok(h.callable('wordcount_count'))
  const other = await host(env, { location: b.location, permission: user })
  assert.ok(other.callable('wordcount_count'))
  // and from a project, changing it is a change for all: asked again
  answer = { allowed: false, reason: 'declined' }
  assert.equal((await other.call('capability_activate', { id: 'wordcount' })).output.error.code, 'NOT_ALLOWED')
})

test('roots: the project itself needs no approval, a folder beside it does, the home folder is no project', async (t) => {
  const { env, project } = workspace(t)
  const a = project('alpha')
  const h = await host(env, { location: a.location })
  const tier = async (id, roots) => {
    const made = await h.call('capability_create', { ...ADAPTER, id, roots })
    implement(made.output.draft)
    const b = await h.call('capability_build_test', { id })
    return { tier: b.output.build.tier, ok: b.output.ok, code: b.output.error?.code }
  }
  assert.deepEqual((await tier('inside', [path.join(a.directory, 'out')])).tier.escalations, [])
  assert.equal((await tier('beside', [path.join(env.dir, 'beta')])).code, 'APPROVAL_REQUIRED')
  const home = await host(env, { location: { directory: process.env.HOME, project: { id: 'global', directory: '/' } } })
  const made = await home.call('capability_create', { ...ADAPTER, id: 'homely' })
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(env.root, 'projects', path.basename(path.dirname(made.output.draft)), 'project.json'), 'utf8')).directories, [])
})

test('a program an adapter uses outside its draft: named when it is built, kept as it was tested, and new only with a new version', async (t) => {
  const { env, project } = workspace(t)
  const a = project('alpha')
  const write = (name, body) => { const file = path.join(a.directory, 'bin', name); fs.mkdirSync(path.dirname(file), { recursive: true }); fs.writeFileSync(file, body, { mode: 0o755 }) }
  const git = (...args) => execFileSync('git', ['-C', a.directory, '-c', 'user.name=t', '-c', 'user.email=t@localhost', ...args], { stdio: 'ignore' })
  write('vendor', '#!/bin/sh\necho 3\n')
  fs.writeFileSync(path.join(a.directory, 'rows.csv'), '1\n')
  git('init', '-q'); git('add', '-A'); git('commit', '-qm', 'vendor')
  write('report.py', '#!/usr/bin/env python3\nimport pathlib, subprocess\nprint(subprocess.run([pathlib.Path(__file__).parent / "vendor"], capture_output=True, text=True).stdout)\n')
  const h = await host(env, { location: a.location, permission: person({ allowed: true }) })
  const draft = (await h.call('capability_create', ADAPTER)).output.draft
  implement(draft, `import pathlib, subprocess, sys; return Result(subprocess.run([sys.executable, str(pathlib.Path(${JSON.stringify(a.directory)}) / "bin" / "report.py"), "rows.csv"], capture_output=True, text=True).stdout)`)
  const built = await h.call('capability_build_test', { id: 'wordcount' })
  assert.match(text(built), /Not its own code, kept with this version as copies of what they are now: bin\/report\.py, bin\/vendor\. A later change/)
  assert.match(text(built), /bin\/report\.py is not in the project's git: .*put it into the draft/)
  const first = built.output.build.version
  await h.call('capability_escalate', { id: 'wordcount', version: first, reason: 'runs the report', escalations: built.output.build.tier.escalations })
  const on = await h.call('capability_activate', { id: 'wordcount' })
  assert.equal(on.output.ok, true, text(on))

  const fail = async () => { const e = { tool: 'wordcount_count', sessionID: 's', id: `c${Math.random()}`, status: 'error', error: { message: 'REPORT_FAILED: no rows', metadata: {} } }; await h.hooks['execute.after'](e); return e.error }
  const answer = async () => { const e = { tool: 'wordcount_count', sessionID: 's', id: `c${Math.random()}`, status: 'completed', result: { content: [{ type: 'text', text: '3' }] } }; await h.hooks['execute.after'](e); return e.result.content.map((x) => x.text) }
  assert.deepEqual(await answer(), ['3'])
  const before = await fail()
  assert.ok(before.message.startsWith('REPORT_FAILED: no rows\n') && before.message.includes(draft) && !before.message.includes('Changed since'), before.message)
  assert.deepEqual(before.metadata.offer_tools, ['capability_build_test'])
  // Changed where it lies, the program the version runs is the copy it was tested and allowed with (2026-12-14, fourth review: changed code ran
  // between two checks). The call is made, and nothing is held against the tool.
  const callTo = async () => { const id = `c${Math.random()}`, e = { tool: 'wordcount_count', sessionID: 's', id }
    try { await h.hooks['execute.before'](e) } catch (error) { await h.hooks['execute.after']({ ...e, status: 'error', error }); return error.message }
    await h.hooks['execute.after']({ ...e, status: 'completed', result: { content: [] } }) }
  assert.equal(await callTo(), undefined)
  write('vendor', '#!/bin/sh\necho "3 words"\n')
  for (let i = 0; i < 4; i++) assert.equal(await callTo(), undefined)
  assert.equal(registry(a.root).capabilities.wordcount.state, 'active')
  assert.doesNotMatch((await fail()).message, /Changed since/)
  const seen = text(await h.call('capability_inspect', { id: 'wordcount' }))
  assert.match(seen, /uses, kept as copies with its version: bin\/report\.py, bin\/vendor/)
  assert.match(seen, /its source has changed since: bin\/vendor\. \S+ goes on running the code it was tested with/)
  assert.doesNotMatch(seen, /CHANGED since|NOT SERVED/)
  const next = await host(env, { location: a.location })
  assert.equal(next.callable('wordcount_count'), true, 'and it is served at the next start')
  // The same draft against the changed program is another version; the earlier one can be gone back to, with what it was tested with.
  const again = await h.call('capability_build_test', { id: 'wordcount' })
  const second = again.output.build.version
  assert.notEqual(second, first)
  await h.call('capability_escalate', { id: 'wordcount', version: second, reason: 'runs the report', escalations: again.output.build.tier.escalations })
  assert.equal((await h.call('capability_activate', { id: 'wordcount', version: second })).output.ok, true)
  const back = await h.call('capability_control', { id: 'wordcount', op: 'rollback', version: first })
  assert.equal(back.output.ok, true, text(back))
  assert.equal(registry(a.root).capabilities.wordcount.active, first)
})

test('a new version that drops a check or a tool says so', async (t) => {
  const { env, project } = workspace(t)
  const a = project('alpha')
  const h = await host(env, { location: a.location })
  const draft = (await h.call('capability_create', ADAPTER)).output.draft
  implement(draft)
  await h.call('capability_build_test', { id: 'wordcount' })
  await h.call('capability_activate', { id: 'wordcount' })
  const file = path.join(draft, 'capability.json')
  const m = JSON.parse(fs.readFileSync(file, 'utf8'))
  m.version = '0.2.0'
  m.tests.smoke = [{ name: 'one word', tool: 'count', arguments: { text: 'a' }, expect: { text_contains: ['1'] } }]
  fs.writeFileSync(file, JSON.stringify(m))
  assert.match(text(await h.call('capability_build_test', { id: 'wordcount' })), /WARNING the active version's smoke case\(s\) three words are gone/)
})

test('what a tool is to the asking session: available, inside execute, to be loaded, restricted', () => {
  const view = { offered: ['read', 'execute'], codemode: ['web_find'], withheld: { draw_table: 'left out until needed (draw): it is offered from the step after you call it by name', agent_x: 'this session has no target' }, denied: { shell: 'denied by the rules of this agent' } }
  const tool = (id, options = {}) => ({ id, name: id, options })
  assert.equal(standing(tool('read'), view).state, 'available')
  assert.match(standing({ id: 'web_find', name: 'find', options: { namespace: 'web' } }, view).how, /inside execute: tools\["web"\]\.find/)
  assert.equal(standing(tool('draw_table'), view).state, 'load_first')
  assert.deepEqual(standing(tool('agent_x'), view), { state: 'restricted', why: 'this session has no target' })
  assert.deepEqual(standing(tool('shell'), view), { state: 'restricted', why: 'denied by the rules of this agent' })
  assert.match(standing(tool('gimp_open'), view, 'gimp').how, /capability_inspect with id gimp/)
  assert.equal(standing({ id: 'web_find', name: 'find', options: { namespace: 'web' } }, { ...view, offered: ['read'] }).state, 'restricted')
})

test('a need nothing covers is a gap, unless a server that may cover it is out of sight', () => {
  const entries = [
    { name: 'read', description: 'Read a file from the project' }, { name: 'shell', description: 'Run a shell command' }, { name: 'glob', description: 'Find files by name' },
    { name: 'invoices_total', description: 'Sum the invoices of a customer for a month' }, { name: 'edit', description: 'Edit a file' },
  ]
  const hit = rank('total the invoices of one customer', entries).matches
  assert.equal(hit[0].name, 'invoices_total')
  assert.equal(verdict(hit, []), 'covered')
  const miss = rank('look up the tariff code of a product in the customs file', entries).matches
  assert.equal(verdict(miss, []), 'gap')
  assert.equal(verdict(miss, [{ server: 'customs', ...serverStanding({ status: 'failed', error: 'ENOENT' }) }]), 'unsure')
  assert.equal(serverStanding({ status: 'connected' }), undefined)
  assert.equal(serverStanding({ status: 'needs_auth' }).state, 'restricted')
  assert.deepEqual([...words('查询发票总额')], ['查询', '询发', '发票', '票总', '总额'])
  // A tool that can do anything fits no need by the words it shares with it, only one that names it (2026-12-22: "your next call is shell itself. Build no other.").
  const anything = [...entries, { name: 'shell', description: 'Execute a shell command and return its output. Create persistent sessions, take text, count lines, any small tool.' },
    { name: 'self_change', description: 'Change this OpenCode itself: plugins, MCP servers, agents, commands, skills.' }]
  for (const need of ['create a small persistent tool that takes text and returns character count and line count', 'an MCP server for my skills and commands'])
    assert.equal(verdict(rank(need, anything).matches, []), 'gap', need)
  assert.equal(rank('run a shell command', anything).matches[0].name, 'shell')
  assert.equal(rank('按客户查询发票总额', [...entries, { name: 'billing', description: '按客户统计发票总额' }]).matches[0].name, 'billing')
})

test('a look that finds a gap, names a kernel tool or a capability to work on leads to the tools it needs next', async (t) => {
  const { env, project } = workspace(t)
  const h = await host(env, { location: project('alpha').location })
  const offered = async (input) => (await h.call('capability_inspect', input)).metadata.offer_tools
  assert.deepEqual(await offered({ query: 'look up the tariff code of a product' }), ['capability_create'])
  assert.deepEqual(await offered({ query: 'capability_control' }), ['capability_control'])
  assert.deepEqual(await offered({ id: 'capability_create' }), ['capability_create'])
  assert.equal(await offered({}), undefined)
  await h.call('capability_create', ADAPTER)
  assert.deepEqual(await offered({ id: 'wordcount' }), ['capability_build_test'])
  // A need about a capability by its name is no gap: it is told where the source is and how it becomes the version in use.
  const renew = await h.call('capability_inspect', { query: 'bring the changed source folder of wordcount in as a new version' })
  assert.deepEqual(renew.metadata.offer_tools, ['capability_build_test'])
  assert.match(renew.content[0].text, /the source is \S+wordcount\. Edit it there; capability_build_test/)
  assert.doesNotMatch(renew.content[0].text, /capability gap/)
})

test('a configured server that does not run is named before a gap is called', async (t) => {
  const { env, project } = workspace(t)
  const a = project('alpha')
  const h = await host(env, { location: a.location, configured: { customs: [] } })
  h.servers.get('customs').failed = true
  const seen = await h.call('capability_inspect', { query: 'tariff code of a product' })
  assert.equal(seen.output.verdict, 'unsure', text(seen))
  assert.match(text(seen), /server customs \[not connected\]/)
})

test('a host that cannot ask changes nothing for every project, with a project or without one', async (t) => {
  const { env, project } = workspace(t)
  const one = addVersion(env.root, 'ruler', '0.0.1', { built: 1, active: true }), two = addVersion(env.root, 'ruler', '0.0.2', { built: 2 })
  const before = stateBytes(env.root)
  for (const location of [undefined, project('alpha').location]) {
    const h = await host(env, { location, permission: null })
    for (const [tool, input] of [['capability_activate', { id: 'ruler', version: two }], ['capability_control', { id: 'ruler', op: 'disable' }]])
      assert.equal((await h.call(tool, input)).output.error?.code, 'NOT_ALLOWED', `${tool} ${location?.directory}`)
    assert.equal(h.serving('ruler'), one)
    assert.equal(stateBytes(env.root), before)
  }
})

test('before every call a version is checked for code where it only reads data; what it runs it has as copies', async (t) => {
  const { env, project } = workspace(t)
  const a = project('alpha')
  const lib = path.join(a.directory, 'lib'), rows = path.join(a.directory, 'rows')
  fs.mkdirSync(lib); fs.mkdirSync(rows)
  fs.writeFileSync(path.join(lib, 'late.py'), 'N = 1\n'); fs.writeFileSync(path.join(rows, 'a.csv'), '1\n')
  const ver = addVersion(env.root, 'ruler', '0.0.1', { active: true, record: { data: [rows] } })
  const record = path.join(env.root, 'kernel', 'packages', 'ruler', ver, '.runtime', 'as-tested.json')
  execFileSync('python3', ['-B', '-c', 'import json,sys; sys.path.insert(0, sys.argv[1]); from capkit import closure as c; open(sys.argv[2], "w").write(json.dumps(c.record_of({}, {sys.argv[3]: c.folder_print(sys.argv[3])}, [sys.argv[4]])))',
    path.resolve(import.meta.dirname, '..'), record, lib, rows])
  const h = await host(env, { location: a.location })
  const callTo = async () => { const id = `c${Math.random()}`, e = { tool: 'ruler_ping', sessionID: 's', id }
    try { await h.hooks['execute.before'](e) } catch (error) { await h.hooks['execute.after']({ ...e, status: 'error', error }); return error.message }
    await h.hooks['execute.after']({ ...e, status: 'completed', result: { content: [] } }) }
  assert.equal(await callTo(), undefined)
  fs.writeFileSync(path.join(rows, 'a.csv'), '1\n2\n')
  assert.equal(await callTo(), undefined, 'data may change')
  fs.utimesSync(path.join(lib, 'late.py'), 1, 1)
  assert.equal(await callTo(), undefined, 'the same bytes')
  fs.writeFileSync(path.join(lib, 'late.py'), 'N = 2\n')
  assert.equal(await callTo(), undefined, 'a module it loads only now is the copy kept with the version')
  fs.writeFileSync(path.join(rows, 'plugin.py'), 'N = 3\n')
  assert.match(await callTo(), /^PROGRAM_CHANGED: .*plugin\.py/)
  fs.rmSync(path.join(rows, 'plugin.py'))
  fs.writeFileSync(record, 'torn')
  assert.match(await callTo(), /^PROGRAM_CHANGED: .*could not be checked/, 'what cannot be checked is not run')
})

test('who lets a capability keep a secret is told what that means', async (t) => {
  const { env, project } = workspace(t)
  const user = person({ allowed: true })
  const a = project('alpha')
  const h = await host(env, { location: a.location, permission: user })
  const draft = (await h.call('capability_create', ADAPTER)).output.draft
  implement(draft)
  const file = path.join(draft, 'capability.json'), m = JSON.parse(fs.readFileSync(file, 'utf8'))
  Object.assign(m.permissions, { secrets: { pin: 'the lock code of the test door, typed on its keypad' }, network: true })
  fs.writeFileSync(file, JSON.stringify(m))
  const b = await h.call('capability_build_test', { id: 'wordcount' })
  await h.call('capability_escalate', { id: 'wordcount', version: b.output.build.version, reason: 'r' })
  assert.match(user.asked[0].metadata.details.join('\n'), /a picture, sound or file that holds one as it is is not handed out; .*could still pass it on in another form \(encoded, compressed, in pieces\).*send it over the network/)
})

test('whatever changes what every project runs is asked about first, by operation and version', async (t) => {
  const { env, project } = workspace(t)
  const one = addVersion(env.root, 'ruler', '0.0.1', { built: 1 }), two = addVersion(env.root, 'ruler', '0.0.2', { built: 2, active: true })
  const user = person({ allowed: false, reason: 'declined' })
  const h = await host(env, { location: project('alpha').location, permission: user })
  const before = stateBytes(env.root)
  const asks = async (tool, input, operation, version) => {
    user.asked.length = 0
    const r = await h.call(tool, input)
    assert.equal(r.output.error?.code, 'NOT_ALLOWED', `${operation}: ${text(r)}`)
    assert.equal(user.asked.length, 1)
    assert.deepEqual([user.asked[0].metadata.operation, user.asked[0].metadata.version], [operation, version])
    assert.match(user.asked[0].title, new RegExp(`${operation} ruler.*for every project`, 'i'))
    assert.equal(stateBytes(env.root), before, `${operation} changed something`)
  }
  await asks('capability_activate', { id: 'ruler', version: one }, 'switch on', one)
  await asks('capability_activate', { id: 'ruler' }, 'switch on', two)
  await asks('capability_control', { id: 'ruler', op: 'rollback' }, 'roll back', one)
  await asks('capability_control', { id: 'ruler', op: 'disable' }, 'disable')
  await asks('capability_control', { id: 'ruler', op: 'quarantine' }, 'quarantine')
  await asks('capability_control', { id: 'ruler', op: 'pin', version: one }, 'pin', one)
  await asks('capability_control', { id: 'ruler', op: 'unpin' }, 'unpin')
  await asks('capability_control', { id: 'ruler', op: 'enable' }, 'switch back on', two)
  await asks('capability_control', { id: 'ruler', op: 'unquarantine' }, 'take out of quarantine', two)
  assert.equal(h.serving('ruler'), two)
})

test('sharing hands over the tested bytes, asks with what they need there, and survives a stop at any step', async (t) => {
  for (const stop of ['import', 'record', 'test', 'plan', 'commit', 'share end']) {
    const { env, project } = workspace(t)
    const a = project('alpha'), b = project('beta')
    const user = person({ allowed: true })
    const h = await host(env, { location: a.location, permission: user })
    const made = await h.call('capability_create', ADAPTER)
    implement(made.output.draft)
    const file = path.join(made.output.draft, 'capability.json'), m = JSON.parse(fs.readFileSync(file, 'utf8'))
    m.permissions.roots = [path.join(a.directory, 'out')]
    fs.writeFileSync(file, JSON.stringify(m))
    const version = (await h.call('capability_build_test', { id: 'wordcount' })).output.build.version
    assert.equal((await h.call('capability_activate', { id: 'wordcount' })).output.ok, true)
    const sha = registry(a.root).capabilities.wordcount.versions[version].source_sha256
    // the draft is already something else: what is shared is the version, not a new build
    fs.appendFileSync(path.join(made.output.draft, 'server.py'), '\n# later\n')
    // The host dies at this step: none of what it would do after that is done. (`share end`: between the account's activation and the project's step back.)
    h.fault(Object.fromEntries([stop, 'share end', 'restore', 'fail'].map((x) => [x, 'before'])))
    const r = await h.call('capability_control', { id: 'wordcount', op: 'share' })
    const q = user.asked.at(-1)
    assert.deepEqual(q.metadata.escalations.filter((e) => e.startsWith('roots:')), [`roots:${path.join(a.directory, 'out')}`], 'the question says what it needs outside its project')
    assert.equal(r.output.ok, stop === 'share end', text(r))
    const left = registry(a.root)
    assert.ok(left.capabilities.wordcount.sharing, `${stop}: what is under way is written down`)
    assert.equal(left.capabilities.wordcount.state, 'active', `${stop}: the project's entry serves until the end`)
    assert.equal((await host(env, { location: a.location })).serving('wordcount'), version, 'another window, meanwhile')
    assert.ok(registry(a.root).capabilities.wordcount.sharing, 'which leaves it to the one that is at it')
    left.capabilities.wordcount.sharing.owner.began = 'another'  // the process is gone
    putRegistry(a.root, left)

    const next = await host(env, { location: a.location, permission: user })
    const mine = registry(a.root).capabilities.wordcount, theirs = hasRegistry(env.root) ? registry(env.root).capabilities.wordcount : undefined
    assert.equal(mine.sharing, undefined, `${stop}: nothing is left open`)
    assert.equal((mine.state === 'active') !== (theirs?.state === 'active'), true, `${stop}: exactly one of them has it`)
    assert.equal(next.serving('wordcount'), version, `${stop}: the project has it all the same`)
    if (theirs?.state === 'active') assert.equal(theirs.versions[version].source_sha256, sha)
    else {
      assert.equal(theirs, undefined, `${stop}: what was begun is taken away`)
      const retry = await next.call('capability_control', { id: 'wordcount', op: 'share' })
      assert.equal(retry.output.ok, true, `${stop}: ${text(retry)}`)
    }
    const other = await host(env, { location: b.location })
    assert.equal(other.serving('wordcount'), version)
  }
})

test('a stop while a capability is being taken out of quarantine leaves it there', async (t) => {
  for (const [op, state] of [['unquarantine', 'quarantined'], ['enable', 'disabled']]) {
    const { env } = workspace(t)
    const ver = addVersion(env.root, 'ruler', '0.0.1', { active: true })
    const reg = registry(env.root)
    Object.assign(reg.capabilities.ruler, { state, ...(state === 'quarantined' ? { quarantine_reason: 'it deleted files' } : {}) })
    putRegistry(env.root, reg)
    const h = await host(env)
    h.fault({ commit: 'before', restore: 'before', fail: 'before' }) // the host dies before the version is recorded
    assert.equal((await h.call('capability_control', { id: 'ruler', op })).output.ok, false)
    const next = await host(env)
    assert.equal(registry(env.root).capabilities.ruler.state, state)
    assert.ok(!next.serving('ruler'), 'not served')
    if (state === 'quarantined') assert.equal(registry(env.root).capabilities.ruler.quarantine_reason, 'it deleted files')
    const r = await next.call('capability_control', { id: 'ruler', op })
    assert.equal(r.output.ok, true, text(r))
    assert.deepEqual([registry(env.root).capabilities.ruler.state, registry(env.root).capabilities.ruler.quarantine_reason, next.serving('ruler')], ['active', undefined, ver])
  }
})

test('a change the ledger cannot record is not made: it would be served behind the ledger\'s back (eighth review, finding 3)', async (t) => {
  const { env } = workspace(t)
  const one = addVersion(env.root, 'ruler', '0.0.1', { active: true })
  const h = await host(env)
  h.fault({ control: 'ledger', record: 'ledger' })
  await h.call('capability_control', { id: 'ruler', op: 'disable' })
  assert.deepEqual([registry(env.root).capabilities.ruler.state, ledger(env.root).map((e) => e.op)], ['active', []], 'not disabled behind the ledger\'s back')
  assert.equal((await host(env)).serving('ruler'), one)
  h.fault({ record: 'ledger' })
  await h.call('capability_record', { id: 'ruler', kind: 'lesson', version: one, text: 'not kept without its line' })
  assert.doesNotMatch(JSON.stringify(registry(env.root).capabilities.ruler.lessons ?? []), /not kept without its line/)
  await host(env)
  assert.deepEqual(ledger(env.root).map((e) => e.op), [], 'nothing follows at the next start: nothing was changed')
})
