// R5.3.1 — Review Context v2 + human-readable presentation closure.
//
// Deterministic gates from the user directive §19 (A–J):
//   A. disabled review      → executionState disabled, verdict null, no round,
//                             no dispatch, no needs_context
//   B. insufficient context → executionState completed, verdict needs_context
//   C. worker handoff       → full text in reviewer prompt, marked UNVERIFIED CLAIM
//   D. user originals       → verbatim, never overridden by the handoff
//   E. review_context_search→ bound worker session only, no cross-session access
//   F. review_context_expand→ exact visible message/tool evidence
//   G. compact + long session → search recovers pre-compact user requirements
//   H. human-readable renderer → no raw JSON walls by default
//   I. raw details          → full exact input/output still recoverable
//   J. unknown tool         → generic human-readable fallback

import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";

import { createPlugin } from "../src/index.js";
import { createGateway } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";
import { createReviewContextTools } from "../src/review-context-tools.js";
import {
  buildContextPack,
  formatContextPackPrompt,
  extractEffectiveContext,
  applyUserMessageBudget,
} from "../src/context-pack.js";
import { buildReviewPrompt } from "../src/reviewer.js";
import {
  buildReviewProjection,
  formatExpandedView,
} from "../src/projection.js";
import {
  formatToolHumanLine,
  formatCheckedLines,
  normalizeToolInvocation,
} from "../src/tool-presentation.js";
import { executionStateOf } from "../src/execution-state.js";

function fakeReviewer(verdict) {
  const calls = [];
  return {
    calls,
    model: "fixture/model-x",
    identity: { model: "fixture/model-x", agent: null },
    unconfigured: false,
    async review(request) {
      calls.push(request);
      if (verdict === null) {
        return { executionState: "error", verdict: null, cause: "reviewer-error", reason: "boom", model: this.model };
      }
      return {
        executionState: "completed",
        verdict,
        reason: `reason for ${verdict}`,
        cause: "reviewer",
        model: this.model,
        contextPack: request.contextPack,
      };
    },
  };
}

function gatewayWith(reviewer, { enabled } = {}) {
  return createGateway({ identity: new SessionIdentityRegistry(), reviewer, enabled });
}

// --- A ----------------------------------------------------------------------

test("A. disabled review: executionState disabled, verdict null, no dispatch, no needs_context", async () => {
  const reviewer = fakeReviewer("looks_good");
  const gateway = gatewayWith(reviewer, { enabled: false });
  const result = await gateway.executeReview({ sessionID: "ses_a" });

  assert.equal(result.executionState, "disabled");
  assert.equal(result.verdict, null);
  assert.notEqual(result.verdict, "needs_context");
  assert.equal(reviewer.calls.length, 0);
  assert.equal(gateway.sessions.size, 0);
  assert.equal(gateway.getSession("ses_a"), null);
  assert.equal(result.projection.title, "Review · off");
  // No fake reviewer-round identity for a disabled control event.
  assert.equal(result.reviewID, null);
  assert.equal(result.round, null);
  assert.ok(result.projection.expandedText.includes("review is disabled"));
});

test("A2. disabled request is not recorded as a reviewer round", async () => {
  const reviewer = fakeReviewer("looks_good");
  const gateway = gatewayWith(reviewer, { enabled: false });
  await gateway.executeReview({ sessionID: "ses_a2" });
  // Still zero rounds after the disabled request.
  assert.equal(gateway.getSession("ses_a2"), null);

  // Re-enable: the first real review is round 1, not round 2.
  const enabledGateway = createGateway({
    identity: new SessionIdentityRegistry(),
    reviewer,
  });
  const on = await enabledGateway.executeReview({ sessionID: "ses_a2" });
  assert.equal(on.round, 1);
});

// --- B ----------------------------------------------------------------------

test("B. real insufficient context: executionState completed, verdict needs_context", async () => {
  const reviewer = fakeReviewer("needs_context");
  const gateway = gatewayWith(reviewer);
  const result = await gateway.executeReview({ sessionID: "ses_b" });
  assert.equal(result.executionState, "completed");
  assert.equal(result.verdict, "needs_context");
  assert.equal(result.projection.symbol, "?");
});

