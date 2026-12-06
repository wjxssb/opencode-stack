// R2.2: Persistent Reviewer Session Memory & Real Review Wiring tests.
//
// Covers, per LOOPRAIL_TASK.md (R2.2) and SPEC_AMENDMENT.md §5/§6/§7/§8/§9:
//   A. ReviewerSession unit behavior:
//      1. independent initial state,
//      2. multi-round accumulation (recordRound / getLastReview),
//      3. HEAD drift detection (checkDrift),
//      4. old-round compaction (compact + auto-compaction), preserving the
//         core audit credentials (round, reviewID, verdict, reason,
//         feedback, gitHead) and marking compacted: true.
//   B. ReviewerSessionRegistry isolation:
//      - different workerSessionIDs are strictly isolated,
//      - getOrCreate idempotency, get/reset/clear/size semantics,
//      - resetSession affects only the target session.
//   C. End-to-end through gateway.executeReview (the real production path):
//      - round 1 returns `round: 1` with an anchor-level boundary and an
//        "anchors"-mode pack,
//      - round 2 returns `round: 2`, reuses the same persistent Reviewer
//        session, and carries the previous round as previousReview in a
//        "delta"-mode pack,
//      - HEAD movement between rounds marks the result `stale: true` and
//        records the gap in the pack (SPEC_AMENDMENT.md §9),
//      - disabled review and the reviewer recursion guard create no
//        session and never dispatch to the reviewer.
//   D. Plugin-level seams:
//      - getReviewerSession/resetReviewerSession on the plugin,
//      - the native `review` tool forwards host context.messages and
//        context.directory into the Context Pack (verbatim user messages,
//        graceful non-git degrade, coverage gaps for non-text parts).

import test from "node:test";
import assert from "node:assert/strict";

import {
  ReviewerSession,
  ReviewerSessionRegistry,
  generateReviewerSessionID,
} from "../src/session-memory.js";
import { createGateway, GateDeniedError, REVIEW_TOOL_NAME } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";
import { createPlugin } from "../src/index.js";

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

/**
 * Deterministic fake reviewer for gateway/plugin wiring tests.
 * Captures every `review()` request so tests can inspect the Context Pack
 * that the production path actually assembles.
 */
function makeFakeReviewer() {
  const calls = [];
  return {
    model: "fixture/test-reviewer-model",
    agent: null,
    calls,
    review: async (request = {}) => {
      calls.push(request);
      return {
        verdict: "looks_good",
        reason: "deterministic reviewer verdict",
        feedback: "deterministic reviewer feedback",
        reviewID: request.reviewID,
      };
    },
  };
}

function makeGateway(reviewer = makeFakeReviewer(), { enabled } = {}) {
  return createGateway({ identity: new SessionIdentityRegistry(), reviewer, enabled });
}

/** A pre-collected git state fixture (the shape collectGitState produces). */
function makeGitState(head, { branch = "main" } = {}) {
  return {
    isGit: true,
    directory: "/repo",
    branch,
    detached: false,
    head,
    stagedFiles: ["src/staged.js"],
    unstagedFiles: ["src/unstaged.js"],
    untrackedFiles: [],
    diffSummary: { staged: " src/staged.js | 2 +-", unstaged: " src/unstaged.js | 1 +-" },
  };
}

// ---------------------------------------------------------------------------
// A. ReviewerSession unit behavior
// ---------------------------------------------------------------------------

test("session-memory: generateReviewerSessionID derives a stable per-worker identity", () => {
  const a1 = generateReviewerSessionID("ses_worker_1");
  const a2 = generateReviewerSessionID("ses_worker_1");
  const b = generateReviewerSessionID("ses_worker_2");
  assert.match(a1, /^ses_rev_ses_worker_1_[0-9a-z]+$/);
  assert.match(b, /^ses_rev_ses_worker_2_[0-9a-z]+$/);
  assert.notEqual(a1, a2); // unique per Reviewer session (random suffix)
  assert.notEqual(a1, b);
  // Missing or invalid worker identity still yields a usable ID.
  assert.match(generateReviewerSessionID(""), /^ses_rev_default_[0-9a-z]+$/);
  assert.match(generateReviewerSessionID(undefined), /^ses_rev_default_[0-9a-z]+$/);
});

