import { resolveSource,verifySource } from './sources/resolver.js';
import { Store } from './core/store.js';
import { createJob, transition, jobStatus } from './core/jobs.js';
import { VisualError, assertOwner, checkAbort } from './core/contracts.js';
import { viewLimits, evidenceView, captureView, clampedRequest, MIN_LONG_EDGE } from './view-limits.js';
import { aimedRegion, placed, aimNote, gridOf, gridNote, LOCATOR_NOTE } from './aim.js';
import { videoCoverage, reviewedViews, reviewRecord, sampledNote, DONE_SCOPE, isVideoSource, frameViewOf } from './video-coverage.js';
import { viewOf, imageViews, audioViews } from './views.js';
import {describeError} from './core/errors.js';

export const DEFAULT_FEATURES=Object.freeze({browser:false,temporal:false,replay:false,judge:false,reasoner:false,media:false,pdf:false,pptx:false,desktop:false});
export function enabledFeatures(input={}){return Object.fromEntries(Object.keys(DEFAULT_FEATURES).map(k=>[k,input[k]===true]));}
function requireFeature(features,key){if(!features[key])throw new VisualError('FEATURE_DISABLED',`Feature ${key} is disabled`);}
/** The latest review's numbers, or the capture's: what was captured is not what anyone examined. */
const videoStatement=t=>t.metrics?.visual_review?.video_coverage??videoCoverage(t);
export function summary(t){
  const metrics={...t.metrics};if(metrics.temporal){const {transitions,...bounded}=metrics.temporal;metrics.temporal={...bounded,transition_pairs:transitions?.length??0};}
  return {timeline_id:t.id,...(t.intent?{intent:t.intent}:{}),source:t.source,...(t.document?{document:{structure:t.document.structure,capabilities:t.document.capabilities,total_pages:t.document.total_pages,total_slides:t.document.total_slides}}:{}),start_time:t.start_time,end_time:t.end_time,frames:t.frames.length,events:t.events.length,snapshots:t.snapshots.length,keyframes:t.keyframes.slice(0,8),motion_segments:t.motion_segments.slice(0,8),findings:t.findings.slice(0,8),evidence:t.evidence.slice(0,8),warnings:t.warnings,metrics,...(videoStatement(t)?{video_coverage:videoStatement(t)}:{}),expires_at:t.expires_at,pinned:t.pinned};
}
function projection(value,limit=4500){
  let omitted=false;
  const visit=(v,depth=0)=>{if(typeof v==='string'){if(v.length>400)omitted=true;return v.slice(0,400);}if(v===null||typeof v==='number'||typeof v==='boolean')return v;if(depth>5){omitted=true;return '[depth limit]';}if(Array.isArray(v)){if(v.length>12)omitted=true;return v.slice(0,12).map(x=>visit(x,depth+1));}if(v&&typeof v==='object'){const entries=Object.entries(v).filter(([,x])=>x!==undefined);if(entries.length>24)omitted=true;return Object.fromEntries(entries.slice(0,24).map(([k,x])=>[k,visit(x,depth+1)]));}return null;};
  const result=visit(value),serialized=JSON.stringify(result);return serialized.length<=limit?{value:result,omitted}:{value:{bounded_text:serialized.slice(0,limit-100)},omitted:true};
}
/** The grid a picture is shown with: its source's where it is a scaled frame or page, so one cell means one place in every
 * view of it, however the scaling rounded. */
function gridBasis(t,evidence,frame,size){
  const page=evidence.page??evidence.slide,sheet=page===undefined?null:t.snapshots.find(s=>(s.page??s.slide)===page&&s.width&&s.height);
  return frame?.source_width&&!frame.bbox?gridOf(frame.source_width,frame.source_height):sheet&&!evidence.bbox?gridOf(sheet.width,sheet.height):gridOf(size.width,size.height);
}
/** Where an evidence picture stands for a review: 0 detail the caller asked for (a document region, a source-native media
 * frame or crop, a checkpoint region), 1 a whole picture of the source (a page, a decoded frame, a checkpoint, a desktop
 * capture), 2 other frames (slideshow playback, screencast), 3 what is cut from those (thumbnails, word crops) or is no
 * frame at all. */
