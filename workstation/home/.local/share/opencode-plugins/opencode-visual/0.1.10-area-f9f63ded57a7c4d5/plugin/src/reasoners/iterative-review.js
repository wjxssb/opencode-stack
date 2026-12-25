import {VisualError,checkAbort} from '../core/contracts.js';

/**
 * A bounded evidence review inside one native child; no action planner or scheduler. Bounded by rounds (at most four)
 * and images (at most three, within the reviewing model's byte budget, per round), not by a clock: a 180 s review deadline cut working rounds and threw
 * the validated earlier rounds away (2026-10-26).
 */
export async function reviewViews(initial,{provider,prepare,read,owner,signal,intent,rubric,maxRounds=4}={}){
 if(!Number.isInteger(maxRounds)||maxRounds<1||maxRounds>4)throw new VisualError('REASONER_BUDGET','Review allows one to four requests');
 const viewed=new Set(),reviewed=new Set(),rounds=[];
 let prepared=initial,review;
 for(let round=1;round<=maxRounds;round++){
  checkAbort(signal);
  let next;
  try{for(const image of prepared.images)await read(image.path);checkAbort(signal);next=await provider.review({...prepared,intent,rubric,round,reviewed_evidence_ids:[...reviewed],prior_review:review?{summary:review.summary,findings:review.findings,limitations:review.limitations}:undefined},{owner,signal});}
  catch(error){
   // A later round that fails keeps what the earlier rounds validated; a cancel is the caller's and goes back to it.
   if(!review||error?.code==='CANCELLED')throw error;
   review.done=false;
   review.limitations.push(`Round ${round} did not complete (${error?.code??'ERROR'}: ${String(error?.message??error).slice(0,200)}); these findings are from round ${round-1}.`);
   break;
  }
  review=next;
  for(const image of prepared.images){viewed.add(JSON.stringify([image.evidence_id,image.crop??null]));reviewed.add(image.evidence_id);}
  rounds.push({round,views:prepared.images.map(image=>({evidence_id:image.evidence_id,sha256:image.sha256,artifact:image.artifact,crop:image.crop??null,quality:image.quality??null})),requested_views:review.next_views??[]});
  if(review.done!==false&&!review.next_views?.length)break;
  if(!review.next_views?.length){review.limitations.push('Model left the review unresolved without requesting a next view.');break;}
  if(round===maxRounds){review.limitations.push('Review request budget reached; requested views remain unreviewed.');break;}
  const requests=review.next_views.filter(view=>!viewed.has(JSON.stringify([view.evidence_id,view.bbox??null])));
  if(!requests.length){review.limitations.push('Repeated view requests stopped; no additional pixels were reviewed.');break;}
  try{prepared=await prepare(requests);}
  catch(error){
   if(error?.code==='CANCELLED')throw error;
   review.done=false;
   review.limitations.push(`Next source view was not prepared (${error?.code??'ERROR'}); earlier findings remain partial.`);
   review.pending_views=requests;
   if(['SOURCE_DETAIL_BUDGET','SOURCE_PRECISION_UNSUPPORTED'].includes(error?.code))review.detail_recovery=error.details;
   break;
  }
 }
 const pending=review.pending_views??review.next_views??[];
 return {...review,reviewed_evidence_ids:[...reviewed],coverage:{rounds:rounds.length,reviewed_evidence:reviewed.size,captured_images:initial.total_image_evidence??initial.available_evidence?.length??initial.images.length,catalogue_omitted:initial.catalogue_omitted??0,unresolved:review.done!==true||pending.length>0,pixel_scope:'Attached views only; navigation overviews do not prove source detail or unseen pixels.',round_log:rounds}};
}
