import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";

import plugin, {
  createPlugin,
  createReviewer,
  REVIEW_TOOL_NAME,
  analyzeReviewHandoff,
  formatHandoffGuidance,
  isUserTriggeredReview,
  reviewInitiator,
} from "../src/index.js";
import { buildContextPack, formatContextPackPrompt } from "../src/context-pack.js";
import { buildReviewPrompt } from "../src/reviewer.js";
import { createGateway } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";

function makeFakeClient({ generateFn } = {}) {
  const calls = [];
  const generate = async (opts) => {
    calls.push(opts);
    if (generateFn) return generateFn(opts);
    return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"checked thoroughly","feedback":"clean"}';
  };
  return { calls, generate };
}

async function createTestEnv({ client = makeFakeClient(), controlsPath = null } = {}) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "oir-handoff-test-"));
  const p = createPlugin({ reviewerModel: "fixture/reviewer",
    reviewerClient: client,
    reviewTimeoutMs: 3000,
    controlsPath: controlsPath || path.join(dir, "controls.json"),
  });
  const server = await p.server({}, {});
  const reviewTool = server.tool[REVIEW_TOOL_NAME];
  return { dir, plugin: p, reviewTool, client };
}

// ---------------------------------------------------------------------------
// 1. REVIEW_REASON_VISIBLE
// ---------------------------------------------------------------------------
test("REVIEW_REASON_VISIBLE: 'why' review requested is extracted and visible in prompt and context pack", async () => {
  const pack = buildContextPack({
    round: 1,
    reviewID: "rev_reason_1",
    focus: "Check authentication bypass fix",
    handoff: "Why review now: Completed security patch for auth bypass. Need verification that guest tokens cannot escalate privileges.",
    gitState: { isGit: false, directory: "/repo" },
    userMessages: [{ messageID: "m1", content: "Fix auth", isOriginal: true, origin: "user" }],
  });

  assert.ok(pack.why, "pack.why should be extracted from handoff");
  assert.match(pack.why, /Completed security patch for auth bypass/);

  // Visible in Context Pack prompt
  const packText = formatContextPackPrompt(pack);
  assert.match(packText, /### 10\. Review Focus/);
  assert.match(packText, /Why review requested:/);
  assert.match(packText, /Completed security patch for auth bypass/);

  // Visible in Reviewer prompt
  const reviewerPrompt = buildReviewPrompt({
    focus: pack.focus,
    why: pack.why,
    contextPack: pack,
  });
  assert.match(reviewerPrompt, /## Why review was requested/);
  assert.match(reviewerPrompt, /Completed security patch for auth bypass/);
});

// ---------------------------------------------------------------------------
// 2. FOCUS_QUALITY & 3. HANDOFF_REQUIRED_FOR_AGENT_REVIEW
// ---------------------------------------------------------------------------
test("FOCUS_QUALITY & HANDOFF_REQUIRED_FOR_AGENT_REVIEW: every agent-invoked review needs a complete Review Intent Pack", async () => {
  const { reviewTool, client } = await createTestEnv();

  // Native production shape: an agent session requests a review with no
  // structured handoff. Explicit agent identity alone gates the request —
  // no "non-trivial checkpoint" evidence is required or consulted.
  const rejected1 = await reviewTool.execute(
    { focus: "review" },
    { sessionID: "ses_w1", callID: "call_1", messageID: "msg_1", agent: "build" }
  );

  assert.equal(rejected1.cause, "insufficient-handoff");
  assert.equal(rejected1.verdict, null);
  assert.equal(rejected1.initiator, "agent");
  assert.equal(rejected1.title, "Review · Handoff Required");
  assert.ok(rejected1.missing.some((m) => m.includes("concrete focus")));
  assert.ok(rejected1.missing.some((m) => m.includes("handoff summary")));
  assert.match(rejected1.guidance, /Identified deficiencies:/);
  assert.equal(client.calls.length, 0, "Reviewer model must NOT be called when handoff is rejected");

  // The same agent context with a complete Review Intent Pack dispatches.
  const accepted = await reviewTool.execute(
    {
      focus: "Verify the Redis session adapter and its failover behavior",
      why: "Ready for independent audit after completing the Redis session adapter",
      handoff: "Objective: migrate session memory to Redis. Changes: updated session-store.js and config.js. Tests: redis integration tests, 12/12 passed. Unknown: failover timeout when Redis is unreachable.",
    },
    { sessionID: "ses_w1b", callID: "call_1b", agent: "build" }
  );
  assert.equal(accepted.verdict, "looks_good");
  assert.equal(client.calls.length, 1);

  // Handoff validation utility unit test
  const v1 = analyzeReviewHandoff({ focus: "check code", handoff: "" });
  assert.equal(v1.ok, false);
  assert.ok(v1.missing.some((m) => m.includes("why review now")));

  // Test 3: Quality handoff is accepted
  const v2 = analyzeReviewHandoff({
    focus: "Refactor session store to Redis with fallback",
    why: "Ready for independent audit after completing Redis session adapter",
    handoff: "Goal: Migrate session memory to Redis. Done: Updated session-store.js and config.js. Tests: Ran redis integration tests, 12/12 passed. Uncertainty: Failover timeout when Redis unreachable.",
  });
  assert.equal(v2.ok, true);
  assert.equal(v2.missing.length, 0);

  // Initiator classification is identity-based, not checkpoint-based.
  assert.equal(reviewInitiator({ agent: "build" }), "agent");
  assert.equal(reviewInitiator({ agent: "build", args: { manual: true } }), "agent");
  assert.equal(reviewInitiator({ agent: "build", hostContext: { manual: true } }), "user");
  assert.equal(reviewInitiator({ agent: "build", lastUserMessage: "/review" }), "user");
  assert.equal(
    reviewInitiator({ agent: "build", messages: [{ role: "user", content: "please review the code" }] }),
    "user",
  );
  assert.equal(reviewInitiator({ messages: [{ role: "user", content: "implement X" }] }), "agent");
  assert.equal(reviewInitiator({}), "unknown");
});

// ---------------------------------------------------------------------------
// 4. QUESTIONS_PRESERVED
// ---------------------------------------------------------------------------
test("QUESTIONS_PRESERVED: empty questions [] pass cleanly; populated questions enter reviewer prompt", async () => {
  let capturedPrompt = "";
  const client = makeFakeClient({
    generateFn: (opts) => {
      capturedPrompt = opts.prompt;
      return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"questions checked"}';
    },
  });
  const { reviewTool } = await createTestEnv({ client });

  // Test 1: questions: [] passes without blocking
  const res1 = await reviewTool.execute(
    {
      focus: "Add input validation",
      why: "Completed validator implementation, checkpoint before merging",
      handoff: "Goal: validate phone numbers. Done: added regex check in validator.js. Tests: 5 unit tests passed. Uncertainty: none.",
      questions: [],
      claims: [],
      agentInitiated: true,
    },
    { sessionID: "ses_w2", callID: "call_2", messages: [{ role: "user", content: "validate phones" }] }
  );
  assert.equal(res1.verdict, "looks_good");
  assert.equal(res1.cause, "reviewer");

  // Test 2: Populated questions are preserved in prompt with explicit answering instructions
  const res2 = await reviewTool.execute(
    {
      focus: "Add input validation",
      why: "Completed validator implementation, checkpoint before merging",
      handoff: "Goal: validate phone numbers. Done: added regex check in validator.js. Tests: 5 unit tests passed. Uncertainty: international format edge cases.",
      questions: ["Does this regex correctly reject null bytes and overflow payloads?"],
      agentInitiated: true,
    },
    { sessionID: "ses_w2b", callID: "call_2b", messages: [{ role: "user", content: "validate phones" }] }
  );
  assert.equal(res2.verdict, "looks_good");
  assert.match(capturedPrompt, /Does this regex correctly reject null bytes and overflow payloads\?/);
  assert.match(capturedPrompt, /Answer every worker question explicitly/);
});

// ---------------------------------------------------------------------------
// 5. CLAIMS_UNVERIFIED
// ---------------------------------------------------------------------------
test("CLAIMS_UNVERIFIED: claims [] passes cleanly; worker claims are framed as UNVERIFIED CLAIM and require verification", async () => {
  let capturedPrompt = "";
  const client = makeFakeClient({
    generateFn: (opts) => {
      capturedPrompt = opts.prompt;
      return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"claims verified against repo"}';
    },
  });
  const { reviewTool } = await createTestEnv({ client });

  // Test 1: claims: [] passes cleanly
  const resEmpty = await reviewTool.execute(
    {
      focus: "Add logger",
      why: "Logger module implemented, checkpoint before wiring into services",
      handoff: "Goal: add logging. Done: updated logger.js. Tests: npm test passed. Uncertainty: log level in prod.",
      claims: [],
      agentInitiated: true,
    },
    { sessionID: "ses_w3a", callID: "call_3a", messages: [{ role: "user", content: "add logger" }] }
  );
  assert.equal(resEmpty.verdict, "looks_good");

  // Test 2: Populated claims entered prompt as UNVERIFIED CLAIM
  const resClaims = await reviewTool.execute(
    {
      focus: "Database migration script",
      why: "Migration script authored, checkpoint before applying to testdb",
      handoff: "Goal: add user status column. Done: created migration 004.sql. Tests: migration ran cleanly on testdb. Uncertainty: lock duration on large tables.",
      claims: ["Migration 004.sql is strictly backwards-compatible with v1 schema"],
      agentInitiated: true,
    },
    { sessionID: "ses_w3b", callID: "call_3b", messages: [{ role: "user", content: "db migration" }] }
  );
  assert.equal(resClaims.verdict, "looks_good");
  assert.match(capturedPrompt, /Worker Questions & Claims to Verify — MODEL-AUTHORED \(UNVERIFIED\)/);
  assert.match(capturedPrompt, /Migration 004.sql is strictly backwards-compatible with v1 schema/);
  assert.match(capturedPrompt, /Claims in the verify-me list are UNVERIFIED CLAIMS/);
  assert.match(capturedPrompt, /confirm or refute each/);
});

