// P2 trace-memory bridge tests:
//   A. collectTraceMemory against a real fixture store layout:
//      available/instruction ordering/unresolved count/latest review ref,
//      missing store fail-open, malformed JSON fail-open.
//   B. Context Pack integration: traceMemory null / unavailable / empty /
//      populated → coverage gaps and the UNVERIFIED section rendering with
//      renumbered sections.
//   C. Gateway production path: an injected bridge's material reaches
//      reviewer.review inside the Context Pack; bridge failure degrades to
//      a coverage gap without throwing.

import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import path from "node:path";
import fs from "node:fs/promises";
import os from "node:os";

import { collectTraceMemory, orderNotes } from "../src/trace-bridge.js";
import { buildContextPack, formatContextPackPrompt } from "../src/context-pack.js";
import { createGateway } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";

const sha256 = (value) => createHash("sha256").update(value).digest("hex");

async function makeFixtureStore(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "trace-bridge-"));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const workspace = path.join(root, "repo");
  await fs.mkdir(workspace, { recursive: true });
  const storeRoot = path.join(root, "store");
  const workspaceDir = path.join(storeRoot, "workspaces", sha256(workspace));
  await fs.mkdir(path.join(workspaceDir, "sessions"), { recursive: true });
  await fs.mkdir(path.join(workspaceDir, "intents"), { recursive: true });
  return { root, workspace, storeRoot, workspaceDir };
}

function writeWorkerSession(store) {
  return {
    sessionID: "ses_w",
    agent: "build",
    intent: {
      ref: "evt_intent1",
      summary: "Ship the parser fix without regressing the tokenizer",
      status: "active",
      paths: ["/repo/src/parser.js", "/repo/src/tokenizer.js"],
      resources: ["node --test"],
      at: 1000,
    },
    notes: [
      { ref: "evt_note1", kind: "decision", at: 1100, text: "Chose approach A over B", source_refs: ["evt_e1"] },
      { ref: "evt_note2", kind: "unresolved", at: 1200, text: "Tokenizer edge case on CRLF input still open", source_refs: [] },
      { ref: "evt_note3", kind: "finding", at: 1150, text: "Baseline tests pass", source_refs: [] },
    ],
    recent: [
      { ref: "evt_read1", type: "tool.after", at: 900, tool: "read", status: "completed" },
      { ref: "evt_review1", type: "tool.after", at: 1050, tool: "review", status: "completed" },
    ],
    conflicts: [],
    intent_conflicts: [{ ref: "c1" }],
    pending: {},
    compact: null,
    lastActivity: 1200,
  };
}

test("bridge A: collects intent, prioritized notes, counts and latest review ref", async (t) => {
  const { workspace, storeRoot, workspaceDir } = await makeFixtureStore(t);
  await fs.writeFile(
    path.join(workspaceDir, "sessions", `${sha256("ses_w")}.json`),
    JSON.stringify(writeWorkerSession()),
  );
  const memory = await collectTraceMemory({ directory: workspace, workerSessionID: "ses_w", storeRoot });
  assert.equal(memory.available, true);
  assert.equal(memory.intent.status, "active");
  assert.equal(memory.intent.ref, "evt_intent1");
  assert.equal(memory.unresolvedCount, 1);
  assert.equal(memory.noteTotal, 3);
  assert.equal(memory.intentConflicts, 1);
  assert.deepEqual(memory.notes.map((n) => n.kind), ["unresolved", "decision", "finding"]);
  assert.equal(memory.notes[0].ref, "evt_note2");
  assert.equal(memory.latestReviewRef.ref, "evt_review1");
  assert.equal(memory.latestReviewRef.identityVerified, false);
  assert.equal(memory.latestReviewRef.identityGap, "invalid_event_ref");
  assert.deepEqual(memory.reviewRefs, [memory.latestReviewRef]);
});

