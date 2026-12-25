// The circuit breaker counts the capability's own failures, never the caller's mistakes or a state outside the call
// (plugin/index.js, execute.after). The plugin runs against a scripted host and a stub capctl that logs its calls.
import './isolate.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import plugin, { faultOf, INTENT } from '../plugin/index.js'

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'capkernel-breaker-'))
const capctl = path.join(dir, 'capctl.py')
const calls = path.join(dir, 'calls.jsonl')
fs.writeFileSync(capctl, `import json, sys
open(${JSON.stringify(calls)}, "a").write(json.dumps(sys.argv[1:]) + "\\n")
server = lambda: {"version": "v1", "config": {"type": "local", "command": ["true"], "codemode": False}, "expected_tools": []}
if "rollback_target" in sys.argv:
    print(json.dumps({"ok": False, "error": {"code": "NO_ROLLBACK_TARGET", "message": "none"}}))
elif sys.argv[1] == "desired":
    print(json.dumps({"ok": True, "servers": {"kdenlive": server()}}))
else:
    print(json.dumps({"ok": True, "capabilities": [], "ledger": []}))
`)
test.after(() => fs.rmSync(dir, { recursive: true, force: true }))

async function host() {
  const hooks = {}
  await plugin.setup({
    options: { capctl, disclosure: 'always' },
    mcp: { transform: async (fn) => { fn({ set() {} }); return () => {} }, list: async () => ({ data: [] }), reload: async () => {} },
    tool: { transform: async (fn) => { fn({ add() {} }); return () => {} }, hook: async (name, fn) => { hooks[name] = fn; return () => {} }, list: async () => [] },
    session: { hook: async () => () => {} },
  })
  return hooks
}
const failed = (text, error) => ({ tool: 'kdenlive_video_validate', sessionID: 's', id: `c${Math.random()}`, status: 'error',
  error: { message: text, metadata: { mcp: { returned: error ? { structured: { ok: false, error } } : {} } } } })
const recorded = () => (fs.existsSync(calls) ? fs.readFileSync(calls, 'utf8').trim().split('\n') : []).map((l) => JSON.parse(l))
  .filter((a) => a[0] === 'record' || a[0] === 'control')

test('faultOf reads the fault the server stated, nothing else', () => {
  assert.equal(faultOf(failed('X: y', { code: 'X', fault: 'caller' })), 'caller')
  assert.equal(faultOf(failed('X: y', { code: 'X', fault: 'nonsense' })), undefined)
  assert.equal(faultOf(failed('X: y')), undefined)
})

test('caller and state faults never count, however many in a row; capability faults trip the breaker', async () => {
  const hooks = await host()
  fs.rmSync(calls, { force: true })
  for (let i = 0; i < 5; i++) await hooks['execute.after'](failed('SUBTITLE_STYLE: no style "x". Retrying unchanged fails the same way.', { code: 'SUBTITLE_STYLE', fault: 'caller' }))
  for (let i = 0; i < 5; i++) await hooks['execute.after'](failed('APP_BUSY: Kdenlive is rendering', { code: 'APP_BUSY', fault: 'state' }))
  for (let i = 0; i < 5; i++) await hooks['execute.after'](failed('NO_AUDIO: this clip has no audio stream'))  // older server, code list
  assert.deepEqual(recorded(), [])
  for (let i = 0; i < 3; i++) await hooks['execute.after'](failed('INTERNAL: boom', { code: 'INTERNAL', fault: 'capability' }))
  const seen = recorded()
  assert.equal(seen.filter((a) => a[0] === 'record').length, 3)
  assert.ok(seen.some((a) => a[0] === 'control' && a.includes('trip')), JSON.stringify(seen))
})

test('a code the list does not know, from a server that states no fault, still counts', async () => {
  const hooks = await host()
  fs.rmSync(calls, { force: true })
  await hooks['execute.after'](failed('WIDGET_BROKE: the widget broke'))
  assert.equal(recorded().filter((a) => a[0] === 'record').length, 1)
})

test('the call that opens the circuit says what happened to the tools', async () => {
  const hooks = await host()
  const broke = () => Object.assign(failed('INTERNAL: boom', { code: 'INTERNAL', fault: 'capability' }), { error: Object.assign(new Failure({ error: 'x', message: 'INTERNAL: boom',
    metadata: { mcp: { returned: { structured: { error: { fault: 'capability' } } } } } })) })
  const told = []
  for (let i = 0; i < 3; i++) { const e = broke(); await hooks['execute.after'](e); told.push(e.error.message) }
  assert.equal(told[0], 'INTERNAL: boom')
  assert.match(told[2], /After 3 failures in a row kdenlive v1 was put out of use .*Tell the user/s)
})

class Failure extends Error { constructor({ error, message, metadata }) { super(message); this.error = error; this.metadata = metadata } }

test('painting by hand brings the painting tools; a flow chart does not', () => {
  for (const said of ['一笔一画的画一个，不再用生图', '画一幅山水画', 'paint a small harbour in watercolour', '帮我画张肖像', 'draw me a landscape']) assert.match(said, INTENT.gimp)
  for (const said of ['画个流程图', '计划一下明天', 'draw a flow chart of the login', '策划案', 'repaint the terminal']) assert.doesNotMatch(said, INTENT.gimp)
})
