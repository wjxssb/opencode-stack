// Finite projection of the protected host's fresh physical guardian observation.
// readCompleted must be wired outside all executor/verifier profiles; JSON is not authority.
import { createHash } from 'node:crypto';
import { ReviewerEvidenceError } from './evidence-producer.js';
const hash = value => `sha256:${createHash('sha256').update(value).digest('hex')}`;
const fail = message => { throw new ReviewerEvidenceError('GUARDIAN_REVIEW_SOURCE_MISMATCH', message); };
export function createGuardianReviewerSource({ contracts, readCompleted, readObligation } = {}) {
  if (!contracts || typeof readCompleted !== 'function' || typeof readObligation !== 'function') fail('Protected physical and obligation readers required');
  const same = (a,b) => contracts.canonicalJson(a) === contracts.canonicalJson(b);
  async function observed(context, request, plan, options) {
    if(plan.method !== 'command') fail('This finite source supports independent mechanical checks only');
    const value = await readCompleted(context,request,plan,options);
    if(options.signal.aborted) throw options.signal.reason;
    const launch=value.launch;
    if(!launch || !(value.launch_bytes instanceof Uint8Array) || !same(JSON.parse(Buffer.from(value.launch_bytes).toString('utf8')),launch) ||
        !same(launch.argv,plan.check.argv) || launch.cwd !== plan.check.cwd || launch.process?.boot_id !== plan.base.environment.boot_id ||
        value.candidate?.before?.content_ref !== plan.base.environment.worktree_digest || value.candidate?.after?.content_ref !== value.candidate.before.content_ref ||
        value.candidate.before.spec_digest !== value.spec_digest || value.candidate.after.spec_digest !== value.spec_digest ||
        value.candidate.before.launch_id !== launch.launch_id || value.candidate.after.launch_id !== launch.launch_id) fail('Actual launch or candidate differs from the protected plan');
    if(!value.output?.stdout || !value.output?.stderr || !(value.stdout instanceof Uint8Array) || !(value.stderr instanceof Uint8Array))fail('Original separate stream bytes unavailable');
    for(const role of ['stdout','stderr']) if(value[role].byteLength !== value.output[role].retained_bytes || hash(value[role]) !== value.output[role].retained_digest)fail('Raw stream differs from its observed digest');
    return value;
  }
  return Object.freeze({
    async readCompletedSource(context,request,plan,options) {
      const value=await observed(context,request,plan,options), native=value.launch;
      const streams={};for(const role of ['stdout','stderr']) {const facts=value.output[role];streams[role]={bytes:Buffer.from(value[role]),observed_bytes:facts.observed_bytes,captured_bytes:facts.retained_bytes,observed_sha256:facts.observed_digest,captured_sha256:facts.retained_digest,complete:facts.complete,reasons:[...facts.errors,...(facts.truncated?['capture truncated']:[]),...(!facts.eof_observed?['EOF unavailable']:[])]};}
      return {method:'command',source:{sourceKind:'guardian-direct',sourceOperation:request.source_operation_ref,nativeReceipt:native,nativeReceiptBytes:Buffer.from(value.launch_bytes),
        launch:{source:'node-child-process.spawn',topology:'direct',status_scope:'launched-sandbox-process',inner_process_observed:false,argv:[...native.argv],cwd:native.cwd,pid:native.process.pid,
          process_identity:{boot_id:native.process.boot_id,start_ticks:native.process.start_ticks,pgid:native.process.pgid},spawned_at:native.spawned_at,finished_at:native.finished_at,duration_ms:native.duration_ms,exit_code:native.exit_code,signal:native.signal},streams}};
    },
    async readObservation(context,request,plan,options) {
      const value=await observed(context,request,plan,options), obligation=await readObligation(context,request,plan,options);
      if(options.signal.aborted)throw options.signal.reason;
      if(!obligation || !['none','pending','unavailable'].includes(obligation.state) || obligation.snapshot_ref !== plan.obligation_snapshot_ref)fail('Current protected obligation snapshot differs');
      return {...structuredClone(plan.review ?? {}),source_operation_ref:request.source_operation_ref,
        candidate:{before:value.candidate.before.content_ref,after:value.candidate.after.content_ref,unchanged:true,observation_ref:hash(contracts.canonicalJson(value.candidate))},obligation:structuredClone(obligation)};
    }
  });
}