test("bridge A: declared intent file is a fallback when the session projection lacks intent", async (t) => {
  const { workspace, storeRoot, workspaceDir } = await makeFixtureStore(t);
  await fs.writeFile(
    path.join(workspaceDir, "sessions", `${sha256("ses_w2")}.json`),
    JSON.stringify({ sessionID: "ses_w2", notes: [], recent: [], intent: null }),
  );
  await fs.writeFile(
    path.join(workspaceDir, "intents", `${sha256("ses_w2")}.json`),
    JSON.stringify({ ref: "evt_i2", summary: "declared", status: "active", paths: [], resources: [], related_refs: [] }),
  );
  const memory = await collectTraceMemory({ directory: workspace, workerSessionID: "ses_w2", storeRoot });
  assert.equal(memory.available, true);
  assert.equal(memory.intent.summary, "declared");
});

test("bridge A: missing store degrades to available:false with a reason", async (t) => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "trace-bridge-none-"));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const memory = await collectTraceMemory({ directory: root, workerSessionID: "ses_absent", storeRoot: path.join(root, "no-store") });
  assert.equal(memory.available, false);
  assert.match(memory.reason, /no trace projection/);
});

test("bridge A: malformed session projection still yields the declared intent", async (t) => {
  const { workspace, storeRoot, workspaceDir } = await makeFixtureStore(t);
  await fs.writeFile(path.join(workspaceDir, "sessions", `${sha256("ses_bad")}.json`), "{not json");
  await fs.writeFile(
    path.join(workspaceDir, "intents", `${sha256("ses_bad")}.json`),
    JSON.stringify({ ref: "evt_ibad", summary: "declared before corruption", status: "waiting", paths: [], resources: [], related_refs: [] }),
  );
  const memory = await collectTraceMemory({ directory: workspace, workerSessionID: "ses_bad", storeRoot });
  assert.equal(memory.available, true);
  assert.equal(memory.intent.summary, "declared before corruption");
  assert.equal(memory.intent.status, "waiting");
  // malformed projection content is indistinguishable from absent at this
  // layer: both fail open, and the pack records the emptiness explicitly.
  assert.deepEqual(memory.notes, []);
});

test("bridge A: guards missing identity and directory inputs", async () => {
  assert.equal((await collectTraceMemory({})).available, false);
  assert.equal((await collectTraceMemory({ workerSessionID: "ses_x" })).available, false);
});

test("bridge A: orderNotes is deterministic and leads with unresolved", () => {
  const ordered = orderNotes([
    { ref: "c", kind: "finding", at: 30 },
    { ref: "a", kind: "unresolved", at: 10 },
    { ref: "b", kind: "unresolved", at: 20 },
  ]);
  assert.deepEqual(ordered.map((n) => n.ref), ["b", "a", "c"]);
});

test("bridge C: exact completed receipt identity wins over nearby or newer records", async () => {
  const { correlatePreviousReviewTraceRef: correlate } = await import("../src/gateway.js");
  const previous = { reviewID: "rev_expected", callID: "call_expected", verdict: "looks_good", timestamp: new Date(1000).toISOString(), boundary: { workerSessionID: "worker" } };
  const exact = { ref: "evt_exact", at: 99000, identityVerified: true, reviewID: previous.reviewID, callID: previous.callID, executionState: "completed", verdict: previous.verdict, workerSessionID: "worker" };
  const wrong = { ...exact, ref: "evt_close", at: 1001, reviewID: "other_review" };
  assert.equal(correlate([wrong, exact], previous), "evt_exact");
  for (const changed of [{identityVerified:false}, {callID:"other"}, {workerSessionID:"other"}, {verdict:"changes_requested"}, {executionState:"timeout"}]) {
    assert.equal(correlate([{...exact, ...changed}, wrong], previous), null);
  }
  assert.equal(correlate([exact, {...exact, ref:"evt_conflict"}], previous), null);
  assert.equal(correlate([exact], {timestamp: previous.timestamp}), null);
  assert.equal(correlate([], previous), null);
  assert.equal(correlate([exact], null), null);
});

function packWith(traceMemory, gaps) {
  return buildContextPack({
    round: 1,
    reviewID: "rev_t",
    gitState: { isGit: false, directory: "/repo" },
    userMessages: [{ messageID: "m1", content: "do the thing", isOriginal: true, timestamp: 1, origin: "user", hasNonText: false }],
    traceMemory,
    coverageGaps: gaps ?? [],
  });
}

