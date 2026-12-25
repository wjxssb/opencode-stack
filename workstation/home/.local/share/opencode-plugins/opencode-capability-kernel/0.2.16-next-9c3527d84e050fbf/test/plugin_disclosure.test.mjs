// A capability's tools stay out of a session's request until the session asks for it (plugin/index.js, disclosure).
// The plugin runs against a scripted host and a stub capctl: no registry, no servers.
import './isolate.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import plugin, { asksFor } from '../plugin/index.js'

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'capkernel-disclosure-'))
const capctl = path.join(dir, 'capctl.py')
fs.writeFileSync(capctl, `import json, sys
server = lambda: {"version": "v1", "config": {"type": "local", "command": ["true"], "codemode": False}, "expected_tools": []}
if sys.argv[1] == "desired":
    print(json.dumps({"ok": True, "servers": {name: server() for name in ("gimp", "kdenlive", "media-compare", "odd")}}))
else:
    print(json.dumps({"ok": True, "capabilities": [], "ledger": []}))
`)
test.after(() => fs.rmSync(dir, { recursive: true, force: true }))

async function host(options = {}) {
  const hooks = {}, defs = []
  const ctx = {
    options: { capctl, ...options },
    mcp: { transform: async (fn) => { fn({ set() {} }); return () => {} }, list: async () => ({ data: [] }) },
    tool: {
      transform: async (fn) => { fn({ add: (def) => defs.push(def) }); return () => {} },
      hook: async (name, fn) => { hooks[name] = fn; return () => {} },
      list: async () => [],
    },
    session: { hook: async (name, fn) => { hooks[`session.${name}`] = fn; return () => {} } },
  }
  await plugin.setup(ctx)
  return { hooks, defs }
}

const user = (...texts) => ({ role: 'user', content: texts.map((text) => ({ type: 'text', text })) })
const ENVIRONMENT = user('<system-reminder>\nUse gimp_image_open for images and kdenlive_video_render for video.\n</system-reminder>')
const ALL = ['gimp_image_open', 'gimp_image_crop', 'kdenlive_video_render', 'media-compare_compare_image', 'odd_thing', 'shell', 'capability_inspect']
const offered = async (h, sessionID, ...messages) => {
  const e = { sessionID, messages, tools: Object.fromEntries(ALL.map((name) => [name, { description: name }])) }
  await h.hooks['session.context'](e)
  return Object.keys(e.tools)
}

test('a plain session is offered no capability tools, and everything else as before', async () => {
  const h = await host()
  assert.deepEqual(await offered(h, 's1', ENVIRONMENT, user('Fix the failing test in parser.ts.')), ['odd_thing', 'shell', 'capability_inspect'])
})

test('what the person writes loads the capability it is about, and only that one', async () => {
  const h = await host()
  assert.deepEqual(await offered(h, 's1', ENVIRONMENT, user('Crop this image in GIMP to 16:9.')), ['gimp_image_open', 'gimp_image_crop', 'odd_thing', 'shell', 'capability_inspect'])
  for (const [said, tool] of [['帮我修图，把背景去掉', 'gimp_image_open'], ['把这段素材剪辑成 30 秒', 'kdenlive_video_render'], ['对比这两张图片有什么不同', 'media-compare_compare_image'],
    ['Edit the video so it starts at 0:05.', 'kdenlive_video_render'], ['Compare the two renders.', 'media-compare_compare_image'], ['Then call kdenlive_video_render.', 'kdenlive_video_render']]) {
    const names = await offered(await host(), 's', user(said))
    assert.ok(names.includes(tool), `${said} -> ${tool}`)
  }
})

test('once asked for, a capability stays for the session; another session starts without it', async () => {
  const h = await host()
  await offered(h, 's1', user('retouch the photo'))
  assert.ok((await offered(h, 's1', user('retouch the photo'), user('one'), user('two'), user('three'), user('thanks'))).includes('gimp_image_open'))
  assert.ok(!(await offered(h, 's2', user('thanks'))).includes('gimp_image_open'))
})

test('the host\'s own text in a user turn asks for nothing', async () => {
  const h = await host()
  assert.ok(!(await offered(h, 's1', ENVIRONMENT, user('What does this function do?'))).some((name) => /^(gimp|kdenlive)_/.test(name)))
  assert.equal(asksFor([ENVIRONMENT], /gimp/i), false)
})

test('capability_inspect with an id loads that capability and says so', async () => {
  const h = await host()
  const inspect = h.defs.find((def) => def.name === 'capability_inspect')
  assert.match(inspect.description, /sent only once a session asks for them: gimp, kdenlive, media-compare\./)
  const answer = await inspect.execute({ id: 'kdenlive' }, { sessionID: 's1' })
  assert.equal(answer.output.tools_loaded, 'kdenlive')
  assert.match(answer.content[0].text, /kdenlive_\* tools are in your tool list from your next step/)
  assert.ok((await offered(h, 's1', user('go on'))).includes('kdenlive_video_render'))
  assert.equal((await inspect.execute({ id: 'kdenlive' }, { sessionID: 's1' })).output.tools_loaded, undefined)
})

test('a session that used a capability tool keeps the capability', async () => {
  const h = await host()
  h.hooks['execute.before']({ tool: 'gimp_image_open', sessionID: 's1', id: 'call_1' })
  assert.ok((await offered(h, 's1', user('next'))).includes('gimp_image_crop'))
})

test('disclosure "always" offers everything; options.intent replaces a pattern', async () => {
  // (review 42b, finding 6: the hook is there in every mode, and leaves out only a capability being switched; nothing is switched here)
  assert.deepEqual(await offered(await host({ disclosure: 'always' }), 's1', user('hello')), ALL)
  const h = await host({ intent: { odd: 'strange request' } })
  assert.ok(!(await offered(h, 's1', user('hello'))).includes('odd_thing'))
  assert.ok((await offered(h, 's2', user('a strange request'))).includes('odd_thing'))
})
