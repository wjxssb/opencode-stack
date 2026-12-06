import {aimOf} from '../../aim.js';
import {readFile,writeFile,mkdtemp,rm,stat} from 'node:fs/promises';
import path from 'node:path';
import {tmpdir} from 'node:os';
import {fileURLToPath} from 'node:url';
import {createHash} from 'node:crypto';
import {newTimeline,id,VisualError,checkAbort} from '../../core/contracts.js';
import {runProcess,sandboxCommand} from '../../core/process.js';
import {FIXED_LIMITS} from '../../view-limits.js';

const worker=fileURLToPath(new URL('../../../worker/documents/capture.py',import.meta.url));
// This is a public dependency environment, not an import of document-plugin internals.
export const DOCUMENT_PYTHON='/home/frank/.local/share/opencode-document/author/venv/bin/python';
export const DOCUMENT_UNO_ROOT=process.env.OVR_DOCUMENT_UNO_ROOT??'/home/frank/.local/share/opencode-visual/deps/uno-24.2.7';
const environment=path.dirname(path.dirname(DOCUMENT_PYTHON));
/** Bytes of images one capture keeps: under the store's 64 MiB per job, beside the structure and any rendered PDF. */
export const DOCUMENT_ARTIFACT_BYTES=60*1024*1024;
const PRIMARY=new Set(['page','slideshow','region']);
const selector=(value,name)=>{if(value===undefined)return undefined;if(!Array.isArray(value)||value.length>24||!value.length||value.some(n=>!Number.isSafeInteger(n)||n<1)||new Set(value).size!==value.length)throw new VisualError('INVALID_INPUT',`${name} must contain 1..24 distinct positive integers`);return [...value].sort((a,b)=>a-b);};
export async function captureDocument(spec,{store,owner,signal,progress=async()=>{},limits=FIXED_LIMITS}){
  checkAbort(signal);const source=spec.source;
  if(!source||!['pdf','pptx'].includes(source.kind)||typeof source.path!=='string')throw new VisualError('INVALID_SOURCE','Document adapter requires resolved pdf/pptx source');
  const pages=selector(spec.pages,'pages'),slides=selector(spec.slides,'slides');
  if(source.kind==='pdf'&&slides||source.kind==='pptx'&&pages)throw new VisualError('INVALID_INPUT','Use pages for PDF and slides for PPTX');
  const regions=spec.regions;if(regions!==undefined&&(!Array.isArray(regions)||regions.length>8||regions.some(b=>!b||!Number.isSafeInteger(b.page??b.slide)||(b.page??b.slide)<1||(aimOf(b)?.cell===undefined&&(!['x','y','width','height'].every(k=>Number.isFinite(b[k]))||b.x<0||b.y<0||b.width<=0||b.height<=0)))))throw new VisualError('INVALID_INPUT','regions must be at most eight page/slide rectangles in points');
  const maxFrames=spec.max_frames??48,maxPages=Math.min(spec.max_pages??12,maxFrames,24), timeout=spec.timeout_ms??60000;
  if(!Number.isSafeInteger(maxFrames)||maxFrames<1||maxFrames>240)throw new VisualError('INVALID_INPUT','max_frames must be 1..240');
  if(!Number.isSafeInteger(maxPages)||maxPages<1||maxPages>24||!Number.isFinite(timeout)||timeout<1||timeout>120000)throw new VisualError('INVALID_INPUT','Document budget is outside supported bounds');
  if(spec.slideshow!==undefined&&typeof spec.slideshow!=='boolean')throw new VisualError('INVALID_INPUT','slideshow must be boolean');
  const info=await stat(source.path);if(!info.isFile()||info.size>64*1024*1024)throw new VisualError('DOCUMENT_INPUT_LIMIT','Document must be a regular file at most 64 MiB');
  const sourceBytes=await readFile(source.path),hash=createHash('sha256').update(sourceBytes).digest('hex');
  if(source.sha256&&source.sha256!==hash)throw new VisualError('SOURCE_CHANGED','Document changed after resolution','recoverable');
  if(source.kind==='pdf'&&!sourceBytes.subarray(0,1024).includes(Buffer.from('%PDF-'))||source.kind==='pptx'&&(sourceBytes.length<4||sourceBytes.readUInt16LE(0)!==0x4b50))throw new VisualError('DOCUMENT_MAGIC','Document magic does not match source kind');
  for(const dependency of [DOCUMENT_PYTHON,'/usr/bin/bwrap'])try{await stat(dependency);}catch(error){throw new VisualError('DEPENDENCY_MISSING',`Document Python dependencies and bwrap are required: ${dependency}: ${error.code??error.name}`,'recoverable');}
  const workspace=await mkdtemp(path.join(tmpdir(),'ovr-documents-')),timeline=newTimeline({...source,sha256:hash,bytes:sourceBytes.length},owner),start=Date.now();
  try{
    const input=path.join(workspace,`input.${source.kind}`);await writeFile(input,sourceBytes,{mode:0o600});
    checkAbort(signal);await progress({phase:'document-parse',kind:source.kind});
    const uno=await stat(path.join(DOCUMENT_UNO_ROOT,'usr/lib/libreoffice/program/pyuno.so')).then(()=>DOCUMENT_UNO_ROOT,()=>undefined);
    const command=sandboxCommand(DOCUMENT_PYTHON,[worker],{readOnly:[environment,path.dirname(worker),'/etc/fonts','/etc/libreoffice','/etc/passwd','/etc/group','/etc/alternatives','/etc/ld.so.cache',...(uno?[uno]:[])],writable:[workspace]});
    // Regions are rendered as large as the viewing model takes them (view-limits.js); pages keep their own fixed size.
    const sizing={region_long_edge:limits.maxSide,...(limits.maxPixels?{region_max_pixels:limits.maxPixels}:{})};
    const processResult=await runProcess(command.executable,command.args,{signal,timeoutMs:timeout,maxOutput:10000,input:JSON.stringify({kind:source.kind,path:input,output:workspace,pages,slides,regions,max_pages:maxPages,slideshow:spec.slideshow===true,start_epoch_ms:start,...sizing}),env:{PYTHONNOUSERSITE:'1',PYTHONDONTWRITEBYTECODE:'1',...(uno?{OVR_DOCUMENT_UNO_ROOT:uno}:{})}});
    const response=JSON.parse(processResult.stdout.toString());if(!response.ok)throw new VisualError(response.code,response.message,'recoverable');
    const metadataBytes=await readFile(path.join(workspace,'structure.json'));if(metadataBytes.length>3*1024*1024)throw new VisualError('DOCUMENT_STRUCTURE_LIMIT','Document structure exceeds 3 MiB','degraded');
    const metadata=JSON.parse(metadataBytes);const structure=await store.putArtifact(metadataBytes,'application/json');
    timeline.document={kind:source.kind,structure,capabilities:metadata.capabilities,total_pages:metadata.total_pages,total_slides:metadata.total_slides,dependencies:metadata.dependencies,libreoffice_version:metadata.libreoffice_version};
    if(metadata.slideshow)timeline.document.playback={status:metadata.slideshow.status,matched_slides:metadata.slideshow.matched_slides,unmatched_slides:metadata.slideshow.unmatched_slides,limitations:metadata.slideshow.limitations,reason:metadata.slideshow.reason};
    if(metadata.rendered_pdf)timeline.document.rendered_pdf=await store.putArtifact(await readFile(path.join(workspace,'input.pdf')),'application/pdf');
    const structureEvidence={id:id('ve'),timeline_id:timeline.id,t_ms:0,artifact:structure,method:'document-structure'};timeline.evidence.push(structureEvidence);
    for(const action of metadata.slideshow?.actions??[])timeline.events.push({type:'slideshow_navigation',t_ms:action.t_ms,data:{...action,requested_slide:action.requested_slide_index+1,observed_slide:action.observed_slide_index+1,evidence_ref:structureEvidence.id,assessment:'controller-state; pixel coverage reported separately'}});
    const framesByPage=new Map();let persisted=metadataBytes.length+(timeline.document.rendered_pdf?.bytes??0),omittedFrames=0;const omittedImages={};
    // Pages, slideshow frames and regions are kept before thumbnails and word crops: the budget goes to what is looked at.
    const ordered=[...metadata.files.filter(file=>PRIMARY.has(file.kind)),...metadata.files.filter(file=>!PRIMARY.has(file.kind))];
    for(const file of ordered){
      checkAbort(signal);const extension=/^[a-z0-9-]+\.(jpg|png)$/.exec(file.path)?.[1];if(!extension)throw new VisualError('DOCUMENT_ARTIFACT_PATH','Invalid renderer output filename');
      if((file.kind==='page'||file.kind==='slideshow')&&timeline.frames.length>=maxFrames){omittedFrames++;continue;}
      const bytes=await readFile(path.join(workspace,file.path));if(persisted+bytes.length>DOCUMENT_ARTIFACT_BYTES){omittedImages[file.kind]=(omittedImages[file.kind]??0)+1;continue;}
      const artifact=await store.putArtifact(bytes,extension==='png'?'image/png':'image/jpeg');persisted+=bytes.length;
      const position=source.kind==='pptx'?{slide:file.page}:{page:file.page};
      const evidence={id:id('ve'),timeline_id:timeline.id,t_ms:file.t_ms??0,artifact,method:`document-${file.kind}`,source_sha256:hash,...position,...(file.bbox?{bbox:file.bbox}:{}),...(file.aim?{aim:file.aim}:{}),...(file.coordinate_space?{coordinate_space:file.coordinate_space}:{}),...(file.render?{render:file.render}:{})};
      if(file.kind==='page'||file.kind==='slideshow'){
        const frame={id:id('fr'),t_ms:file.t_ms??0,timestamp_basis:file.timestamp_basis??'static-page-no-time',artifact,width:file.width,height:file.height,capture_mode:file.kind==='slideshow'?'slideshow-xvfb':'document-render',temporal:file.kind==='slideshow',checkpoint:file.kind==='page'?`${source.kind==='pdf'?'page':'slide'}:${file.page}`:undefined,...position};timeline.frames.push(frame);evidence.frame_id=frame.id;
        if(file.kind==='page')framesByPage.set(file.page,evidence.id);
      }
      timeline.evidence.push(evidence);
    }
    for(const item of metadata.pages??metadata.slides??[]){
      const number=item.page??item.slide;timeline.snapshots.push({id:id('sn'),t_ms:0,...(source.kind==='pdf'?{page:number}:{slide:number}),type:'document',evidence_ref:structureEvidence.id,width:item.width??metadata.width,height:item.height??metadata.height,elements:(item.elements??item.shapes??[]).map(e=>({id:e.id,bbox:e.bbox,text:e.text,role:e.type??'text',source:'document-structure',confidence:1,evidence_ref:framesByPage.get(number)??structureEvidence.id}))});
    }
    for(const finding of metadata.findings.slice(0,100)){const scope=`${finding.page?'page':'slide'}:${finding.page??finding.slide}`;timeline.findings.push({id:id('vf'),...finding,scope,target:finding.element,issue_key:`${scope}:${finding.category}:${finding.element}`,severity:'warning',evidence:[framesByPage.get(finding.page??finding.slide)??structureEvidence.id,structureEvidence.id],suggested_fix:'Move or resize the indicated text/shape inside the visible page, then rerender and compare.',confidence:1,assessment:'observed-geometry',method:'document-layout-boundary'});}
    timeline.warnings.push(...metadata.warnings);if(omittedFrames)timeline.warnings.push({code:'DOCUMENT_FRAME_BUDGET',omitted:omittedFrames});
    if(Object.keys(omittedImages).length)timeline.warnings.push({code:'DOCUMENT_ARTIFACT_BUDGET',message:`Additional document images omitted past ${DOCUMENT_ARTIFACT_BYTES/1024/1024} MiB for this capture; observe fewer pages at a time.`,omitted:omittedImages});if(metadata.slideshow?.status!=='PARTIAL'&&source.kind==='pptx')timeline.warnings.push({code:'SLIDESHOW_'+metadata.slideshow.status,message:metadata.slideshow.reason});
    timeline.source.timeline_semantics=timeline.frames.some(f=>f.temporal)?'document-pages-with-slideshow':'document-pages';
    timeline.frames.sort((a,b)=>a.t_ms-b.t_ms);timeline.metrics={duration_ms:Date.now()-start,frames:timeline.frames.length,static_pages:!timeline.frames.some(f=>f.temporal),artifact_bytes:persisted,omitted_pages:metadata.omitted_pages??metadata.omitted_slides??0,parser_sandbox:'bwrap-network-device-isolated',cpu_only:true,...metadata.resource_metrics};
    timeline.end_time=new Date().toISOString();checkAbort(signal);await progress({phase:'document-complete',frames:timeline.frames.length});return timeline;
  }finally{await rm(workspace,{recursive:true,force:true});}
}
