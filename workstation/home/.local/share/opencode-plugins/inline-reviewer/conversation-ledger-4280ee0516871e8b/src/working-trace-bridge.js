// Read-only current-conversation ledger bridge. No Store init, migration,
// directory enumeration, transcript hydration or fallback to stale legacy
// state once the conversation has a vNext ledger.
import { DatabaseSync } from 'node:sqlite';
import { createHash } from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
const hash=value=>createHash('sha256').update(value).digest('hex');
const clip=(v,n=240)=>String(v??'').slice(0,n);
const shortRef=ref=>typeof ref==='string'&&/^evidence_[a-f0-9]{64}$/.test(ref)?`evidence:${ref.slice(9,21)}`:ref;
/** Whether this worker has a conversation ledger, the store Trace's working-ledger tools read. */
export async function hasWorkingLedger({root,directory,workerSessionID}){
  try{await fs.access(path.join(root,'working-v1',hash(await fs.realpath(directory)),hash(workerSessionID),'ledger.sqlite'));return true;}
  catch{return false;}
}
export async function collectWorkingTrace({root,real,workerSessionID,maxNotes=8}){
  const dir=path.join(root,'working-v1',hash(real),hash(workerSessionID)),file=path.join(dir,'ledger.sqlite');
  try{await fs.access(file);}catch(e){if(e.code==='ENOENT')return null;return {available:false,reason:'Working ledger inaccessible'};}
  let db,cold;
  try{
    db=new DatabaseSync(file,{readOnly:true});db.exec('PRAGMA query_only=ON; PRAGMA busy_timeout=50;');
    const state=JSON.parse(db.prepare('SELECT json FROM ledger WHERE id=1').get().json);
    if(state.conversation_id!==workerSessionID)throw new Error('Working ledger conversation mismatch');
    const decisions=db.prepare("SELECT json FROM receipts WHERE category='decision' ORDER BY seq DESC LIMIT ?")
      .all(Math.max(0,Math.min(24,maxNotes))).map(x=>JSON.parse(x.json));
    const notes=[...state.blockers.map(text=>({ref:null,kind:'unresolved',text:clip(text),source_refs:[]})),
      ...decisions.map(r=>({ref:r.ref,kind:'decision',text:clip(r.result_summary),at:Date.parse(r.completed_at),source_refs:r.evidence_refs?.map(x=>shortRef(x.ref))??[]}))].slice(0,maxNotes);
    const coverageGaps=['Task state and notes are operational assertions, not independent verification. Use trace_find(ref=...) for exact source; it reads the bound worker\'s ledger.'];
    const reviewRefs=[];
    // Failed review calls are categorized as failures by the working view;
    // they still belong in the review identity audit and must not disappear.
    for(const {json} of db.prepare("SELECT json FROM receipts WHERE kind='review' ORDER BY seq DESC LIMIT 16").all()){
      const receipt=JSON.parse(json),candidate={ref:receipt.ref,at:Date.parse(receipt.completed_at),status:receipt.observation?.host_status};
      try{
        const ref=receipt.review_identity?.ref;
        if(!/^evidence_[a-f0-9]{64}$/.test(ref??''))throw new Error('review identity evidence missing');
        const item=JSON.parse(db.prepare('SELECT json FROM evidence WHERE ref=?').get(ref)?.json??'null');
        if(!item || item.size>65536)throw new Error('review identity evidence invalid');
        let bytes;
        if(item.storage==='inline_cold'){
          cold??=new DatabaseSync(path.join(dir,'evidence.sqlite'),{readOnly:true});
          cold.exec('PRAGMA query_only=ON; PRAGMA busy_timeout=50;');
          bytes=cold.prepare('SELECT data FROM payloads WHERE hash=?').get(item.sha256)?.data;
        }else bytes=await fs.readFile(path.join(dir,'blobs',item.sha256.slice(0,2),item.sha256));
        if(!bytes || bytes.length!==item.size || hash(bytes)!==item.sha256 || ref!==`evidence_${item.sha256}`)throw new Error('review evidence hash mismatch');
        const identity=JSON.parse(Buffer.from(bytes).toString());
        if(identity.conversation_id!==workerSessionID || identity.call_id!==receipt.tool_call_id ||
          identity.boundary?.workerSessionID!==workerSessionID || typeof identity.reviewID!=='string' ||
          (identity.boundary.reviewID && identity.boundary.reviewID!==identity.reviewID))throw new Error('review boundary mismatch');
        reviewRefs.push({...candidate,identityVerified:true,reviewID:identity.reviewID,callID:identity.call_id,workerSessionID,
          executionState:identity.executionState??null,verdict:identity.verdict??null,payloadRef:ref,
          identitySource:'conversation-local receipt and hash-verified structured review boundary; not task-success authority'});
      }catch(e){reviewRefs.push({...candidate,identityVerified:false,identityGap:e.message});coverageGaps.push(`review ${candidate.ref}: ${e.message}`);}
    }
    const pending=db.prepare("SELECT count(*) AS n FROM calls WHERE state='pending'").get().n;
    if(pending)coverageGaps.push(`${pending} uncertain transactions require reconciliation; no automatic side-effect replay`);
    return {available:true,workspaceID:hash(real),workerSessionID,coverageGaps,projectionScope:'conversation-local working ledger; bounded explicit claims and receipts',
      notesAvailable:true,noteWindowLimit:maxNotes,compact:null,intentCandidates:[],intent:{ref:null,summary:clip(state.objective,300),status:state.progress_state,
        at:Date.parse(state.updated_at),paths:[],resources:[],related_refs:[]},intentConflicts:null,unresolvedCount:state.blockers.length+state.unresolved_questions.length,
      notes,noteTotal:decisions.length+state.blockers.length,supersededCount:0,projectionSnapshotsOmitted:0,notesOmitted:Math.max(0,decisions.length+state.blockers.length-notes.length),
      reviewRefs,latestReviewRef:reviewRefs[0]??null};
  }catch(e){return {available:false,reason:`Working trace unavailable: ${e.code??e.message}; stale legacy projection not substituted`};}
  finally{cold?.close();db?.close();}
}