test("session-memory: ReviewerSession starts with independent empty state", () => {
  const session = new ReviewerSession({
    workerSessionID: "ses_w_init",
    reviewerModel: "model-x",
    reviewerAgent: "agent-x",
    directory: "/repo/x",
  });
  assert.equal(session.workerSessionID, "ses_w_init");
  assert.match(session.reviewerSessionID, /^ses_rev_ses_w_init_[0-9a-z]+$/);
  assert.equal(session.reviewerModel, "model-x");
  assert.equal(session.reviewerAgent, "agent-x");
  assert.equal(session.directory, "/repo/x");
  assert.equal(session.currentRound, 0);
  assert.deepEqual(session.rounds, []);
  assert.equal(session.getLastReview(), null);
  assert.ok(!Number.isNaN(Date.parse(session.createdAt)));
  // A second session for a different worker shares nothing.
  const other = new ReviewerSession({ workerSessionID: "ses_w_other" });
  assert.notEqual(session.reviewerSessionID, other.reviewerSessionID);
});

test("session-memory: recordRound accumulates rounds and keeps core audit credentials", () => {
  const session = new ReviewerSession({ workerSessionID: "ses_w_rec", reviewerModel: "m" });
  const r1 = session.recordRound({
    reviewID: "rev_1",
    verdict: "looks_good",
    reason: "r1 reason",
    feedback: "r1 feedback",
    gitHead: "head-1",
    boundary: { reviewID: "rev_1", round: 1, isGit: true, gitHead: "head-1", workerSessionID: "ses_w_rec" },
  });
  const r2 = session.recordRound({
    reviewID: "rev_2",
    verdict: "changes_requested",
    reason: "r2 reason",
    gitHead: "head-2",
  });
  const r3 = session.recordRound({
    reviewID: "rev_3",
    verdict: "needs_context",
    reason: "r3 reason",
    gitHead: "head-3",
    cause: "reviewer-unavailable",
  });

  assert.equal(session.currentRound, 3);
  assert.equal(session.rounds.length, 3);
  assert.equal(r1.round, 1);
  assert.equal(r2.round, 2);
  assert.equal(r3.round, 3);
  assert.equal(r1.compacted, false);
  assert.equal(r1.verdict, "looks_good");
  assert.equal(r1.reason, "r1 reason");
  assert.equal(r1.feedback, "r1 feedback");
  assert.equal(r1.gitHead, "head-1");
  assert.equal(r2.feedback, undefined); // feedback omitted when not provided
  assert.equal(r3.cause, "reviewer-unavailable");
  assert.equal(session.getLastReview(), r3);

  // Fail-safe defaults: a bare record still yields a well-formed round.
  const bare = new ReviewerSession({ workerSessionID: "ses_w_bare" });
  const f = bare.recordRound({});
  assert.equal(f.verdict, "needs_context");
  assert.equal(f.reason, "");
  assert.equal(f.reviewID, "rev_r1");
  assert.equal(f.gitHead, null);
  assert.equal(f.boundary, null);
});

test("session-memory: checkDrift detects HEAD movement between reviews", () => {
  const session = new ReviewerSession({ workerSessionID: "ses_w_drift" });
  // No previous review → nothing can drift.
  assert.deepEqual(session.checkDrift("head-a"), {
    drifted: false,
    previousHead: null,
    currentHead: "head-a",
  });
  session.recordRound({ reviewID: "rev_1", verdict: "looks_good", reason: "ok", gitHead: "head-a" });
  assert.deepEqual(session.checkDrift("head-a"), {
    drifted: false,
    previousHead: "head-a",
    currentHead: "head-a",
  });
  assert.deepEqual(session.checkDrift("head-b"), {
    drifted: true,
    previousHead: "head-a",
    currentHead: "head-b",
  });
  // A null current HEAD never drifts (it is unknown, not a change).
  assert.deepEqual(session.checkDrift(null), {
    drifted: false,
    previousHead: "head-a",
    currentHead: null,
  });
  // A null HEAD baseline cannot drift either.
  const noBaseline = new ReviewerSession({ workerSessionID: "ses_w_drift2" });
  noBaseline.recordRound({ reviewID: "rev_1", verdict: "looks_good", reason: "ok", gitHead: null });
  assert.equal(noBaseline.checkDrift("head-x").drifted, false);
});