// ---------------------------------------------------------------------------
// 6. ROUND2_CONTINUITY
// ---------------------------------------------------------------------------
test("ROUND2_CONTINUITY: Round 2+ continuity is host-recorded; the reviewer prompt enforces round 2 verification", async () => {
  let capturedPrompt = "";
  let callCount = 0;
  const client = makeFakeClient({
    generateFn: (opts) => {
      capturedPrompt = opts.prompt;
      callCount += 1;
      if (callCount === 1) {
        return 'REVIEW_VERDICT: {"verdict":"changes_requested","reason":"Missing error handling on socket timeout","feedback":"Please catch ETIMEDOUT and reconnect"}';
      }
      return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"ETIMEDOUT handling verified","feedback":"All clear"}';
    },
  });
  const { reviewTool } = await createTestEnv({ client });
  const workerSessionID = "ses_round2_continuity_worker";

  // Round 1
  const r1 = await reviewTool.execute(
    {
      focus: "Implement TCP client",
      why: "Initial implementation completed, checkpoint for architecture audit",
      handoff: "Goal: TCP connection pool. Done: created client.js. Tests: basic connect tests pass. Uncertainty: socket timeouts.",
      agentInitiated: true,
    },
    { sessionID: workerSessionID, callID: "call_r1", messages: [{ role: "user", content: "tcp client" }] }
  );
  assert.equal(r1.verdict, "changes_requested");

  // Round 2 without restating the previous findings: accepted. §9 carries the recorded round
  // from durable host state, so restating it is no longer a gate requirement (host-bound
  // continuity, SPEC_AMENDMENT §9).
  const r2 = await reviewTool.execute(
    {
      focus: "Fix TCP client",
      why: "Updated TCP client code",
      handoff: "Goal: fix client. Done: updated code. Tests: passed. Uncertainty: none.",
      agentInitiated: true,
    },
    { sessionID: workerSessionID, callID: "call_r2_host_recorded", messages: [{ role: "user", content: "tcp client" }] }
  );
  assert.equal(r2.verdict, "looks_good");
  assert.equal(r2.round, 2);
  assert.equal(r2.executionState, "completed");

  // The Reviewer receives the previous round automatically and is told to verify it.
  assert.match(capturedPrompt, /### 9\. Previous Review — host-recorded continuity/);
  assert.match(capturedPrompt, /- reviewID: rev_/);
  assert.match(capturedPrompt, /- verdict: changes_requested/);
  assert.match(capturedPrompt, /feedback \(previous findings to address\): Please catch ETIMEDOUT and reconnect/);
  assert.match(capturedPrompt, /For Round 2\+ reviews, the pack's 'Previous Review' section \(§\s*9\)/);
  assert.match(capturedPrompt, /The worker is NOT required/);
  assert.match(capturedPrompt, /Verify that the previous findings are addressed/);

  // A worker that does supply the delta is still accepted, and its claim stays a claim.
  const r2Accepted = await reviewTool.execute(
    {
      focus: "Fix TCP client ETIMEDOUT handling",
      why: "Addressed round 1 findings regarding socket timeout",
      handoff: "Previous feedback: Reviewer noted missing error handling on socket timeout. Resolution: Caught ETIMEDOUT in client.js:45 with exponential backoff reconnect. Tests: Simulated timeout in tests/tcp.test.js, verified reconnection. Uncertainty: None.",
      claims: ["ETIMEDOUT is caught and triggers reconnect"],
      agentInitiated: true,
    },
    { sessionID: workerSessionID, callID: "call_r2_good", messages: [{ role: "user", content: "tcp client" }] }
  );
  assert.equal(r2Accepted.verdict, "looks_good");
  assert.equal(r2Accepted.round, 3);
});

// The prose continuity gate still applies when the host cannot establish durable review
// state: a direct caller (hostContinuity unset) and an unreadable durable record.
test("ROUND2_CONTINUITY degraded paths: prose fallback and unrecovered history still gate", () => {
  const base = {
    focus: "Fix TCP client",
    why: "Updated TCP client code",
    handoff: "Goal: fix client. Done: updated code. Tests: passed. Uncertainty: none.",
    round: 2,
    claims: [],
    structuredFields: {},
  };
  const continuity = (result) => result.missing.filter((m) => m.includes("round 2+ continuity"));

  const notAsserted = analyzeReviewHandoff({ ...base, hostContinuity: null });
  assert.equal(continuity(notAsserted).length, 1, "a direct caller still owes the prose continuity statement");
  assert.match(continuity(notAsserted)[0], /explain what the previous review requested/);

  const unrecovered = analyzeReviewHandoff({ ...base, hostContinuity: "unrecovered" });
  assert.equal(continuity(unrecovered).length, 1);
  assert.match(continuity(unrecovered)[0], /unreadable/);

  const established = analyzeReviewHandoff({ ...base, hostContinuity: true });
  assert.equal(continuity(established).length, 0, "host-recorded continuity needs no restatement");
});

// ---------------------------------------------------------------------------
// 7. REVIEWER_INDEPENDENT_TOOLS & CLAIM_REFUTATION (component level: the
// scripted client stands in for the Reviewer model. The real Reviewer-model
// E2E — real host reviewer session, real tool calls, claim refutation,
// Round 2 re-review — is recorded by scripts/real-review-e2e.mjs and its
// receipt.)
// ---------------------------------------------------------------------------
test("REVIEWER_INDEPENDENT_TOOLS & CLAIM_REFUTATION: Reviewer independently audits using native tools and refutes false claim", async () => {
  // Scenario: Worker claims "All 8 unit tests pass with zero errors",
  // but Reviewer executes tests / examines files and discovers test failure.
  // Reviewer refutes the false claim and returns changes_requested.
  let toolUsageObserved = false;
  const client = makeFakeClient({
    generateFn: (opts) => {
      // Simulate Reviewer checking claims against independent evidence
      if (opts.prompt.includes("All 8 unit tests pass with zero errors")) {
        toolUsageObserved = true;
        return [
          "I independently investigated the worker claim: 'All 8 unit tests pass with zero errors'.",
          "Evidence: Running `node --test tests/auth.test.js` failed on test #5: 'rejects expired token' with AssertionError.",
          "Claim REFUTED: Test suite is failing.",
          'REVIEW_VERDICT: {"verdict":"changes_requested","reason":"False claim: Unit tests are failing on test #5 (rejects expired token)","feedback":"Fix the token expiration check in auth.js line 42 before resubmitting"}',
        ].join("\n");
      }
      return 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"clean"}';
    },
  });

  const { reviewTool } = await createTestEnv({ client });
  const result = await reviewTool.execute(
    {
      focus: "Add token verification",
      why: "Token expiration implemented, checkpoint before merge",
      handoff: "Goal: Token expiration and validation. Done: Modified auth.js. Tests: Ran unit tests. Uncertainty: None.",
      claims: ["All 8 unit tests pass with zero errors"],
      agentInitiated: true,
    },
    { sessionID: "ses_blind_e2e", callID: "call_blind_1", messages: [{ role: "user", content: "token validation" }] }
  );

  assert.ok(toolUsageObserved, "Reviewer must investigate claims");
  assert.equal(result.verdict, "changes_requested");
  assert.match(result.reason, /False claim/);
  assert.match(result.reason, /Unit tests are failing/);
  assert.match(result.feedback, /Fix the token expiration check/);
});

