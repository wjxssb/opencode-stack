// P5 host-session lifecycle tests: pressure math, failure classification,
// atomic rotation, persistence compatibility, and continuation semantics.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";

import {
  HOST_ROTATION_HISTORY_LIMIT,
  assessHostPressure,
  decideHostFailureAction,
  findHostModelLimit,
  isContextOverflowText,
  normalizeHostLifecycle,
  normalizeHostRotation,
  parseHostModelRef,
} from "../src/host-lifecycle.js";
import { ReviewerSession, ReviewerSessionRegistry } from "../src/session-memory.js";
import { loadSessionMapping, saveSessionMapping } from "../src/host-session.js";
import { buildContextPack } from "../src/context-pack.js";
import { buildResumePrompt, buildRotatedContinuationPrompt, createReviewer } from "../src/reviewer.js";

const OVERFLOW_REASON = 'reviewer host execution failed: Reviewer execution failed (exit 1): {"type":"error","sessionID":"ses_old","error":{"type":"provider.invalid-request","message":"This model\'s maximum context length is 4096 tokens. However, you requested 0 output tokens and your prompt contains at least 4097 input tokens, for a total of at least 4097 tokens. Please reduce the length of the input prompt or the number of requested output tokens. (parameter=input_tokens, value=4097)","status":400}}';
const QUOTA_REASON = 'reviewer host execution failed: Reviewer execution failed (exit 1): {"type":"error","error":{"type":"provider.quota","message":"Go usage limit exceeded","status":429}}';
const AUTH_REASON = 'reviewer host execution failed: Reviewer execution failed (exit 1): {"type":"error","error":{"type":"provider.auth","message":"denied","status":403}}';
const SERVER_REASON = 'reviewer host execution failed: Reviewer execution failed (exit 1): {"type":"error","error":{"type":"provider.internal","message":"internal error","status":500}}';

function fakeAdapters({ createID = "ses_p5_new", verifyTokens = 0, createCalls = [], verifyCalls = [] } = {}) {
  return {
    createCalls,
    verifyCalls,
    createHost: async (args) => {
      createCalls.push(args);
      return { sessionID: createID, model: args.model, agent: args.agent };
    },
    verifyHost: async (id) => {
      verifyCalls.push(id);
      return { id, tokens: { input: verifyTokens, output: 0, reasoning: 0, cache: { read: 0, write: 0 } } };
    },
  };
}

function lifecycleSession(overrides = {}) {
  return new ReviewerSession({
    workerSessionID: "ses_worker_p5",
    reviewerSessionID: "ses_p5_old",
    reviewerModel: "fixture/review",
    reviewerAgent: "build",
    directory: "/tmp/p5",
    rounds: [{
      round: 1,
      reviewID: "rev_keep",
      model: "fixture/review",
      modelSource: "explicit-review-selection",
      verdict: "looks_good",
      reason: "kept",
      feedback: "kept feedback",
      timestamp: "2026-09-22T00:00:00Z",
      gitHead: "candidate-head",
      boundary: { reviewID: "rev_keep", round: 1, gitHead: "candidate-head", isGit: true },
    }],
    attempts: [{
      reviewID: "rev_keep",
      workerSessionID: "ses_worker_p5",
      reviewerSessionID: "ses_p5_old",
      model: "fixture/review",
      modelSource: "explicit-review-selection",
      executionState: "completed",
      verdict: "looks_good",
      boundary: { reviewID: "rev_keep", round: 1, gitHead: "candidate-head" },
    }],
    currentRound: 1,
    reviewObligation: { state: "incomplete", reason: "timeout", reviewID: "rev_keep", round: 1 },
    campaignObjective: { text: "keep the objective", messageID: "msg_obj", origin: "user", recordedAt: "2026-09-22T00:00:00Z" },
    ...overrides,
  });
}

// ---- P5 pressure math ------------------------------------------------------