test("session-memory: compact trims old rounds but preserves core credentials", () => {
  const session = new ReviewerSession({ workerSessionID: "ses_w_c" });
  const specs = [
    { reviewID: "rev_c1", verdict: "looks_good", reason: "c1", feedback: "fb1", gitHead: "h1" },
    { reviewID: "rev_c2", verdict: "changes_requested", reason: "c2", feedback: "fb2", gitHead: "h2" },
    { reviewID: "rev_c3", verdict: "looks_good", reason: "c3", gitHead: "h3" },
    { reviewID: "rev_c4", verdict: "needs_context", reason: "c4", gitHead: "h4" },
  ];
  for (const spec of specs) {
    session.recordRound({
      ...spec,
      boundary: {
        reviewID: spec.reviewID,
        round: session.currentRound + 1,
        snapshotTime: "t",
        gitHead: spec.gitHead,
        isGit: true,
        workerSessionID: "ses_w_c",
        reviewerSessionID: "ses_rev_c",
      },
    });
  }
  assert.equal(session.rounds.length, 4);
  // Below the auto-compaction threshold: nothing compacted yet.
  assert.equal(session.rounds.filter((r) => r.compacted).length, 0);

  const compacted = session.compact({ maxRecent: 2 });
  assert.equal(compacted, 2);
  const [c1, c2, c3, c4] = session.rounds;
  assert.equal(c1.compacted, true);
  assert.equal(c2.compacted, true);
  assert.equal(c3.compacted, false);
  assert.equal(c4.compacted, false);

  // Core audit credentials survive compaction.
  assert.equal(c1.round, 1);
  assert.equal(c1.reviewID, "rev_c1");
  assert.equal(c1.verdict, "looks_good");
  assert.equal(c1.reason, "c1");
  assert.equal(c1.feedback, "fb1");
  assert.equal(c1.gitHead, "h1");
  // Deep boundary metadata is trimmed to the core refs only.
  assert.deepEqual(Object.keys(c1.boundary), ["reviewID", "round", "gitHead", "isGit"]);
  assert.equal(c1.boundary.reviewID, "rev_c1");
  assert.equal(c1.boundary.round, 1);
  assert.equal(c1.boundary.gitHead, "h1");
  assert.equal(c1.boundary.isGit, true);
  // The most recent rounds keep their full boundary.
  assert.equal(c4.boundary.workerSessionID, "ses_w_c");
  assert.equal(c4.boundary.reviewerSessionID, "ses_rev_c");
  assert.equal(session.getLastReview(), c4);

  // Idempotent: nothing new to compact on a second pass.
  assert.equal(session.compact(), 0);
});

test("session-memory: auto-compaction keeps recent rounds intact as history grows", () => {
  const session = new ReviewerSession({ workerSessionID: "ses_w_auto" });
  for (let i = 1; i <= 6; i++) {
    session.recordRound({
      reviewID: `rev_a${i}`,
      verdict: "looks_good",
      reason: `a${i}`,
      gitHead: `h${i}`,
    });
  }
  assert.equal(session.currentRound, 6);
  assert.equal(session.rounds.length, 6);
  // History exceeded the threshold: older rounds are compacted, the most
  // recent ones stay full.
  assert.ok(session.rounds.slice(0, 3).every((r) => r.compacted === true));
  assert.ok(session.rounds.slice(3).every((r) => r.compacted === false));
  assert.equal(session.getLastReview().reviewID, "rev_a6");
  assert.equal(session.getLastReview().compacted, false);
});

// ---------------------------------------------------------------------------
// B. Registry isolation
// ---------------------------------------------------------------------------

