// Loaded only by protected host composition. Native plugins/receipt JSON cannot
// mint a verifier grant; final criterion decisions remain in cwkd.
import { createHash } from 'node:crypto';
const digest = bytes => `sha256:${createHash('sha256').update(bytes).digest('hex')}`;
export class ReviewerEvidenceError extends Error {
  constructor(code, message) { super(message); this.name = 'ReviewerEvidenceError'; this.code = code; }
}
const fail = (code, message) => { throw new ReviewerEvidenceError(code, message); };
const sourceRef = value => {
  if (typeof value !== 'string' || !value || value.length > 1024 || /[\u0000-\u001f]/.test(value)) fail('BAD_SOURCE', 'A bounded native source operation is required');
  return value;
};

/** See docs/independent-evidence-producer.md for the protected resolver contract. */
export function createIndependentReviewerProducer({ contracts, custody, gate, authorizeOperation, resolveVerifierPlan, readReviewObservation, deadlineMs = 10000 } = {}) {
  if (!contracts || !custody || !gate || typeof authorizeOperation !== 'function' || typeof resolveVerifierPlan !== 'function' || typeof readReviewObservation !== 'function')
    fail('BAD_CONFIG', 'Protected admission, custody and canonical verifier-plan/observation resolvers are required');
  if (!Number.isSafeInteger(deadlineMs) || deadlineMs < 1 || deadlineMs > 300000) fail('BAD_CONFIG', 'Finite producer deadline is required');
  const boundedRun = async (signal, action) => {
    const abort = new AbortController();
    let timer;
    const stop = () => abort.abort(signal?.reason ?? new ReviewerEvidenceError('ABORTED', 'Verifier capture was aborted'));
    if (signal?.aborted) stop(); else signal?.addEventListener('abort', stop, { once: true });
    const check = () => { if (abort.signal.aborted) throw abort.signal.reason; };
    const active = { signal: abort.signal, check, async wait(value) {
      check(); let listener;
      try { return await Promise.race([Promise.resolve(value), new Promise((_, reject) => { listener = () => reject(abort.signal.reason); abort.signal.addEventListener('abort', listener, { once: true }); })]); }
      finally { abort.signal.removeEventListener('abort', listener); check(); }
    } };
    timer = setTimeout(() => abort.abort(new ReviewerEvidenceError('DEADLINE', 'Verifier evidence preparation deadline exceeded')), deadlineMs);
    try { check(); return await action(active); }
    finally { clearTimeout(timer); signal?.removeEventListener('abort', stop); abort.abort(new ReviewerEvidenceError('CLOSED', 'Verifier evidence operation ended')); }
  };
  const canonical = value => contracts.canonicalJson(value);
  const equal = (left, right) => canonical(left) === canonical(right);
  const copy = value => JSON.parse(canonical(value));
  const authenticated = (context, method) => {
    const grant = gate.assertCurrent(context);
    if (grant.mode !== 'canonical' || !['verifier_profile', 'host_adapter'].includes(grant.origin) || !grant.evidence_methods.includes(method))
      fail('VERIFIER_NOT_GRANTED', 'Independent verifier or explicitly authorized host method is required');
    return grant;
  };
  const load = async (context, source, method, active) => {
    const grant = authenticated(context, method);
    const plan = copy(await active.wait(resolveVerifierPlan(context, source, { signal: active.signal })));
    if (!plan || plan.schema !== 'reviewer.verifier-plan/v1' || plan.method !== method || !grant.policy_refs.includes(plan.policy_ref) ||
        plan.grant_ref !== grant.grant_ref || plan.grant_revision !== grant.grant_revision || !equal(plan.binding, grant.binding))
      fail('PLAN_MISMATCH', 'Verifier plan is not the externally granted immutable plan');
    if (plan.base?.producer?.principal_ref !== grant.actor.principal || !Array.isArray(grant.task_scope) || !grant.task_scope.includes(plan.base?.subject?.task_id) ||
        (grant.binding && (plan.base?.subject?.task_id !== grant.binding.task_id || plan.base?.subject?.attempt_id !== grant.binding.attempt_id)) || plan.base?.environment?.workspace_ref !== grant.workspace_ref ||
        plan.base?.provenance?.source_operation_ref !== source)
      fail('PLAN_MISMATCH', 'Verifier receipt base differs from the admitted subject/source');
    const observation = copy(await active.wait(readReviewObservation(context, source, { signal: active.signal })));
    if (!observation || observation.source_operation_ref !== source) fail('OBSERVATION_UNAVAILABLE', 'Exact protected review observation is unavailable');
    if (['review','aggregate'].includes(method) && !plan.review) fail('PLAN_MISMATCH', 'Model review requires exact native review context');
    for (const name of (plan.review ? ['definition_ref', 'model', 'review_ref', 'round', 'worker_session_ref', 'reviewer_session_ref', 'scope_ref', 'input_boundary_ref'] : []))
      if (!equal(observation[name], plan.review[name])) fail('REVIEW_BINDING_MISMATCH', `Observed ${name} differs from the approved verifier plan`);
    if (observation.candidate?.before !== plan.base.environment.worktree_digest ||
        observation.obligation?.snapshot_ref !== plan.obligation_snapshot_ref)
      fail('CANDIDATE_MISMATCH', 'Protected candidate or obligation snapshot differs from the approved plan');
    if (typeof observation.candidate.unchanged !== 'boolean' || !/^sha256:[a-f0-9]{64}$/.test(observation.candidate.after ?? '') ||
        (observation.candidate.unchanged && observation.candidate.before !== observation.candidate.after))
      fail('CANDIDATE_MISMATCH', 'Observed candidate stability contradicts its exact endpoint digests');
    authenticated(context, method);
    return { grant, plan, observation };
  };
  const operationContext = async (context, grant, operation, source, active) => {
    active.check();
    gate.assertCurrent(context);
    const next = await active.wait(authorizeOperation(context, { operation, source_operation_ref: source }));
    const actual = gate.assertCurrent(next, { operation, source_operation_ref: source });
    if (actual.grant_ref !== grant.grant_ref || actual.grant_revision !== grant.grant_revision || actual.origin !== grant.origin || !equal(actual.binding, grant.binding))
      fail('GRANT_CHANGED', 'Derived evidence operation moved to a different grant');
    return next;
  };
  const put = async (context, grant, source, key, bytes, mediaType, role, active) => {
    const admitted = await operationContext(context, grant, 'artifact.put', source, active);
    const result = await active.wait(custody.putArtifact(admitted, { source_operation_ref: source, artifact_key: key, bytes, media_type: mediaType, role }, { signal: active.signal }));
    return result.artifact;
  };
  const prepare = async (context, grant, source, receipt, active) => {
    active.check();
    contracts.parseEvidenceReceipt(receipt); contracts.assertEvidenceReceiptConsistency(receipt);
    const admitted = await operationContext(context, grant, 'evidence.prepare', source, active);
    const prepared = await active.wait(custody.prepare(admitted, { source_operation_ref: source, receipt }, { signal: active.signal }));
    return { prepared, context: admitted };
  };
  const modelResult = (method, context, { source_operation_ref, native_result_bytes }, { onPrepared, signal } = {}) => boundedRun(signal, async active => {
      const source = sourceRef(source_operation_ref);
      const { grant, plan, observation } = await load(context, source, method, active);
      if (plan.review.worker_session_ref === plan.review.reviewer_session_ref) fail('PLAN_MISMATCH', 'Independent review requires a reviewer session distinct from the worker');
      if (!(native_result_bytes instanceof Uint8Array) || native_result_bytes.byteLength > 1024 * 1024 || digest(native_result_bytes) !== observation.native_result_digest)
        fail('SOURCE_MISMATCH', 'Original review result differs from the protected observation');
      const observationArtifacts = [];
      if (observation.candidate_observation !== undefined) {
        const bytes = Buffer.from(canonical(observation.candidate_observation));
        if (digest(bytes) !== observation.candidate.observation_ref) fail('SOURCE_MISMATCH', 'Candidate observation bytes differ from their protected reference');
        observationArtifacts.push(await put(context, grant, source, 'candidate-observation', bytes, 'application/json', 'candidate_observation', active));
      }
      const nativeArtifact = await put(context, grant, source, 'native-result', Buffer.from(native_result_bytes), 'application/json', 'native_review_result', active);
      const boundary = await put(context, grant, source, 'verifier-context', Buffer.from(canonical({ plan, observation })), 'application/json', 'protected_verifier_context', active);
      const artifacts = [...plan.artifacts, ...(observation.artifacts ?? []), ...observationArtifacts, nativeArtifact, boundary];
      let receipt;
      if(method==='aggregate'){
        const rule=plan.aggregate;
        if(plan.base.subject.kind!=='aggregate'||!rule||!Array.isArray(rule.dependencies)||!rule.dependencies.length||!Array.isArray(rule.allowed_verdicts)||!rule.allowed_verdicts.length||rule.allowed_verdicts.some(v=>!['pass','looks_good'].includes(v))||typeof rule.require_no_findings!=='boolean'||!plan.artifacts.some(a=>a.artifact_id===rule.integration_ref))fail('PLAN_MISMATCH','Exact aggregate integration and independent review policy required');
        const complete=observation.execution_state==='completed'&&!observation.stale&&observation.candidate.unchanged&&observation.obligation.state==='none';
        const passed=complete&&rule.allowed_verdicts.includes(observation.verdict)&&(!rule.require_no_findings||observation.finding_refs?.length===0);
        // An incomplete or stale review never contradicts the aggregate; it is unknown.
        const outcome=!complete?'unknown':passed?'pass':observation.verdict==='changes_requested'?'fail':'unknown';
        const decision=await put(context,grant,source,'aggregate-decision',Buffer.from(canonical({schema_version:1,kind:'independent-integration-review',integration_ref:rule.integration_ref,candidate:observation.candidate,dependencies:rule.dependencies,review:plan.review,obligation:observation.obligation,native_result_ref:nativeArtifact.artifact_id,observation_ref:boundary.artifact_id,outcome})), 'application/json','aggregate_independent_decision',active);
        receipt={schema:'harness.evidence/v1',...plan.base,environment:{config_digest:plan.base.environment.config_digest},verification_class:'aggregate_derived',method:{kind:'aggregate',dependencies:rule.dependencies},timing:{observed_at:observation.timing.finished_at},result:{outcome,decision_ref:decision.artifact_id},artifacts:[...artifacts,decision]};
      }else receipt={schema:'harness.evidence/v1',...plan.base,verification_class:'model_assessment',method:{kind:'review',...plan.review,candidate:observation.candidate,obligation:observation.obligation},timing:observation.timing,result:{execution_state:observation.execution_state,verdict:observation.verdict,stale:observation.stale,finding_refs:observation.finding_refs,result_ref:nativeArtifact.artifact_id},artifacts};
      const result=await prepare(context,grant,source,receipt,active);
      if(onPrepared)await active.wait(onPrepared(result.prepared,result.context,{signal:active.signal}));
      authenticated(context,method);return {...result,nativeResultArtifact:nativeArtifact};
  });
  return Object.freeze({
    prepareAggregate(context,request,options){return modelResult('aggregate',context,request,options)},
    /** Install this callback only on the protected host's actual check manager. */
    checkSink(context, { onPrepared, signal } = {}) {
      authenticated(context, 'command');
      return (source, delivery = {}) => boundedRun(signal && delivery.signal ? AbortSignal.any([signal, delivery.signal]) : signal ?? delivery.signal, async active => {
        const operation = sourceRef(source?.sourceOperation);
        const { grant, plan, observation } = await load(context, operation, 'command', active);
        if (!(source.nativeReceiptBytes instanceof Uint8Array) || source.nativeReceiptBytes.byteLength > 1024 * 1024)
          fail('SOURCE_UNAVAILABLE', 'Original native check receipt bytes are unavailable');
        const originalBytes = Buffer.from(source.nativeReceiptBytes);
        const native = JSON.parse(originalBytes.toString('utf8'));
        if (!equal(native, source.nativeReceipt)) fail('SOURCE_MISMATCH', 'Native receipt object differs from its original bytes');
        const launch = copy(source.launch);
        if (!launch || launch.state === 'unavailable' || launch.source !== 'node-child-process.spawn' || launch.topology !== 'direct' ||
            launch.status_scope !== 'launched-sandbox-process' || launch.inner_process_observed !== false || !launch.process_identity)
          fail('OBSERVATION_UNAVAILABLE', 'Actual protected check launch observation is unavailable');
        const guardian = source.sourceKind === 'guardian-direct';
        if (source.sourceKind !== undefined && !guardian) fail('SOURCE_MISMATCH', 'Unsupported protected check source');
        if (guardian && (native.schema_version !== 1 || native.kind !== 'direct-guardian-launch' || native.scope !== 'direct-sandbox-launch-only' ||
            !equal(native.argv, launch.argv) || native.cwd !== launch.cwd || native.process?.pid !== launch.pid ||
            native.process?.boot_id !== launch.process_identity.boot_id || native.process?.start_ticks !== launch.process_identity.start_ticks ||
            native.process?.pgid !== launch.process_identity.pgid || native.spawned_at !== launch.spawned_at || native.finished_at !== launch.finished_at ||
            native.duration_ms !== launch.duration_ms || native.exit_code !== launch.exit_code || native.signal !== launch.signal))
          fail('SOURCE_MISMATCH', 'Original guardian launch differs from its measured projection');
        const command = guardian ? plan.check.command : native.command;
        if (command !== plan.check.command || !equal(launch.argv, plan.check.argv) || launch.cwd !== plan.check.cwd ||
            launch.process_identity.boot_id !== plan.base.environment.boot_id)
          fail('LAUNCH_MISMATCH', 'Actual check launch differs from the approved command/argv/cwd/boot');
        for (const [name, expected] of Object.entries(guardian ? {} : plan.native_review ?? {}))
          if (!equal(native.candidate?.[name], expected)) fail('REVIEW_BINDING_MISMATCH', 'Native check round/candidate binding differs');
        const streams = {};
        for (const role of ['stdout', 'stderr']) {
          const stream = source.streams?.[role];
          if (!(stream?.bytes instanceof Uint8Array) || stream.bytes.byteLength > 64 * 1024 * 1024 || stream.captured_bytes !== stream.bytes.byteLength ||
              stream.captured_sha256 !== digest(stream.bytes) || !Number.isSafeInteger(stream.observed_bytes) || stream.observed_bytes < stream.captured_bytes ||
              !Array.isArray(stream.reasons) || typeof stream.complete !== 'boolean' ||
              (stream.complete && (stream.observed_bytes !== stream.captured_bytes || stream.observed_sha256 !== stream.captured_sha256 || stream.reasons.length)))
            fail('SOURCE_MISMATCH', 'Raw check stream bytes/count/hash/completeness disagree');
          streams[role] = { bytes: Buffer.from(stream.bytes), complete: stream.complete };
        }
        // The observed process is the actual bwrap launch. Its status must never
        // be copied into an invented independently observed inner/wrapper pair.
        const process = contracts.parseProcessRef({ host_ref: plan.base.environment.host_ref, boot_id: launch.process_identity.boot_id,
          pid: launch.pid, start_ticks: launch.process_identity.start_ticks,
          ...(launch.process_identity.pgid === undefined ? {} : { pgid: launch.process_identity.pgid }) });
        const nativeArtifact = await put(context, grant, operation, 'native-receipt', originalBytes, 'application/json', guardian ? 'native_guardian_check' : 'native_review_check', active);
        const stdout = await put(context, grant, operation, 'stdout', streams.stdout.bytes, 'application/octet-stream', 'stdout', active);
        const stderr = await put(context, grant, operation, 'stderr', streams.stderr.bytes, 'application/octet-stream', 'stderr', active);
        const observed = await put(context, grant, operation, 'launch', Buffer.from(canonical(launch)), 'application/json', 'native_launch_observation', active);
        const boundary = await put(context, grant, operation, 'verifier-context', Buffer.from(canonical({ plan, observation })), 'application/json', 'protected_verifier_context', active);
        const exit = Number.isSafeInteger(launch.exit_code) ? launch.exit_code : null;
        const signal = typeof launch.signal === 'string' ? launch.signal : null;
        const timedOut = native.timedOut === true;
        const complete = streams.stdout.complete && streams.stderr.complete;
        if (!Number.isFinite(launch.duration_ms) || launch.duration_ms < 0 || launch.duration_ms > Number.MAX_SAFE_INTEGER)
          fail('OBSERVATION_UNAVAILABLE', 'Bounded monotonic launch duration is unavailable');
        // Canonical receipts use whole milliseconds. Keep the exact fractional
        // monotonic value in both original launch artifacts retained above.
        const durationMs = Math.floor(launch.duration_ms);
        const outcome = timedOut || signal !== null || (exit !== null && exit !== 0) ? 'fail' :
          exit === 0 && complete && observation.candidate.unchanged ? 'pass' : 'unknown';
        const receipt = { schema: 'harness.evidence/v1', ...plan.base, verification_class: 'host_measured',
          method: { kind: 'command', definition_ref: plan.check.definition_ref, command, argv: launch.argv, cwd: launch.cwd, process,
            topology: { kind: 'direct', launch_ref: observed.artifact_id } },
          timing: { started_at: launch.spawned_at, finished_at: launch.finished_at, duration_ms: durationMs },
          result: { outcome, exit_code: exit, signal, wrapper_exit_code: null, wrapper_signal: null, timed_out: timedOut,
            stdout_coverage: streams.stdout.complete ? 'complete' : 'tail', stderr_coverage: streams.stderr.complete ? 'complete' : 'tail', combined_output_coverage: 'unavailable' },
          stdout_ref: stdout.artifact_id, stderr_ref: stderr.artifact_id, combined_output_ref: null,
          artifacts: [...plan.artifacts, ...(observation.artifacts ?? []), nativeArtifact, stdout, stderr, observed, boundary] };
        const result = await prepare(context, grant, operation, receipt, active);
        if (onPrepared) await active.wait(onPrepared(result.prepared, result.context, { signal: active.signal }));
        authenticated(context, 'command');
        return { status: 'durable', receiptArtifact: nativeArtifact, outputArtifacts: [stdout, stderr],
          retentionRefs: [nativeArtifact, stdout, stderr].map(artifact => artifact.retention_ref), canonicalReceiptId: result.prepared.receipt_id,
          canonicalEvidence: 'prepared-not-admitted' };
      });
    },
    /** Original result bytes are supplied; trusted observations are fetched separately. */
    prepareReview(context,request,options){return modelResult('review',context,request,options)},
  });
}
