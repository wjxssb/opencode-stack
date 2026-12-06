import { resolveSource,verifySource } from './sources/resolver.js';
import { Store } from './core/store.js';
import { createJob, transition, jobStatus } from './core/jobs.js';
import { VisualError, assertOwner, checkAbort } from './core/contracts.js';

export const DEFAULT_FEATURES=Object.freeze({browser:false,temporal:false,replay:false,judge:false,reasoner:false,media:false,pdf:false,pptx:false,desktop:false});
export function enabledFeatures(input={}){return Object.fromEntries(Object.keys(DEFAULT_FEATURES).map(k=>[k,input[k]===true]));}
function requireFeature(features,key){if(!features[key])throw new VisualError('FEATURE_DISABLED',`Feature ${key} is disabled`);}
export function summary(t){
  const metrics={...t.metrics};if(metrics.temporal){const {transitions,...bounded}=metrics.temporal;metrics.temporal={...bounded,transition_pairs:transitions?.length??0};}
  return {timeline_id:t.id,source:t.source,...(t.document?{document:{structure:t.document.structure,capabilities:t.document.capabilities,total_pages:t.document.total_pages,total_slides:t.document.total_slides}}:{}),start_time:t.start_time,end_time:t.end_time,frames:t.frames.length,events:t.events.length,snapshots:t.snapshots.length,keyframes:t.keyframes.slice(0,8),motion_segments:t.motion_segments.slice(0,8),findings:t.findings.slice(0,8),evidence:t.evidence.slice(0,8),warnings:t.warnings,metrics,expires_at:t.expires_at,pinned:t.pinned};
}
function projection(value,limit=4500){
  let omitted=false;
  const visit=(v,depth=0)=>{if(typeof v==='string'){if(v.length>400)omitted=true;return v.slice(0,400);}if(v===null||typeof v==='number'||typeof v==='boolean')return v;if(depth>5){omitted=true;return '[depth limit]';}if(Array.isArray(v)){if(v.length>12)omitted=true;return v.slice(0,12).map(x=>visit(x,depth+1));}if(v&&typeof v==='object'){const entries=Object.entries(v).filter(([,x])=>x!==undefined);if(entries.length>24)omitted=true;return Object.fromEntries(entries.slice(0,24).map(([k,x])=>[k,visit(x,depth+1)]));}return null;};
  const result=visit(value),serialized=JSON.stringify(result);return serialized.length<=limit?{value:result,omitted}:{value:{bounded_text:serialized.slice(0,limit-100)},omitted:true};
}
export async function run(request,{signal,progress,store:provided}={}){
  assertOwner(request.owner);checkAbort(signal);
  const features=enabledFeatures(request.features);
  const operation=request.operation,input=request.input??{};
  const store=provided??await new Store(request.root,{...request.budget,owner:request.owner}).init();
  if(!store.owner)store.owner=request.owner;
  if(operation==='inspect'&&(input.source||input.path||input.url))return run({...request,operation:'observe'},{signal,progress,store});
  if(operation==='inspect'){
    if(input.recent===true)return store.references(request.owner,{limit:input.limit??8,offset:input.offset??0});
    if(input.job_id){
      const job=await store.getJob(input.job_id,request.owner);if(!job.result?.artifact)throw new VisualError('NO_COMPARISON','Job has no comparison artifact');
      const result=JSON.parse(await store.readArtifact(job.result.artifact));
      if(!input.section)return {job_id:job.id,...job.result,issue_counts:{before:result.issue_delta.before_count,after:result.issue_delta.after_count},alignment:result.alignment};
      const rows=['introduced','resolved','persisting'].includes(input.section)?result.issue_delta[input.section]:result[input.section];
      if(!Array.isArray(rows))throw new VisualError('INVALID_SECTION','Comparison section must be an array');
      const offset=input.offset??0,limit=input.limit??5;if(!Number.isInteger(offset)||offset<0||!Number.isInteger(limit)||limit<1||limit>10)throw new VisualError('INVALID_PAGE','offset >= 0 and limit 1..10 required');
      return {job_id:job.id,comparison_id:result.id,section:input.section,total:rows.length,offset,next_offset:offset+limit<rows.length?offset+limit:null,items:rows.slice(offset,offset+limit)};
    }
    const t=await store.getTimeline(input.timeline_id,request.owner);
    if(!input.section)return summary(t);
    const offset=input.offset??0,limit=input.limit??5;
    if(!Number.isInteger(offset)||offset<0||!Number.isInteger(limit)||limit<1||limit>10)throw new VisualError('INVALID_PAGE','offset >= 0 and limit 1..10 required');
    let rows;
    if(input.section==='structure'&&t.document?.structure){
      const structure=JSON.parse(await store.readArtifact(t.document.structure));rows=Array.isArray(structure)?structure:structure.pages??structure.slides??Object.entries(structure).map(([key,value])=>({key,value}));
    }else if(input.section==='grounding'){const n=input.snapshot??t.snapshots.length-1;rows=t.snapshots[n]?.grounded_elements??t.grounded_elements??(t.snapshots[n]?.elements??[]).filter(e=>e.evidence_ref);}
    else if(input.section==='accessibility'){
      const n=input.snapshot??t.snapshots.length-1;if(!Number.isInteger(n)||n<0||n>=t.snapshots.length)throw new VisualError('INVALID_SNAPSHOT','Snapshot index out of range');rows=Array.isArray(t.snapshots[n].accessibility)?t.snapshots[n].accessibility:String(t.snapshots[n].accessibility??'').split('\n');
    }else if(input.section==='transitions')rows=t.metrics.temporal?.transitions??[];
    else if(input.section==='elements'||input.section==='animations'){
      const n=input.snapshot??t.snapshots.length-1;if(!Number.isInteger(n)||n<0||n>=t.snapshots.length)throw new VisualError('INVALID_SNAPSHOT','Snapshot index out of range');rows=t.snapshots[n][input.section]??[];
    }else if(['events','frames','findings','evidence','actions','keyframes','motion_segments'].includes(input.section))rows=t[input.section];
    else throw new VisualError('INVALID_SECTION','Unsupported inspection section');
    const page=rows.slice(offset,offset+limit).map(row=>projection(row,Math.floor(14000/limit)));return {timeline_id:t.id,section:input.section,total:rows.length,offset,next_offset:offset+limit<rows.length?offset+limit:null,items:page.map(x=>x.value),items_truncated:page.some(x=>x.omitted)};
  }
  if(operation==='health')return store.health(request.owner);
  if(operation==='repair')return store.repairLock();
  if(operation==='gc')return store.gc();
  if(operation==='bind')return store.bind(input.job_id,request.owner,input.shell_id);
  if(operation==='binding')return store.binding(input.job_id,request.owner,input.shell_id);
  if(operation==='job')return jobStatus(store,input.job_id,request.owner);
  if(operation==='pin'){await store.pin(input.timeline_id,request.owner,input.pinned!==false);return {timeline_id:input.timeline_id,pinned:input.pinned!==false};}
  if(operation==='evidence'){
    const t=await store.getTimeline(input.timeline_id,request.owner);
    const evidence=await store.evidence(input.timeline_id,input.evidence_id,request.owner);
    const result={timeline_id:t.id,evidence};
    if(input.include_image===true){
      requireFeature(features,'reasoner');
      if(!evidence.artifact)throw new VisualError('NO_FRAME','This evidence has no frame');
      if(!evidence.artifact.mime?.startsWith('image/'))throw new VisualError('NOT_IMAGE_EVIDENCE','Select a decoded image evidence item; clips/documents cannot be delivered as JPEG');
      const {curateImage}=await import('./analysis/index.js');
      const curated=await curateImage(evidence.artifact,{store,signal,bbox:input.bbox,format:input.format??'jpeg'});
      Object.assign(t.evidence.find(e=>e.id===evidence.id),{preview:curated.artifact,preview_info:{crop:curated.crop??null,width:curated.width,height:curated.height}});
      await store.saveTimeline(t);
      result.image={path:store.artifactPath(curated.artifact),...curated,view_binding:{timeline_id:t.id,evidence_id:evidence.id,source_sha256:evidence.source_sha256??t.source.sha256,source_artifact_sha256:evidence.artifact.sha256,view_sha256:curated.artifact.sha256,coordinate_space:'artifact-image-pixels',crop:curated.crop??null,original_width:curated.original_width,original_height:curated.original_height,width:curated.width,height:curated.height,...(evidence.source_frame_index!==undefined?{source_frame_index:evidence.source_frame_index}:{}),...(evidence.source_pts_ms!==undefined?{source_pts_ms:evidence.source_pts_ms}:{}),status:'PREPARED_FOR_NATIVE_READ'}};
    }
    return result;
  }
  if(operation==='review_prepare'){
    requireFeature(features,'reasoner');const t=await store.getTimeline(input.timeline_id,request.owner);
    const candidates=[...new Map(t.evidence.filter(e=>e.artifact?.mime?.startsWith('image/')).map(e=>[e.artifact.id,e])).values()].sort((a,b)=>(a.t_ms??0)-(b.t_ms??0));
    const selected=candidates.length<=3?candidates:[candidates[0],candidates[Math.floor((candidates.length-1)/2)],candidates.at(-1)];
    const views=input.views??(input.evidence_ids??selected.map(e=>e.id)).map(evidence_id=>({evidence_id}));
    const ids=views.map(view=>view.evidence_id);
    if(!Array.isArray(ids)||!ids.length||ids.length>3)throw new VisualError('REASONER_BUDGET','Select 1..3 frame evidence IDs');
    const images=[],selected_evidence=[];const {curateImage}=await import('./analysis/index.js');
    for(const view of views){const e=await store.evidence(t.id,view.evidence_id,request.owner);if(!e.artifact?.mime?.startsWith('image/'))throw new VisualError('NO_FRAME','Selected review evidence is not an image');const curated=await curateImage(e.artifact,{store,signal,bbox:view.bbox,format:'png'});t.evidence.find(x=>x.id===e.id).preview=curated.artifact;images.push({path:store.artifactPath(curated.artifact),bytes:curated.artifact.bytes,evidence_id:e.id,sha256:curated.artifact.sha256,artifact:curated.artifact,mime:curated.mime,crop:curated.crop??null});selected_evidence.push({id:e.id,t_ms:e.t_ms,original_width:curated.original_width,original_height:curated.original_height,display_width:curated.width,display_height:curated.height,crop:curated.crop??null,...(e.page!==undefined?{page:e.page}:{}),...(e.slide!==undefined?{slide:e.slide}:{}),...(e.bbox?{bbox:e.bbox}:{})});}
    const sampledSnapshots=selected_evidence.map(e=>(e.page!==undefined||e.slide!==undefined?t.snapshots.filter(s=>(e.page===undefined||s.page===e.page)&&(e.slide===undefined||s.slide===e.slide)):t.snapshots).reduce((nearest,s)=>!nearest||Math.abs(s.t_ms-e.t_ms)<Math.abs(nearest.t_ms-e.t_ms)?s:nearest,null)).filter(Boolean);
    const structure=projection(sampledSnapshots,4000),metrics=projection(t.metrics,3000),findings=projection(t.findings.slice(0,6),3500),source=projection(t.source,1800),warnings=projection(t.warnings,1200);
    const catalogue=[...new Map([...selected_evidence,...candidates].map(e=>[e.id,e])).values()];
    const available_evidence=catalogue.slice(0,96).map(e=>({id:e.id,t_ms:e.t_ms,...(e.page!==undefined?{page:e.page}:{}),...(e.slide!==undefined?{slide:e.slide}:{}),...(e.source_frame_index!==undefined?{frame:e.source_frame_index}:{})}));
    await store.saveTimeline(t);return {timeline_id:t.id,timeline:{id:t.id,source:source.value,metrics:metrics.value,warnings:warnings.value,structured_metadata:structure.value,metadata_omitted:[structure,metrics,findings,source,warnings].some(x=>x.omitted),review_coverage:{selected_images:images.length,captured_frames:t.frames.length,partial:images.length<t.frames.length,unobserved_intervals:'NOT_ASSESSED'}},selected_evidence,images,available_evidence,total_image_evidence:candidates.length,catalogue_omitted:Math.max(0,catalogue.length-available_evidence.length),current_findings:findings.value};
  }
  if(operation==='review_commit'){
    requireFeature(features,'reasoner');const t=await store.getTimeline(input.timeline_id,request.owner);const {validateReview}=await import('./reasoners/native-session.js');
    const review=validateReview(input.review,new Set(t.evidence.map(e=>e.id)));const {id}=await import('./core/contracts.js');
    const findings=review.findings.map(f=>({...f,id:id('vf'),scope:'capture',issue_key:JSON.stringify([f.category,'capture',f.description.slice(0,120)])}));
    t.findings=[...t.findings.filter(f=>f.assessment!=='model_visual_judgment'),...findings];t.metrics.visual_review={summary:review.summary,limitations:review.limitations,provider:input.review.provider,coverage:input.review.coverage,reviewed_evidence_ids:input.review.reviewed_evidence_ids,reviewed_at:new Date().toISOString()};
    await store.saveTimeline(t);return {timeline_id:t.id,findings,review:t.metrics.visual_review};
  }
  if(!['observe','replay','compare'].includes(operation))throw new VisualError('UNKNOWN_OPERATION','Unsupported visual operation');
  if(operation==='compare')requireFeature(features,'temporal');
  if(operation==='replay'||input.scenario?.length)requireFeature(features,'replay');
  const timeout=Math.min(60000,Math.max(1000,input.timeout_ms??30000));
  if(!Number.isFinite(timeout))throw new VisualError('INVALID_TIMEOUT','timeout_ms must be finite');
  const timeoutController=new AbortController();const timer=setTimeout(()=>timeoutController.abort(),timeout);
  const combined=signal?AbortSignal.any([signal,timeoutController.signal]):timeoutController.signal;
  let job;
  try{
    job=await createJob(store,request.owner,operation,request.job_id);await transition(store,job,'starting');checkAbort(combined);
    if(operation==='compare'){
      await transition(store,job,'verifying');
      const before=await store.getTimeline(input.before_id,request.owner),after=await store.getTimeline(input.after_id,request.owner);
      const {compareTimelines}=await import('./analysis/index.js');const result=await compareTimelines(before,after,{store,signal:combined,judge:features.judge});
      checkAbort(combined);
      for(const timeline of [before,after]){
        timeline.evidence=[...new Map([...timeline.evidence,...result.evidence.filter(e=>e.timeline_id===timeline.id)].map(e=>[e.id,e])).values()];
        await store.saveTimeline(timeline);
      }
      const artifact=await store.putArtifact(Buffer.from(JSON.stringify(result)),'application/json');
      await transition(store,job,'completed',{result:{id:result.id,before_id:before.id,after_id:after.id,classification:result.classification,assessment:result.assessment,artifact}});return {job_id:job.id,...result};
    }
    await transition(store,job,operation==='replay'?'replaying':'capturing');
    const source=await resolveSource(input,{signal:combined});
    if(source.path)await store.assertExternalSourcePath(source.path);
    const feature=source.kind==='browser'?'browser':['image','gif','apng','video'].includes(source.kind)?'media':source.kind;
    requireFeature(features,feature);
    if(feature!=='media' && ['frame_indices','frame_range','timestamps_ms','time_range'].some(k=>input[k]!==undefined))throw new VisualError('SOURCE_SELECTION_UNSUPPORTED','Frame/time selectors apply only to image/GIF/video sources');
    if(source.kind==='browser' && input.regions?.length)throw new VisualError('SOURCE_SELECTION_UNSUPPORTED','Browser URL captures are isolated observations. Use the existing Playwright tab screenshot, then inspect its original image regions');
    const args={...input,source,...(source.url?{url:source.url}:{}),timeout_ms:timeout},context={store,owner:request.owner,signal:combined,progress,...(request.desktopProxy?{desktopProxy:request.desktopProxy,desktopProxyBinding:request.desktopProxyBinding}:{})};
    let timeline;
    if(source.kind==='browser')timeline=await (await import('./browser/index.js')).captureBrowser(args,context);
    else if(feature==='media')timeline=await (await import('./adapters/media/index.js')).captureMedia(args,context);
    else if(['pdf','pptx'].includes(source.kind))timeline=await (await import('./adapters/documents/index.js')).captureDocument(args,context);
    else if(source.kind==='desktop')timeline=await (await import('./adapters/desktop/index.js')).captureDesktop(args,context);
    else throw new VisualError('UNSUPPORTED_SOURCE','No adapter for resolved source kind');
    await verifySource(source,combined);
    timeline.source={...timeline.source,...source};
    checkAbort(combined);await transition(store,job,'analyzing');
    if(features.temporal||features.judge){
      const {analyzeTimeline}=await import('./analysis/index.js');const adapterFindings=[...timeline.findings],keyframes=[...timeline.keyframes],segments=[...timeline.motion_segments];
      const temporalFrames=timeline.frames.filter(f=>f.capture_mode!=='document-render');
      const analysis={...timeline,frames:temporalFrames.length?temporalFrames:timeline.frames};
      await analyzeTimeline(analysis,{store,signal:combined,temporal:features.temporal&&timeline.metrics.static_pages!==true&&temporalFrames.length>0&&(timeline.metrics.media?.coverage?.requested?.regions?.length??0)<=1,judge:features.judge});
      timeline.metrics=analysis.metrics;timeline.evidence=analysis.evidence;timeline.findings=[...adapterFindings,...analysis.findings];
      timeline.keyframes=keyframes.length?keyframes:analysis.keyframes;timeline.motion_segments=segments.length?segments:analysis.motion_segments;
    }
    checkAbort(combined);
    if(!timeline.evidence.length&&timeline.frames.length){
      const {id}=await import('./core/contracts.js');const f=timeline.frames.at(-1);
      timeline.evidence.push({id:id('ve'),timeline_id:timeline.id,t_ms:f.t_ms,frame_id:f.id,artifact:f.artifact,confidence:1});
    }
    if(source.kind==='browser'){
      const {makeLedger,stableId}=await import('./analysis/evidence.js');const ledger=makeLedger(timeline);let grounded=0;
      for(const snapshot of timeline.snapshots){snapshot.grounded_elements=[];for(const element of snapshot.elements??[]){if(!element.visible||!element.bbox)continue;if(grounded>=128)break;const evidence_ref=ledger.add(snapshot,{bbox:element.bbox});snapshot.grounded_elements.push({id:stableId('vg',timeline.id,snapshot.t_ms,element.selector),bbox:element.bbox,role:element.role??element.tag??'element',label:String(element.label??element.text??'').slice(0,200),text:String(element.text??'').slice(0,500),source:'dom',confidence:1,dom_ref:element.selector,evidence_ref,t_ms:snapshot.t_ms});grounded++;}}
      timeline.evidence=ledger.values();if(grounded>=128)timeline.warnings.push({code:'GROUNDING_BUDGET',limit:128,message:'Grounded element projection is bounded; inspect DOM snapshots for additional elements.'});
    }
    timeline.findings=timeline.findings.map(f=>{const e=timeline.evidence.find(e=>e.id===f.evidence?.[0]);return {...f,finding_id:f.id,kind:f.category,evidence_refs:f.evidence,confidence:f.confidence??1,...(f.page!==undefined?{}:e?.page!==undefined?{page:e.page}:{}),...(f.slide!==undefined?{}:e?.slide!==undefined?{slide:e.slide}:{}),...(e?.t_ms!==undefined?{t_ms:e.t_ms}:{}),...(f.bbox?{}:e?.bbox?{bbox:e.bbox}:{})};});
    const saved=await store.saveTimeline(timeline);
    await transition(store,job,'completed',{timeline_id:saved.id});return {job_id:job.id,...summary(saved)};
  }catch(error){
    const e=combined.aborted?new VisualError(signal?.aborted?'CANCELLED':'TIMEOUT',signal?.aborted?'Visual job cancelled':'Visual job exceeded its deadline','recoverable'):error;
    const partial=error.partial_timeline;
    if(partial){
      try{const saved=await store.saveTimeline(partial);e.partial_timeline_id=saved.id;}
      catch(partialError){e.details={...e.details,partial_persistence:{status:'FAILED',code:partialError.code??'STORE_WRITE_FAILED'}};}
    }
    if(job&&!['completed','failed','cancelled','timeout'].includes(job.state)){
      try{await transition(store,job,e.code==='CANCELLED'?'cancelled':e.code==='TIMEOUT'?'timeout':'failed',{...(e.partial_timeline_id?{timeline_id:e.partial_timeline_id,partial:true,replay_allowed:false}:{}),error:e.toJSON?.()??{code:e.code??'INTERNAL',message:String(e.message).slice(0,600)}});}
      catch(persistenceError){e.terminal_persistence={status:'FAILED',code:persistenceError.code??'STORE_WRITE_FAILED',outcome:'UNKNOWN'};}
    }
    if(job)e.job_id=job.id;throw e;
  }finally{clearTimeout(timer);}
}