test("registry: different worker sessions are strictly isolated", () => {
  const registry = new ReviewerSessionRegistry();
  const a = registry.getOrCreate("ses_worker_a", { reviewerModel: "m", directory: "/a" });
  const b = registry.getOrCreate("ses_worker_b", { reviewerModel: "m", directory: "/b" });
  assert.notEqual(a, b);
  assert.equal(registry.size, 2);
  assert.equal(a.workerSessionID, "ses_worker_a");
  assert.equal(b.workerSessionID, "ses_worker_b");
  assert.match(a.reviewerSessionID, /^ses_rev_ses_worker_a_/);
  assert.match(b.reviewerSessionID, /^ses_rev_ses_worker_b_/);

  a.recordRound({ reviewID: "rev_a1", verdict: "looks_good", reason: "a", gitHead: "ha" });
  assert.equal(a.currentRound, 1);
  assert.equal(b.currentRound, 0);
  assert.equal(b.getLastReview(), null); // no cross-session leakage

  b.recordRound({ reviewID: "rev_b1", verdict: "changes_requested", reason: "b", gitHead: "hb" });
  assert.equal(a.getLastReview().reviewID, "rev_a1");
  assert.equal(b.getLastReview().reviewID, "rev_b1");
});

test("registry: getOrCreate idempotency and get/reset/clear/size semantics", () => {
  const registry = new ReviewerSessionRegistry();
  const a = registry.getOrCreate("ses_worker_a");
  assert.equal(registry.getOrCreate("ses_worker_a"), a); // same session reused
  assert.equal(registry.get("ses_worker_a"), a);
  assert.equal(registry.get("ses_missing"), null);
  assert.equal(registry.get(null), null);
  assert.equal(registry.get(42), null);
  assert.equal(registry.size, 1);

  assert.equal(registry.reset("ses_missing"), false);
  assert.equal(registry.reset("ses_worker_a"), true);
  assert.equal(registry.get("ses_worker_a"), null);
  assert.equal(registry.size, 0);

  // A fresh session after reset starts over (no history carries over).
  const a2 = registry.getOrCreate("ses_worker_a");
  assert.notEqual(a2, a);
  assert.equal(a2.currentRound, 0);
  assert.deepEqual(a2.rounds, []);

  registry.getOrCreate("ses_worker_b");
  registry.clear();
  assert.equal(registry.size, 0);
  assert.equal(registry.get("ses_worker_a"), null);
  assert.equal(registry.get("ses_worker_b"), null);
});

test("registry: a deleted worker session is tombstoned (no recreation, no revival)", async () => {
  const registry = new ReviewerSessionRegistry();
  registry.getOrCreate("ses_w_deleted", { reviewerModel: "m" });
  assert.equal(registry.size, 1);

  // Deletion drops the in-memory session and removes the durable mapping.
  await registry.delete("ses_w_deleted");
  assert.equal(registry.get("ses_w_deleted"), null);
  assert.equal(registry.size, 0);

  // The deleted identity can never be recreated or revived from disk: this is
  // what makes a review request from a deleted session a refusal (no durable
  // state, no dispatch) instead of a resurrected review round.
  assert.throws(() => registry.getOrCreate("ses_w_deleted"), /worker session was deleted/);
  assert.equal(await registry.reviveFromDisk("ses_w_deleted"), null);
});

// ---------------------------------------------------------------------------
// C. End-to-end: gateway.executeReview (the production path)
// ---------------------------------------------------------------------------

