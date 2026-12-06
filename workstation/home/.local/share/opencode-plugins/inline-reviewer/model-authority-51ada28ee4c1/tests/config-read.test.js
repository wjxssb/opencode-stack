import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { createPlugin } from "../src/index.js";
import { createHostV2Plugin } from "../activation.js";
import { checkReviewerTool } from "../src/permissions.js";

export async function fixture(t, { safeTool = true } = {}) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "review-safe-config-"));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const calls = [];
  const tools = new Map([["read", { name: "read", description: "native read", async execute(input, context) {
    calls.push({ tool: "read", input, context }); return { content: "ordinary file", output: { type: "text-page", content: "ordinary file", mime: "text/plain", offset: 1, truncated: false } };
  } }]]);
  if (safeTool) tools.set("config_env", { name: "config_env", async execute(input, context) {
    calls.push({ tool: "config_env", input, context });
    if (input.path === "permission.env") throw new Error("native read permission denied");
    return { content: JSON.stringify({ operation: "inspect", path: input.path, version: "opaque-session-receipt", view: { schema: "env-config-view/v1", entries: [{ key: "PORT", value: 8080 }, { key: "API_KEY", configured: true }] } }), metadata: { redacted: true, rawRead: false, writeAuthorization: false } };
  } });
  const hooks = new Map();
  const ctx = { location: { directory }, tool: {
    async transform(callback) {
      callback({ get: name => tools.get(name), update: (name, update) => update(tools.get(name)), add: tool => tools.set(tool.name, tool) });
      return { async dispose() {} };
    },
    async hook(name, callback) { hooks.set(name, callback); return { async dispose() {} }; },
  }, session: { async hook() { return { async dispose() {} }; } } };
  let backend;
  const plugin = createHostV2Plugin({ persistControls: false, reviewer: { model: "fixture/reviewer", async review() { throw new Error("no review execution"); } } }, options => (backend = createPlugin(options)));
  const cleanup = await plugin.setup(ctx);
  t.after(cleanup);
  const context = { sessionID: `ses_config_${path.basename(directory)}`, agent: "reviewer", messageID: "msg_config", id: "call_config" };
  backend.identity.markReviewerSession(context.sessionID, { source: "config-fixture" });
  const invoke = async (tool, input, caller = context) => {
    await hooks.get("execute.before")({ tool, input, ...caller });
    return tools.get(tool).execute(input, caller);
  };
  return { directory, tools, hooks, context, invoke, calls };
}

test("Review read delegates only inspect with the original caller; no raw native execution", async t => {
  const f = await fixture(t);
  const result = await f.invoke("read", { path: "gptr.env", offset: 100, limit: 1, raw: true, operation: "update" });
  assert.equal(f.calls.length, 1);
  assert.deepEqual(f.calls[0], { tool: "config_env", input: { operation: "inspect", path: "gptr.env" }, context: f.context });
  assert.equal(result.metadata.rawRead, false);
  assert.equal(result.metadata.writeAuthorization, false);
  assert.deepEqual(result.output, { type: "file", uri: "opencode-redacted-env:configuration", encoding: "utf8", content: result.content, mime: "application/json" });
  assert.match(result.content, /opaque-session-receipt/);
  await assert.rejects(() => f.invoke("read", { path: "permission.env" }), /native read permission denied/);
});

test("examples and symlink aliases route to the view; other credentials remain blocked", async t => {
  const f = await fixture(t);
  await fs.writeFile(path.join(f.directory, "app.env"), "SYNTHETIC_FIXTURE_ONLY=unused\n");
  await fs.symlink("app.env", path.join(f.directory, "ordinary-link"));
  await fs.writeFile(path.join(f.directory, "secret.key"), "SYNTHETIC_FIXTURE_ONLY");
  await fs.symlink("secret.key", path.join(f.directory, "looks.env"));
  for (const name of ["app.env.example", "ordinary-link"]) await f.invoke("read", { path: name });
  assert.deepEqual(f.calls.map(call => call.tool), ["config_env", "config_env"]);
  await assert.rejects(() => f.invoke("read", { path: "looks.env" }), /credential path/);
  await assert.rejects(() => f.invoke("read", { path: "ssh://host/path/app.env" }), /local filesystem path/);
  await assert.rejects(() => f.invoke("read", { path: "user@host:/path/app.env" }), /local filesystem path/);
  await f.invoke("read", { path: "main.js" });
  await f.invoke("read", { path: "app.env" }, { ...f.context, sessionID: "ses_worker", agent: "build" });
  assert.deepEqual(f.calls.slice(-2).map(call => call.tool), ["read", "read"]);
});

test("a host without the safe-view tool refuses Review env reads", async t => {
  const f = await fixture(t, { safeTool: false });
  await assert.rejects(() => f.invoke("read", { path: "app.env" }), /secret-bearing path/);
  assert.equal(f.calls.length, 0);
});

test("Review config_env is inspect-only; shell/SSH raw reads and arbitrary tools stay denied", () => {
  assert.equal(checkReviewerTool("config_env", { operation: "inspect", path: "app.env" }).allowed, true);
  for (const args of [{ operation: "update", path: "app.env", changes: { PORT: "80" } }, { path: "app.env" }])
    assert.equal(checkReviewerTool("config_env", args).allowed, false);
  assert.equal(checkReviewerTool("config_env", { operation: "inspect", path: "/home/user/.ssh/config.env" }).allowed, false);
  assert.equal(checkReviewerTool("config_env_raw", { path: "app.env" }).allowed, false);
  for (const command of ["cat app.env", "ssh user@host 'cat /tmp/app.env'", "source app.env; echo ok"])
    assert.equal(checkReviewerTool("shell", { command }).allowed, false, command);
});
