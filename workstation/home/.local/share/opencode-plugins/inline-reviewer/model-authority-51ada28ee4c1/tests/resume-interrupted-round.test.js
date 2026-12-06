import test from "node:test";
import assert from "node:assert/strict";
import { createGateway } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";
import { buildResumePrompt } from "../src/reviewer.js";

// Interrupted-round continuation: a verdict-less round that ended
// cancelled/timeout/error is continued by the next review request — the
// persistent reviewer session resumes where it stopped (same reviewID and
// round) instead of paying a fresh full-pack round. Workspace drift, a
// stale/inconclusive obligation, or two failed continuations fall back to a
// fresh round.

function fixture(review, { gitState, workspaceSnapshot } = {}) {
  const reviewer = { model: "fixture/resume", calls: [], async review(request) {
    this.calls.push(request);
    await review(request);
    return { executionState: "completed", verdict: "looks_good", reason: `reviewed ${request.focus}`, reviewID: request.reviewID };
  } };
  const gateway = createGateway({ identity: new SessionIdentityRegistry(), reviewer, workspaceSnapshot,
    transcriptLoader: async () => [{ id: "msg_requirement", type: "user", text: "inspect fixture task" }],
    effectiveContextLoader: async () => [], traceBridge: async () => ({ available: false, reason: "isolated test" }) });
  // Preserve real ReviewerSession obligation/round reads, but keep terminal
  // persistence entirely in memory. No user session or server is touched.
  const created = [];
  const getOrCreate = gateway.sessions.getOrCreate.bind(gateway.sessions);
  const prepared = new WeakSet();
  gateway.sessions.getOrCreate = (...args) => {
    const session = getOrCreate(...args);
    if (!prepared.has(session)) {
      prepared.add(session);
      created.push(session);
      session.persist = async () => {};
      session.recordAttempt = value => { session.attempts.push(value); return value; };
      session.recordRound = value => {
        const record = { ...value, round: value.round ?? session.currentRound + 1 };
        session.currentRound = Math.max(session.currentRound, record.round);
        session.rounds.push(record);
        return record;
      };
    }
    return session;
  };
  const request = (sessionID, focus) => gateway.executeReview({ sessionID, callID: `call_${focus}`, focus,
    messages: [{ id: "msg_requirement", type: "user", text: "inspect fixture task" }],
    gitState: typeof gitState === "function" ? gitState() : (gitState ?? { isGit: false }) });
  return { gateway, reviewer, request, created };
}

test("a cancelled round is continued by the next request with the same reviewID and round", { timeout: 3000 }, async () => {
  const f = fixture(async request => {
    if (f.reviewer.calls.length === 1) {
      throw Object.assign(new Error("review cancelled before dispatch"), { code: "ECANCELLED" });
    }
  });
  await assert.rejects(f.request("worker", "interrupted"));
  assert.equal(f.reviewer.calls.length, 1);
  const [interrupted] = f.reviewer.calls;
  assert.equal(interrupted.resume, undefined);

  const outcome = await f.request("worker", "continue");
  assert.equal(f.reviewer.calls.length, 2);
  const resumed = f.reviewer.calls[1];
  assert.equal(resumed.resume.reviewID, interrupted.reviewID, "the continuation reuses the interrupted round's reviewID");
  assert.equal(resumed.resume.round, interrupted.round ?? interrupted.contextPack?.boundary?.round);
  assert.equal(resumed.resume.reason, "cancelled");
  assert.equal(resumed.reviewID, interrupted.reviewID, "the continuation dispatches under the interrupted round's identity");
  assert.equal(resumed.contextPack.boundary.round, interrupted.contextPack.boundary.round);
  assert.equal(outcome.resumed, true, "the worker-visible result marks the resumed round");
  assert.equal(outcome.resumedFrom, interrupted.reviewID);
  assert.equal(outcome.reviewID, interrupted.reviewID);
  assert.equal(outcome.round, 1);
});

test("a completed round is not resumed: the next request is a fresh round", { timeout: 3000 }, async () => {
  const f = fixture(async () => {});
  const first = await f.request("worker", "done");
  const second = await f.request("worker", "next");
  assert.equal(second.resumed, undefined);
  assert.notEqual(second.reviewID, first.reviewID);
  assert.equal(second.round, 2);
  assert.equal(f.reviewer.calls[1].resume, undefined);
});