test("gateway e2e: first review is round 1 with an anchor-level boundary", async () => {
  const reviewer = makeFakeReviewer();
  const gateway = makeGateway(reviewer);
  const result = await gateway.executeReview({
    sessionID: "ses_w_e2e",
    callID: "call_1",
    messageID: "msg_1",
    focus: "is the wiring correct?",
    gitState: makeGitState("head-aaaa"),
  });

  assert.equal(result.round, 1);
  assert.equal(result.verdict, "looks_good");
  assert.match(result.reviewID, /^rev_\d+_[0-9a-z]+$/);
  assert.equal(result.stale, undefined);

  // Anchor-level boundary: full snapshot identity for the first round.
  const boundary = result.boundary;
  assert.equal(boundary.round, 1);
  assert.equal(boundary.reviewID, result.reviewID);
  assert.equal(boundary.gitHead, "head-aaaa");
  assert.equal(boundary.isGit, true);
  assert.equal(boundary.workerSessionID, "ses_w_e2e");
  assert.match(boundary.reviewerSessionID, /^ses_rev_ses_w_e2e_/);
  assert.equal(typeof boundary.snapshotTime, "string");

  // Round 1 pack: anchors mode, no previous review, no messages → gap marker.
  const request = reviewer.calls[0];
  assert.equal(request.sessionID, "ses_w_e2e");
  assert.equal(request.focus, "is the wiring correct?");
  const pack = request.contextPack;
  assert.equal(pack.boundary, boundary);
  assert.equal(pack.actions.mode, "anchors");
  assert.equal(pack.previousReview, null);
  assert.deepEqual(pack.userMessages, []);
  assert.ok(pack.coverageGaps.includes("no user messages captured for this round"));
  assert.equal(pack.workspace.head, "head-aaaa");

  // The round is recorded so the next review can build on it.
  const session = gateway.getSession("ses_w_e2e");
  assert.equal(session.currentRound, 1);
  assert.equal(session.reviewerSessionID, boundary.reviewerSessionID);
  assert.equal(session.getLastReview().reviewID, result.reviewID);
  assert.equal(gateway.sessions.size, 1);
});

test("gateway e2e: second review reuses the persistent session and carries previousReview", async () => {
  const reviewer = makeFakeReviewer();
  const gateway = makeGateway(reviewer);
  const r1 = await gateway.executeReview({
    sessionID: "ses_w_e2e",
    callID: "call_1",
    gitState: makeGitState("head-aaaa"),
  });

  const hostMessages = [
    { role: "system", content: "You are a coding assistant." },
    {
      id: "msg_u1",
      role: "user",
      content: "Implement the persistent reviewer wiring. 不要改动 R1 行为",
      createdAt: "2026-09-11T08:00:00Z",
    },
    { role: "assistant", content: "On it." },
    {
      id: "msg_u2",
      role: "user",
      content: [
        { type: "text", text: "其实请先把 gateway 接线补上，" },
        { type: "text", text: "并补充测试。" },
      ],
      createdAt: "2026-09-11T09:00:00Z",
    },
  ];
  const r2 = await gateway.executeReview({
    sessionID: "ses_w_e2e",
    callID: "call_2",
    messageID: "msg_2",
    focus: "did the second round fix the feedback?",
    gitState: makeGitState("head-aaaa"), // same HEAD → no drift
    messages: hostMessages,
  });

  assert.equal(r2.round, 2);
  assert.equal(r2.boundary.round, 2);
  assert.equal(r2.boundary.reviewerSessionID, r1.boundary.reviewerSessionID); // persistent identity
  assert.notEqual(r2.boundary.reviewID, r1.boundary.reviewID);
  assert.equal(r2.stale, undefined);

  // Round 2 pack: delta mode, and the previous round is carried forward.
  const pack = reviewer.calls[1].contextPack;
  assert.equal(pack.actions.mode, "delta");
  assert.equal(pack.previousReview.reviewID, r1.reviewID);
  assert.equal(pack.previousReview.round, 1);
  assert.equal(pack.previousReview.verdict, "looks_good");
  assert.equal(pack.previousReview.reason, "deterministic reviewer verdict");
  assert.equal(pack.previousReview.feedback, "deterministic reviewer feedback");
  assert.equal(pack.previousReview.gitHead, "head-aaaa");

  // Verbatim user messages: identity, source and text only — no filtering.
  assert.equal(pack.userMessages.length, 2);
  assert.equal(pack.userMessages[0].messageID, "msg_u1");
  assert.equal(pack.userMessages[0].isOriginal, true);
  assert.equal(pack.userMessages[0].content, "Implement the persistent reviewer wiring. 不要改动 R1 行为");
  assert.equal(pack.userMessages[0].origin, "unverified-native-user");
  assert.equal(pack.userMessages[1].messageID, "msg_u2");
  assert.equal(pack.userMessages[1].isOriginal, false);
  assert.equal(pack.userMessages[1].content, "其实请先把 gateway 接线补上，\n并补充测试。");

  // The session object itself is reused across rounds.
  const session = gateway.getSession("ses_w_e2e");
  assert.equal(session.currentRound, 2);
  assert.equal(gateway.sessions.size, 1);
  assert.equal(reviewer.calls.length, 2);
});