test("B2. timeout and error executions carry verdict null, not needs_context", async () => {
  assert.equal(
    executionStateOf({ executionState: "timeout", verdict: null }),
    "timeout",
  );
  const timedOut = buildReviewProjection({
    model: "fixture/model-x",
    executionState: "timeout",
    verdict: null,
    durationMs: 90000,
    reason: "the reviewer did not finish within its time budget",
  });
  assert.equal(timedOut.title, "Review · timeout");
  assert.equal(timedOut.verdict, null);

  const errored = buildReviewProjection({
    model: "fixture/model-x",
    executionState: "error",
    verdict: null,
    reason: "provider failed",
  });
  assert.equal(errored.title, "Review · error");
  assert.equal(errored.verdict, null);
});

// --- C ----------------------------------------------------------------------

test("C. worker handoff enters the reviewer prompt marked UNVERIFIED CLAIM", async () => {
  const reviewer = fakeReviewer("looks_good");
  const gateway = gatewayWith(reviewer);
  await gateway.executeReview({
    sessionID: "ses_c",
    handoff: "I moved generation tracking into checkpoint state and all tests pass",
  });
  const request = reviewer.calls[0];
  const prompt = request.contextPack
    ? formatContextPackPrompt(request.contextPack)
    : "";
  assert.match(prompt, /### 3\. Worker Handoff — UNVERIFIED CLAIM/);
  assert.match(prompt, /generation tracking into checkpoint state/);
  assert.match(prompt, /may be incomplete,\s+misleading, or wrong/);
});

test("C2. handoff is also rendered on the packless R1 prompt path", () => {
  const prompt = buildReviewPrompt({
    focus: "f",
    handoff: "packless handoff text",
  });
  assert.match(prompt, /## Worker handoff \(UNVERIFIED CLAIM\)/);
  assert.match(prompt, /packless handoff text/);
});

// --- D ----------------------------------------------------------------------

test("D. user originals stay verbatim and are not overridden by the handoff", async () => {
  const reviewer = fakeReviewer("looks_good");
  const gateway = gatewayWith(reviewer);
  const userOriginal = "必须保持 public API 不变\n禁止修改 restart.test.js";
  await gateway.executeReview({
    sessionID: "ses_d",
    handoff: "the user asked for a full rewrite of the public API",
    messages: [
      { type: "user", id: "msg_d1", content: userOriginal, time: { created: 1 } },
      { type: "assistant", id: "msg_d2", content: [{ type: "text", text: "working" }], time: { created: 2 } },
    ],
  });
  const pack = reviewer.calls[0].contextPack;
  assert.equal(pack.userMessages.length, 1);
  assert.equal(pack.userMessages[0].content, userOriginal);
  assert.equal(pack.userMessages[0].isOriginal, true);
  const markdown = formatContextPackPrompt(pack);
  assert.match(markdown, /### 2\. User-role Messages — Recorded Text & Provenance/);
  assert.match(markdown, /必须保持 public API 不变/);
  assert.match(markdown, /禁止修改 restart\.test\.js/);
  // The handoff remains a separate, clearly-marked claim.
  assert.match(markdown, /### 3\. Worker Handoff — UNVERIFIED CLAIM/);
});

test("D2. user message budget degrades middle messages to refs with explicit gaps", () => {
  const messages = [
    { messageID: "m0", content: "x".repeat(100), isOriginal: true },
    { messageID: "m1", content: "y".repeat(100) },
    { messageID: "m2", content: "z".repeat(100) },
    { messageID: "m3", content: "latest correction" },
  ];
  const { messages: out, gaps } = applyUserMessageBudget(messages, 250);
  // Original and latest survive verbatim.
  assert.equal(out[0].content, messages[0].content);
  assert.equal(out[3].content, "latest correction");
  // Some middle message was reduced to a ref...
  const refIndex = out.findIndex((m) => m.truncatedToRef === true);
  assert.ok(refIndex > 0, "expected a middle message degraded to a ref");
  assert.match(out[refIndex].content, /review_context_expand/);
  // ...and the loss is recorded, never silent.
  assert.ok(gaps.length >= 1);
  assert.match(gaps[0], /truncated to a reference by the context budget/);
});

// --- E ----------------------------------------------------------------------

function makeSearchTools(messages, binding = { reviewer: "ses_rev_bound", worker: "ses_worker_bound" }) {
  const identity = new SessionIdentityRegistry();
  identity.markReviewerSession(binding.reviewer);
  // A second reviewer session exists but is NOT bound to this worker.
  identity.markReviewerSession("ses_rev_other");
  return createReviewContextTools({
    isReviewerSession: (id) => identity.isReviewerSession(id),
    resolveWorkerSession: async (reviewerID) =>
      reviewerID === binding.reviewer ? binding.worker : null,
    getSessionContext: async (workerID) =>
      workerID === binding.worker ? messages : null,
  });
}

test("E. review_context_search serves only the bound worker session", async () => {
  const tools = makeSearchTools([
    {
      type: "user",
      id: "msg_e1",
      content: "find the NEVFP4 quantization constraint",
      time: { created: 1 },
    },
    {
      type: "assistant",
      id: "msg_e2",
      content: [{ type: "text", text: "investigating" }],
      time: { created: 2 },
    },
  ]);

  // Bound reviewer session: search works. The V2 host tool contract wraps
  // results in an object with an `output` string.
  const ok = JSON.parse(
    (await tools.search.execute({ query: "NEVFP4" }, { sessionID: "ses_rev_bound" })).output,
  );
  assert.equal(ok.total, 1);
  assert.equal(ok.results[0].messageID, "msg_e1");
  assert.equal(ok.results[0].role, "user");
  assert.match(ok.results[0].snippet, /NEVFP4/);

  // A different reviewer session is not bound to this worker: refused.
  const stranger = (
    await tools.search.execute({ query: "NEVFP4" }, { sessionID: "ses_rev_other" })
  ).output;
  assert.match(stranger, /no worker session is currently bound/);

  // A worker session: refused outright.
  const worker = (
    await tools.search.execute({ query: "NEVFP4" }, { sessionID: "ses_worker_bound" })
  ).output;
  assert.match(worker, /available only to the bound reviewer session/);
});

test("E2. the execution gate denies review_context tools for non-reviewer sessions", async () => {
  const reviewer = fakeReviewer("looks_good");
  const gateway = gatewayWith(reviewer);
  await assert.rejects(
    () =>
      gateway.beforeToolExecute(
        { tool: "review_context_search", sessionID: "ses_worker_x", args: { query: "q" } },
        {},
      ),
    (error) => /reviewer-only-tool|bound reviewer session/.test(error.message),
  );
  // Reviewer sessions may use them (allowlisted investigation tools).
  const identity = new SessionIdentityRegistry();
  identity.markReviewerSession("ses_rev_ok");
  const gate = createGateway({ identity, reviewer });
  await gate.beforeToolExecute(
    { tool: "review_context_search", sessionID: "ses_rev_ok", args: { query: "q" } },
    {},
  );
});

test("E3. roles filter and limit are mechanical", async () => {
  const tools = makeSearchTools([
    { type: "user", id: "u1", content: "alpha token", time: { created: 1 } },
    { type: "assistant", id: "a1", content: [{ type: "text", text: "alpha work" }], time: { created: 2 } },
    {
      type: "assistant",
      id: "t1",
      content: [{ type: "tool", name: "read", state: { status: "completed", input: { path: "alpha.js" }, output: "file" } }],
      time: { created: 3 },
    },
  ]);
  const usersOnly = JSON.parse(
    (await tools.search.execute({ query: "alpha", roles: ["user"] }, { sessionID: "ses_rev_bound" })).output,
  );
  assert.equal(usersOnly.total, 1);
  assert.equal(usersOnly.results[0].role, "user");

  const limited = JSON.parse(
    (await tools.search.execute({ query: "alpha", limit: 1 }, { sessionID: "ses_rev_bound" })).output,
  );
  assert.equal(limited.results.length, 1);
  assert.equal(limited.truncated, true);
});

// --- F ----------------------------------------------------------------------

test("F. review_context_expand returns exact visible message and tool evidence", async () => {
  const tools = makeSearchTools([
    {
      type: "user",
      id: "msg_f1",
      content: "verify sum.js returns a + b",
      time: { created: 1 },
    },
    {
      type: "assistant",
      id: "msg_f2",
      content: [
        { type: "reasoning", text: "public reasoning part" },
        { type: "tool", name: "read", state: { status: "completed", input: { path: "sum.js" }, output: "return a + b" } },
      ],
      time: { created: 2 },
    },
  ]);
  const expanded = JSON.parse(
    (await tools.expand.execute({ messageID: "msg_f2" }, { sessionID: "ses_rev_bound" })).output,
  );
  assert.equal(expanded.role, "tool");
  assert.deepEqual(expanded.reasoning, ["public reasoning part"]);
  assert.equal(expanded.tools[0].name, "read");
  assert.deepEqual(expanded.tools[0].input, { path: "sum.js" });
  assert.equal(expanded.tools[0].output, "return a + b");

  const userMsg = JSON.parse(
    (await tools.expand.execute({ messageID: "msg_f1" }, { sessionID: "ses_rev_bound" })).output,
  );
  assert.equal(userMsg.text, "verify sum.js returns a + b");

  const missing = (
    await tools.expand.execute({ messageID: "msg_nope" }, { sessionID: "ses_rev_bound" })
  ).output;
  assert.match(missing, /was not found/);
});

// --- G ----------------------------------------------------------------------

test("G. compact + long session: search recovers pre-compact user requirements", () => {
  const longSession = [
    { type: "compaction", id: "c1", content: "Summary: user wants restart recovery without public API changes.", time: { created: 0 } },
    { type: "user", id: "old1", content: "original requirement: never break the restart recovery contract", time: { created: 1 } },
    { type: "assistant", id: "a1", content: [{ type: "text", text: "much later work" }], time: { created: 5000 } },
  ];
  const effective = extractEffectiveContext(longSession);
  assert.match(effective.compact, /restart recovery without public API changes/);

  const pack = buildContextPack({
    userMessages: [], // pre-compact verbatim messages were dropped from the pack
    effectiveContext: effective,
  });
  const markdown = formatContextPackPrompt(pack);
  assert.match(markdown, /### 5\. OpenCode Effective Context/);
  assert.match(markdown, /restart recovery without public API changes/);
  assert.match(markdown, /review_context_search/);
  assert.match(
    markdown,
    /no user messages were captured for this round/i,
  );

  // The reviewer can still find the pre-compact requirement through search.
  const tools = makeSearchTools(longSession);
  return tools.search
    .execute({ query: "restart recovery contract" }, { sessionID: "ses_rev_bound" })
    .then((result) => {
      const found = JSON.parse(result.output);
      assert.equal(found.total, 1);
      assert.equal(found.results[0].messageID, "old1");
    });
});

// --- H ----------------------------------------------------------------------

test("H. human-readable renderer: no raw JSON walls in the default layers", () => {
  const projection = buildReviewProjection({
    reviewID: "rev_h",
    round: 1,
    model: "fixture/model-x",
    executionState: "completed",
    verdict: "changes_requested",
    reason: "stale generation id reuse",
    feedback: "Regenerate the checkpoint id after a failed restore.",
    durationMs: 8400,
    reasoning: "I checked the restore path.",
    tools: [
      {
        name: "read",
        state: { status: "completed", input: { path: "/very/long/path/src/runtime.js" }, output: "Read file /very/long/path/src/runtime.js, lines 1-512" },
      },
      {
        name: "grep",
        state: { status: "completed", input: { pattern: "restoreCheckpoint" }, output: "Found 4 matches" },
      },
    ],
  });
  const expanded = formatExpandedView(projection);

  // Human layers present.
  assert.match(expanded, /Thought/);
  assert.match(expanded, /Checked/);
  assert.match(expanded, /• Read `src\/runtime\.js` · 512 lines inspected/);
  assert.match(expanded, /• Searched `restoreCheckpoint` · 4 matches/);
  assert.match(expanded, /✗ Changes requested/);
  assert.match(expanded, /Recommended changes/);

  // Raw JSON only lives in the forensic layer.
  const evidenceIndex = expanded.indexOf("▸ Evidence / raw tool details");
  assert.ok(evidenceIndex > 0);
  const humanLayer = expanded.slice(0, evidenceIndex);
  assert.doesNotMatch(humanLayer, /\{"path"/);
  assert.doesNotMatch(humanLayer, /"pattern"/);
});

// --- I ----------------------------------------------------------------------

test("I. raw details: exact inputs and outputs remain recoverable", () => {
  const projection = buildReviewProjection({
    executionState: "completed",
    verdict: "looks_good",
    model: "m",
    reason: "ok",
    tools: [
      {
        name: "read",
        state: { status: "completed", input: { path: "src/foo.js" }, output: "Read file src/foo.js, lines 1-137" },
      },
    ],
  });
  const expanded = formatExpandedView(projection);
  const evidence = expanded.slice(expanded.indexOf("▸ Evidence / raw tool details"));
  assert.match(evidence, /\$ read · completed/);
  assert.match(evidence, /"path": "src\/foo\.js"/);
  assert.match(evidence, /Read file src\/foo\.js, lines 1-137/);
});

// --- J ----------------------------------------------------------------------

test("J. unknown tool renders a generic human-readable fallback", () => {
  const line = formatToolHumanLine({
    name: "lsp_document",
    status: "completed",
    input: { path: "a.ts" },
    output: "",
  });
  assert.match(line, /^lsp_document `a\.ts` · done$/);

  const weird = normalizeToolInvocation({ name: "future_tool", state: { status: "completed" } });
  assert.match(formatToolHumanLine(weird), /^future_tool · completed$/);

  // String traces and malformed entries never throw.
  assert.match(formatCheckedLines(["grep", null, 42])[0], /• grep/);
});

// --- plugin-level integration -------------------------------------------------

test("plugin exposes the review_context tools and they refuse non-reviewer callers", async () => {
  const plugin = createPlugin({ reviewer: fakeReviewer("looks_good") });
  assert.equal(typeof plugin.reviewContextTools.search.execute, "function");
  assert.equal(typeof plugin.reviewContextTools.expand.execute, "function");

  const refused = (
    await plugin.reviewContextTools.search.execute(
      { query: "anything" },
      { sessionID: "ses_not_a_reviewer" },
    )
  ).output;
  assert.match(refused, /available only to the bound reviewer session/);
});

test("review tool forwards handoff from model args into the gateway", async () => {
  const reviewer = fakeReviewer("looks_good");
  const plugin = createPlugin({ reviewer });
  const out = await plugin.reviewTool.execute(
    { focus: "f", handoff: "did the thing" },
    { sessionID: "ses_handoff_fwd", callID: "c1" },
  );
  assert.equal(out.executionState, "completed");
  assert.equal(out.verdict, "looks_good");
  assert.equal(reviewer.calls[0].contextPack.workerHandoff, "did the thing");
});

test("rounds are only recorded for completed verdicts (timeout/error are mechanical)", async () => {
  let flakyCalls = 0;
  const flaky = {
    model: "fixture/model-x",
    identity: { model: "fixture/model-x", agent: null },
    unconfigured: false,
    // calls array marks this reviewer as a mock for the gateway, keeping
    // the round-recording test on the in-memory session path.
    calls: [],
    async review(request) {
      flakyCalls += 1;
      this.calls.push(`call-${flakyCalls}`);
      if (flakyCalls === 1) {
        return { executionState: "timeout", verdict: null, cause: "timeout", reason: "slow", model: this.model };
      }
      return {
        executionState: "completed",
        verdict: "looks_good",
        reason: "fine now",
        cause: "reviewer",
        model: this.model,
        reviewID: request.reviewID,
      };
    },
  };
  const gateway = createGateway({ identity: new SessionIdentityRegistry(), reviewer: flaky,
    // Resume is valid only for a complete, unchanged delivered-input boundary.
    transcriptLoader: async () => [{ type: "user", id: "flaky-requirement", text: "Check this fixture" }],
    effectiveContextLoader: async () => [],
  });
  const timedOut = await gateway.executeReview({ sessionID: "ses_flaky" });
  assert.equal(timedOut.executionState, "timeout");
  assert.equal(timedOut.verdict, null);
  const session = gateway.getSession("ses_flaky");
  assert.equal(session.rounds.length, 0);

  const ok = await gateway.executeReview({ sessionID: "ses_flaky" });
  assert.equal(ok.executionState, "completed");
  assert.equal(ok.round, 1);
  assert.equal(gateway.getSession("ses_flaky").rounds.length, 1);
});


// --- R5.3.4: chronological reviewer timeline ---------------------------------

test("timeline: preserves real execution order (reasoning -> tool -> reasoning -> tool -> text)", async () => {
  const { buildReviewerTimeline, stripVerdictLine } = await import("../src/reviewer-timeline.js");
  const messages = [
    { type: "user", id: "u0", text: "review prompt", time: { created: 100 } },
    { type: "assistant", id: "a1", time: { created: 200 }, content: [
      { type: "reasoning", text: "why A" },
      { type: "tool", id: "call_1", name: "grep", state: { status: "completed", input: { pattern: "x" }, content: [{ type: "text", text: "src/a.js\n  3 │ xxx" }] } },
    ]},
    { type: "assistant", id: "a2", time: { created: 300 }, content: [
      { type: "reasoning", text: "why B" },
      { type: "tool", id: "call_2", name: "read", state: { status: "completed", input: { path: "src/a.js" }, content: [{ type: "text", text: "1: code" }] } },
      { type: "text", text: "Findings so far.\nREVIEW_VERDICT: {\"verdict\":\"looks_good\",\"reason\":\"ok\"}" },
    ]},
  ];
  const timeline = buildReviewerTimeline(messages, { since: 150 });
  assert.deepEqual(timeline.map((e) => e.type), ["reasoning", "tool", "reasoning", "tool", "text"]);
  assert.equal(timeline[0].text, "why A");
  assert.equal(timeline[1].tool, "grep");
  assert.match(timeline[1].output, /src\/a\.js/);
  assert.equal(timeline[2].text, "why B");
  assert.equal(timeline[4].text, "Findings so far."); // verdict line stripped
  assert.equal(stripVerdictLine("REVIEW_VERDICT: {\"verdict\":\"looks_good\"}"), "");
});

test("timeline: excludes earlier-round messages and bounds explicitly", async () => {
  const { buildReviewerTimeline } = await import("../src/reviewer-timeline.js");
  const messages = [
    { type: "assistant", id: "old", time: { created: 100 }, content: [{ type: "reasoning", text: "previous round" }] },
    { type: "assistant", id: "new", time: { created: 5000 }, content: [{ type: "reasoning", text: "current round" }] },
  ];
  assert.deepEqual(buildReviewerTimeline(messages, { since: 4000 }).map((e) => e.text), ["current round"]);
  const many = Array.from({ length: 30 }, (_, i) => ({
    type: "assistant", id: `a${i}`, time: { created: 1000 + i },
    content: [{ type: "reasoning", text: `t${i}` }],
  }));
  const bounded = buildReviewerTimeline(many, { since: 0, maxEvents: 10 });
  assert.equal(bounded.length, 11);
  assert.equal(bounded[10].type, "truncated");
});

test("reviewerSessionRegistry reverse lookup resolves worker bindings", async () => {
  const { ReviewerSessionRegistry } = await import("../src/session-memory.js");
  const registry = new ReviewerSessionRegistry();
  const session = registry.getOrCreate("ses_worker_rev", { reviewerSessionID: "ses_rev_lookup" });
  assert.equal(await registry.findWorkerSessionID("ses_rev_lookup"), "ses_worker_rev");
  assert.equal(await registry.findWorkerSessionID("ses_rev_unknown"), null);
  void session;
});
