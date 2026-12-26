// The REAL older kernel's plugin (0.1.8, as released), started as Core starts a plugin that a configuration file names: the package directory's
// server entry, given that entry's options. Nothing else is involved: no OpenCode process, so no scan of processes can see it (it is a node
// program), which is what a start through a configuration nobody governs looks like to the kernel. Its host records the MCP servers the plugin
// registers; printed as JSON ({<plugin directory>: {<server>: <version folder>}}), then it ends.
// argv: <configuration file>   (review 42b, finding 7: an old host started through an alternate configuration at any moment)
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const file = process.argv[2]
const doc = JSON.parse(fs.readFileSync(file, 'utf8').replace(/^\s*\/\/.*$/gm, '').replace(/,(\s*[}\]])/g, '$1'))
const out = {}
for (const item of doc.plugins ?? doc.plugin ?? []) {
  const spec = typeof item === 'string' ? item : item.package
  const options = typeof item === 'string' ? {} : item.options ?? {}
  const dir = path.resolve(path.dirname(file), spec)
  const entry = ['server.js', 'index.js'].map((n) => path.join(dir, n)).find((f) => fs.existsSync(f))
  const plugin = (await import(pathToFileURL(entry).href)).default
  const servers = {}
  const editor = { set: (k, v) => { servers[k] = v }, list: () => [], get: () => undefined, remove: () => {} }
  const stop = await plugin.setup({
    options,
    mcp: { transform: async (fn) => { fn(editor); return { dispose() {} } }, list: async () => ({ data: [] }), reload: async () => {} },
    tool: { transform: async (fn) => { fn({ add() {} }); return { dispose() {} } }, hook: async () => ({ dispose() {} }), list: async () => [] },
    session: { hook: async () => ({ dispose() {} }) },
  })
  out[dir] = Object.fromEntries(Object.entries(servers).map(([k, v]) => [k, (v.command || []).map((a) => new RegExp(`/packages/${k}/([^/\\s]+)`).exec(a)?.[1]).find(Boolean) ?? null]))
  try { await stop?.() } catch {}
}
console.log(JSON.stringify(out))
process.exit(0)