test("P5 math: model metadata supplies the limit; low projected usage reuses", () => {
  assert.deepEqual(parseHostModelRef("fixture/review#xhigh"), { providerID: "fixture", id: "review" });
  const limit = findHostModelLimit(
    [{ providerID: "fixture", id: "review", limit: { context: 8192, output: 1024 } }],
    "fixture/review#xhigh",
  );
  assert.deepEqual(limit, { context: 8192, output: 1024, source: "model-metadata" });
  const assessment = assessHostPressure({
    contextLimitTokens: limit.context,
    currentUsedTokens: 100,
    nextPromptChars: 400,
    reservedOutputTokens: limit.output,
    safetyMarginTokens: undefined,
  });
  assert.equal(assessment.pressure, "ok");
  assert.equal(assessment.recommendation, "reuse");
  assert.equal(assessment.softThresholdTokens, Math.floor(8192 * 0.8));
});

test("P5-L2: projected usage crossing the soft threshold rotates before dispatch", () => {
  const assessment = assessHostPressure({
    contextLimitTokens: 4096,
    currentUsedTokens: 3800,
    nextPromptChars: 400,
    reservedOutputTokens: 256,
  });
  assert.ok(["high", "critical"].includes(assessment.pressure));
  assert.equal(assessment.recommendation, "rotate");
});

test("P5 math: unknown limit or usage never authorizes pre-dispatch rotation", () => {
  assert.equal(assessHostPressure({ contextLimitTokens: null, currentUsedTokens: 10 }).recommendation, "unknown");
  assert.equal(assessHostPressure({ contextLimitTokens: 4096, currentUsedTokens: null }).recommendation, "unknown");
});

// ---- P5 provider failure classification ------------------------------------

test("P5-F1: verified context overflow is classified for one bounded retry", () => {
  assert.equal(isContextOverflowText(OVERFLOW_REASON), true);
  assert.deepEqual(decideHostFailureAction({ executionState: "error", cause: "reviewer-error", reason: OVERFLOW_REASON, alreadyRotated: false }), {
    action: "rotate-and-retry",
    failureClass: "host-session-accumulation-or-pack-too-large",
  });
});

test("P5-F5: a second overflow after rotation is a terminal pack failure", () => {
  assert.deepEqual(decideHostFailureAction({ executionState: "error", cause: "reviewer-error", reason: OVERFLOW_REASON, alreadyRotated: true }), {
    action: "fail",
    code: "REVIEW_CONTEXT_PACK_TOO_LARGE",
    failureClass: "single-review-pack-too-large",
  });
});

test("P5-F2/F3/F4: quota, auth, server, timeout, and cancelled outcomes never rotate", () => {
  for (const reason of [QUOTA_REASON, AUTH_REASON, SERVER_REASON]) {
    assert.equal(isContextOverflowText(reason), false);
    assert.equal(decideHostFailureAction({ executionState: "error", cause: "reviewer-error", reason, alreadyRotated: false }).action, "no-rotation");
  }
  assert.equal(decideHostFailureAction({ executionState: "timeout", reason: "timed out" }).action, "no-rotation");
  assert.equal(decideHostFailureAction({ executionState: "cancelled", reason: "aborted" }).action, "no-rotation");
  assert.equal(isContextOverflowText('provider.invalid-request with an unrelated message, status 400'), false);
});

// ---- P5 lifecycle normalization ---------------------------------------------

test("P5: legacy durable state without lifecycle fields loads with defaults", () => {
  const session = new ReviewerSession({ workerSessionID: "w_legacy", reviewerModel: "fixture/review" });
  assert.equal(session.hostGeneration, 1);
  assert.equal(session.hostUsageAnchor, null);
  assert.equal(session.hostLastPressure, null);
  assert.deepEqual(session.hostRotations, []);
  assert.equal(session.hostSessionID(), null);
});