test("gateway e2e: HEAD drift between rounds marks the previous verdict stale and records the gap", async () => {
  const reviewer = makeFakeReviewer();
  const gateway = makeGateway(reviewer);
  const r1 = await gateway.executeReview({ sessionID: "ses_w_drift", gitState: makeGitState("head-aaaa") });
  assert.equal(r1.round, 1);
  assert.equal(r1.stale, undefined);

  // The working tree moved after the previous review round.
  const r2 = await gateway.executeReview({ sessionID: "ses_w_drift", gitState: makeGitState("head-bbbb") });
  assert.equal(r2.round, 2);
  assert.equal(r2.stale, undefined);
  assert.equal(r2.previousReview.stale, true);
  assert.equal(r2.boundary.gitHead, "head-bbbb");
  const pack2 = reviewer.calls[1].contextPack;
  assert.ok(
    pack2.coverageGaps.includes("git HEAD drifted from head-aaaa to head-bbbb since previous review"),
  );

  // A third round on the new HEAD is no longer stale.
  const r3 = await gateway.executeReview({ sessionID: "ses_w_drift", gitState: makeGitState("head-bbbb") });
  assert.equal(r3.round, 3);
  assert.equal(r3.stale, undefined);
});

test("gateway e2e: disabled review returns the disabled result without creating a session", async () => {
  const reviewer = makeFakeReviewer();
  const gateway = makeGateway(reviewer, { enabled: false });
  const result = await gateway.executeReview({
    sessionID: "ses_w_off",
    gitState: makeGitState("head-1"),
  });
  assert.equal(result.disabled, true);
  assert.equal(result.executionState, "disabled");
  assert.equal(result.verdict, null); // mechanical OFF state, never a verdict
  assert.equal(result.projection.title, "Review · off");
  assert.equal(gateway.sessions.size, 0);
  assert.equal(gateway.getSession("ses_w_off"), null);
  assert.equal(reviewer.calls.length, 0); // never dispatched to the reviewer
});

test("gateway e2e: a reviewer session cannot request a review (recursion guard)", async () => {
  const reviewer = makeFakeReviewer();
  const identity = new SessionIdentityRegistry();
  identity.markReviewerSession("ses_reviewer_e2e");
  const gateway = createGateway({ identity, reviewer });
  await assert.rejects(
    () => gateway.executeReview({ sessionID: "ses_reviewer_e2e", gitState: makeGitState("head-1") }),
    (error) => error instanceof GateDeniedError && error.decision.cause === "review-recursion",
  );
  assert.equal(gateway.sessions.size, 0); // no session is ever created for it
  assert.equal(reviewer.calls.length, 0);
});

test("gateway e2e: getSession/resetSession affect only the target worker session", async () => {
  const reviewer = makeFakeReviewer();
  const gateway = makeGateway(reviewer);
  await gateway.executeReview({ sessionID: "ses_worker_a", gitState: makeGitState("head-a") });
  await gateway.executeReview({ sessionID: "ses_worker_b", gitState: makeGitState("head-b") });
  assert.equal(gateway.sessions.size, 2);
  assert.equal(gateway.getSession("ses_worker_a").currentRound, 1);
  assert.equal(gateway.getSession("ses_worker_b").currentRound, 1);

  assert.equal(gateway.resetSession("ses_worker_a"), true);
  assert.equal(gateway.getSession("ses_worker_a"), null);
  // The other worker session is untouched by the reset.
  assert.equal(gateway.getSession("ses_worker_b").currentRound, 1);
  assert.equal(gateway.resetSession("ses_missing"), false);

  // A new review for the reset worker starts fresh at round 1.
  const again = await gateway.executeReview({ sessionID: "ses_worker_a", gitState: makeGitState("head-a") });
  assert.equal(again.round, 1);
  assert.equal(gateway.sessions.size, 2);
});

