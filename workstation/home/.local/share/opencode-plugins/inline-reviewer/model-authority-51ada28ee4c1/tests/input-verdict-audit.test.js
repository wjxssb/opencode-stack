import test from 'node:test';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
const base = process.env.REVIEW_TEST_ROOT ? pathToFileURL(`${process.env.REVIEW_TEST_ROOT}/src/`).href : new URL('../src/', import.meta.url).href;
const { parseVerdict } = await import(`${base}decision.js`);
const { normalizeReviewInput } = await import(`${base}normalization.js`);
const { buildContextPack } = await import(`${base}context-pack.js`);
const { executionStateOf, hasVerdict } = await import(`${base}execution-state.js`);
const { reviewInputSchema } = await import(`${base}schema.js`);

test('reasoning-only and unfinished reasoning never supply a final verdict', () => {
  const good = '{"verdict":"looks_good","reason":"example"}';
  for (const text of [`<think>${good}</think>`, `<thought>${good}</thought> no final answer`, `<reasoning>${good}`, `<think>outer<thought>inner</thought>${good}</think>`]) {
    assert.equal(parseVerdict(text).ok, false, text);
  }
  const bad = '{"verdict":"changes_requested","reason":"real final"}';
  assert.equal(parseVerdict(`<think>${good}</think>${bad}`).verdict, 'changes_requested');
  assert.equal(parseVerdict(`{"verdict":"looks_good","reason":"literal <think> tag in code"}`).ok, true);
});

test('all accepted questions and claims survive normalization so pack clipping is reported', () => {
  const list = Array.from({ length: 16 }, (_, i) => `item-${i}`);
  const r = normalizeReviewInput({ questions: list, claims: list });
  assert.equal(r.ok, true);
  assert.deepEqual(r.value.questions, list);
  assert.deepEqual(r.value.claims, list);
  const pack = buildContextPack({ ...r.value, gitState: { isGit: false }, userMessages: [] });
  assert.ok(pack.coverageGaps.some(x => x.includes('questions clipped')));
  assert.ok(pack.coverageGaps.some(x => x.includes('claims clipped')));
});

test('structured handoff preserves additional context and schema advertises supported object form', () => {
  const r = normalizeReviewInput({ handoff: { objective: 'fix', current_state: 'blocked', deployment: { allowed: false } } });
  assert.equal(r.ok, true);
  assert.match(r.value.handoff, /current_state: blocked/);
  assert.match(r.value.handoff, /deployment:.*"allowed":false/);
  assert.ok(reviewInputSchema.properties.handoff.anyOf.some(x => x.type === 'object'));
});

test('unknown verdict vocabulary never implies completed approval', () => {
  assert.equal(executionStateOf({ verdict: 'approved-ish' }), 'error');
  assert.equal(hasVerdict({ executionState: 'completed', verdict: 'approved-ish' }), false);
  for (const state of ['error', 'timeout', 'disabled', 'cancelled']) {
    assert.equal(hasVerdict({ executionState: state, verdict: 'looks_good' }), false);
  }
  assert.equal(hasVerdict({ verdict: 'looks_good' }), true);
});

test('over-limit review lists and handoff fail explicitly instead of silently clipping', () => {
  for (const key of ['questions', 'claims']) {
    assert.equal(normalizeReviewInput({ [key]: Array(17).fill('entry') }).ok, false);
  }
  assert.equal(normalizeReviewInput({ handoff: 'x'.repeat(16001) }).ok, false);
  assert.equal(normalizeReviewInput({ focus: 'x'.repeat(4001) }).ok, false);
});

test('review execution returns error with no verdict for reasoning-only output', async () => {
  const { createReviewer } = await import(`${base}reviewer.js`);
  const reviewer = createReviewer({ model: 'fixture/reviewer', timeoutMs: 1000, client: {
    async generate() { return '<think>{"verdict":"looks_good","reason":"draft only"}</think>'; },
  } });
  const result = await reviewer.review({ focus: 'audit', sessionID: 'isolated-worker', callID: 'isolated-call' });
  assert.equal(result.executionState, 'error');
  assert.equal(result.verdict, null);
});