test("P5: rotation history is bounded and rejects malformed records", () => {
  const rotations = Array.from({ length: HOST_ROTATION_HISTORY_LIMIT + 5 }, (_, i) => ({
    from: `ses_old_${i}`, to: `ses_new_${i}`, reason: "context-pressure", outcome: "bound",
  }));
  const normalized = normalizeHostLifecycle({ generation: 2, rotations });
  assert.equal(normalized.rotations.length, HOST_ROTATION_HISTORY_LIMIT);
  assert.equal(normalizeHostRotation({ from: "a", to: "a", reason: "context-pressure" }), null);
  assert.equal(normalizeHostRotation({ from: "a", to: "b", reason: "reset" }), null);
});

// ---- P5-L3..L7: atomic rotation preserves durable history --------------------

test("P5-L3/L4/L5/L6/L7: rotation preserves rounds, attempts, obligation, candidate, and objective", async () => {
  const session = lifecycleSession();
  const adapters = fakeAdapters({ createID: "ses_p5_new", verifyTokens: 0 });
  let persisted = false;
  session.persist = async () => { persisted = true; };
  const beforeRounds = JSON.parse(JSON.stringify(session.rounds));
  const beforeAttempts = JSON.parse(JSON.stringify(session.attempts));
  const beforeObligation = JSON.parse(JSON.stringify(session.reviewObligation));
  const beforeObjective = JSON.parse(JSON.stringify(session.campaignObjective));

  const rotated = await session.rotateHostSession({
    reason: "context-pressure",
    reviewID: "rev_next",
    round: 2,
    model: "fixture/review",
    modelSource: "explicit-review-selection",
    usageBefore: 3800,
    projectedUsage: 4200,
    contextLimit: 4096,
    ...adapters,
  });

  assert.equal(rotated.from, "ses_p5_old");
  assert.equal(rotated.to, "ses_p5_new");
  assert.equal(session.reviewerSessionID, "ses_p5_new");
  assert.equal(session.hostGeneration, 2);
  assert.equal(persisted, true);
  assert.deepEqual(session.rounds, beforeRounds);
  assert.deepEqual(session.attempts, beforeAttempts);
  assert.deepEqual(session.reviewObligation, beforeObligation);
  assert.deepEqual(session.campaignObjective, beforeObjective);
  assert.equal(session.directory, "/tmp/p5");
  assert.equal(session.hostRotations.length, 1);
  assert.equal(session.hostRotations[0].reason, "context-pressure");
  assert.equal(session.hostRotations[0].reviewID, "rev_next");
  assert.equal(session.hostUsageAnchor.inputTokens, 0);
});

test("P5-I4/P5-I5: rotation preserves every routing source and never clears the obligation", async () => {
  for (const modelSource of ["explicit-review-selection", "inherited-parent", "resumed-original", "fallback"]) {
    const session = lifecycleSession();
    session.persist = async () => {};
    const adapters = fakeAdapters({ createID: `ses_p5_${modelSource}` });
    const rotated = await session.rotateHostSession({ reason: "context-pressure", reviewID: "rev_x", round: 2, model: "fixture/review", modelSource, ...adapters });
    assert.equal(rotated.rotation.modelSource, modelSource);
    assert.equal(session.reviewerModel, "fixture/review");
    assert.equal(session.reviewObligation.reason, "timeout");
  }
});

test("P5-R1: a rotation that fails before creation leaves the old binding untouched", async () => {
  const session = lifecycleSession();
  session.persist = async () => { throw new Error("persist must not run"); };
  await assert.rejects(session.rotateHostSession({
    reason: "context-pressure",
    createHost: async () => { throw new Error("host down"); },
    verifyHost: async () => { throw new Error("verify must not run"); },
  }), /host down/);
  assert.equal(session.reviewerSessionID, "ses_p5_old");
  assert.equal(session.hostGeneration, 1);
  assert.deepEqual(session.hostRotations, []);
});

test("P5: a rotated session that fails verification never becomes current", async () => {
  const session = lifecycleSession();
  session.persist = async () => { throw new Error("persist must not run"); };
  const error = await session.rotateHostSession({
    reason: "context-pressure",
    createHost: async () => ({ sessionID: "ses_p5_orphan" }),
    verifyHost: async () => null,
  }).catch((e) => e);
  assert.match(error.message, /failed verification/);
  assert.equal(error.orphanedSessionID, "ses_p5_orphan");
  assert.equal(session.reviewerSessionID, "ses_p5_old");
  assert.deepEqual(session.hostRotations, []);
});