// ---------------------------------------------------------------------------
// D. Plugin-level seams
// ---------------------------------------------------------------------------

test("plugin: getReviewerSession/resetReviewerSession expose the persistent session", async () => {
  const reviewer = makeFakeReviewer();
  const plugin = createPlugin({ reviewer, workerContext: "worker implementing R2.2" });
  assert.equal(typeof plugin.getReviewerSession, "function");
  assert.equal(typeof plugin.resetReviewerSession, "function");
  assert.equal(plugin.getReviewerSession("ses_w_p1"), null);

  const r1 = await plugin.executeReview({ sessionID: "ses_w_p1", gitState: makeGitState("head-p1") });
  assert.equal(r1.round, 1);
  const s1 = plugin.getReviewerSession("ses_w_p1");
  assert.equal(s1.currentRound, 1);
  assert.match(s1.reviewerSessionID, /^ses_rev_ses_w_p1_/);

  const r2 = await plugin.executeReview({ sessionID: "ses_w_p1", gitState: makeGitState("head-p1") });
  assert.equal(r2.round, 2);
  assert.equal(plugin.getReviewerSession("ses_w_p1"), s1); // same persistent session

  assert.equal(plugin.resetReviewerSession("ses_w_p1"), true);
  assert.equal(plugin.getReviewerSession("ses_w_p1"), null);
  assert.equal(plugin.resetReviewerSession("ses_w_p1"), false); // already dropped
});

test("plugin: review tool execute forwards host messages and directory into the Context Pack", async () => {
  const reviewer = makeFakeReviewer();
  const plugin = createPlugin({ reviewer });
  const hooks = await plugin.server({}, {});
  const result = await hooks.tool[REVIEW_TOOL_NAME].execute(
    {
      focus: "Check the review wiring and context pack forwarding",
      why: "Ready for review after wiring the host messages into the context pack",
      handoff: "Objective: forward host messages and directory into the Context Pack. Changes: verified the review tool path. Tests: node --test tests/session-memory.test.js. Unknown: none.",
    },
    {
      sessionID: "ses_w_tool",
      callID: "call_t1",
      messageID: "msg_t1",
      directory: "/repo/does-not-exist",
      messages: [
        {
          role: "user",
          id: "msg_u1",
          content: "Implement the review wiring. 不要引入新依赖",
          createdAt: "2026-09-11T08:00:00Z",
        },
        {
          role: "user",
          id: "msg_u2",
          content: [
            { type: "text", text: "其实还要加测试。" },
            { type: "file", url: "file:///tmp/a.txt" },
          ],
        },
      ],
    },
  );

  assert.equal(result.round, 1);
  assert.equal(result.verdict, "looks_good");
  assert.equal(result.boundary.workerSessionID, "ses_w_tool");
  assert.match(result.boundary.reviewerSessionID, /^ses_rev_ses_w_tool_/);
  // A non-existent directory degrades gracefully (isGit: false), never throws.
  assert.equal(result.boundary.isGit, false);

  const pack = reviewer.calls[0].contextPack;
  assert.equal(pack.userMessages.length, 2);
  assert.equal(pack.userMessages[0].content, "Implement the review wiring. 不要引入新依赖");
  assert.equal(pack.userMessages[0].isOriginal, true);
  // Text parts are preserved verbatim; the non-text part is flagged, not dropped silently.
  assert.equal(pack.userMessages[1].content, "其实还要加测试。");
  assert.equal(pack.userMessages[1].hasNonText, true);
  assert.ok(pack.coverageGaps.includes("workspace is not a git repository; git state unavailable"));
  assert.ok(pack.coverageGaps.includes("non-text content part in user message msg_u2"));
  assert.equal(pack.workspace.directory, "/repo/does-not-exist");

  // The tool path records the round on the same persistent session the
  // plugin seams expose.
  const session = plugin.getReviewerSession("ses_w_tool");
  assert.equal(session.currentRound, 1);
  assert.equal(session.reviewerSessionID, result.boundary.reviewerSessionID);
});
