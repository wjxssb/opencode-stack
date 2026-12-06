import test from "node:test";
import assert from "node:assert/strict";
import os from "node:os";
import fs from "node:fs/promises";
import path from "node:path";
import { createHostV2Plugin } from "../activation.js";
import { checkReviewerTool } from "../src/permissions.js";

async function fixture(t, safe = true) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "review-safe-grep-"));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const calls = [];
  const tools = new Map([["grep", { name: "grep", description: "native search", execute: async (input, context) => {
    calls.push({ tool: "grep", input, context }); return { output: [], content: "ordinary native result" };
  } }]]);
  const projected = { output: [{ entry: { path: "config-view:app.env", type: "file" }, line: 1, offset: 0, text: "OPENAI_API_KEY configured=true", submatches: [] }],
    content: "Redacted projection row; hidden values were not searched", metadata: { configurationView: true, rawRead: false, writeAuthorization: false, redacted: true } };
  if (safe) tools.set("config_search", { name: "config_search", execute: async (input, context) => {
    calls.push({ tool: "config_search", input, context });
    if (input.pattern === "DENIED") throw new Error("native grep permission denied");
    return projected;
  } });
  let options;
  const plugin = createHostV2Plugin({}, provided => {
    options = provided;
    return { identity: { isReviewerSession: id => id === "reviewer" || id === "inherited-build" }, async setup(ctx) {
      await ctx.tool.register("review", { description: "fixture", input: { type: "object" }, execute: async () => ({ content: "unused" }) });
      return async () => {};
    } };
  });
  const cleanup = await plugin.setup({ location: { directory }, tool: { async transform(callback) {
    callback({ get: name => tools.get(name), update: (name, update) => update(tools.get(name)), add: tool => tools.set(tool.name, tool) });
    return { async dispose() {} };
  } } });
  t.after(cleanup);
  return { tools, calls, options, projected };
}

test("every Review grep delegates untouched arguments and real caller to native safe search", async t => {
  const f = await fixture(t);
  assert.equal(f.options.safeEnvGrep(), true);
  for (const input of [{ pattern: "OPENAI", path: "app.env" }, { pattern: "PORT", path: ".", include: "*.env*", literal: true, caseSensitive: false, limit: 1 }, { pattern: "x" }, { pattern: "x", path: "alias.txt" }]) {
    const caller = { sessionID: "reviewer", agent: "reviewer", id: "real-tool-call", messageID: "real-message", signal: new AbortController().signal };
    assert.equal(await f.tools.get("grep").execute(input, caller), f.projected);
    assert.deepEqual(f.calls.at(-1), { tool: "config_search", input, context: caller });
  }
  assert.equal(f.calls.some(call => call.tool === "grep"), false);
  await assert.rejects(() => f.tools.get("grep").execute({ pattern: "DENIED", path: "app.env" }, { sessionID: "reviewer" }), /native grep permission denied/);
});

test("inherited Review identity stays safe even with agent build; ordinary workers retain native grep", async t => {
  const f = await fixture(t);
  await f.tools.get("grep").execute({ pattern: "OPENAI", path: "app.env" }, { sessionID: "inherited-build", agent: "build" });
  await f.tools.get("grep").execute({ pattern: "OPENAI", path: "app.env" }, { sessionID: "worker", agent: "build" });
  assert.deepEqual(f.calls.map(call => call.tool), ["config_search", "grep"]);
});

test("hosts without safe search refuse reviewer directory scans and explicit env stays capability gated", async t => {
  const f = await fixture(t, false);
  assert.equal(f.options.safeEnvGrep(), false);
  await assert.rejects(() => f.tools.get("grep").execute({ pattern: "x" }, { sessionID: "reviewer" }), /no configuration-safe search/);
  assert.equal(f.calls.length, 0);
  assert.equal(checkReviewerTool("grep", { pattern: "OPENAI", path: "app.env" }, { safeEnvRead: true }).allowed, false);
  assert.equal(checkReviewerTool("grep", { pattern: "OPENAI", path: "app.env" }, { safeEnvGrep: true }).allowed, true);
  assert.equal(checkReviewerTool("grep", { pattern: "x", path: "/tmp/.ssh/private.env" }, { safeEnvGrep: true }).allowed, false);
  assert.equal(checkReviewerTool("config_search", { pattern: "OPENAI", path: "." }).allowed, true);
  assert.equal(checkReviewerTool("config_search_raw", { pattern: "x" }).allowed, false);
});
