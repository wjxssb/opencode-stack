// Protected projection of an independently contained native reviewer. Native
// output remains model assessment; only outside callbacks establish provenance.
import {createHash} from 'node:crypto';
import {parseVerdict} from './decision.js';
import {ReviewerEvidenceError} from './evidence-producer.js';
const hash=value=>`sha256:${createHash('sha256').update(value).digest('hex')}`;
const fail=message=>{throw new ReviewerEvidenceError('GUARDIAN_MODEL_SOURCE_MISMATCH',message);};
export function parseNativeReviewOutput(bytes,sessionRef){
 if(!(bytes instanceof Uint8Array)||bytes.byteLength===0||bytes.byteLength>1024*1024)fail('Complete bounded original native output required');
 let text;try{text=new TextDecoder('utf-8',{fatal:true}).decode(bytes);}catch{fail('Native JSONL is not UTF8');}
 if(!text.endsWith('\n'))fail('Native JSONL terminal line is incomplete');
 const lines=text.trimEnd().split('\n');if(lines.length>8192)fail('Native output record limit');
 const messages=new Map();let terminal=null;
 for(const line of lines){let row;try{row=JSON.parse(line);}catch{fail('Native JSONL record malformed');}
  if(!row||row.sessionID!==sessionRef||typeof row.type!=='string'||!Number.isFinite(row.timestamp))fail('Native output session or event identity differs');
  if(row.type==='error')fail('Native review reported an execution error');
  if(!['text','reasoning','step_start','step_finish','tool_use'].includes(row.type))fail('Unsupported native output event');
  if(row.type==='text'){
   const part=row.part;if(!part||part.sessionID!==sessionRef||typeof part.messageID!=='string'||typeof part.text!=='string')fail('Native text lacks exact message binding');
   if(!messages.has(part.messageID)&&messages.size>=256)fail('Native message limit');messages.set(part.messageID,(messages.get(part.messageID)??'')+part.text);
  }
  if(row.type==='step_finish'){
   if(row.part?.sessionID!==sessionRef||typeof row.part?.messageID!=='string')fail('Native terminal step lacks exact message binding');
   terminal=row.part;
  }
 }
 if(!terminal||!['stop','end-turn','end_turn'].includes(terminal.reason)||!messages.has(terminal.messageID))fail('Native final response is unavailable or incomplete');
 const raw=messages.get(terminal.messageID),verdict=parseVerdict(raw);
 if(!verdict.ok)fail('Native final result lacks an unambiguous Reviewer verdict');
 return Object.freeze({verdict:verdict.verdict,raw,reason:verdict.reason,feedback:verdict.feedback??null});
}
export function createGuardianModelReviewerSource({contracts,readCompleted,readModelObservation,readObligation}={}){
 if(!contracts||typeof readCompleted!=='function'||typeof readModelObservation!=='function'||typeof readObligation!=='function')fail('Protected physical, provider and obligation readers required');
 const same=(a,b)=>contracts.canonicalJson(a)===contracts.canonicalJson(b);
 async function observed(context,request,plan,options){
  if(!['review','aggregate'].includes(plan.method)||!plan.review)fail('Exact protected model review plan required');
  const value=await readCompleted(context,request,plan,options);options.signal.throwIfAborted();const launch=value.launch;
  if(!launch||!(value.launch_bytes instanceof Uint8Array)||!same(JSON.parse(Buffer.from(value.launch_bytes).toString('utf8')),launch)||launch.exit_code!==0||launch.signal!==null||launch.process?.boot_id!==plan.base.environment.boot_id)fail('Independent reviewer did not complete its exact launch');
  if(value.candidate?.before?.content_ref!==plan.base.environment.worktree_digest||value.candidate?.after?.content_ref!==value.candidate.before.content_ref||value.candidate.before.spec_digest!==value.spec_digest||value.candidate.after.spec_digest!==value.spec_digest||value.candidate.before.launch_id!==launch.launch_id||value.candidate.after.launch_id!==launch.launch_id)fail('Candidate boundary changed');
  for(const role of ['stdout','stderr']){const bytes=value[role],stream=value.output?.[role];if(!(bytes instanceof Uint8Array)||!stream||bytes.length!==stream.retained_bytes||hash(bytes)!==stream.retained_digest||stream.observed_bytes!==stream.retained_bytes||stream.observed_digest!==stream.retained_digest||!stream.complete||!stream.eof_observed||stream.truncated||stream.errors.length)fail('Original complete separate stream bytes unavailable');}
  const parsed=parseNativeReviewOutput(value.stdout,plan.review.reviewer_session_ref);
  const model=await readModelObservation(context,request,plan,options);options.signal.throwIfAborted();
  if(!model||model.state!=='response_complete'||!same(model.model,plan.review.model)||model.reviewer_session_ref!==plan.review.reviewer_session_ref||model.input_boundary_ref!==plan.review.input_boundary_ref||!/^sha256:[a-f0-9]{64}$/.test(model.observation_ref??''))fail('Actual provider route or input boundary is unproven');
  return{value,parsed,model};
 }
 return Object.freeze({
  async readCompletedSource(context,request,plan,options){const {value}=await observed(context,request,plan,options);return{method:plan.method,native_result_bytes:Buffer.from(value.stdout)};},
  async readObservation(context,request,plan,options){const {value,parsed,model}=await observed(context,request,plan,options),obligation=await readObligation(context,request,plan,options);options.signal.throwIfAborted();
   if(!obligation||!['none','pending','unavailable'].includes(obligation.state)||obligation.snapshot_ref!==plan.obligation_snapshot_ref)fail('Current obligation snapshot differs');
   const launch=value.launch;if(!Number.isFinite(launch.duration_ms)||launch.duration_ms<0)fail('Actual launch timing unavailable');
   return{...structuredClone(plan.review),source_operation_ref:request.source_operation_ref,
    candidate:{before:value.candidate.before.content_ref,after:value.candidate.after.content_ref,unchanged:true,observation_ref:hash(contracts.canonicalJson(value.candidate))},
    candidate_observation:structuredClone(value.candidate),
    obligation:structuredClone(obligation),native_result_digest:hash(value.stdout),timing:{started_at:launch.spawned_at,finished_at:launch.finished_at,duration_ms:Math.floor(launch.duration_ms)},execution_state:'completed',verdict:parsed.verdict,stale:false,finding_refs:[],
    artifacts:model.artifacts??[]};
  },
 });
}