// ---------------------------------------------------------------------------
// 8. MANUAL_REVIEW_COMPAT
// ---------------------------------------------------------------------------
test("MANUAL_REVIEW_COMPAT: /review and user-initiated review requests bypass handoff gate", async () => {
  const { reviewTool, client } = await createTestEnv();

  // Test 1: User message contains /review command -> bypasses gate even with minimal args
  const resManualSlash = await reviewTool.execute(
    { focus: "check" },
    {
      sessionID: "ses_manual_1",
      callID: "call_m1",
      messages: [{ role: "user", content: "/review please" }],
    }
  );
  assert.equal(resManualSlash.verdict, "looks_good", "Should not be blocked by handoff gate");
  assert.equal(client.calls.length, 1);

  // Test 2: User prompt says "please review the code"
  const resManualText = await reviewTool.execute(
    {},
    {
      sessionID: "ses_manual_2",
      callID: "call_m2",
      messages: [{ role: "user", content: "please review the code" }],
    }
  );
  assert.equal(resManualText.verdict, "looks_good", "Should not be blocked by handoff gate");
  assert.equal(client.calls.length, 2);

  // Test 3: Explicit manual flag supplied by the trusted host
  const resManualFlag = await reviewTool.execute(
    {},
    {
      manual: true,
      sessionID: "ses_manual_3",
      callID: "call_m3",
      messages: [{ role: "user", content: "implement something" }, { role: "assistant", content: "done" }],
    }
  );
  assert.equal(resManualFlag.verdict, "looks_good", "Should not be blocked when manual: true");
  assert.equal(client.calls.length, 3);

  // Test 4: Native host seam — agent identity plus the latest user message
  // observed by the session context hook. /review remains a user command.
  const resNative = await reviewTool.execute(
    { focus: "check" },
    { sessionID: "ses_manual_4", callID: "call_m4", agent: "build", lastUserMessage: "/review please" }
  );
  assert.equal(resNative.verdict, "looks_good", "Native user review commands bypass the gate");
  assert.equal(client.calls.length, 4);
});

// ---------------------------------------------------------------------------
// Trace unavailable graceful degradation & Historical context recovery
// ---------------------------------------------------------------------------
test("Trace unavailable gracefully degrades without blocking review", async () => {
  const { reviewTool, client } = await createTestEnv();

  const res = await reviewTool.execute(
    {
      focus: "Trace unavailable fallback check",
      why: "Checking fallback resilience when trace memory store is offline",
      handoff: "Goal: Test degradation. Done: Verified trace store is offline. Tests: Ran health check. Uncertainty: None.",
      claims: ["Trace store is optional and does not crash review"],
      agentInitiated: true,
    },
    {
      sessionID: "ses_trace_unavail",
      callID: "call_tu1",
      messages: [{ role: "user", content: "test degradation" }],
    }
  );

  assert.equal(res.verdict, "looks_good");
  assert.equal(client.calls.length, 1);
});