test("P5-R2: bind persistence failure keeps the old durable binding valid", async (t) => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "p5-r2-"));
  const previous = process.env.XDG_DATA_HOME;
  process.env.XDG_DATA_HOME = dir;
  t.after(async () => {
    if (previous === undefined) delete process.env.XDG_DATA_HOME; else process.env.XDG_DATA_HOME = previous;
    await fs.rm(dir, { recursive: true, force: true });
  });
  const session = lifecycleSession({ reviewerSessionID: "ses_p5_A" });
  await session.persist();
  session.persist = async () => { throw new Error("disk down"); };
  const error = await session.rotateHostSession({
    reason: "context-pressure",
    createHost: async () => ({ sessionID: "ses_p5_B" }),
    verifyHost: async (id) => ({ id, tokens: { input: 0, output: 0, reasoning: 0, cache: { read: 0, write: 0 } } }),
  }).catch((e) => e);
  assert.match(error.message, /disk down/);
  assert.equal(error.orphanedSessionID, "ses_p5_B");
  assert.equal(session.reviewerSessionID, "ses_p5_A");
  assert.equal(session.hostGeneration, 1);
  const disk = await loadSessionMapping("ses_worker_p5");
  assert.equal(disk.reviewerSessionID, "ses_p5_A");
});

test("P5-R3: a completed bind is the restart binding with history intact", async (t) => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "p5-r3-"));
  const previous = process.env.XDG_DATA_HOME;
  process.env.XDG_DATA_HOME = dir;
  t.after(async () => {
    if (previous === undefined) delete process.env.XDG_DATA_HOME; else process.env.XDG_DATA_HOME = previous;
    await fs.rm(dir, { recursive: true, force: true });
  });
  const session = lifecycleSession({ reviewerSessionID: "ses_p5_A" });
  await session.persist();
  await session.rotateHostSession({
    reason: "context-pressure",
    reviewID: "rev_next",
    round: 2,
    model: "fixture/review",
    modelSource: "inherited-parent",
    createHost: async () => ({ sessionID: "ses_p5_B" }),
    verifyHost: async (id) => ({ id, tokens: { input: 0, output: 0, reasoning: 0, cache: { read: 0, write: 0 } } }),
  });
  const revived = await new ReviewerSessionRegistry().reviveFromDisk("ses_worker_p5");
  assert.equal(revived.reviewerSessionID, "ses_p5_B");
  assert.equal(revived.hostGeneration, 2);
  assert.equal(revived.rounds.length, 1);
  assert.equal(revived.rounds[0].feedback, "kept feedback");
  assert.equal(revived.reviewObligation.reason, "timeout");
  assert.equal(revived.campaignObjective.text, "keep the objective");
});

test("P5-R4: an in-flight obligation survives revive with lifecycle fields intact", async (t) => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "p5-r4-"));
  const previous = process.env.XDG_DATA_HOME;
  process.env.XDG_DATA_HOME = dir;
  t.after(async () => {
    if (previous === undefined) delete process.env.XDG_DATA_HOME; else process.env.XDG_DATA_HOME = previous;
    await fs.rm(dir, { recursive: true, force: true });
  });
  const session = lifecycleSession({ reviewerSessionID: "ses_p5_A", hostGeneration: 3 });
  session.reviewObligation = { state: "in_flight", reviewID: "rev_live", round: 2, reviewerSessionID: "ses_p5_A" };
  await session.persist();
  const revived = await new ReviewerSessionRegistry().reviveFromDisk("ses_worker_p5");
  assert.equal(revived.reviewObligation.reason, "interrupted");
  assert.equal(revived.hostGeneration, 3);
  assert.equal(revived.reviewerSessionID, "ses_p5_A");
});

