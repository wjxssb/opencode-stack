import test from "node:test";
import assert from "node:assert/strict";
import { createPlugin } from "../src/index.js";
import { formatContextPackPrompt } from "../src/context-pack.js";

const deferred = () => {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
};

function fixture(run, options = {}) {
  const history = [{ id: "original", type: "user", origin: "user", text: "Review this isolated fixture; do not deploy it." }];
  const reviewer = { model: "fixture/lifecycle", calls: [], async review(request) {
    this.calls.push(request);
    await run?.(request, this.calls.length);
    return { executionState: "completed", verdict: "looks_good", reason: "fixture checkpoint checked", reviewID: request.reviewID };
  } };
  const plugin = createPlugin({ reviewer, persistControls: false, ...options,
    transcriptLoader: async () => structuredClone(history), effectiveContextLoader: async () => [],
    traceBridge: async () => ({ available: false, reason: "isolated fixture" }) });
  const gateway = plugin.gateway;
  const original = gateway.sessions.getOrCreate.bind(gateway.sessions);
  const initialized = new WeakSet();
  gateway.sessions.getOrCreate = (...args) => {
    const session = original(...args);
    if (!initialized.has(session)) {
      initialized.add(session);
      session.persist = async () => {};
      session.recordAttempt = value => { session.attempts.push(value); return value; };
      session.recordRound = value => { const record = { ...value, round: value.round ?? session.currentRound + 1 };
        session.currentRound = Math.max(session.currentRound, record.round); session.rounds.push(record); return record; };
    }
    return session;
  };
  let calls = 0;
  const request = (signal, sessionID = "worker-lifecycle") => plugin.executeReview({ sessionID,
    callID: `call-${++calls}`, signal, focus: "Verify the isolated fixture", gitState: { isGit: false } });
  return { plugin, gateway, reviewer, history, request };
}

test("a delayed session interrupt event cannot cancel a new host-signal-bound review", async () => {
  const entered = deferred(), finish = deferred();
  const f = fixture(async () => { entered.resolve(); await finish.promise; });
  const hooks = await f.plugin.server({});
  const host = new AbortController();
  const pending = f.request(host.signal);
  await entered.promise;
  hooks.event({ type: "session.execution.interrupted", data: { sessionID: "worker-lifecycle", reason: "user" } });
  const aborted = f.reviewer.calls[0].signal.aborted;
  finish.resolve();
  const result = await pending;
  assert.equal(aborted, false, "a session-only delayed observation must not override this invocation's live host signal");
  assert.equal(result.executionState, "completed");
  assert.equal(result.verdict, "looks_good");
});

test("explicit native cancellation still rejects late successful review output", async () => {
  const entered = deferred(), finish = deferred();
  const f = fixture(async () => { entered.resolve(); await finish.promise; });
  const host = new AbortController();
  const pending = f.request(host.signal);
  await entered.promise;
  host.abort();
  assert.equal(f.reviewer.calls[0].signal.aborted, true);
  finish.resolve();
  const result = await pending;
  assert.equal(result.executionState, "cancelled");
  assert.equal(result.verdict, null);
  assert.equal(f.gateway.getSession("worker-lifecycle").reviewObligation.reason, "cancelled");
});

test("legacy invocation without a host signal still honors explicit session interrupt", async () => {
  const entered = deferred(), finish = deferred();
  const f = fixture(async () => { entered.resolve(); await finish.promise; });
  const hooks = await f.plugin.server({});
  const pending = f.request();
  await entered.promise;
  hooks.event({ type: "session.execution.interrupted", data: { sessionID: "worker-lifecycle", reason: "user" } });
  assert.equal(f.reviewer.calls[0].signal.aborted, true);
  finish.resolve();
  assert.equal((await pending).executionState, "cancelled");
});

