// Protected composition only. This transport never launches work or accepts a
// role, command, path, result, observation, or producer identity from its caller.
import { createHash } from 'node:crypto';
import { createIndependentReviewerProducer, ReviewerEvidenceError } from './evidence-producer.js';
const fail = (code, message) => { throw new ReviewerEvidenceError(code, message); };
const digest = value => `sha256:${createHash('sha256').update(value).digest('hex')}`;
export function decodeCollectRequest(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value) || Object.getPrototypeOf(value) !== Object.prototype ||
      Object.keys(value).length !== 3 || !['schema_version', 'plan_ref', 'source_operation_ref'].every(key => Object.hasOwn(value, key)) ||
      value.schema_version !== 1 || !/^sha256:[a-f0-9]{64}$/.test(value.plan_ref ?? '') ||
      typeof value.source_operation_ref !== 'string' || !value.source_operation_ref || value.source_operation_ref.length > 512 || /[\u0000-\u001f\u007f]/.test(value.source_operation_ref))
    fail('REVIEWER_REQUEST_INVALID', 'Exact finite Reviewer collection identity is required');
  return Object.freeze({ schema_version: 1, plan_ref: value.plan_ref, source_operation_ref: value.source_operation_ref });
}
const freeze = value => { if (value && typeof value === 'object') { Object.freeze(value); for (const child of Object.values(value)) freeze(child); } return value; };
export function createProtectedReviewerBridge({ contracts, gate, custody, resolvePlan, readCompletedSource, readObservation,
  onPrepared, resourceForRequest = request => request.plan_ref, deadlineMs = 10000, maxInFlight = 4 } = {}) {
  if (!contracts || !gate || !custody || [resolvePlan, readCompletedSource, readObservation].some(fn => typeof fn !== 'function') ||
      onPrepared !== undefined && typeof onPrepared !== 'function' || typeof resourceForRequest !== 'function' || !Number.isSafeInteger(deadlineMs) || deadlineMs < 1 || deadlineMs > 300000 ||
      !Number.isSafeInteger(maxInFlight) || maxInFlight < 1 || maxInFlight > 32) fail('REVIEWER_CONFIG_INVALID', 'Protected resolvers, custody and bounded lifecycle are required');
  let closed = false;
  const active = new Set();
  const admission = value => { const request = decodeCollectRequest(value), resource = resourceForRequest(request); if (typeof resource !== 'string' || !/^sha256:[a-f0-9]{64}$/.test(resource)) fail('REVIEWER_PLAN_MISMATCH', 'Protected finite resource selection is unavailable'); return { operation: 'reviewer.collect', source_operation_ref: request.source_operation_ref, resource_refs: [resource] }; };
  async function collect(context, value, signal, execution) {
    const request = decodeCollectRequest(value), admitted = admission(request);
    const grant = gate.assertCurrent(context, admitted);
    if (grant.origin !== 'verifier_profile' || grant.mode !== 'canonical') fail('VERIFIER_NOT_GRANTED', 'Only the independently admitted verifier profile may collect');
    if (closed || signal?.aborted) fail('REVIEWER_CLOSED', 'Reviewer collection is closed');
    if (active.size >= maxInFlight) fail('REVIEWER_BUSY', 'Reviewer collection capacity is still owned');
    if (typeof execution?.deriveOperation !== 'function') fail('REVIEWER_ADMISSION_UNAVAILABLE', 'Request-scoped derived admission is required');
    const controller = new AbortController(), abort = () => controller.abort(signal.reason);
    signal?.addEventListener('abort', abort, { once: true });
    if (signal?.aborted) abort();
    const timer = setTimeout(() => controller.abort(new ReviewerEvidenceError('DEADLINE', 'Reviewer collection deadline exceeded')), deadlineMs);
    let done = false, release;
    const entry = { controller, pending: new Set(), settled: new Promise(resolve => { release = resolve; }) };
    active.add(entry);
    const check = () => { if (controller.signal.aborted) throw controller.signal.reason; if (closed) fail('REVIEWER_CLOSED', 'Reviewer collection is closed'); gate.assertCurrent(context, admitted); };
    const maybeRelease = () => { if (done && entry.pending.size === 0) { active.delete(entry); release(); } };
    const own = promise => {
      entry.pending.add(promise);
      promise.finally(() => { entry.pending.delete(promise); maybeRelease(); }).catch(() => {});
      return promise;
    };
    const track = fn => {
      check();
      return own(Promise.resolve().then(() => { check(); return fn(); }));
    };
    const wait = async promise => {
      check(); let listener;
      try { return await Promise.race([promise, new Promise((_, reject) => { listener = () => reject(controller.signal.reason); controller.signal.addEventListener('abort', listener, { once: true }); })]); }
      finally { controller.signal.removeEventListener('abort', listener); check(); }
    };
    const options = { signal: controller.signal, onOwned: own };
    try {
      execution.retainOwned?.(entry.settled);
      const plan = freeze(JSON.parse(contracts.canonicalJson(await wait(track(() => resolvePlan(context, request, options))))));
      const planBytes = contracts.canonicalJson(plan);
      if (Buffer.byteLength(planBytes) > 1024 * 1024 || digest(planBytes) !== request.plan_ref ||
          !['command', 'review','aggregate'].includes(plan.method) || plan.base?.provenance?.source_operation_ref !== request.source_operation_ref)
        fail('REVIEWER_PLAN_MISMATCH', 'Selected immutable plan differs from the requested content/source identity');
      const recheckPlan = async () => {
        const current = await wait(track(() => resolvePlan(context, request, options)));
        if (contracts.canonicalJson(current) !== planBytes) fail('REVIEWER_PLAN_CHANGED', 'Protected plan changed during collection');
        check(); return plan;
      };
      const source = await wait(track(() => readCompletedSource(context, request, plan, options)));
      check();
      if (source?.method !== plan.method) fail('REVIEWER_SOURCE_MISMATCH', 'Completed protected source has a different method');
      let preparedIdentity;
      const producer = createIndependentReviewerProducer({ contracts, gate, deadlineMs,
        custody: {
          putArtifact: (context, request, options) => track(() => custody.putArtifact(context, request, { ...options, onOwned: own })),
          prepare: (context, request, options) => track(() => custody.prepare(context, request, { ...options, onOwned: own })),
        },
        authorizeOperation: (origin, operation) => track(() => execution.deriveOperation(origin, operation)),
        resolveVerifierPlan: () => recheckPlan(),
        readReviewObservation: () => track(() => readObservation(context, request, plan, options)),
      });
      const prepared = async (proof, derived, delivery) => {
        await recheckPlan(); check();
        preparedIdentity = proof.receipt_id;
        if (onPrepared) await track(() => onPrepared(proof, derived, { ...delivery, request, plan, onOwned: own }));
        check();
      };
      if (plan.method === 'command') {
        if (source.source?.sourceOperation !== request.source_operation_ref) fail('REVIEWER_SOURCE_MISMATCH', 'Completed scratch source differs from the admitted operation');
        await wait(track(() => producer.checkSink(context, { signal: controller.signal, onPrepared: prepared })(source.source)));
      } else {
        await wait(track(() => producer[plan.method==='aggregate'?'prepareAggregate':'prepareReview'](context, { source_operation_ref: request.source_operation_ref, native_result_bytes: source.native_result_bytes }, { signal: controller.signal, onPrepared: prepared })));
      }
      await recheckPlan(); check();
      if (!/^rcpt_[a-f0-9]{64}$/.test(preparedIdentity ?? '')) fail('REVIEWER_PREPARATION_MISSING', 'Protected preparation did not produce an exact receipt identity');
      return Object.freeze({ schema_version: 1, status: 'prepared', plan_ref: request.plan_ref, source_operation_ref: request.source_operation_ref,
        receipt_id: preparedIdentity, canonical_evidence: 'prepared-not-admitted' });
    } finally {
      clearTimeout(timer); signal?.removeEventListener('abort', abort); controller.abort(new ReviewerEvidenceError('REVIEWER_CLOSED', 'Reviewer collection ended'));
      done = true; maybeRelease();
    }
  }
  const handler = Object.freeze({ maxBodyBytes: 16384, maxResponseBytes: 16384, deadlineMs, admission, execute: collect });
  return Object.freeze({ handlers: Object.freeze({ '/v1/reviewer/collect': handler }), collect,
    status: () => Object.freeze({ closed, in_flight: active.size }),
    close() { closed = true; for (const entry of active) entry.controller.abort(new ReviewerEvidenceError('REVIEWER_CLOSED', 'Reviewer bridge closed')); },
    async whenQuiescent() { while (active.size) await Promise.all([...active].map(entry => entry.settled)); },
  });
}
