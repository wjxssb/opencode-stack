import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
const base = process.env.REVIEW_TEST_ROOT ? pathToFileURL(`${process.env.REVIEW_TEST_ROOT}/src/`).href : new URL('../src/', import.meta.url).href;
const { createReviewer } = await import(`${base}reviewer.js`);
const { createGateway } = await import(`${base}gateway.js`);
const { SessionIdentityRegistry } = await import(`${base}identity.js`);
const { buildReviewHandoff } = await import(`${base}handoff-builder.js`);

function gatewayFor(reviewer, extra = {}) {
  return createGateway({ identity: new SessionIdentityRegistry(), reviewer,
    transcriptLoader: async () => [], effectiveContextLoader: async () => [],
    traceBridge: async () => ({ available: false, reason: 'isolated fixture' }),
    workspaceSnapshot: async () => ({ available: false }), ...extra });
}

test('worker cancellation prevents dispatch and cancels an uncooperative client with no timeout', async () => {
  let calls = 0, signalSeen;
  const client = { generate: ({ signal }) => { calls++; signalSeen = signal; return new Promise(() => {}); } };
  const reviewer = createReviewer({ client, timeoutMs: 0, model: 'fixture/reviewer' });
  const already = new AbortController(); already.abort();
  const before = await reviewer.review({ signal: already.signal });
  assert.equal(before.executionState, 'cancelled'); assert.equal(before.verdict, null); assert.equal(calls, 0);
  const active = new AbortController();
  const pending = reviewer.review({ signal: active.signal });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 1); active.abort();
  const result = await pending;
  assert.equal(result.executionState, 'cancelled'); assert.equal(result.verdict, null);
  assert.equal(signalSeen.aborted, true);
});

test('gateway preserves cancelled classification and does not accept a late success', async t => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'review-worker-cancel-')); t.after(() => rm(dir,{recursive:true,force:true}));
  let started; const dispatched = new Promise(resolve => { started = resolve; });
  let finish;
  const reviewer = createReviewer({ timeoutMs: 0, model: 'fixture/reviewer', client: { generate() {
    started(); return new Promise(resolve => { finish = resolve; });
  } } });
  const gateway = gatewayFor(reviewer);
  const abort = new AbortController();
  const pending = gateway.executeReview({ sessionID: 'isolated-cancel', directory: dir, gitState: { isGit: false }, signal: abort.signal });
  await dispatched; abort.abort();
  const result = await pending;
  finish('{"verdict":"looks_good","reason":"late"}');
  assert.equal(result.executionState, 'cancelled'); assert.equal(result.verdict, null);
  assert.equal(result.completionState, 'REVIEW_BLOCKED');
});

test('change evidence failure yields an explicit coverage gap and review instead of a TDZ crash', async t => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'review-worker-tdz-')); t.after(() => rm(dir,{recursive:true,force:true}));
  const calls = [];
  const reviewer = { model: 'fixture/reviewer', calls, async review(r) { calls.push(r); return { verdict: 'needs_context', reason: 'diff unavailable' }; } };
  const gateway = gatewayFor(reviewer);
  const result = await gateway.executeReview({ sessionID: 'isolated-missing-diff', directory: path.join(dir,'missing'), gitState: { isGit: true } });
  assert.equal(calls.length, 1); assert.equal(result.verdict, 'needs_context');
  assert.ok(calls[0].contextPack.coverageGaps.some(gap => gap.includes('per-file change evidence could not be collected')));
});

test('stale looks_good is never reported as task completion', async t => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'review-worker-stale-')); t.after(() => rm(dir,{recursive:true,force:true}));
  let n = 0;
  const reviewer = { model: 'fixture/reviewer', calls: [], async review() { return { verdict:'looks_good', reason:'snapshot checked' }; } };
  const gateway = gatewayFor(reviewer,{workspaceSnapshot:async()=>({available:true,fingerprint:String(n++)})});
  const result = await gateway.executeReview({ sessionID: 'isolated-stale', directory: dir, gitState: { isGit: true } });
  assert.equal(result.stale, true); assert.equal(result.completionState, 'REVIEW_BLOCKED');
  assert.notEqual(result.taskStatus, 'COMPLETE');
});

test('handoff synthesis does not invent command exit codes or call worker claims verified evidence', () => {
  const input = { focus: 'Verify patch test suite completed', claims: [{ command: 'pytest' }], traceMemory: { intent: { summary: 'test gates claimed pass', paths: ['/declared/path'] } } };
  const result = buildReviewHandoff(input);
  assert.doesNotMatch(result.handoff, /exit: 0|verified evidence|Modified files: \/declared\/path/);
  assert.match(result.handoff, /exit: unknown/);
});

test('worker cannot spoof a human review command through model-authored manual flag', async t => {
  const { createPlugin } = await import(`${base}index.js`);
  const dir = await mkdtemp(path.join(os.tmpdir(), 'review-worker-identity-')); t.after(() => rm(dir,{recursive:true,force:true}));
  let calls = 0;
  const plugin = createPlugin({ reviewerModel: "fixture/reviewer", controlsPath: path.join(dir,'controls.json'), persistControls: false,
    reviewerClient: { generate: async()=>{ calls++; return '{"verdict":"looks_good","reason":"checked"}'; } },
    transcriptLoader:async()=>[],effectiveContextLoader:async()=>[],traceBridge:async()=>({available:false}) });
  const host = { sessionID:'isolated-manual-spoof',callID:'a',agent:'build',directory:dir, messages:[{role:'user',content:'implement feature'}] };
  const result = await plugin.reviewTool.execute({ manual:true },host);
  assert.equal(calls,0);assert.equal(result.cause,'insufficient-handoff');
  const allowed = await plugin.reviewTool.execute({}, {...host, manual:true,callID:'b'});
  assert.equal(calls,1);assert.equal(allowed.verdict,'looks_good');
});
