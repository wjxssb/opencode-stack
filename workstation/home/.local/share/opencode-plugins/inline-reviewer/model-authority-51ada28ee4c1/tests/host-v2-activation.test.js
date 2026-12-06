import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import server from "../server.js";
import legacy, { createPlugin } from "../src/index.js";
import { createHostV2Plugin, projectHostReviewResult, selectRoundReasoning } from "../activation.js";

function workspace(t, model = "fixture/model-a") {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "inline-reviewer-v2-"));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const controlsPath = path.join(directory, ".opencode", "inline-reviewer", "controls.json");
  fs.mkdirSync(path.dirname(controlsPath), { recursive: true });
  fs.writeFileSync(controlsPath, JSON.stringify({ enabled: true, model }));
  return { directory, controlsPath };
}

function host(directory, { failHook } = {}) {
  const tools = new Map();
  const hooks = new Map();
  const disposed = [];
  let signal;
  return {
    tools,
    hooks,
    disposed,
    get signal() { return signal; },
    ctx: {
      location: { id: "location-fixture", directory },
      tool: {
        async transform(callback) {
          await callback({ add(tool) { tools.set(tool.name, tool); } });
          return { async dispose() { await Promise.resolve(); tools.clear(); disposed.push("transform"); } };
        },
        async hook(name, callback) {
          if (failHook === name) throw new Error("host hook registration failed");
          hooks.set(name, callback);
          return { async dispose() { await Promise.resolve(); hooks.delete(name); disposed.push(name); } };
        },
      },
      event: {
        subscribe(options) {
          signal = options.signal;
          return { async *[Symbol.asyncIterator]() {
            await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }));
          } };
        },
      },
    },
  };
}

function reviewer() {
  return {
    model: "fixture/default",
    calls: [],
    setModel(model) { this.model = model; },
    async review(request) {
      this.calls.push(request);
      return { verdict: "looks_good", reason: "Reviewed the supplied checkpoint", model: this.model };
    },
  };
}

function context(id = "worker-contract") {
  return {
    sessionID: id,
    id: "call-contract",
    messageID: "message-contract",
    agent: "build",
    messages: [{ role: "user", content: "/review" }],
  };
}

test("server activates through transform with native content and preserves the backend export", async (t) => {
  assert.equal(server.id, legacy.id);
  assert.notEqual(server, legacy);
  assert.equal(typeof legacy.reviewTool.execute, "function");
  const location = workspace(t);
  const v2 = host(location.directory);
  const model = reviewer();
  const plugin = createHostV2Plugin({ reviewer: model, persistControls: false });
  const cleanup = await plugin.setup(v2.ctx);
  t.after(cleanup);

  const tool = v2.tools.get("review");
  assert.deepEqual(tool.options, { codemode: false });
  assert.equal(tool.input.type, "object");
  assert.equal(tool.input.properties.focus.type, "string");
  assert.equal(tool.input.additionalProperties, false);
  assert.equal("args" in tool, false);
  assert.equal("output" in tool, false);
  const result = await tool.execute({ focus: "native contract", directory: "/forged-argument" }, {
    ...context(), directory: "/unrelated-process-context",
  });
  assert.deepEqual(Object.keys(result).sort(), ["content", "metadata"]);
  assert.match(result.content, /Reviewed the supplied checkpoint/);
  assert.equal(result.metadata.verdict, "looks_good");
  assert.equal(result.metadata.model, "fixture/model-a");
  assert.equal(result.metadata.title, result.metadata.projection.title);
  assert.equal(model.calls[0].workspaceDir, location.directory);
  assert.equal(model.calls[0].contextPack.workspace.directory, location.directory);
  assert.equal(model.calls[0].callID, "call-contract");

  // R5.3.1: the review tool plus the two reviewer-only session tools.
  const search = v2.tools.get("review_context_search");
  const expand = v2.tools.get("review_context_expand");
  assert.deepEqual(search.input.required, []); // empty query browses all history
  assert.equal(expand.input.required[0], "messageID");
  // Reviewer scratch tools: disposable RW area + sandboxed execution.
  assert.deepEqual(v2.tools.get("review_scratch_write").input.required, ["path", "content"]);
  assert.deepEqual(v2.tools.get("review_scratch_edit").input.required, ["path", "oldString", "newString"]);
  assert.deepEqual(v2.tools.get("review_scratch_exec").input.required, ["command"]);
  assert.deepEqual(v2.tools.get("review_check").input.required, ["command"]);
  assert.deepEqual(tool.input.properties.handoff.anyOf.map(x => x.type), ["string", "object"]);

  await cleanup();
  assert.equal(v2.signal.aborted, true);
  // Seven tool registrations: review, review_context_search, review_context_expand,
  // review_scratch_write, review_scratch_edit, review_scratch_exec, review_check.
  assert.deepEqual(v2.disposed.sort(), [
    "execute.after", "execute.before", "transform", "transform", "transform", "transform", "transform", "transform", "transform",
  ]);
  assert.equal(v2.tools.size, 0);
  assert.equal(v2.hooks.size, 0);
});

