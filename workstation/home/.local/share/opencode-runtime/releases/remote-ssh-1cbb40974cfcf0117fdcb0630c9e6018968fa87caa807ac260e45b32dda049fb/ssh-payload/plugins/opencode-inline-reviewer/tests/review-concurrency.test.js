import test from "node:test";
import assert from "node:assert/strict";
import { createGateway } from "../src/gateway.js";
import { SessionIdentityRegistry } from "../src/identity.js";

const deferred = () => {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
};
const turn = () => new Promise(resolve => setImmediate(resolve));

function fixture(review) {
  const reviewer = { model: "fixture/concurrency", calls: [], async review(request) {
    this.calls.push(request);
    await review(request);
    return { executionState: "completed", verdict: "looks_good", reason: `reviewed ${request.focus}`, reviewID: request.reviewID };
  } };
  const gateway = createGateway({ identity: new SessionIdentityRegistry(), reviewer,
    transcriptLoader: async () => [{ id: "msg_requirement", type: "user", text: "inspect fixture task" }],
    effectiveContextLoader: async () => [], traceBridge: async () => ({ available: false, reason: "isolated test" }) });
  // Preserve real ReviewerSession round/drift reads, but keep terminal
  // persistence entirely in memory. No user session or server is touched.
  const getOrCreate = gateway.sessions.getOrCreate.bind(gateway.sessions);
  const prepared = new WeakSet();
  gateway.sessions.getOrCreate = (...args) => {
    const session = getOrCreate(...args);
    if (!prepared.has(session)) {
      prepared.add(session);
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
  const request = (sessionID, focus, extra = {}) => gateway.executeReview({ sessionID, callID: `call_${focus}`, focus, ...extra,
    messages: [{ id: "msg_requirement", type: "user", text: "inspect fixture task" }], gitState: { isGit: false } });
  return { gateway, reviewer, request };
}

test("concurrent review calls by one worker have one active reviewer request and distinct ordered rounds", { timeout: 3000 }, async () => {
  const entered = deferred(), release = deferred();
  let active = 0, maximumActive = 0;
  const f = fixture(async request => {
    active++;
    maximumActive = Math.max(maximumActive, active);
    try {
      if (request.focus === "first") { entered.resolve(); await release.promise; }
    } finally { active--; }
  });
  const firstPending = f.request("worker", "first");
  await entered.promise;
  const secondPending = f.request("worker", "second");
  // Injected loaders are immediate promises. One event-loop turn lets an
  // unguarded second call reach reviewer.review while first remains held.
  await turn();
  const enteredBeforeRelease = f.reviewer.calls.length;
  release.resolve();
  const [first, second] = await Promise.all([firstPending, secondPending]);
  assert.equal(maximumActive, 1, "same worker sent overlapping prompts into the same persistent reviewer session");
  assert.equal(enteredBeforeRelease, 1);
  assert.equal(first.round, 1);
  assert.equal(second.round, 2);
  assert.equal(second.previousReview.reviewID, first.reviewID);
  assert.equal(f.reviewer.calls[0].reviewerSessionID, f.reviewer.calls[1].reviewerSessionID);
  assert.deepEqual(f.reviewer.calls.map(call => call.contextPack.boundary.round), [1, 2]);
});

test("independent workers keep parallel reviewer execution instead of sharing a global lock", { timeout: 3000 }, async () => {
  const entered = deferred(), release = deferred();
  const f = fixture(async request => {
    if (request.focus === "first") { entered.resolve(); await release.promise; }
  });
  const firstPending = f.request("worker-A", "first");
  await entered.promise;
  const secondPending = f.request("worker-B", "second");
  await turn();
  const enteredBeforeRelease = f.reviewer.calls.length;
  release.resolve();
  const [first, second] = await Promise.all([firstPending, secondPending]);
  assert.equal(enteredBeforeRelease, 2, "independent worker was blocked by another worker's review");
  assert.equal(first.round, 1);
  assert.equal(second.round, 1);
  assert.notEqual(first.boundary.reviewerSessionID, second.boundary.reviewerSessionID);
});

test("a failing reviewer releases same-worker admission so queued review can proceed", { timeout: 3000 }, async () => {
  const entered = deferred(), release = deferred();
  const f = fixture(async request => {
    if (request.focus === "first") { entered.resolve(); await release.promise; throw new Error("fixture reviewer transport failed"); }
  });
  const firstPending = f.request("worker", "first");
  const failure = assert.rejects(firstPending, /fixture reviewer transport failed/);
  await entered.promise;
  const secondPending = f.request("worker", "second");
  await turn();
  release.resolve();
  await failure;
  const second = await secondPending;
  assert.equal(second.executionState, "completed");
  assert.equal(second.round, typeof f.gateway.getSession("worker").beginReview === "function" ? 2 : 1, "durable attempt numbering includes failures; legacy completed-round numbering does not");
});

test("cancelled queued review returns before its predecessor while later callers remain ordered", { timeout: 3000 }, async () => {
  const entered = deferred(), release = deferred();
  const f = fixture(async request => {
    if (request.focus === "first") { entered.resolve(); await release.promise; }
  });
  const pending = [];
  const first = f.request("worker", "first"); pending.push(first);
  await entered.promise;
  const controller = new AbortController();
  let cancelled = false;
  const second = f.request("worker", "second", { signal: controller.signal }).then(
    () => { throw new Error("cancelled queued review dispatched"); },
    error => { assert.equal(error.code, "ECANCELLED"); cancelled = true; },
  ); pending.push(second);
  const third = f.request("worker", "third"); pending.push(third);
  try {
    controller.abort();
    await turn();
    assert.equal(cancelled, true, "queue cancellation waited for the first review to finish");
    const fourth = f.request("worker", "fourth"); pending.push(fourth);
    await turn();
    assert.deepEqual(f.reviewer.calls.map(call => call.focus), ["first"], "cancellation released the predecessor's admission slot");
    release.resolve();
    const [firstResult, , thirdResult, fourthResult] = await Promise.all(pending);
    assert.deepEqual(f.reviewer.calls.map(call => call.focus), ["first", "third", "fourth"]);
    assert.deepEqual([firstResult.round, thirdResult.round, fourthResult.round], [1, 2, 3]);
    assert.equal(f.reviewer.calls[0].signal.aborted, false);
  } finally { release.resolve(); await Promise.allSettled(pending); }
});

test("pre-aborted queue entry returns without releasing an active predecessor", { timeout: 3000 }, async () => {
  const entered = deferred(), release = deferred();
  const f = fixture(async request => {
    if (request.focus === "first") { entered.resolve(); await release.promise; }
  });
  const first = f.request("worker", "first");
  await entered.promise;
  const controller = new AbortController(); controller.abort();
  let cancelled = false;
  const second = f.request("worker", "second", { signal: controller.signal }).catch(error => {
    assert.equal(error.code, "ECANCELLED"); cancelled = true;
  });
  let third;
  try {
    await turn();
    assert.equal(cancelled, true);
    third = f.request("worker", "third");
    await turn();
    assert.deepEqual(f.reviewer.calls.map(call => call.focus), ["first"]);
  } finally { release.resolve(); await Promise.allSettled([first, second, ...(third ? [third] : [])]); }
});

test("session interruption cancels a queued legacy review without cancelling the active host invocation", { timeout: 3000 }, async () => {
  const entered = deferred(), release = deferred();
  const f = fixture(async request => {
    if (request.focus === "first") { entered.resolve(); await release.promise; }
  });
  const firstController = new AbortController();
  const first = f.request("worker", "first", { signal: firstController.signal });
  await entered.promise;
  let cancelled = false;
  const second = f.request("worker", "second").catch(error => {
    assert.equal(error.code, "ECANCELLED"); cancelled = true;
  });
  try {
    f.gateway.interruptReview("worker", { unscopedOnly: true });
    await turn();
    assert.equal(cancelled, true);
    assert.equal(f.reviewer.calls[0].signal.aborted, false);
    assert.deepEqual(f.reviewer.calls.map(call => call.focus), ["first"]);
  } finally { release.resolve(); await Promise.allSettled([first, second]); }
});