test("workspace head drift since the interrupted round forces a fresh round", { timeout: 3000 }, async () => {
  let headValue = "head-at-interrupt";
  const f = fixture(async request => {
    if (f.reviewer.calls.length === 1) {
      throw Object.assign(new Error("review cancelled"), { code: "ECANCELLED" });
    }
  }, { gitState: () => ({ isGit: true, head: headValue }) });
  await assert.rejects(f.request("worker", "interrupted"));
  headValue = "head-after-commit";
  // The interrupted round recorded the head it saw; the next request runs on a
  // different head, so the round is not continued.
  const outcome = await f.request("worker", "continue");
  assert.equal(f.reviewer.calls[1].resume, undefined);
  assert.equal(outcome.resumed, undefined);
});

test("an unavailable current checkpoint cannot resume a previously verified workspace boundary", async () => {
  let available = true;
  const f = fixture(async () => {
    if (f.reviewer.calls.length === 1) {
      throw Object.assign(new Error("review cancelled"), { code: "ECANCELLED" });
    }
  }, {
    gitState: { isGit: true, head: "stable-head" },
    workspaceSnapshot: async () => available
      ? { available: true, fingerprint: "verified-before", head: "stable-head" }
      : { available: false, reason: "fixture snapshot failed" },
  });
  await assert.rejects(f.request("worker", "interrupted"));
  assert.equal(f.created[0].reviewObligation.checkpointFingerprint, "verified-before");
  available = false;
  const outcome = await f.request("worker", "continue");
  assert.equal(f.reviewer.calls[1].resume, undefined, "missing evidence cannot establish workspace equivalence");
  assert.notEqual(outcome.reviewID, f.reviewer.calls[0].reviewID);
  assert.equal(outcome.round, 2);
});

test("two failed continuations exhaust the resume budget: the next request starts fresh", { timeout: 3000 }, async () => {
  const f = fixture(async () => {
    if (f.reviewer.calls.length <= 3) {
      throw Object.assign(new Error("review cancelled"), { code: "ECANCELLED" });
    }
  });
  await assert.rejects(f.request("worker", "round"));
  await assert.rejects(f.request("worker", "round"));
  await assert.rejects(f.request("worker", "round"));
  // Two continuations were attempted after the interrupted round.
  const resumedCalls = f.reviewer.calls.slice(1, 3);
  assert.equal(resumedCalls.length, 2, "exactly two continuations run after the interrupted round");
  assert.ok(resumedCalls.every(call => call.resume));
  const fourth = await f.request("worker", "round");
  assert.equal(f.reviewer.calls[3].resume, undefined, "the resume budget is exhausted");
  assert.equal(fourth.resumed, undefined);
  assert.notEqual(fourth.reviewID, f.reviewer.calls[0].reviewID, "the fresh round carries a new reviewID");
});

test("a failed continuation increments the counter; a conclusive one clears the obligation", { timeout: 3000 }, async () => {
  const f = fixture(async () => {
    if (f.reviewer.calls.length <= 2) {
      throw Object.assign(new Error("review cancelled"), { code: "ECANCELLED" });
    }
  });
  await assert.rejects(f.request("worker", "round"));
  await assert.rejects(f.request("worker", "round"));
  assert.equal(f.created[0].reviewObligation.resumeAttempts, 1, "the failed continuation is counted");
  const third = await f.request("worker", "round");
  assert.equal(third.resumed, true, "the second continuation still resumes (budget 2)");
  assert.equal(third.verdict, "looks_good");
  assert.equal(f.created[0].reviewObligation, null, "a conclusive resumed round clears the obligation");
});

test("buildResumePrompt names the interrupted round, budget, and the verdict contract", () => {
  const prompt = buildResumePrompt({
    reviewID: "rev_123",
    round: 4,
    reason: "cancelled",
    attempts: 1,
    head: "abc123",
    focus: "verify the resume path",
    handoff: "worker handoff text",
    why: "checkpoint requires a conclusive review",
  });
  assert.match(prompt, /CONTINUING an interrupted review round/);
  assert.match(prompt, /#4 \(reviewID rev_123\)/);
  assert.match(prompt, /reason: cancelled/);
  assert.match(prompt, /Continuation attempt: 2/);
  assert.match(prompt, /Current workspace HEAD: abc123/);
  assert.match(prompt, /verify the resume path/);
  assert.match(prompt, /worker handoff/);
  assert.match(prompt, /REVIEW_VERDICT: \{"verdict":"looks_good","reason"/);
  assert.match(prompt, /A response without that exact verdict line is rejected/);
});