test("each setup binds its own workspace controls and review rounds", async (t) => {
  const first = workspace(t, "fixture/first");
  const second = workspace(t, "fixture/second");
  const a = host(first.directory);
  const b = host(second.directory);
  const plugin = createHostV2Plugin({ reviewer: reviewer(), persistControls: false });
  t.after(await plugin.setup(a.ctx));
  t.after(await plugin.setup(b.ctx));
  const a1 = await a.tools.get("review").execute({}, context());
  const b1 = await b.tools.get("review").execute({}, context());
  assert.equal(a1.metadata.round, 1);
  assert.equal(b1.metadata.round, 1);
  assert.equal(a1.metadata.model, "fixture/first");
  assert.equal(b1.metadata.model, "fixture/second");

  fs.writeFileSync(first.controlsPath, JSON.stringify({ enabled: false, model: "fixture/first" }));
  const disabled = await a.tools.get("review").execute({}, context());
  assert.equal(disabled.metadata.disabled, true);
  assert.equal(disabled.metadata.reason, "review is disabled");
  const b2 = await b.tools.get("review").execute({}, context());
  assert.equal(b2.metadata.round, 2);
  assert.equal(b2.metadata.verdict, "looks_good");
});

test("native generate.text does not select the backend single-shot client mode", async (t) => {
  const location = workspace(t);
  const v2 = host(location.directory);
  let generateCalls = 0;
  const generate = { async text() { generateCalls += 1; return { text: "single-shot response" }; } };
  v2.ctx.generate = generate;
  let backend;
  const plugin = createHostV2Plugin({ persistControls: false }, (options) => {
    backend = createPlugin(options);
    return backend;
  });
  t.after(await plugin.setup(v2.ctx));
  // These are the real backend's mode properties consumed by gateway.review.
  assert.equal(backend.reviewer.isMock, false);
  assert.equal(backend.reviewer.unconfigured, false);
  assert.ok(backend.reviewer.identity);
  assert.equal(Array.isArray(backend.reviewer.calls), false);
  assert.equal(generateCalls, 0);
  assert.equal(v2.ctx.generate, generate);
  assert.equal(typeof v2.tools.get("review").execute, "function");
});

test("native hooks retain reviewer restrictions and ordinary worker pass-through", async (t) => {
  const location = workspace(t);
  const v2 = host(location.directory);
  const plugin = createHostV2Plugin({
    reviewer: reviewer(), persistControls: false, reviewerSessionIDs: ["reviewer-contract"],
  });
  t.after(await plugin.setup(v2.ctx));
  const before = v2.hooks.get("execute.before");
  await before({ ...context(), tool: "write", input: { path: "file", content: "allowed worker" } });
  await assert.rejects(before({
    ...context("reviewer-contract"), tool: "write", input: { path: "file", content: "denied reviewer" },
  }), /denied|not allowed|read.only/i);
  await assert.rejects(before({ ...context("reviewer-contract"), tool: "review", input: {} }), /review|recurs/i);
  await v2.hooks.get("execute.after")({
    ...context(), tool: "read", input: { path: "file" }, status: "completed",
    result: { content: [{ type: "text", text: "native read result" }] },
  });
});

