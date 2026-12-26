import {VisualError,checkAbort} from '../core/contracts.js';

/** A bounded evidence review inside one native child; no action planner or scheduler. */
export async function reviewViews(initial,{provider,prepare,read,owner,signal,intent,rubric,maxRounds=4}={}){
 if(!Number.isInteger(maxRounds)||maxRounds<1||maxRounds>4)throw new VisualError('REASONER_BUDGET','Review allows one to four requests');
 const viewed=new Set(),reviewed=new Set(),rounds=[];
 let prepared=initial,review;
 const started=Date.now();
 for(let round=1;round<=maxRounds;round++){
  checkAbort(signal);
  if(180000-(Date.now()-started)<1000){if(!review)throw new VisualError('PROVIDER_TIMEOUT','Review expired before image admission');review.limitations.push('Review deadline reached with unresolved views.');break;}
  for(const image of prepared.images)await read(image.path);
  checkAbort(signal);
  const remaining=180000-(Date.now()-started);
  if(remaining<1000){if(!review)throw new VisualError('PROVIDER_TIMEOUT','Review expired before model admission');review.limitations.push('Review deadline reached before the next model request.');break;}
  review=await provider.review({...prepared,intent,rubric,round,reviewed_evidence_ids:[...reviewed],prior_review:review?{summary:review.summary,findings:review.findings,limitations:review.limitations}:undefined,budget:{timeout_ms:Math.min(90000,remaining)}},{owner,signal});
  for(const image of prepared.images){viewed.add(JSON.stringify([image.evidence_id,image.crop??null]));reviewed.add(image.evidence_id);}
  rounds.push({round,views:prepared.images.map(image=>({evidence_id:image.evidence_id,sha256:image.sha256,artifact:image.artifact,crop:image.crop??null})),requested_views:review.next_views??[]});
  if(review.done!==false&&!review.next_views?.length)break;
  if(!review.next_views?.length){review.limitations.push('Model left the review unresolved without requesting a next view.');break;}
  if(round===maxRounds){review.limitations.push('Review request budget reached; requested views remain unreviewed.');break;}
  const requests=review.next_views.filter(view=>!viewed.has(JSON.stringify([view.evidence_id,view.bbox??null])));
  if(!requests.length){review.limitations.push('Repeated view requests stopped; no additional pixels were reviewed.');break;}
  prepared=await prepare(requests);
 }
 const pending=review.next_views??[];
 return {...review,reviewed_evidence_ids:[...reviewed],coverage:{rounds:rounds.length,reviewed_evidence:reviewed.size,captured_images:initial.total_image_evidence??initial.available_evidence?.length??initial.images.length,catalogue_omitted:initial.catalogue_omitted??0,unresolved:review.done===false||pending.length>0,round_log:rounds}};
}
