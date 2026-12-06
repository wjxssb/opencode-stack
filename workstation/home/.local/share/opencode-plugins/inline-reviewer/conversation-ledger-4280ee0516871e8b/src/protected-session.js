// Host-only continuity over the original ReviewerSession mapping and protocol.
// The caller must own one protected task scope; this facade grants no authority.
import {constants,openSync,closeSync,fstatSync,fsyncSync,readSync,writeFileSync,renameSync,unlinkSync,statSync} from 'node:fs';
import {isAbsolute,normalize} from 'node:path';
import {randomUUID,createHash} from 'node:crypto';
import {ReviewerSession} from './session-memory.js';
import {sessionMappingText} from './host-session.js';
import {buildReviewPrompt} from './reviewer.js';
import {buildContextPack} from './context-pack.js';
import {parseNativeReviewOutput} from './guardian-model-source.js';
const owners=new Set();
const hash=bytes=>`sha256:${createHash('sha256').update(bytes).digest('hex')}`;
const fail=code=>{throw Error(code);};
const clone=value=>JSON.parse(JSON.stringify(value));
function pin(root){
 if(typeof root!=='string'||!isAbsolute(root)||normalize(root)!==root||root.includes('\0'))fail('REVIEWER_STATE_ROOT');
 let fd=openSync('/',constants.O_RDONLY|constants.O_DIRECTORY|constants.O_NOFOLLOW);
 try{for(const part of root.split('/').filter(Boolean)){const next=openSync(`/proc/self/fd/${fd}/${part}`,constants.O_RDONLY|constants.O_DIRECTORY|constants.O_NOFOLLOW);fsyncSync(fd);closeSync(fd);fd=next;}
  const stat=fstatSync(fd);if(stat.uid!==process.getuid()||stat.mode&0o077)fail('REVIEWER_STATE_PRIVATE');fsyncSync(fd);return{fd,stat};
 }catch(error){closeSync(fd);throw error;}
}
export function openProtectedReviewerSession({root,workerSessionID,reviewerSessionID,reviewerModel,reviewerAgent,directory='/work',maxBytes=1024*1024,maxRounds=1000}={}){
 if(!/^ses_[A-Za-z0-9_-]{1,124}$/.test(workerSessionID??'')||!/^ses_[A-Za-z0-9_-]{1,124}$/.test(reviewerSessionID??'')||typeof reviewerModel!=='string'||!reviewerModel||typeof reviewerAgent!=='string'||!reviewerAgent||!Number.isSafeInteger(maxBytes)||maxBytes<1024||maxBytes>4*1024*1024||!Number.isSafeInteger(maxRounds)||maxRounds<1||maxRounds>1000)fail('REVIEWER_STATE_OPTIONS');
 const pinned=pin(root),owner=`${pinned.stat.dev}:${pinned.stat.ino}/${workerSessionID}`;
 if(owners.has(owner)){closeSync(pinned.fd);fail('REVIEWER_STATE_ALREADY_OWNED');}owners.add(owner);
 let closed=false,currentDigest=null,busy=false;
 const mutate=async action=>{if(closed)fail('REVIEWER_STATE_CLOSED');if(busy)fail('REVIEWER_STATE_BUSY');busy=true;try{return await action();}finally{busy=false;}};
 const path=name=>`/proc/self/fd/${pinned.fd}/${name}`,leaf=workerSessionID+'.json';
 const check=()=>{if(closed)fail('REVIEWER_STATE_CLOSED');const actual=statSync(root);if(actual.dev!==pinned.stat.dev||actual.ino!==pinned.stat.ino||actual.uid!==process.getuid()||actual.mode&0o077)fail('REVIEWER_STATE_ROOT_CHANGED');};
 function bytes(){check();let fd;try{fd=openSync(path(leaf),constants.O_RDONLY|constants.O_NOFOLLOW|constants.O_NONBLOCK);}catch(error){if(error.code==='ENOENT')return null;throw error;}
  try{const before=fstatSync(fd);if(!before.isFile()||before.nlink!==1||before.uid!==process.getuid()||before.mode&0o077||before.size>maxBytes)fail('REVIEWER_STATE_UNAVAILABLE');const out=Buffer.alloc(before.size+1);let offset=0,n;while(offset<out.length&&(n=readSync(fd,out,offset,out.length-offset,offset))>0)offset+=n;const after=fstatSync(fd);if(offset!==before.size||['dev','ino','size','mtimeMs','ctimeMs','mode','nlink'].some(k=>before[k]!==after[k]))fail('REVIEWER_STATE_CHANGED');return out.subarray(0,offset);
  }finally{closeSync(fd);}}
 const read=()=>{const raw=bytes();if(!raw)return null;const row=JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(raw));if(row.workerSessionID!==workerSessionID||!Array.isArray(row.rounds)||!Array.isArray(row.attempts)||row.rounds.length>maxRounds||row.attempts.length>maxRounds*3||!Number.isSafeInteger(row.currentRound)||row.currentRound<0||row.currentRound>maxRounds||typeof row.reviewerSessionID!=='string')fail('REVIEWER_STATE_RECORD');return{raw,row};};
 const persist=async session=>{check();const prior=bytes();if((prior?hash(prior):null)!==currentDigest)fail('REVIEWER_STATE_CONCURRENT_CHANGE');const raw=Buffer.from(sessionMappingText(workerSessionID,session));if(raw.length>maxBytes||session.rounds.length>maxRounds||session.attempts.length>maxRounds*3)fail('REVIEWER_STATE_CAPACITY');const temp='.'+workerSessionID+'.'+randomUUID()+'.tmp';let file;
  try{file=openSync(path(temp),constants.O_WRONLY|constants.O_CREAT|constants.O_EXCL|constants.O_NOFOLLOW,0o600);writeFileSync(file,raw);fsyncSync(file);closeSync(file);file=undefined;check();renameSync(path(temp),path(leaf));fsyncSync(pinned.fd);currentDigest=hash(raw);return path(leaf);}finally{if(file!==undefined)closeSync(file);try{unlinkSync(path(temp));}catch(error){if(error.code!=='ENOENT')throw error;}}};
 let session;
 try{const existing=read();currentDigest=existing?hash(existing.raw):null;session=new ReviewerSession({...existing?.row,workerSessionID,reviewerSessionID:existing?.row.reviewerSessionID??reviewerSessionID,reviewerModel:existing?.row.model??reviewerModel,reviewerAgent:existing?.row.agent??reviewerAgent,directory:existing?.row.directory??directory,persistMapping:persist});}
 catch(error){owners.delete(owner);closeSync(pinned.fd);throw error;}
 const snapshot=()=>{check();const raw=bytes();if((raw?hash(raw):null)!==currentDigest)fail('REVIEWER_STATE_CONCURRENT_CHANGE');return{bytes:raw??Buffer.from(sessionMappingText(workerSessionID,session,0)),state:clone(JSON.parse(sessionMappingText(workerSessionID,session,0)))};};
 const render=({reviewID,round,focus,handoff,workerContext='',reviewer_session_ref=reviewerSessionID,context={}},snapshotTime)=>{
  if(typeof focus!=='string'||typeof handoff!=='string'||typeof workerContext!=='string'||Buffer.byteLength(focus)+Buffer.byteLength(handoff)+Buffer.byteLength(workerContext)>1024*1024)fail('REVIEWER_PROMPT_INPUT_LIMIT');
  const pack=buildContextPack({...clone(context),round,reviewID,focus,workerHandoff:handoff,previousReview:session.getLastReview(),snapshotTime,sessionID:workerSessionID,reviewerSessionID:reviewer_session_ref});
  return buildReviewPrompt({focus,sessionID:workerSessionID,workerContext,handoff,contextPack:pack});
 };
 return Object.freeze({read:snapshot,
  preview(input){check();if(busy)fail('REVIEWER_STATE_BUSY');snapshot();const pending=session.reviewObligation,time=pending?.reviewID===input.reviewID&&pending?.round===input.round?pending.startedAt:new Date().toISOString(),prompt=render(input,time);return{prompt,bytes:Buffer.byteLength(prompt)};},
  async prepare({reviewID,round,focus,handoff,workerContext='',candidate_digest,input_boundary,reviewer_session_ref=reviewerSessionID,model=reviewerModel,context={}}){
   return mutate(async()=>{
   check();if(typeof reviewID!=='string'||!reviewID||reviewID.length>512||!Number.isSafeInteger(round)||round<1||round>maxRounds||!/^sha256:[a-f0-9]{64}$/.test(candidate_digest)||!/^ses_[A-Za-z0-9_-]{1,124}$/.test(reviewer_session_ref)||typeof input_boundary!=='object'||input_boundary===null)fail('REVIEWER_ROUND_INVALID');
   const boundary={...clone(input_boundary),reviewID,round,candidate_digest},pending=session.reviewObligation;
   const exact=pending?.reviewID===reviewID&&pending?.round===round&&pending?.checkpointFingerprint===candidate_digest&&JSON.stringify(pending?.inputBoundary)===JSON.stringify(boundary);
   if(!exact&&round<=session.currentRound)fail('REVIEWER_ROUND_CONFLICT');
   if(exact&&session.reviewerSessionID!==reviewer_session_ref)fail('REVIEWER_PHYSICAL_SESSION_CHANGED');
   const before=snapshot();
   if(Buffer.byteLength(render({reviewID,round,focus,handoff,workerContext,reviewer_session_ref,context},exact?pending.startedAt:new Date().toISOString()))>65536)fail('REVIEWER_PROMPT_LIMIT');
   if(!exact){if(session.reviewerSessionID!==reviewer_session_ref){session.recordHostRotation({from:session.reviewerSessionID,to:reviewer_session_ref,reason:'protected-readonly-candidate',outcome:'prepared',reviewID,round,model,at:new Date().toISOString()});session.hostGeneration++;session.reviewerSessionID=reviewer_session_ref;}session.reviewerModel=model;
    await session.beginReview({reviewID,round,focus,checkpointFingerprint:candidate_digest,gitHead:null,model,inputBoundary:boundary});}
   const prompt=render({reviewID,round,focus,handoff,workerContext,reviewer_session_ref:session.reviewerSessionID,context},session.reviewObligation.startedAt);
   if(Buffer.byteLength(prompt)>65536)fail('REVIEWER_PROMPT_LIMIT');
   return{prompt,before,pending:snapshot(),replay:exact};
   });
  },
  async settle({reviewID,round,native_result_bytes,reviewer_session_ref,candidate_digest,stale=false}){
   return mutate(async()=>{
   check();const pending=session.reviewObligation,prior=session.rounds.find(row=>row.reviewID===reviewID&&row.round===round);
   const parsed=parseNativeReviewOutput(native_result_bytes,reviewer_session_ref),native_ref=hash(native_result_bytes);
   if(prior){
    if(prior.boundary?.native_result_ref!==native_ref||prior.boundary?.candidate_digest!==candidate_digest||prior.boundary?.reviewer_session_ref!==reviewer_session_ref||prior.stale!==(stale===true))fail('REVIEWER_RESULT_CONFLICT');
    // The original protocol persists the round before the attempt and obligation.
    // Complete an interrupted exact settlement without appending a second round
    // or clearing a newer obligation.
    if(pending?.reviewID===reviewID&&pending?.round===round){
     if(pending.checkpointFingerprint!==candidate_digest||session.reviewerSessionID!==reviewer_session_ref)fail('REVIEWER_RESULT_SCOPE');
     const result={reviewID,round,...parsed,boundary:prior.boundary,model:prior.model,executionState:'completed',stale:prior.stale};
     if(!session.attempts.some(row=>row.reviewID===reviewID&&row.boundary?.round===round&&row.boundary?.native_result_ref===native_ref))session.recordAttempt(result);
     await session.settleReview(result);await session.persist();
    }
    return{parsed,snapshot:snapshot(),replay:true};
   }
   if(!pending||pending.reviewID!==reviewID||pending.round!==round||pending.checkpointFingerprint!==candidate_digest||session.reviewerSessionID!==reviewer_session_ref)fail('REVIEWER_RESULT_SCOPE');
   const boundary={...pending.inputBoundary,reviewID,round,candidate_digest,reviewer_session_ref,native_result_ref:native_ref};
   const result={reviewID,round,...parsed,boundary,model:session.reviewerModel,executionState:'completed',stale:stale===true};
   session.recordRound(result);session.recordAttempt(result);await session.settleReview(result);await session.persist();return{parsed,snapshot:snapshot(),replay:false};
   });
  },
  close(){if(busy)fail('REVIEWER_STATE_BUSY');if(!closed){closed=true;owners.delete(owner);closeSync(pinned.fd);}}
 });
}