test("missing location or native registration fails explicitly and partial setup disposes", async (t) => {
  await assert.rejects(server.setup({ tool: {} }), /location.directory/);
  await assert.rejects(server.setup({ location: { directory: "/tmp" }, tool: {} }), /tool.transform/);
  const location = workspace(t);
  const v2 = host(location.directory, { failHook: "execute.after" });
  await assert.rejects(createHostV2Plugin({ reviewer: reviewer(), persistControls: false }).setup(v2.ctx), /registration failed/);
  assert.deepEqual(v2.disposed.sort(), ["execute.before", "transform", "transform", "transform", "transform", "transform", "transform", "transform"]);
  assert.equal(v2.tools.size, 0);
  assert.equal(v2.hooks.size, 0);
});

// Native record excerpts from the completed hot-switch round captured on
// 2026-09-11 in hot-switch-{worker,reviewer}-messages.json. IDs, timestamps,
// scope fields and this complete public reasoning part are from that round.
const capturedBoundary = {
  reviewID: "rev_1789152301137_734cjmry",
  round: 2,
  snapshotTime: "2026-09-11T18:45:01.320Z",
  workerSessionID: "ses_f6e3d063effeTdfqh86r4z1eKk",
  reviewerSessionID: "ses_f6e366f63ffepT0SVhg5cKjRsI",
};
const capturedPrompt = {
  id: "msg_091c99164001Mopv6e3N6iIRYe",
  type: "user",
  time: { created: 1789152301451 },
  text: "### 1. Scope & Boundaries\n- reviewID: rev_1789152301137_734cjmry\n- round: 2\n- snapshotTime: 2026-09-11T18:45:01.320Z\n- git HEAD: 4f8b2aef6a63beaa3b118f51d3b6b56045c7b932\n- workspace is a git repository: yes\n- worker session: ses_f6e3d063effeTdfqh86r4z1eKk\n- reviewer session: ses_f6e366f63ffepT0SVhg5cKjRsI\n\n### 2. User Requirements (Verbatim)",
};
const capturedAssistant = {
  id: "msg_091c9b8ae0014K4SwgQSppfpHK",
  type: "assistant",
  time: { created: 1789152316918, streamed: 1789152317383, completed: 1789152317412 },
  model: { id: "glm-5.2", providerID: "zai-coding-plan", variant: "default" },
  content: [{
    type: "reasoning",
    text: "Both files exist at the fixture root. Now grep for the return expression in sum.js, and read both files.",
    state: { reasoningField: "reasoning_content" },
    time: { created: 1789152316920, completed: 1789152317370 },
  }],
  finish: "tool-calls",
};
const capturedModel = "zai-coding-plan/glm-5.2";

test("captured native round reasoning excludes earlier and later user turns", () => {
  const old = {
    ...capturedAssistant, id: "old-assistant", time: { created: 1789152300000, completed: 1789152300100 },
    content: [{ type: "reasoning", text: "earlier round sentinel" }],
  };
  const next = { ...capturedPrompt, id: "next-user", time: { created: 1789152320000 }, text: "Next user turn" };
  const later = {
    ...capturedAssistant, id: "later-assistant", time: { created: 1789152321000, completed: 1789152321100 },
    content: [{ type: "reasoning", text: "later round sentinel" }],
  };
  const selected = selectRoundReasoning(
    [later, next, capturedAssistant, capturedPrompt, old], capturedBoundary, capturedModel, 1789152332000,
  );
  assert.equal(selected.reasoning, capturedAssistant.content[0].text);
  assert.deepEqual(selected.reasoningSource.messageIDs, [capturedAssistant.id]);
  assert.equal(selected.reasoningSource.promptMessageID, capturedPrompt.id);
  assert.equal(selected.reasoningSource.status, "available");
});

