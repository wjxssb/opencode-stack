// E2 unit tests for the derived safety-guard release (node --test)
import { test } from "node:test"
import assert from "node:assert/strict"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "sg-e21-"))
process.env.SAFETY_GUARD_DECISION_LOG = path.join(tmp, "decisions.jsonl")  // never the real ~/backups log
const { isSecretPath, cleanShellEnv, findSecretPathLiterals, default: plugin } = await import("./server.js")

test("isSecretPath: original coverage retained", () => {
  assert.equal(isSecretPath("~/.ssh/id_ed25519"), true)
  assert.equal(isSecretPath("~/.ssh/id_ed25519.pub"), false)
  assert.equal(isSecretPath("~/.netrc"), true)
  assert.equal(isSecretPath("/home/u/.config/opencode/auth.json"), true)
  assert.equal(isSecretPath("/home/u/notes.txt"), false)
})

test("isSecretPath: P8/E2 extension covers reality-check gaps", () => {
  assert.equal(isSecretPath("~/.config/opencode/service.json"), true)
  assert.equal(isSecretPath("~/.config/opencode/service-canonical.json"), true)
  assert.equal(isSecretPath("~/.config/opencode/secrets/deepseek-api-key"), true)
  assert.equal(isSecretPath("~/.config/opencode/secrets/zai.token"), true)
  assert.equal(isSecretPath("/srv/x/deb.token"), true, "*.token")
  assert.equal(isSecretPath("/srv/x/hub.bearer"), true, "*.bearer")
  assert.equal(isSecretPath("/srv/x/db.password"), true, "*.password")
  assert.equal(isSecretPath("/home/u/.local/share/cwk/two-host/secret.key"), true)
  assert.equal(isSecretPath("/home/u/.local/share/engineering-memory/llm-backend-0.credential"), true)
  assert.equal(isSecretPath("/home/u/.local/share/opencode-ssh-bridge/deb.token"), true)
  // non-secrets stay open (opencode.jsonc holds only {file:} references since E2.1)
  assert.equal(isSecretPath("/home/u/.config/opencode/opencode.jsonc"), false)
  assert.equal(isSecretPath("/home/u/.config/opencode/opencode.json5"), false)
  assert.equal(isSecretPath("/home/u/.config/opencode/agents/build.md"), false)
})

test("cleanShellEnv removes known and pattern-matching secret keys", () => {
  const env = {
    PATH: "/usr/bin",
    HOME: "/home/u",
    GITHUB_PERSONAL_ACCESS_TOKEN: "x",
    OPENAI_API_KEY: "y",
    MY_APP_BEARER: "z",
    TERM: "xterm-256color",
    OPENCODE_TERMINAL: "1",
  }
  const removed = cleanShellEnv(env)
  assert.deepEqual(removed.sort(), ["GITHUB_PERSONAL_ACCESS_TOKEN", "MY_APP_BEARER", "OPENAI_API_KEY"])
  assert.equal(env.PATH, "/usr/bin")
  assert.equal(env.TERM, "xterm-256color")
  assert.equal(env.OPENCODE_TERMINAL, "1")
  assert.equal("GITHUB_PERSONAL_ACCESS_TOKEN" in env, false)
})

test("findSecretPathLiterals detects secret paths inside shell commands", () => {
  const hits = findSecretPathLiterals("cat ~/.config/opencode/service.json | wc -l")
  assert.equal(hits.length, 1)
  const hits2 = findSecretPathLiterals("cp foo.service.jsonc /tmp/ 2>/dev/null; ls")
  assert.ok(hits2.length >= 0) // relative name only — must not crash
  const none = findSecretPathLiterals("ls -la /home/u/project && make test")
  assert.equal(none.length, 0)
})

test("shell env enforcer audits removed key names, never the command text", async () => {
  let hook
  const ctx = { shell: { hook: async (name, cb) => { if (name === "create.before") hook = cb; return { dispose() {} } } },
                tool: { hook: async () => ({ dispose() {} }) } }
  const dispose = await plugin.setup(ctx)
  const invocation = { command: "curl -H 'Authorization: Bearer inline-secret-value' https://example.test", env: { PATH: "/usr/bin", GITHUB_TOKEN: "x" } }
  await hook(invocation)
  assert.equal("GITHUB_TOKEN" in invocation.env, false)
  const log = fs.readFileSync(process.env.SAFETY_GUARD_DECISION_LOG, "utf8")
  assert.match(log, /GITHUB_TOKEN/)
  assert.doesNotMatch(log, /inline-secret-value/)
  assert.ok(process.env.SAFETY_GUARD_DECISION_LOG.startsWith(os.tmpdir()))
  await dispose?.()
})