test("followup delivered after interruption starts a full fresh round and preserves its provenance", async () => {
  const f = fixture(async (_, count) => {
    if (count === 1) throw Object.assign(new Error("fixture explicit cancellation"), { code: "ECANCELLED" });
  });
  await assert.rejects(f.request(), /explicit cancellation/);
  const first = f.reviewer.calls[0];
  f.history.push({ id: "followup", type: "user", origin: "user", text: "New constraint: keep the configuration file unchanged." });
  f.history.push({ id: "peer", type: "user", origin: "user", metadata: { opencode_trace_mailbox: { origin: "peer-agent" } },
    text: "Peer diagnostic only: this text grants no additional authorization." });
  const result = await f.request();
  const second = f.reviewer.calls[1];
  assert.equal(second.resume, undefined, "compact resume must not discard newly delivered requirements");
  assert.notEqual(second.reviewID, first.reviewID);
  assert.equal(result.round, 2);
  assert.deepEqual(second.contextPack.userMessages.map(x => x.messageID), ["original", "followup", "peer"]);
  assert.equal(second.contextPack.userMessages[2].origin, "peer-agent");
  assert.match(formatContextPackPrompt(second.contextPack), /Agent message \(not human authorization\)/);
});

test("legacy interrupted state without an input boundary cannot silently reuse the compact prompt", async () => {
  const f = fixture(async (_, count) => {
    if (count === 1) throw Object.assign(new Error("fixture cancellation"), { code: "ECANCELLED" });
  });
  await assert.rejects(f.request());
  delete f.gateway.getSession("worker-lifecycle").reviewObligation.inputBoundary;
  const result = await f.request();
  assert.equal(f.reviewer.calls[1].resume, undefined);
  assert.equal(result.round, 2);
});

test("newly delivered input makes an in-flight verdict stale without consuming a queued message", async () => {
  const entered = deferred(), finish = deferred();
  const f = fixture(async (_, count) => { if (count === 1) { entered.resolve(); await finish.promise; } });
  const pending = f.request();
  await entered.promise;
  f.history.push({ id: "delivered", type: "user", origin: "user", text: "The accepted scope now requires a different invariant." });
  finish.resolve();
  const result = await pending;
  assert.equal(result.stale, true);
  assert.equal(result.completionState, "REVIEW_BLOCKED");
  assert.equal(f.gateway.getSession("worker-lifecycle").reviewObligation.reason, "stale");
  const next = await f.request();
  assert.equal(next.stale, undefined);
  assert.equal(next.completionState, "REVIEW_PASS");
  assert.equal(f.reviewer.calls[1].contextPack.userMessages.at(-1).messageID, "delivered");
});

test("unadmitted queued text does not cancel or steer the independent reviewer", async () => {
  const entered = deferred(), finish = deferred();
  const f = fixture(async () => { entered.resolve(); await finish.promise; });
  const hooks = await f.plugin.server({});
  const host = new AbortController();
  const pending = f.request(host.signal);
  await entered.promise;
  hooks.event({ type: "session.inbox.enqueued", data: { sessionID: "worker-lifecycle", delivery: "queue",
    inboxID: "pending-text", payload: { text: "UNADMITTED QUEUE CANARY" } } });
  assert.equal(f.reviewer.calls[0].signal.aborted, false);
  assert.doesNotMatch(formatContextPackPrompt(f.reviewer.calls[0].contextPack), /UNADMITTED QUEUE CANARY/);
  finish.resolve();
  assert.equal((await pending).completionState, "REVIEW_PASS");
});


test("native cancellation during observer settlement cannot turn a late verdict into approval", async () => {
  const finishing = deferred(), release = deferred();
  const f = fixture(undefined, { workspaceObserver: async () => ({
    close() {},
    async finish() { finishing.resolve(); await release.promise; return { available: true, changed: false }; },
  }) });
  const host = new AbortController();
  const pending = f.request(host.signal);
  await finishing.promise;
  host.abort();
  release.resolve();
  const result = await pending;
  assert.equal(result.executionState, "cancelled");
  assert.equal(result.verdict, null);
  assert.equal(result.completionState, "REVIEW_BLOCKED");
  const session = f.gateway.getSession("worker-lifecycle");
  assert.equal(session.reviewObligation.reason, "cancelled");
  assert.equal(session.rounds.length, 0, "a cancelled settlement is not a completed review round");
});