test("reasoning selection requires the unique exact current scope and completed model output", () => {
  const records = [capturedAssistant, capturedPrompt];
  for (const boundary of [
    { ...capturedBoundary, reviewID: "another-review" },
    { ...capturedBoundary, snapshotTime: "2026-09-11T18:45:01.319Z" },
    { ...capturedBoundary, round: 1 },
    { ...capturedBoundary, reviewerSessionID: "ses_other" },
  ]) {
    assert.equal(selectRoundReasoning(records, boundary, capturedModel).reasoningSource.status, "round-unresolved");
  }
  const duplicate = { ...capturedPrompt, id: "duplicate-prompt" };
  assert.equal(selectRoundReasoning([...records, duplicate], capturedBoundary, capturedModel).reasoning, undefined);
  assert.equal(selectRoundReasoning(records, capturedBoundary, "another/model").reasoning, undefined);
  assert.equal(selectRoundReasoning(records, capturedBoundary, capturedModel, 1789152317400).reasoning, undefined);
  const historyOnly = {
    ...capturedPrompt,
    text: capturedPrompt.text.replace("- reviewID: rev_1789152301137_734cjmry", "- reviewID: another-review") +
      "\n### 5. Previous Review\n- reviewID: rev_1789152301137_734cjmry",
  };
  assert.equal(selectRoundReasoning([capturedAssistant, historyOnly], capturedBoundary, capturedModel).reasoning, undefined);
});

test("native context enrichment adds recorded reasoning without changing existing tool results", async () => {
  const tools = [{ id: "call_bc5efef1bc6545de80b3a2a4", tool: "glob", state: { status: "completed", input: { pattern: "**/sum.js" } } }];
  const projection = {
    ...capturedBoundary, boundary: capturedBoundary, model: capturedModel, tools,
    title: "Recorded reviewer title", verdict: "looks_good", reason: "Recorded verdict", duration: "30s",
  };
  const original = { title: projection.title, output: "Existing result", metadata: { ...projection, projection } };
  const result = await projectHostReviewResult(original, {
    async context(input) {
      assert.deepEqual(input, { sessionID: capturedBoundary.reviewerSessionID });
      return { data: [capturedAssistant, capturedPrompt] };
    },
  });
  assert.equal(result.metadata.reasoning, capturedAssistant.content[0].text);
  assert.equal(result.metadata.reasoningSource.status, "available");
  assert.equal(result.metadata.tools, tools);
  assert.equal(result.metadata.projection.tools, tools);
  assert.equal(result.metadata.title, original.title);
  assert.equal(result.metadata.verdict, original.metadata.verdict);
  assert.match(result.content, /Thought\n\s+Both files exist/);
  assert.equal(original.metadata.reasoning, undefined);
});

test("context read failure does not assert provider reasoning was unavailable", async () => {
  const original = { title: "Recorded title", output: "Existing result", metadata: { boundary: capturedBoundary, model: capturedModel } };
  const result = await projectHostReviewResult(original, { async context() { throw new Error("context read failed"); } });
  assert.equal(result.content, original.output);
  assert.equal(result.metadata.reasoningSource.status, "context-unavailable");
  assert.equal(result.metadata.reasoning, undefined);
  assert.equal(result.metadata.providerUnavailable, undefined);
  const completeWithoutReasoning = { ...capturedAssistant, finish: "stop", content: [{ type: "text", text: "Final answer" }] };
  assert.equal(selectRoundReasoning([completeWithoutReasoning, capturedPrompt], capturedBoundary, capturedModel).reasoningSource.status, "not-returned");
});


