// Every node test runs with a HOME, an account root (OPENCODE_CAP_ROOT), drafts and a cache of its own: the plugin's default root is the
// account's (2026-12-15: tests that gave no root wrote host notes into ~/.local/share/opencode-capabilities/hosts). Imported first.
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

export const isolated = fs.mkdtempSync(path.join(os.tmpdir(), 'capkernel-isolated-'))
for (const [k, d] of [['HOME', 'home'], ['OPENCODE_CAP_ROOT', 'root'], ['OPENCODE_CAP_DRAFTS', 'drafts'], ['XDG_CACHE_HOME', 'cache']]) {
  fs.mkdirSync(path.join(isolated, d))
  process.env[k] = path.join(isolated, d)
}
process.on('exit', () => { try { fs.rmSync(isolated, { recursive: true, force: true }) } catch {} })