test("bridge B: absent trace memory records a coverage gap", () => {
  const pack = packWith(null);
  assert.ok(pack.coverageGaps.some((gap) => gap.includes("trace memory was not collected")));
});

test("bridge B: unavailable trace memory records the reason", () => {
  const pack = packWith({ available: false, reason: "no trace projection" });
  assert.ok(pack.coverageGaps.some((gap) => gap.includes("unavailable: no trace projection")));
});

test("bridge B: empty-but-available trace memory is flagged, not silent", () => {
  const pack = packWith({ available: true, intent: null, notes: [], unresolvedCount: 0, intentConflicts: 0, noteTotal: 0 });
  assert.ok(pack.coverageGaps.some((gap) => gap.includes("available but empty")));
});

test("bridge B: populated memory renders the UNVERIFIED section with refs and renumbering", () => {
  const pack = packWith({
    available: true,
    workspaceID: "w1",
    intent: { ref: "evt_intent1", summary: "Ship the parser fix", status: "active", paths: ["/repo/src/parser.js"] },
    intentConflicts: 1,
    unresolvedCount: 1,
    noteTotal: 3,
    notes: [
      { ref: "evt_note2", kind: "unresolved", at: 1200, text: "CRLF edge case open", source_refs: [] },
      { ref: "evt_note1", kind: "decision", at: 1100, text: "Chose approach A", source_refs: ["evt_e1"] },
    ],
    latestReviewRef: { ref: "evt_review1", at: 1050, status: "completed" },
  });
  const text = formatContextPackPrompt(pack);
  assert.match(text, /### 6\. Worker Trace Memory — MODEL-AUTHORED \(UNVERIFIED\)/);
  assert.match(text, /Current intent\*\* \(active, ref: evt_intent1\)/);
  assert.match(text, /\[unresolved\] \(ref: evt_note2\)/);
  assert.match(text, /cites: evt_e1/);
  assert.match(text, /Latest recorded review tool receipt: evt_review1/);
  assert.match(text, /trace_expand/);
  // renumbered sections
  assert.match(text, /### 7\. Workspace & Code Changes/);
  assert.match(text, /### 8\. Actions & Events/);
  assert.match(text, /### 12\. Coverage & Gaps/);
  assert.equal(pack.coverageGaps.some((gap) => gap.includes("trace memory")), false);
});

test("bridge C: gateway passes bridge material into the reviewer's Context Pack", async (t) => {
  const calls = [];
  const reviewer = {
    model: "fixture/test-reviewer-model",
    agent: null,
    review: async (request) => {
      calls.push(request);
      return { verdict: "looks_good", reason: "ok", reviewID: request.reviewID };
    },
  };
  const gateway = createGateway({
    identity: new SessionIdentityRegistry(),
    reviewer,
    traceBridge: async () => ({
      available: true,
      intent: { ref: "evt_i", summary: "worker intent", status: "active", paths: [] },
      notes: [{ ref: "evt_n", kind: "unresolved", at: 1, text: "open question", source_refs: [] }],
      unresolvedCount: 1,
      noteTotal: 1,
      intentConflicts: 0,
      latestReviewRef: null,
    }),
  });
  const result = await gateway.executeReview({ sessionID: "ses_bridge", gitState: { isGit: false, directory: "/repo" } });
  assert.equal(result.executionState, "completed");
  const pack = calls[0]?.contextPack;
  assert.ok(pack, "reviewer received a context pack");
  assert.equal(pack.traceMemory.available, true);
  assert.equal(pack.traceMemory.intent.summary, "worker intent");
  const rendered = formatContextPackPrompt(pack);
  assert.match(rendered, /worker intent/);
  assert.match(rendered, /open question/);
});

test("bridge C: a failing bridge degrades to a coverage gap and review still completes", async () => {
  const calls = [];
  const reviewer = {
    model: "fixture/test-reviewer-model",
    agent: null,
    review: async (request) => {
      calls.push(request);
      return { verdict: "changes_requested", reason: "fix this", reviewID: request.reviewID };
    },
  };
  const gateway = createGateway({
    identity: new SessionIdentityRegistry(),
    reviewer,
    traceBridge: async () => {
      throw new Error("bridge exploded");
    },
  });
  const result = await gateway.executeReview({ sessionID: "ses_bridge_fail", gitState: { isGit: false, directory: "/repo" } });
  assert.equal(result.verdict, "changes_requested");
  const pack = calls[0]?.contextPack;
  assert.equal(pack.traceMemory.available, false);
  assert.match(pack.traceMemory.reason, /bridge exploded|trace bridge failed/);
  assert.ok(pack.coverageGaps.some((gap) => gap.includes("trace memory unavailable")));
});

test("bridge C: previous review cites its identity-verified completed trace receipt", async () => {
  const calls = [];
  const reviewer = {
    model: "fixture/test-reviewer-model",
    agent: null,
    review: async (request) => {
      calls.push(request);
      return { verdict: "looks_good", reason: "ok", reviewID: request.reviewID };
    },
  };
  // Simulates the trace store's recent window: the review evidence event
  // lands moments after the round is recorded.
  const reviewLog = [];
  const gateway = createGateway({
    identity: new SessionIdentityRegistry(),
    reviewer,
    traceBridge: async () => ({
      available: true,
      intent: null,
      notes: [{ ref: "evt_n", kind: "decision", at: 1, text: "decided", source_refs: [] }],
      unresolvedCount: 0,
      noteTotal: 1,
      intentConflicts: 0,
      reviewRefs: [...reviewLog],
      latestReviewRef: reviewLog[reviewLog.length - 1] ?? null,
    }),
  });
  await gateway.executeReview({ sessionID: "ses_loop", gitState: { isGit: false, directory: "/repo" } });
  reviewLog.push({ ref: "evt_prev_review", at: Date.now(), status: "completed", identityVerified: true, reviewID: calls[0].reviewID, workerSessionID:"ses_loop", executionState:"completed", verdict:"looks_good" });
  await gateway.executeReview({ sessionID: "ses_loop", gitState: { isGit: false, directory: "/repo" } });
  const pack2 = calls[1]?.contextPack;
  assert.ok(pack2?.previousReview, "second round carries a previous review");
  assert.equal(pack2.previousReview.trace_ref, "evt_prev_review");
  const rendered = formatContextPackPrompt(pack2);
  assert.match(rendered, /trace evidence of that round: evt_prev_review/);
});

test("bridge C: a timed-out intermediate invocation is never cited as the previous round's evidence", async () => {
  // The reviewer-requested regression: round 1 succeeds, the next review
  // TIMES OUT (its trace event lands much later), then a new review runs.
  // previousReview is still round 1; the timeout event must NOT be cited.
  const calls = [];
  let mode = "ok";
  const reviewer = {
    model: "fixture/test-reviewer-model",
    agent: null,
    review: async (request) => {
      calls.push(request);
      if (mode === "timeout") {
        return { executionState: "timeout", verdict: null, reason: "the reviewer did not finish within its time budget", reviewID: request.reviewID };
      }
      return { verdict: "looks_good", reason: "ok", reviewID: request.reviewID };
    },
  };
  const reviewLog = [];
  const gateway = createGateway({
    identity: new SessionIdentityRegistry(),
    reviewer,
    traceBridge: async () => ({
      available: true,
      intent: null,
      notes: [],
      unresolvedCount: 0,
      noteTotal: 0,
      intentConflicts: 0,
      reviewRefs: [...reviewLog],
      latestReviewRef: reviewLog[reviewLog.length - 1] ?? null,
    }),
  });

  // Round 1 completes; its trace evidence lands right after.
  await gateway.executeReview({ sessionID: "ses_t1", gitState: { isGit: false, directory: "/repo" } });
  reviewLog.push({ ref: "evt_round1", at: Date.now(), status: "completed", identityVerified: true, reviewID: calls[0].reviewID, workerSessionID:"ses_t1", executionState:"completed", verdict:"looks_good" });

  // The intermediate invocation times out ~3 minutes later; the trace store
  // still records a completed tool.after event for it.
  mode = "timeout";
  const timedOut = await gateway.executeReview({ sessionID: "ses_t1", gitState: { isGit: false, directory: "/repo" } });
  assert.equal(timedOut.executionState, "timeout");
  assert.equal(timedOut.verdict, null);
  reviewLog.push({ ref: "evt_round2_timeout", at: Date.now() + 180_000, status: "completed", identityVerified:true, reviewID:calls[1].reviewID, workerSessionID:"ses_t1", executionState:"timeout", verdict:null });

  // A new review: previousReview must be round 1, and its evidence must be
  // the correlated ref — never the timeout invocation's ref.
  mode = "ok";
  await gateway.executeReview({ sessionID: "ses_t1", gitState: { isGit: false, directory: "/repo" } });
  const pack3 = calls[2]?.contextPack;
  assert.ok(pack3?.previousReview, "round 3 carries round 1 as previous review");
  assert.equal(pack3.previousReview.reviewID, calls[0].reviewID);
  assert.equal(pack3.previousReview.trace_ref, "evt_round1", "correlated ref wins over the newest ref");
  assert.notEqual(pack3.previousReview.trace_ref, "evt_round2_timeout");
});

test("bridge C: no correlatable evidence -> explicit coverage gap, no trace_ref", async () => {
  const calls = [];
  const reviewer = {
    model: "fixture/test-reviewer-model",
    agent: null,
    review: async (request) => {
      calls.push(request);
      return { verdict: "looks_good", reason: "ok", reviewID: request.reviewID };
    },
  };
  // Only an unrelated (much later) review event exists in the window.
  const gateway = createGateway({
    identity: new SessionIdentityRegistry(),
    reviewer,
    traceBridge: async () => ({
      available: true,
      intent: null,
      notes: [],
      unresolvedCount: 0,
      noteTotal: 0,
      intentConflicts: 0,
      reviewRefs: [{ ref: "evt_unrelated", at: Date.now() + 180_000, status: "completed" }],
      latestReviewRef: { ref: "evt_unrelated", at: Date.now() + 180_000, status: "completed" },
    }),
  });
  await gateway.executeReview({ sessionID: "ses_gap", gitState: { isGit: false, directory: "/repo" } });
  await gateway.executeReview({ sessionID: "ses_gap", gitState: { isGit: false, directory: "/repo" } });
  const pack2 = calls[1]?.contextPack;
  assert.ok(pack2?.previousReview);
  assert.equal(pack2.previousReview.trace_ref, undefined, "unproven ref is not attached");
  assert.ok(
    pack2.coverageGaps.some((gap) => gap.includes("lacks a unique verified identity match")),
    "the mis-binding risk is recorded as a coverage gap",
  );
  const rendered = formatContextPackPrompt(pack2);
  assert.ok(!rendered.includes("trace evidence of that round"));
});

test('bridge excludes superseded unresolved notes and preserves correction lineage and clipping', async t => {
  const { workspace, storeRoot, workspaceDir } = await makeFixtureStore(t);
  const projection = writeWorkerSession();
  projection.notes.push({ ref: 'evt_correction', kind: 'correction', at: 1300,
    text: 'resolved '.repeat(100), supersedes: ['evt_note2'], depends_on: ['evt_note1'], source_refs: ['evt_e1'] });
  await fs.writeFile(path.join(workspaceDir, 'sessions', `${sha256('ses_w')}.json`), JSON.stringify(projection));
  await fs.writeFile(path.join(workspaceDir, 'intents', `${sha256('ses_w')}.json`), JSON.stringify({
    ref: 'evt_new_intent', at: 1400, summary: 'newer atomic declaration', status: 'done' }));
  const memory = await collectTraceMemory({ directory: workspace, workerSessionID: 'ses_w', storeRoot });
  assert.equal(memory.unresolvedCount, 0);
  assert.equal(memory.supersededCount, 1);
  assert.ok(!memory.notes.some(n => n.ref === 'evt_note2'));
  const correction = memory.notes.find(n => n.ref === 'evt_correction');
  assert.deepEqual(correction.supersedes, ['evt_note2']);
  assert.deepEqual(correction.depends_on, ['evt_note1']);
  assert.equal(correction.clipped, true);
  assert.equal(memory.intent.ref, 'evt_new_intent');
});