test("worker checkpoint guidance follows Review ON/OFF and excludes bound reviewers", async (t) => {
  const location = workspace(t);
  const v2 = host(location.directory);
  let disposed = false;
  const sessionHooks = new Map();
  v2.ctx.session = { async hook(name, fn) {
    sessionHooks.set(name, fn);
    return { dispose() { disposed = true; } };
  } };
  const plugin = createHostV2Plugin({ reviewer: reviewer(), persistControls: false, reviewerSessionIDs: ["reviewer-fixture"] });
  const cleanup = await plugin.setup(v2.ctx);
  t.after(cleanup);
  // The reviewer registers both session hooks: "prompt" tags the reviewer's own review
  // origin, "context" carries worker guidance and the runtime obligation state.
  assert.deepEqual([...sessionHooks.keys()].sort(), ["context", "prompt"]);
  const callback = sessionHooks.get("context");
  const event = { sessionID: "worker-fixture", system: [] };
  await callback(event);
  assert.equal(event.system.length, 1);
  assert.match(event.system[0].text, /does not run reviews automatically/);
  assert.match(event.system[0].text, /nontrivial behavior, security, deployment or data changes/);
  assert.match(event.system[0].text, /Skip routine read-only queries and trivial edits/);
  assert.match(v2.tools.get("review").description, /meaningful checkpoint/);
  const reviewerEvent = { sessionID: "reviewer-fixture", system: [] };
  await callback(reviewerEvent);
  assert.equal(reviewerEvent.system.length, 0);
  fs.writeFileSync(location.controlsPath, JSON.stringify({ enabled: false, model: "fixture/model-a" }));
  const disabled = { sessionID: "worker-fixture", system: [] };
  await callback(disabled);
  assert.equal(disabled.system.length, 0);
  await cleanup(); assert.equal(disposed, true);
});

test("native review gate classifies the initiator from agent identity and the latest user command", async (t) => {
  const location = workspace(t);
  const v2 = host(location.directory);
  const sessionHooks = new Map();
  v2.ctx.session = { async hook(name, fn) {
    sessionHooks.set(name, fn);
    return { dispose() {} };
  } };
  const model = reviewer();
  const plugin = createHostV2Plugin({ reviewer: model, persistControls: false });
  t.after(await plugin.setup(v2.ctx));
  assert.deepEqual([...sessionHooks.keys()].sort(), ["context", "prompt"]);
  const callback = sessionHooks.get("context");
  const tool = v2.tools.get("review");
  // The real native Tool.Context: session/message identity + agent, no messages.
  const nativeContext = { sessionID: "worker-gate", id: "call-gate", messageID: "message-gate", agent: "build" };

  // A normal user task is not a review command: the host agent identity alone
  // gates the review, with no reviewer dispatch.
  await callback({ sessionID: "worker-gate", messages: [
    { id: "u1", type: "user", text: "Fix the retry delay regression." },
  ] });
  const gated = await tool.execute({ focus: "review" }, nativeContext);
  assert.equal(gated.metadata.cause, "insufficient-handoff");
  assert.equal(gated.metadata.initiator, "agent");
  assert.equal(model.calls.length, 0);

  // A complete Review Intent Pack dispatches the review.
  const accepted = await tool.execute({
    focus: "Verify the retry delay fix and its validation coverage",
    why: "Implementation finished, checkpoint before reporting completion",
    handoff: "Objective: fix the retry delay regression. Changes: updated retry.js. Tests: node --test retry.test.js, 15/15 passed. Unknown: none.",
  }, nativeContext);
  assert.equal(accepted.metadata.verdict, "looks_good");
  assert.equal(model.calls.length, 1);

  // An explicit user review command in the latest user message bypasses the gate.
  await callback({ sessionID: "worker-gate", messages: [
    { id: "u2", type: "user", text: "/review" },
  ] });
  const manual = await tool.execute({ focus: "check" }, nativeContext);
  assert.equal(manual.metadata.verdict, "looks_good");
  assert.equal(model.calls.length, 2);
});