function reviewTier(evidence,frame){
  const method=evidence.method??'';
  if(method==='document-thumbnail'||method==='document-crop')return 3;
  if(method==='document-region'||method.startsWith('source-native-media-'))return 0;
  const region=frame?.view?.region,viewport=frame?.view?.viewport;
  if(frame?.capture_mode==='checkpoint'&&region&&viewport&&(region.width<viewport.width||region.height<viewport.height))return 0;
  if(frame&&['screencast','slideshow-xvfb'].includes(frame.capture_mode))return 2;
  return frame||method==='document-page'?1:3;
}
/** `count` items spread over `list`, first and last included. */
const spread=(list,count)=>count<=0||!list.length?[]:list.length<=count?list:Array.from({length:count},(_,i)=>list[i===count-1?list.length-1:Math.floor(i*(list.length-1)/Math.max(1,count-1))]);
/** A review's pictures. `candidates`: one evidence per distinct picture (the picture's own evidence before an element box
 * on it). `selected`: round 1, real pictures only: detail the caller asked for, then whole pictures spread over the
 * capture; slideshow and screencast frames only when there is nothing else. 2026-11-22: round 1 took the first, middle and
 * last of everything, so a PDF review showed page 1 and two automatic word crops. `catalogue`: what the reviewer may ask
 * for next, real pictures first; thumbnails and word crops only when there is nothing else. */
export function reviewPlan(t){
  const pictures=(t.evidence??[]).filter(e=>e.artifact?.mime?.startsWith('image/'));
  // A still image's decoded frame and its exact original are one picture: it is reviewed once, as the original
  // (2026-10-26: both went to the reviewer at two scales, doubling a local model's image encoding and spending
  // the next round on the same pixels).
  const original=t.source?.kind==='image'?pictures.find(e=>e.artifact.sha256===t.source.sha256):undefined;
  if(original)return {candidates:[original],selected:[original],catalogue:[original]};
  const unique=new Map();
  for(const e of pictures){const kept=unique.get(e.artifact.id);if(!kept||kept.bbox!==undefined||e.bbox===undefined)unique.set(e.artifact.id,e);}
  const candidates=[...unique.values()].sort((a,b)=>(a.t_ms??0)-(b.t_ms??0));
  const frames=new Map((t.frames??[]).map(f=>[f.id,f])),tiers=[[],[],[],[]];
  for(const e of candidates)tiers[reviewTier(e,frames.get(e.frame_id))].push(e);
  const [explicit,whole,other,cut]=tiers;
  let selected=explicit.slice(0,3);selected=[...selected,...spread(whole,3-selected.length)];
  if(!selected.length)selected=spread(other,3);
  if(!selected.length)selected=spread(candidates,3);
  const primary=[...explicit,...whole,...other];
  return {candidates,selected,catalogue:primary.length?primary:cut};
}
const MEDIA_SOURCES=new Set(['image','video','gif','apng']);
/** What a view of one evidence image is of: the media file where the timeline has one, its box in that file's display pixels;
 * otherwise (a page capture, a document page, a desktop) the picture the evidence holds, its box in that picture's pixels. */