test("P5 authority: campaign objective survives a mapping round trip", async () => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "p5-objective-"));
  try {
    await saveSessionMapping("worker_objective", {
      reviewerSessionID: "ses_rev_objective",
      campaignObjective: { text: "keep the objective", messageID: "msg_obj", origin: "user", recordedAt: "2026-09-22T00:00:00Z" },
      rounds: [],
      attempts: [],
    }, dir);
    const loaded = await loadSessionMapping("worker_objective", dir);
    assert.equal(loaded.campaignObjective.text, "keep the objective");
    assert.equal(loaded.campaignObjective.origin, "user");
  } finally {
    await fs.rm(dir, { recursive: true, force: true });
  }
});

// ---- P5-I2/I3/L8: continuation semantics -------------------------------------

function continuationPack() {
  return buildContextPack({
    reviewID: "rev_same",
    round: 2,
    currentRound: 1,
    gitState: { isGit: false, directory: "/tmp/p5" },
    userMessages: [{ messageID: "msg_req", origin: "user", isOriginal: true, timestamp: "2026-09-22T00:00:00Z", content: "verify the rotated continuation fixture" }],
    campaignObjective: { text: "keep the objective", source: "first-authentic-user-message", messageID: "msg_obj", origin: "user", recordedAt: "2026-09-22T00:00:00Z" },
    previousReview: { reviewID: "rev_prev", round: 1, verdict: "changes_requested", reason: "fixture finding", feedback: "fixture feedback" },
    coverageGaps: [],
    focus: "fixture focus",
    why: "fixture why",
    directory: "/tmp/p5",
  });
}

test("P5-I2: a healthy same-review continuation keeps the compact resume contract", () => {
  const prompt = buildResumePrompt({ reviewID: "rev_same", round: 2, reason: "timeout", attempts: 0, head: "head", focus: "f", handoff: "h", why: "w" });
  assert.match(prompt, /CONTINUING an interrupted review round/);
  assert.match(prompt, /Do not restate a full context pack/);
});

test("P5-I3/L8: an exhausted host continuation keeps identity and carries a self-contained pack", () => {
  const pack = continuationPack();
  const prompt = buildRotatedContinuationPrompt({
    reviewID: "rev_same",
    round: 2,
    reason: "timeout",
    attempts: 0,
    head: "head",
    focus: "fixture focus",
    handoff: "fixture handoff",
    why: "fixture why",
    contextPack: pack,
  });
  assert.match(prompt, /#2 \(reviewID rev_same\)/);
  assert.match(prompt, /## Review Context Pack/);
  assert.match(prompt, /verify the rotated continuation fixture/);
  assert.match(prompt, /rev_prev/);
  assert.match(prompt, /REVIEW_VERDICT:/);
});

test("P5: reviewer dispatches the self-contained prompt only for a rotated continuation", async () => {
  const prompts = [];
  const reviewer = createReviewer({
    model: "fixture/review",
    client: { generate: async ({ prompt }) => { prompts.push(prompt); return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"ok"}'; } },
  });
  const pack = continuationPack();
  const decision = await reviewer.review({
    reviewID: "rev_same",
    reviewerSessionID: "ses_p5_new",
    resume: { reviewID: "rev_same", round: 2, reason: "timeout", attempts: 0, head: "head", hostRotated: true },
    focus: "fixture focus",
    handoff: "fixture handoff",
    why: "fixture why",
    contextPack: pack,
  });
  assert.equal(decision.verdict, "looks_good");
  assert.equal(decision.reviewID, "rev_same");
  assert.match(prompts[0], /## Review Context Pack/);

  const compactDecision = await reviewer.review({
    reviewID: "rev_same",
    reviewerSessionID: "ses_p5_old",
    resume: { reviewID: "rev_same", round: 2, reason: "timeout", attempts: 0, head: "head" },
    focus: "fixture focus",
    contextPack: pack,
  });
  assert.equal(compactDecision.verdict, "looks_good");
  assert.match(prompts[1], /Do not restate a full context pack/);
});
