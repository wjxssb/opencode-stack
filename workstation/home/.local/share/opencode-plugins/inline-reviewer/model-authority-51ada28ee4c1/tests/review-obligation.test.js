import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { createGateway } from '../src/gateway.js';
import { SessionIdentityRegistry } from '../src/identity.js';
import { ReviewerSessionRegistry } from '../src/session-memory.js';
import { loadSessionMapping, saveSessionMapping, getSessionStorageDir } from '../src/host-session.js';
import { completionGate, obligationContext } from '../src/review-obligation.js';
import { createHostV2Plugin } from '../activation.js';

async function fixture(t) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'obligation-case-'));
  const previous = process.env.XDG_DATA_HOME;
  process.env.XDG_DATA_HOME = dir;
  t.after(async () => {
    if (previous === undefined) delete process.env.XDG_DATA_HOME; else process.env.XDG_DATA_HOME = previous;
    await fs.rm(dir, { recursive: true, force: true });
  });
  return dir;
}
const request = { sessionID: 'worker', workspaceDir: process.cwd(), focus: 'verify exact fixture', messages: [{ id: 'user', type: 'user', text: 'review fixture' }], gitState: { isGit: true, head: 'same' } };
const pass = input => ({ executionState: 'completed', verdict: 'looks_good', reason: 'verified', reviewID: input.reviewID });
function gateway(run = pass, snapshot = async () => ({ available: false })) {
  const calls = [];
  const reviewer = { model: 'fixture/model', calls, async review(input) { calls.push(input); return run(input); } };
  const gate = createGateway({ identity: new SessionIdentityRegistry(), reviewer,
    workspaceSnapshot: snapshot, traceBridge: async () => null,
    transcriptLoader: async () => null, effectiveContextLoader: async () => null });
  return { gate, calls };
}

test('O1/O2: dispatch awaits disk obligation, then a conclusive verdict clears with history', async t => {
  await fixture(t);
  const { gate } = gateway(async input => {
    const disk = await loadSessionMapping('worker');
    assert.equal(disk.reviewObligation.state, 'in_flight');
    assert.equal(disk.reviewObligation.reviewID, input.reviewID);
    assert.equal(disk.currentRound, 1);
    assert.equal(disk.rounds.length, 0);
    return pass(input);
  });
  const result = await gate.executeReview(request);
  assert.equal(result.taskStatus, 'COMPLETE');
  const disk = await loadSessionMapping('worker');
  assert.equal(disk.reviewObligation, null);
  assert.equal(disk.rounds[0].reviewID, result.reviewID);
});

test('O3/O4: timeout and cancellation keep debt and never dispatch a retry', async t => {
  await fixture(t);
  for (const executionState of ['timeout', 'cancelled', 'error']) {
    const { gate, calls } = gateway(input => ({ executionState, verdict: null, reviewID: input.reviewID }));
    const result = await gate.executeReview({ ...request, sessionID: executionState });
    assert.equal(result.verdict, null);
    assert.equal(result.completionState, 'REVIEW_BLOCKED');
    const disk = await loadSessionMapping(executionState);
    assert.equal(disk.reviewObligation.state, 'incomplete');
    assert.equal(disk.reviewObligation.reason, executionState);
    await new Promise(resolve => setTimeout(resolve, 20));
    assert.equal(calls.length, 1);
  }
});

test('O4: authoritative host interruption forwards abort to the existing execution only', async t => {
  await fixture(t);
  let ready;
  const started = new Promise(resolve => { ready = resolve; });
  const { gate, calls } = gateway(input => new Promise(resolve => {
    input.signal.addEventListener('abort', () => resolve({ executionState: 'cancelled', verdict: null, reviewID: input.reviewID }), { once: true });
    ready();
  }));
  const result = gate.executeReview(request);
  await started;
  gate.interruptReview('worker');
  assert.equal((await result).executionState, 'cancelled');
  assert.equal((await loadSessionMapping('worker')).reviewObligation.reason, 'cancelled');
  assert.equal(calls.length, 1);
});

