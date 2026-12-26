// Review 48b, finding 2: an interpreter installed outside the system is asked about where it is installed (review 47b, finding 1). An ordinary
// OpenCode update moves it: release A's toolchain on the search path is replaced by release B's. What the version needs is then B, and the
// question the person is asked (capability_escalate), its tests, its start and its serving must all say B, and only B: until 0.2.15 the question
// read the tier the build recorded and asked about A again (or, for a version whose build needed nothing, found NOTHING_TO_APPROVE), while
// serving needed B, and tests needed A and B in one yes. Real plugin, real capctl, real sandbox; no source is edited after the move.
import './isolate.mjs'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { projectOf } from '../plugin/index.js'
import { host, registry, scratch } from './kernel_host.mjs'

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const text = (r) => r.content[0].text
const ADAPTER = { id: 'wordcount', description: 'Counts the words of a text with wc', tools: [{ name: 'count', description: 'Count words', input_schema: { type: 'object', properties: { text: { type: 'string' } }, required: ['text'] } }],
  smoke: [{ name: 'three words', tool: 'count', arguments: { text: 'a b c' }, expect: { text_contains: ['3'] } }] }

function implement(draft) {
  const file = path.join(draft, 'server.py')
  const s = fs.readFileSync(file, 'utf8')
  const next = s.replace(/raise ToolError\("NOT_IMPLEMENTED"[^\n]*\)/, 'return Result(str(len(args["text"].split())), {"words": len(args["text"].split())})')
  assert.notEqual(next, s, `the template changed:\n${s}`)
  fs.writeFileSync(file, next)
}
const person = () => {
  const asked = []
  return { asked, confirm: async (input) => { asked.push(input); return { allowed: true } } }
}

/** Two OpenCode releases, each with a python3 of its own in its toolchain (a copy of the system's: a genuine interpreter), in the account's home
 * as OpenCode's are (~/.local/share/opencode-runtime/releases/<release>/toolchain). `asked(r)`: what the kernel asks about for it, its
 * installation: the toolchain (install_of; the file itself where the folder is not in the home). */
function releases(t) {
  const base = process.env.OPENCODE_TEST_HOME_TMP || path.resolve(REPO, '..', '..', 'tmp', 'node-tests')
  fs.mkdirSync(base, { recursive: true })
  const dir = fs.mkdtempSync(path.join(base, 'releases-'))
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }))
  const python = fs.realpathSync('/usr/bin/python3')
  const made = {}
  for (const r of ['A', 'B']) {
    const toolchain = path.join(dir, 'opencode-runtime', 'releases', r, 'toolchain')
    fs.mkdirSync(path.join(toolchain, 'bin'), { recursive: true })
    fs.copyFileSync(python, path.join(toolchain, 'bin', 'python3'))
    fs.chmodSync(path.join(toolchain, 'bin', 'python3'), 0o755)
    const inHome = toolchain.startsWith(os.userInfo().homedir + path.sep)
    made[r] = { bin: path.join(toolchain, 'bin'), asked: inHome ? toolchain : path.join(toolchain, 'bin', 'python3') }
  }
  return made
}

function workspace(t) {
  const env = scratch('capkernel-moved-')
  t.after(env.dispose)
  const directory = path.join(env.dir, 'alpha')
  fs.mkdirSync(directory, { recursive: true })
  const location = { directory, project: { id: 'alpha', directory, canonical: directory } }
  return { env, location, root: path.join(env.root, 'projects', projectOf(location).key) }
}

/** An OpenCode update: the search path its processes have leads to the other release's toolchain. */
function onPath(t, bin) {
  const was = process.env.PATH
  t.after(() => { process.env.PATH = was })
  return (r) => { process.env.PATH = r ? `${r.bin}:${was}` : was }
}