function viewSource(t,evidence,frame,curated){
  const artifact=[curated.original_width,curated.original_height];
  if(MEDIA_SOURCES.has(t.source?.kind)&&/^[0-9a-f]{64}$/.test(t.source?.sha256??'')){
    const width=frame?.source_width??artifact[0],height=frame?.source_height??artifact[1];
    return {record:{source_sha256:t.source.sha256,source_width:width,source_height:height,source_kind:t.source.kind},base:frame?.bbox??{x:0,y:0,width,height},artifact};
  }
  return {record:{source_sha256:evidence.artifact.sha256,source_width:artifact[0],source_height:artifact[1],source_kind:t.source?.kind??'image',source_identity:'the captured picture this evidence holds'},base:{x:0,y:0,width:artifact[0],height:artifact[1]},artifact};
}
/** One shown picture as `image_views` states it. `delivery` names the result field whose file carries it, for the plugin to match. */
function evidenceViewOf(t,evidence,frame,curated,{kind,delivery,overlays=[]}={}){
  const {record,base,artifact}=viewSource(t,evidence,frame,curated);
  const crop=curated.crop??{x:0,y:0,width:artifact[0],height:artifact[1]},fx=base.width/artifact[0],fy=base.height/artifact[1];
  const video=isVideoSource(t),kindOf=t.source?.kind;
  const named=kind??(curated.crop?'crop':frame?.bbox||evidence.bbox?'region':video?'frame':kindOf==='browser'?'screenshot':['pdf','pptx'].includes(kindOf)?'page':'image');
  const view=viewOf({kind:named,box:{x:base.x+crop.x*fx,y:base.y+crop.y*fy,width:crop.width*fx,height:crop.height*fy},output:{width:curated.width,height:curated.height},
    format:curated.mime==='image/jpeg'?'jpeg':'png',sha256:curated.artifact.sha256,
    ...(video?frameViewOf(t,evidence,frame,curated.crop??null):{}),
    ...(evidence.page!==undefined?{page:evidence.page}:{}),...(evidence.slide!==undefined?{slide:evidence.slide}:{}),
    // A Visual page capture is a fresh isolated browser at a known viewport; its scroll offset is not recorded with the frame.
    ...(kindOf==='browser'?{viewport:frame?.view?.viewport??t.source?.viewport??null,...(frame?.view?.region?{viewport_region:frame.view.region}:{}),scroll:null}:{}),
    ...(overlays.length?{overlays}:{}),...(delivery?{delivery}:{}),evidence_id:evidence.id});
  return {record,view};
}
/** Views ride beside a result, not in it: own properties JSON and the embedding API leave out, read by name by the CLI for its
 * result line (cli.js), so every result keeps the shape it had. */