test('O5: actual process death inside reviewer before recordRound is reconciled on disk', async t => {
  await fixture(t);
  const gatewayURL = new URL('../src/gateway.js', import.meta.url).href;
  const identityURL = new URL('../src/identity.js', import.meta.url).href;
  const code = `import {createGateway} from ${JSON.stringify(gatewayURL)};
    import {SessionIdentityRegistry} from ${JSON.stringify(identityURL)};
    const gate=createGateway({identity:new SessionIdentityRegistry(),reviewer:{calls:[],model:'fixture/model',review:async()=>process.kill(process.pid,'SIGKILL')},workspaceSnapshot:async()=>({available:false}),traceBridge:async()=>null});
    await gate.executeReview(${JSON.stringify(request)});`;
  const child = spawn(process.execPath, ['--input-type=module', '-e', code], { env: process.env, stdio: 'ignore' });
  const signal = await new Promise((resolve, reject) => { child.on('error', reject); child.on('exit', (_code, signal) => resolve(signal)); });
  assert.equal(signal, 'SIGKILL');
  assert.equal((await loadSessionMapping('worker')).reviewObligation.state, 'in_flight');
  const registry = new ReviewerSessionRegistry();
  const restored = await registry.reviveFromDisk('worker');
  assert.equal(restored.currentRound, 1);
  assert.equal(restored.rounds.length, 0);
  assert.equal(restored.reviewObligation.reason, 'interrupted');
  assert.equal((await loadSessionMapping('worker')).reviewObligation.state, 'incomplete');
});

test('O6/O11: existing native context hook exposes pending fact, leaves normal turns unchanged', async t => {
  await fixture(t);
  let hook;
  let pending = null;
  let executions = 0;
  const plugin = createHostV2Plugin({}, () => ({
    identity: { isReviewerSession: () => false }, isReviewEnabled: () => true,
    getReviewObligation: async () => pending, setup: async () => {},
  }));
  const cleanup = await plugin.setup({ location: { directory: process.cwd() },
    tool: { transform: async () => { executions++; } },
    session: { hook: async (_name, callback) => { hook = callback; return { dispose() {} }; } } });
  t.after(cleanup);
  const normal = { sessionID: 'ordinary', messages: [], system: [] };
  await hook(normal);
  assert.equal(normal.system.some(x => x.text.includes('PREVIOUS REQUIRED')), false);
  pending = { state: 'incomplete', round: 1, reason: 'cancelled' };
  const resumed = { sessionID: 'worker', messages: [], system: [] };
  await hook(resumed);
  assert.match(resumed.system.map(x => x.text).join('\n'), /PREVIOUS REQUIRED REVIEW INCOMPLETE/);
  assert.match(resumed.system.map(x => x.text).join('\n'), /must not be treated as a passed review/);
  assert.equal(executions, 0);
  assert.equal(obligationContext(null), null);
});

test('O7: pending debt blocks COMPLETE even with a claimed passing result', () => {
  const result = { executionState: 'completed', verdict: 'looks_good' };
  assert.equal(completionGate(result).taskStatus, 'COMPLETE');
  const gate = completionGate({ ...result, reviewObligation: { state: 'incomplete' } });
  assert.equal(gate.completionState, 'REVIEW_BLOCKED');
  assert.equal(gate.taskStatus, 'IMPLEMENTED_BUT_REVIEW_INCOMPLETE');
});

test('O8/O9/O10/O12: restart, changed workspace, same chain and fresh next round clears', async t => {
  await fixture(t);
  const first = gateway(input => ({ executionState: 'cancelled', verdict: null, reviewID: input.reviewID }), async () => ({ available: true, fingerprint: 'old', head: 'same' }));
  await first.gate.executeReview(request);
  const before = await loadSessionMapping('worker');
  const second = gateway(async input => {
    const disk = await loadSessionMapping('worker');
    assert.equal(disk.reviewObligation.state, 'in_flight');
    assert.equal(disk.reviewObligation.round, 2);
    assert.equal(input.reviewerSessionID, before.reviewerSessionID);
    assert.ok(input.contextPack.coverageGaps.some(x => x.includes('previous evidence may be stale')));
    assert.ok(input.contextPack.coverageGaps.some(x => x.includes('PREVIOUS REQUIRED REVIEW INCOMPLETE')));
    return pass(input);
  }, async () => ({ available: true, fingerprint: 'new', head: 'same' }));
  await second.gate.sessions.reviveFromDisk('worker');
  const result = await second.gate.executeReview(request);
  assert.equal(result.round, 2);
  assert.equal(result.taskStatus, 'COMPLETE');
  const disk = await loadSessionMapping('worker');
  assert.equal(disk.currentRound, 2);
  assert.equal(disk.reviewObligation, null);
  assert.equal(disk.rounds.length, 1);
  assert.equal(disk.rounds[0].round, 2);
});

test('legacy schema, ordinary sessions, and actual deletion do not inherit pending debt', async t => {
  await fixture(t);
  await saveSessionMapping('legacy', { reviewerSessionID: 'ses_rev_legacy', rounds: [], attempts: [] });
  const registry = new ReviewerSessionRegistry();
  assert.equal((await registry.reviveFromDisk('legacy')).reviewObligation, null);
  const { gate } = gateway(input => ({ executionState: 'cancelled', verdict: null, reviewID: input.reviewID }));
  await gate.executeReview(request);
  assert.equal(await gate.getReviewObligation('new-worker'), null);
  await gate.deleteSession('worker');
  assert.equal(await loadSessionMapping('worker'), null);
});