test('approved on release A, moved to B: the person is asked about B alone, and with that yes it is tested and served (review 48b, finding 2)', async (t) => {
  const { env, location, root } = workspace(t)
  const rel = releases(t)
  const use = onPath(t)
  use(rel.A)
  const first = person()
  const h = await host(env, { location, permission: first })
  const made = await h.call('capability_create', ADAPTER)
  assert.equal(made.output.ok, true, text(made))
  implement(made.output.draft)
  const built = await h.call('capability_build_test', { id: 'wordcount' })
  assert.equal(built.output.error?.code, 'APPROVAL_REQUIRED', text(built))
  const version = built.output.build.version
  assert.deepEqual(built.output.build.tier.escalations, [`interpreter:${rel.A.asked}`])
  assert.equal((await h.call('capability_escalate', { id: 'wordcount', version, reason: 'runs on the toolchain of this OpenCode' })).output.ok, true)
  assert.deepEqual(first.asked.map((q) => q.metadata.asks), [[{ kind: 'interpreter', names: [rel.A.asked] }]])
  const tested = await h.call('capability_build_test', { id: 'wordcount' })
  assert.equal(tested.output.ok, true, text(tested))
  assert.equal((await h.call('capability_activate', { id: 'wordcount' })).output.ok, true)
  assert.equal((await host(env, { location })).serving('wordcount'), version, 'served on A')

  use(rel.B) // OpenCode is updated: its next start finds release B's toolchain where A's was
  const second = person()
  const after = await host(env, { location, permission: second })
  assert.equal(after.serving('wordcount'), null, 'not served on B before the person says yes to B')
  const asked = await after.call('capability_escalate', { id: 'wordcount', version, reason: 'OpenCode was updated' })
  assert.equal(asked.output.ok, true, text(asked))
  assert.deepEqual(second.asked.map((q) => q.metadata.escalations), [[`interpreter:${rel.B.asked}`]], 'the question is about B, and only B')
  assert.deepEqual(second.asked[0].metadata.asks, [{ kind: 'interpreter', names: [rel.B.asked] }])
  assert.deepEqual(registry(root).capabilities.wordcount.approvals.at(-1).asks, [{ kind: 'interpreter', names: [rel.B.asked] }], 'and the yes recorded is for B')
  const again = await after.call('capability_build_test', { id: 'wordcount' }) // nothing of its source was changed
  assert.equal(again.output.ok, true, text(again))
  assert.equal(again.output.build.version, version)
  assert.deepEqual(again.output.build.tier.escalations, [`interpreter:${rel.B.asked}`], 'the version, as it is now')
  assert.equal((await host(env, { location })).serving('wordcount'), version, 'served on B')
  assert.equal(second.asked.length, 1)
})

test('a version whose build needed no yes, moved onto a toolchain outside the system: the person is asked about it, and then it is served (review 48b, finding 2)', async (t) => {
  const { env, location } = workspace(t)
  const rel = releases(t)
  const use = onPath(t)
  use(null) // python3 is the system's
  const h = await host(env, { location, permission: person() })
  const made = await h.call('capability_create', ADAPTER)
  implement(made.output.draft)
  const built = await h.call('capability_build_test', { id: 'wordcount' })
  assert.equal(built.output.ok, true, text(built))
  const version = built.output.build.version
  assert.equal(built.output.build.tier.tier, 'auto')
  assert.equal((await h.call('capability_activate', { id: 'wordcount' })).output.ok, true)

  use(rel.B)
  const yes = person()
  const after = await host(env, { location, permission: yes })
  assert.equal(after.serving('wordcount'), null, 'not served on B unasked')
  const asked = await after.call('capability_escalate', { id: 'wordcount', version, reason: 'OpenCode was updated' })
  assert.equal(asked.output.ok, true, text(asked)) // until 0.2.15: NOTHING_TO_APPROVE, and nothing could ever serve it again
  assert.deepEqual(yes.asked.map((q) => q.metadata.escalations), [[`interpreter:${rel.B.asked}`]])
  const again = await after.call('capability_build_test', { id: 'wordcount' })
  assert.equal(again.output.ok, true, text(again))
  assert.equal((await host(env, { location })).serving('wordcount'), version, 'served on B')
})