export function withViews(result,views){
  for(const [key,value] of Object.entries(views??{}))if(value!==undefined)Object.defineProperty(result,key,{value,enumerable:false,configurable:true,writable:true});
  return result;
}
/** `image_views` for views of one source, and `image_views_also` for any other sources: Core reads one source per result. */
function statedViews(entries){
  const groups=new Map();
  for(const {record,view} of entries){const group=groups.get(record.source_sha256)??{record,views:[]};group.views.push(view);groups.set(record.source_sha256,group);}
  const [first,...rest]=[...groups.values()].map(group=>imageViews(group.record,group.views));
  return first?{image_views:first,...(rest.length?{image_views_also:rest}:{})}:{};
}
/** What visual_listen measured, by source milliseconds: a measurement, never words. */
function listenViews(value){
  if(!value?.measured)return value?.sha256?audioViews({source_sha256:value.sha256},[]):undefined;
  return audioViews({source_sha256:value.sha256,duration_ms:value.duration_ms,stream_index:value.stream?.index,sample_rate:value.stream?.sample_rate,channels:value.stream?.channels},
    [{kind:'measurement',produced:'measurement',time_ms:value.window_ms,channels:value.working_pcm?.source_channels,sample_rate:value.working_pcm?.sample_rate,mixed:false,method:'decoded PCM segments at 0.1 s',segments:value.segments?.length??0}]);
}
/** What visual_measure measured of the sound: the whole first audio stream when its pass ran, nothing when it was cut short. */
export function measureViews(value){
  const sha=value?.file?.sha256?.value;
  if(!sha)return undefined;
  const audio=value.audio,ran=audio&&audio.integrated_lufs&&['measured','decode_errors','no_signal'].includes(audio.integrated_lufs.status);
  const seconds=value.streams?.find?.(stream=>stream?.index===audio?.stream_index)?.duration_s?.value??value.container?.duration_s?.value;
  const duration=Number.isFinite(seconds)?Math.round(seconds*1000):undefined;
  return audioViews({source_sha256:sha,duration_ms:duration},ran&&duration!==undefined?[{kind:'measurement',produced:'measurement',time_ms:[0,duration],stream_index:audio.stream_index,channels:'all',
    method:'ffmpeg ebur128, silencedetect and decoded PCM peak over the whole stream',status:audio.integrated_lufs.status}]:[]);
}
export async function run(request,{signal,progress,store:provided}={}){
  assertOwner(request.owner);checkAbort(signal);
  const features=enabledFeatures(request.features);
  const operation=request.operation,input=request.input??{},limits=viewLimits(request.vision);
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
  if(operation==='listen'){requireFeature(features,'media');const given=input.path??input.source;if(typeof given==='string'&&given.trim()){const {realpath}=await import('node:fs/promises');const file=await realpath(given).catch(()=>given);await store.assertExternalSourcePath(file);}const heard=await (await import('./adapters/media/listen.js')).listenMedia(input,{signal});return withViews(heard,{audio_views:listenViews(heard)});}
  if(operation==='measure'){
    requireFeature(features,'media');
    const given=input.path;if(typeof given==='string'&&given.trim()){const {realpath}=await import('node:fs/promises');await store.assertExternalSourcePath(await realpath(given).catch(()=>given));}
    const {measureMedia}=await import('./adapters/media/measure.js');
    const job=await createJob(store,request.owner,'measure',request.job_id);
    try{
      await transition(store,job,'starting');await transition(store,job,'verifying');
      const result={job_id:job.id,...await measureMedia(input,{signal,background:Boolean(request.job_id)})};
      await transition(store,job,'completed',{result});
      const heard=measureViews(result);
      return withViews({...result},{audio_views:heard});
    }catch(error){
      await transition(store,job,error?.code==='CANCELLED'?'cancelled':'failed',{error:error.toJSON?.()??{code:error?.code??'INTERNAL',message:describeError(error).text.slice(0,600)}}).catch(()=>{});
      error.job_id=job.id;throw error;
    }
  }
  if(operation==='health')return store.health(request.owner);
  if(operation==='repair')return store.repairLock();
  if(operation==='gc')return store.gc();
  if(operation==='bind')return store.bind(input.job_id,request.owner,input.shell_id);
  if(operation==='binding')return store.binding(input.job_id,request.owner,input.shell_id);
  if(operation==='job'){const status=await jobStatus(store,input.job_id,request.owner);const heard=status.operation==='measure'&&status.state==='completed'?measureViews(status.result):undefined;return withViews(status,{audio_views:heard});}
  if(operation==='pin'){await store.pin(input.timeline_id,request.owner,input.pinned!==false);return {timeline_id:input.timeline_id,pinned:input.pinned!==false};}
  if(operation==='evidence'){
    const t=await store.getTimeline(input.timeline_id,request.owner);
    const evidence=await store.evidence(input.timeline_id,input.evidence_id,request.owner);
    const result={timeline_id:t.id,evidence};
    if(input.include_image===true){
      requireFeature(features,'reasoner');
      if(!evidence.artifact)throw new VisualError('NO_FRAME','This evidence has no frame');
      if(!evidence.artifact.mime?.startsWith('image/'))throw new VisualError('NOT_IMAGE_EVIDENCE','Select a decoded image evidence item; clips/documents cannot be delivered as JPEG');
      const {curateImage,artifactSize}=await import('./analysis/index.js');
      const frame=t.frames.find(f=>f.id===evidence.frame_id);
      const needsSize=input.grid===true||placed(input.bbox)||(input.overview===true&&input.bbox);
      const size=needsSize?await artifactSize(evidence.artifact,{store,signal}):null,grid=size&&gridBasis(t,evidence,frame,size);
      const aimed=aimedRegion(input.bbox,size?.width,size?.height,{grid,name:'bbox'});
      const side=input.long_edge===undefined?limits.maxSide:clampedRequest('long_edge',input.long_edge,limits.maxSide,MIN_LONG_EDGE);
      const curated=await curateImage(evidence.artifact,{store,signal,bbox:aimed.region,format:input.format??'png',byteBudget:limits.imageBytes,limits:{...limits,maxSide:side},keepPixels:input.format===undefined&&!input.bbox,...(input.grid===true&&!input.bbox?{annotate:{grid}}:{})});
      Object.assign(t.evidence.find(e=>e.id===evidence.id),{preview:curated.artifact,preview_info:{crop:curated.crop??null,width:curated.width,height:curated.height}});
      await store.saveTimeline(t);
      result.image={path:store.artifactPath(curated.artifact),...curated,view_binding:{timeline_id:t.id,evidence_id:evidence.id,source_sha256:evidence.source_sha256??t.source.sha256,source_artifact_sha256:evidence.artifact.sha256,view_sha256:curated.artifact.sha256,coordinate_space:'artifact-image-pixels',crop:curated.crop??null,original_width:curated.original_width,original_height:curated.original_height,width:curated.width,height:curated.height,...(evidence.source_frame_index!==undefined?{source_frame_index:evidence.source_frame_index}:{}),...(evidence.source_pts_ms!==undefined?{source_pts_ms:evidence.source_pts_ms}:{}),status:'PREPARED_FOR_NATIVE_READ'}};
      const aim=aimed.aim??(input.bbox?null:evidence.aim??frame?.view?.aim??null);
      if(aim)result.aim={...aim,note:aimNote(aim)};
      if(input.grid===true)result.grid={...grid,note:gridNote(grid,'visual_evidence bbox')};
      // An overview beside a crop shows where the crop came from.
      if(aimed.region&&(input.grid===true||input.overview===true)){
        const overview=await curateImage(evidence.artifact,{store,signal,format:input.format??'png',byteBudget:limits.imageBytes,limits:{...limits,maxSide:side},keepPixels:input.format===undefined,annotate:{...(input.grid===true?{grid}:{}),boxes:[{n:1,...curated.crop}]}});
        result.overview_image={path:store.artifactPath(overview.artifact),artifact:overview.artifact,mime:overview.mime,width:overview.width,height:overview.height,boxes:[{n:1,...curated.crop}]};
        result.aim={...result.aim,note:`${aimNote(aim)} ${LOCATOR_NOTE}`};
      }
      if(limits.profiled||input.report_view===true)result.view=evidenceView(curated,frame,limits,side);
      const entries=[evidenceViewOf(t,evidence,frame,curated,{delivery:'image',overlays:input.grid===true&&!input.bbox?['grid']:[]})];
      if(result.overview_image)entries.push(evidenceViewOf(t,evidence,frame,{...result.overview_image,original_width:curated.original_width,original_height:curated.original_height,crop:null,width:result.overview_image.width,height:result.overview_image.height,mime:result.overview_image.mime,artifact:result.overview_image.artifact},{kind:'overview',delivery:'overview_image',overlays:[...(input.grid===true?['grid']:[]),'boxes']}));
      const stated=statedViews(entries);withViews(result,stated);
      const shown=videoCoverage(t,{views:stated.image_views?.views??[]});if(shown)result.video_coverage=shown;
    }
    return result;
  }
  if(operation==='review_prepare'){
    requireFeature(features,'reasoner');const t=await store.getTimeline(input.timeline_id,request.owner);
    const {candidates,selected,catalogue:navigable}=reviewPlan(t);
    const views=input.views??(input.evidence_ids??selected.map(e=>e.id)).map(evidence_id=>({evidence_id}));
    const ids=views.map(view=>view.evidence_id);
    if(!Array.isArray(ids)||!ids.length||ids.length>3)throw new VisualError('REASONER_BUDGET','Select 1..3 frame evidence IDs');
    const images=[],selected_evidence=[],shown=[];const {curateImage,artifactSize}=await import('./analysis/index.js');
    // A whole picture beside crops of it this round shows where they came from; crops first, so their boxes are known.
    const aimedViews=new Map(),boxes=new Map();
    for(const view of views){const parts=placed(view.bbox)||view.bbox?.label!==undefined;if(!parts)continue;const e=await store.evidence(t.id,view.evidence_id,request.owner);const size=!placed(view.bbox)?null:await artifactSize(e.artifact,{store,signal});aimedViews.set(view,aimedRegion(view.bbox,size?.width,size?.height,{grid:size&&gridBasis(t,e,t.frames.find(f=>f.id===e.frame_id),size),name:'bbox'}));}
    views.forEach((view,index)=>{const region=aimedViews.get(view)?.region??view.bbox;if(region&&views.some(other=>other.evidence_id===view.evidence_id&&!other.bbox))boxes.set(view.evidence_id,[...(boxes.get(view.evidence_id)??[]),{n:index+1,x:region.x,y:region.y,width:region.width,height:region.height}]);});
    for(const view of views){const e=await store.evidence(t.id,view.evidence_id,request.owner);if(!e.artifact?.mime?.startsWith('image/'))throw new VisualError('NO_FRAME','Selected review evidence is not an image');const aimed=aimedViews.get(view);const whole=!view.bbox,locator=whole?boxes.get(view.evidence_id):undefined,gridded=whole&&input.grid===true;const shownGrid=gridded?gridBasis(t,e,t.frames.find(f=>f.id===e.frame_id),await artifactSize(e.artifact,{store,signal})):null;const curated=await curateImage(e.artifact,{store,signal,bbox:aimed?aimed.region:view.bbox,format:'png',byteBudget:Math.floor(limits.imageBytes/views.length),limits,keepPixels:!view.bbox,...(gridded||locator?{annotate:{...(gridded?{grid:shownGrid}:{}),...(locator?{boxes:locator}:{})}}:{})});t.evidence.find(x=>x.id===e.id).preview=curated.artifact;const quality={purpose:curated.purpose,source_pixels_preserved:curated.source_pixels_preserved,resized:curated.resized,byte_budget:curated.byte_budget,source_bit_depth:curated.source_bit_depth,view_bit_depth:curated.view_bit_depth,precision_reduced:curated.precision_reduced,source_mode:curated.source_mode,view_mode:curated.view_mode,color_mode_changed:curated.color_mode_changed};shown.push(evidenceViewOf(t,e,t.frames.find(f=>f.id===e.frame_id),curated,{overlays:[...(gridded?['grid']:[]),...(locator?['boxes']:[])]}));images.push({path:store.artifactPath(curated.artifact),bytes:curated.artifact.bytes,evidence_id:e.id,sha256:curated.artifact.sha256,artifact:curated.artifact,mime:curated.mime,crop:curated.crop??null,quality});selected_evidence.push({id:e.id,t_ms:e.t_ms,original_width:curated.original_width,original_height:curated.original_height,display_width:curated.width,display_height:curated.height,crop:curated.crop??null,quality,...(aimed?.aim?{aim:{...aimed.aim,note:aimNote(aimed.aim)}}:{}),...(shownGrid?{grid:shownGrid}:{}),...(locator?{locator_boxes:locator}:{}),...(e.page!==undefined?{page:e.page}:{}),...(e.slide!==undefined?{slide:e.slide}:{}),...(e.bbox?{bbox:e.bbox}:{})});}
    const sampledSnapshots=selected_evidence.map(e=>(e.page!==undefined||e.slide!==undefined?t.snapshots.filter(s=>(e.page===undefined||s.page===e.page)&&(e.slide===undefined||s.slide===e.slide)):t.snapshots).reduce((nearest,s)=>!nearest||Math.abs(s.t_ms-e.t_ms)<Math.abs(nearest.t_ms-e.t_ms)?s:nearest,null)).filter(Boolean);
    const structure=projection(sampledSnapshots,4000),metrics=projection(t.metrics,3000),findings=projection(t.findings.slice(0,6),3500),source=projection(t.source,1800),warnings=projection(t.warnings,1200);
    const catalogue=[...new Map([...selected_evidence,...navigable].map(e=>[e.id,e])).values()];
    const available_evidence=catalogue.slice(0,96).map(e=>({id:e.id,t_ms:e.t_ms,...(e.page!==undefined?{page:e.page}:{}),...(e.slide!==undefined?{slide:e.slide}:{}),...(e.source_frame_index!==undefined?{frame:e.source_frame_index}:{})}));
    const stated=statedViews(shown),round=videoCoverage(t,{views:shown.map(entry=>entry.view)});
    // The same pictures as a clip, for a reviewer that takes video and no pictures (the media gateway).
    const clip=input.clip===true?await (await import('./adapters/media/still-clip.js')).stillClip(images.map((image,index)=>({path:image.path,evidence_id:image.evidence_id,width:selected_evidence[index].display_width,height:selected_evidence[index].display_height})),{store,signal}):undefined;
    await store.saveTimeline(t);return withViews({timeline_id:t.id,...(t.intent?{intent:t.intent}:{}),timeline:{id:t.id,source:source.value,metrics:metrics.value,warnings:warnings.value,structured_metadata:structure.value,metadata_omitted:[structure,metrics,findings,source,warnings].some(x=>x.omitted),review_coverage:{selected_images:images.length,captured_frames:t.frames.length,partial:images.length<t.frames.length||round?.coverage==='sampled',unobserved_intervals:'NOT_ASSESSED',...(round?{frames_examined:round.frames_examined,total_frames:round.total_frames,total_frames_basis:round.total_frames_basis,coverage:round.coverage}:{})}},selected_evidence,images,available_evidence,total_image_evidence:candidates.length,catalogue_omitted:Math.max(0,catalogue.length-available_evidence.length),current_findings:findings.value,image_bytes:limits.imageBytes,...(input.grid===true?{aim_grid:true}:{}),...(clip?{clip}:{})},stated);
  }
  if(operation==='review_commit'){
    requireFeature(features,'reasoner');const t=await store.getTimeline(input.timeline_id,request.owner);const {validateReview}=await import('./reasoners/native-session.js');
    const review=validateReview(input.review,new Set(t.evidence.map(e=>e.id)));const {id}=await import('./core/contracts.js');
    const findings=review.findings.map(f=>({...f,id:id('vf'),scope:'capture',issue_key:JSON.stringify([f.category,'capture',f.description.slice(0,120)])}));
    t.findings=[...t.findings.filter(f=>f.assessment!=='model_visual_judgment'),...findings];// The numbers are this timeline's and the views' own: nothing the review says can raise them.
    const video=videoCoverage(t,{views:reviewedViews(t,input.review)}),sampled=video?.coverage==='sampled';
    t.metrics.visual_review={summary:review.summary,limitations:sampled?[...review.limitations,sampledNote(video)]:review.limitations,done:review.done,...(sampled?{done_scope:DONE_SCOPE}:{}),pending_views:input.review.pending_views??review.next_views??[],...(input.review.detail_recovery?{detail_recovery:input.review.detail_recovery}:{}),provider:input.review.provider,coverage:reviewRecord(input.review.coverage),reviewed_evidence_ids:input.review.reviewed_evidence_ids,reviewed_at:new Date().toISOString(),...(video?{video_coverage:video}:{})};
    await store.saveTimeline(t);return {timeline_id:t.id,findings,review:t.metrics.visual_review,...(video?{video_coverage:video}:{})};
  }
  if(!['observe','replay','compare'].includes(operation))throw new VisualError('UNKNOWN_OPERATION','Unsupported visual operation');
  if(operation==='compare')requireFeature(features,'temporal');
  if(input.long_edge!==undefined)clampedRequest('long_edge',input.long_edge,limits.maxSide,MIN_LONG_EDGE);
  if(input.intent!==undefined&&(typeof input.intent!=='string'||!input.intent.length||input.intent.length>2000))throw new VisualError('INVALID_INPUT','intent must be nonempty text of at most 2000 characters','recoverable');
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
    if(input.network!==undefined&&!source.local)throw new VisualError('INVALID_INPUT','network applies only to a local HTML page source');
    if(source.kind==='browser' && input.regions?.length)throw new VisualError('SOURCE_SELECTION_UNSUPPORTED','Browser URL captures are isolated observations. Use the existing Playwright tab screenshot, then inspect its original image regions');
    const args={...input,source,...(source.url?{url:source.url}:{}),timeout_ms:timeout},context={store,owner:request.owner,signal:combined,progress,limits};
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
      // Every checkpoint picture is evidence a later visual_evidence or review can name, not only those the temporal
      // summary kept (2026-11-22: a region checkpoint had no evidence at all with temporal off).
      for(const frame of timeline.frames)if(frame.capture_mode==='checkpoint')ledger.add(frame);
      for(const snapshot of timeline.snapshots){snapshot.grounded_elements=[];for(const element of snapshot.elements??[]){if(!element.visible||!element.bbox)continue;if(grounded>=128)break;const evidence_ref=ledger.add(snapshot,{bbox:element.bbox});snapshot.grounded_elements.push({id:stableId('vg',timeline.id,snapshot.t_ms,element.selector),bbox:element.bbox,role:element.role??element.tag??'element',label:String(element.label??element.text??'').slice(0,200),text:String(element.text??'').slice(0,500),source:'dom',confidence:1,dom_ref:element.selector,evidence_ref,t_ms:snapshot.t_ms});grounded++;}}
      timeline.evidence=ledger.values();if(grounded>=128)timeline.warnings.push({code:'GROUNDING_BUDGET',limit:128,message:'Grounded element projection is bounded; inspect DOM snapshots for additional elements.'});
    }
    timeline.findings=timeline.findings.map(f=>{const e=timeline.evidence.find(e=>e.id===f.evidence?.[0]);return {...f,finding_id:f.id,kind:f.category,evidence_refs:f.evidence,confidence:f.confidence??1,...(f.page!==undefined?{}:e?.page!==undefined?{page:e.page}:{}),...(f.slide!==undefined?{}:e?.slide!==undefined?{slide:e.slide}:{}),...(e?.t_ms!==undefined?{t_ms:e.t_ms}:{}),...(f.bbox?{}:e?.bbox?{bbox:e.bbox}:{})};});
    if(input.intent)timeline.intent=input.intent;
    const saved=await store.saveTimeline(timeline);
    await transition(store,job,'completed',{timeline_id:saved.id});return {job_id:job.id,...summary(saved),...captureView(saved,input,limits)};
  }catch(error){
    const e=combined.aborted?new VisualError(signal?.aborted?'CANCELLED':'TIMEOUT',signal?.aborted?'Visual job cancelled':'Visual job exceeded its deadline','recoverable'):error;
    const partial=error.partial_timeline;
    if(partial){
      try{const saved=await store.saveTimeline(partial);e.partial_timeline_id=saved.id;}
      catch(partialError){e.details={...e.details,partial_persistence:{status:'FAILED',code:partialError.code??'STORE_WRITE_FAILED'}};}
    }
    if(job&&!['completed','failed','cancelled','timeout'].includes(job.state)){
      try{await transition(store,job,e.code==='CANCELLED'?'cancelled':e.code==='TIMEOUT'?'timeout':'failed',{...(e.partial_timeline_id?{timeline_id:e.partial_timeline_id,partial:true,replay_allowed:false}:{}),error:e.toJSON?.()??{code:e.code??'INTERNAL',message:describeError(e).text.slice(0,600)}});}
      catch(persistenceError){e.terminal_persistence={status:'FAILED',code:persistenceError.code??'STORE_WRITE_FAILED',outcome:'UNKNOWN'};}
    }
    if(job)e.job_id=job.id;throw e;
  }finally{clearTimeout(timer);}
}