test('crash after a durable conclusive round clears only uniquely matching evidence', async t => {
  await fixture(t);
  const obligation = { state: 'in_flight', reviewID: 'review-exact', round: 1, reviewerSessionID: 'ses_rev_existing' };
  const boundary = { workerSessionID: 'worker', reviewerSessionID: obligation.reviewerSessionID, round: 1 };
  const record = { reviewID: obligation.reviewID, round: 1, verdict: 'looks_good', boundary };
  const mapping = { reviewerSessionID: obligation.reviewerSessionID, currentRound: 1,
    reviewObligation: obligation, rounds: [record], attempts: [{ ...record, executionState: 'completed' }] };
  await saveSessionMapping('worker', mapping);
  assert.equal((await new ReviewerSessionRegistry().reviveFromDisk('worker')).reviewObligation, null);
  await saveSessionMapping('worker', { ...mapping, rounds: [{ ...record, stale: true }] });
  assert.equal((await new ReviewerSessionRegistry().reviveFromDisk('worker')).reviewObligation.reason, 'interrupted');
});

test('unwritable obligation storage prevents dispatch and malformed history is never overwritten', async t => {
  const dir = await fixture(t);
  const blocked = path.join(dir, 'not-a-directory');
  await fs.writeFile(blocked, 'preserve');
  process.env.XDG_DATA_HOME = blocked;
  const { gate, calls } = gateway();
  await assert.rejects(gate.executeReview(request), /persistence failed/);
  assert.equal(calls.length, 0);
  process.env.XDG_DATA_HOME = dir;
  const storage = getSessionStorageDir(); await fs.mkdir(storage, { recursive: true });
  const file = path.join(storage, 'broken.json'); await fs.writeFile(file, '{broken');
  await assert.rejects(new ReviewerSessionRegistry().reviveFromDisk('broken'));
  assert.equal(await fs.readFile(file, 'utf8'), '{broken');
});

test('needs_context, stale results and mismatched verdict identities cannot clear debt', async t => {
  await fixture(t);
  for (const mode of ['needs_context', 'stale', 'wrong-id']) {
    let n = 0;
    const { gate } = gateway(input => ({ ...pass(input), ...(mode === 'needs_context' ? { verdict: 'needs_context' } : {}),
      ...(mode === 'wrong-id' ? { reviewID: 'unrelated-review' } : {}) }),
      async () => ({ available: true, fingerprint: mode === 'stale' ? String(n++) : 'same' }));
    const result = await gate.executeReview({ ...request, sessionID: mode });
    assert.notEqual(result.taskStatus, 'COMPLETE');
    assert.equal((await loadSessionMapping(mode)).reviewObligation.state, 'incomplete');
  }
});


test('concurrent context and dispatch revival share one live obligation owner', async t => {
  await fixture(t);
  await saveSessionMapping('race', { reviewerSessionID: 'ses_fixture', rounds: [], attempts: [],
    currentRound: 1, reviewObligation: { state: 'in_flight', round: 1 } });
  const registry = new ReviewerSessionRegistry();
  const [a, b] = await Promise.all([registry.reviveFromDisk('race'), registry.reviveFromDisk('race')]);
  assert.equal(a, b);
  assert.equal(registry.get('race'), a);
  assert.equal(a.reviewObligation.reason, 'interrupted');
});

test('session deletion wins over an outstanding disk revival and prevents recreation', async t => {
  await fixture(t);
  await saveSessionMapping('deleted', { reviewerSessionID: 'ses_fixture', rounds: [], attempts: [],
    reviewObligation: { state: 'in_flight', round: 1 } });
  const registry = new ReviewerSessionRegistry();
  const revival = registry.reviveFromDisk('deleted');
  await registry.delete('deleted');
  assert.equal(await revival, null);
  assert.equal(await loadSessionMapping('deleted'), null);
  assert.throws(() => registry.getOrCreate('deleted'), /deleted/);
});

test('Esc cancels a queued native review without dispatching a new round', async t => {
  await fixture(t);
  let ready;
  const started = new Promise(resolve => { ready = resolve; });
  const { gate, calls } = gateway(input => new Promise(resolve => {
    input.signal.addEventListener('abort', () => resolve({ executionState: 'cancelled', verdict: null, reviewID: input.reviewID }), { once: true });
    ready();
  }));
  const first = gate.executeReview(request);
  await started;
  const queued = gate.executeReview(request);
  const rejected = assert.rejects(queued, error => error.code === 'ECANCELLED');
  gate.interruptReview('worker');
  await first; await rejected;
  assert.equal(calls.length, 1);
  const disk = await loadSessionMapping('worker');
  assert.equal(disk.currentRound, 1);
  assert.equal(disk.reviewObligation.reason, 'cancelled');
});
