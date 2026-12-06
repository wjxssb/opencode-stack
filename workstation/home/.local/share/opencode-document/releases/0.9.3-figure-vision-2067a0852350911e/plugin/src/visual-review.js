// Actual pixels use the existing visual tool and its capability-selected native model.
// OCR text never satisfies this contract. Local rendering/cropping performs no ML.
import fs from 'node:fs/promises';
import path from 'node:path';
import {CAS,VENV} from './paths.js';
import {renderPdfPages,RENDER_DIR} from './render.js';
import {baseBwrapArgs,envArgs} from './sandbox.js';
import {runChild,mkdirp,sha256Bytes,checkCancelled,DocError,atomicWriteFile} from './util.js';

const WHOLE=[0,0,1,1];
export function adjustedRegion(current,suggested,padding=.08) {
  if (!Array.isArray(suggested)||suggested.length!==4||!suggested.every(Number.isFinite)||suggested[0]<0||suggested[1]<0||suggested[2]>1||suggested[3]>1||suggested[0]>=suggested[2]||suggested[1]>=suggested[3]) return null;
  const w=current[2]-current[0],h=current[3]-current[1];
  const box=[current[0]+suggested[0]*w,current[1]+suggested[1]*h,current[0]+suggested[2]*w,current[1]+suggested[3]*h];
  const px=(box[2]-box[0])*padding,py=(box[3]-box[1])*padding;
  return [Math.max(0,box[0]-px),Math.max(0,box[1]-py),Math.min(1,box[2]+px),Math.min(1,box[3]+py)];
}

/** A model's approximate ROI may enclose a detected structure, but never silently cuts its known bounds. */
export function encloseLayoutObject(region,blocks=[]) {
 const area=b=>Math.max(0,b[2]-b[0])*Math.max(0,b[3]-b[1]);
 const scored=blocks.filter(b=>['table','equation','image'].includes(b.type)&&Array.isArray(b.bbox)&&b.bbox.length===4&&b.bbox.every(Number.isFinite)).map(b=>{
  const box=b.bbox,intersection=area([Math.max(region[0],box[0]),Math.max(region[1],box[1]),Math.min(region[2],box[2]),Math.min(region[3],box[3])]);
  return {block:b,overlap:intersection/(area(region)+area(box)-intersection)};
 }).filter(b=>b.overlap>=.3).sort((a,b)=>b.overlap-a.overlap);
 if(!scored.length)return {region,support:null};
 const {block,overlap}=scored[0],box=block.bbox;
 const enclosed=[Math.min(region[0],box[0]),Math.min(region[1],box[1]),Math.max(region[2],box[2]),Math.max(region[3],box[3])];
 return {region:adjustedRegion([0,0,1,1],enclosed,.02),support:{type:block.type,bbox:[...box],iou:overlap,method:'heuristic_layout_enclosure_not_ground_truth'}};
}

// Conservative pixel evidence: foreground touching an edge can contradict a model's false-negative.
// This does not recognize text, infer missing pixels or establish photo boundaries.
const BOUNDARY_SCRIPT = `
import collections,json,sys
from PIL import Image
Image.MAX_IMAGE_PIXELS=150000000
with Image.open(sys.argv[1]) as src:
 im=src.convert('RGB');w,h=im.size;p=im.load()
 corners=[p[x,y] for x,y in [(0,0),(w-1,0),(0,h-1),(w-1,h-1)]]
 bg,count=collections.Counter(corners).most_common(1)[0]
 if count<3:
  print(json.dumps({'status':'unknown','reason':'nonuniform_corner_background','dimensions':[w,h]}));sys.exit(0)
 def foreground(c):return max(abs(c[i]-bg[i]) for i in range(3))>45
 def run(values):
  longest=current=0
  for v in values:
   current=current+1 if foreground(v) else 0;longest=max(longest,current)
  return longest
 contact={
 'left':max(run([p[x,y] for y in range(h)]) for x in range(min(2,w)))>=2,
 'right':max(run([p[w-1-x,y] for y in range(h)]) for x in range(min(2,w)))>=2,
 'top':max(run([p[x,y] for x in range(w)]) for y in range(min(2,h)))>=2,
 'bottom':max(run([p[x,h-1-y] for x in range(w)]) for y in range(min(2,h)))>=2}
 print(json.dumps({'status':'checked','edge_contact':any(contact.values()),'edges':contact,'dimensions':[w,h],
 'meaning':'Foreground contact with a uniform corner background; conservative clipping warning, not OCR or proof of completeness'}))
`;
export async function checkPixelBoundary(file,session) {
 const {work}=await session.stage();
 await fs.writeFile(path.join(work,'boundary.py'),BOUNDARY_SCRIPT);
 const result=await runChild('bwrap',[...baseBwrapArgs(),'--bind',work,'/work','--ro-bind',file,'/review-input.png','--ro-bind',VENV,VENV,
  ...envArgs({LANG:'C.UTF-8',HOME:'/work',PYTHONDONTWRITEBYTECODE:'1'}),'--',VENV+'/bin/python','/work/boundary.py','/review-input.png'],{timeoutMs:60000,signal:session.signal});
 if(result.code!==0) return {status:'unknown',reason:'boundary_decode_unavailable'};
 try {return JSON.parse(result.stdout.trim());} catch {return {status:'unknown',reason:'boundary_evidence_invalid'};}
}

async function imageCrop(session,region,attempt) {
  const staged=await session.stage();
  const work=staged.work;
  const source=`/work/in/input${session.ext}`;
  const run=(args)=>runChild('bwrap',[...baseBwrapArgs(),'--bind',work,'/work',...envArgs({LANG:'C.UTF-8',HOME:'/work',PATH:'/usr/bin:/bin'}),'--',
    '/usr/bin/convert','-limit','memory','512MiB','-limit','map','1GiB','-limit','area','256MP',...args],{timeoutMs:60000,signal:session.signal});
  const dimensions=await run([source,'-auto-orient','-format','%w %h','info:']);
  if (dimensions.code!==0) throw new DocError('PARSE_FAILED','Image dimensions could not be safely decoded');
  const [width,height]=dimensions.stdout.trim().split(/\s+/).map(Number);
  if (!Number.isInteger(width)||!Number.isInteger(height)||width<1||height<1) throw new DocError('PARSE_FAILED','Invalid oriented image dimensions');
  const x=Math.floor(region[0]*width),y=Math.floor(region[1]*height);
  const right=Math.ceil(region[2]*width),bottom=Math.ceil(region[3]*height);
  const target=`review-${attempt}.png`;
  const converted=await run([source,'-auto-orient','-crop',`${right-x}x${bottom-y}+${x}+${y}`,'+repage',`/work/${target}`]);
  if(converted.code!==0) throw new DocError('PARSE_FAILED','Lossless image crop failed');
  const bytes=await fs.readFile(path.join(work,target)),sha=sha256Bytes(bytes);
  const file=path.join(CAS,'visual-review',`${sha}.png`);
  await atomicWriteFile(file,bytes);
  return {path:file,sha256:sha,source_dimensions:[width,height],source_pixels:[x,y,right,bottom],format:'png',exif_orientation_applied:true};
}

export async function reviewDocument({prepared,session,pages=[1],regions=[],intent='',layout=[],reviewer=session.visualReviewer,remote=null}) {
  const sourceSHA=await session.sha256();
  const base={source_sha256:sourceSHA,source:prepared.realpath,compute_device:null,attempts:[],pending_pages:pages.slice(4)};
  if (!reviewer && !remote) return {...base,status:'visual_verification_unavailable',reason:'VISUAL_REVIEWER_UNAVAILABLE'};
  if (!['pdf','image'].includes(prepared.format.format)) return {...base,status:'visual_verification_unavailable',reason:'UNSUPPORTED_VISUAL_SOURCE'};
  for (const page of pages.slice(0,4)) {
    let region=regions.find(r=>r.page===page)?.region ?? WHOLE;
    const seen=new Set();
    for (let attempt=0;attempt<3;attempt++) {
      checkCancelled(session.signal);
      const key=JSON.stringify(region);
      if(seen.has(key)) break;
      seen.add(key);
      let image;
      try {
        if(prepared.format.format==='pdf') {
          const rendered=await renderPdfPages({st:prepared.st,sha16:sourceSHA.slice(0,16),pages:[page],session,dpi:attempt ? 600:150,image_format:'png',region:region===WHOLE ? null:region});
          image=rendered.images[0];
        } else image=await imageCrop(session,region,`${page}-${attempt}`);
        if(!image?.path) throw new DocError('PARSE_FAILED','No actual review pixels were rendered');
        const staged=await session.stage(),outDir=path.join(staged.work,`review-output-${page}-${attempt}`);
        await mkdirp(outDir);
        const reply=reviewer ? await reviewer({path:image.path,signal:session.signal,host:session.hostContext,intent}) : await remote({staged:image.path,pages:null,outDir,signal:session.signal,jobId:`${session.jobId}-review-${page}-${attempt}`,mode:'review',intent});
        if(reply.ok) base.compute_device=reply.compute_device ?? null;
        const visual=reply.visual_pages?.[0];
        const boundary=await checkPixelBoundary(image.path,session);
        const receipt={page,region:[...region],attempt:attempt+1,image,source_sha256:sourceSHA,remote_job_id:reply.remote_job ?? null,parser:reply.parser ?? null,engine:reply.engine ?? null,compute_device:reply.compute_device ?? null,model:reply.model ?? null,reviewer_session_id:reply.reviewer_session_id ?? null,receipt_id:reply.receipt_id ?? null,native_review:reply.native_review ?? null,
          boundary, pixels_read:reply.ok===true&&visual?.pixels_read===true,review:visual?.review ?? null,review_status:visual?.review_status ?? null,observation_uncertainty:visual?.uncertainty ?? []};
        base.attempts.push(receipt);
        if(!reply.ok||!receipt.pixels_read||!['reviewed','reviewed_native','reviewed_roi_invalid'].includes(receipt.review_status)) return {...base,status:'visual_verification_unavailable',reason:reply.code ?? 'PIXEL_REVIEW_INVALID',detail:reply.reason ?? null};
        const review=receipt.review;
        if(!review.needs_recrop && !review.edge_truncation && !boundary.edge_contact) break;
        const next=adjustedRegion(region,review.suggested_region) ?? (boundary.edge_contact ? adjustedRegion(region,WHOLE) : null);
        if(!next) break;
        const bound=encloseLayoutObject(next,layout.find(p=>p.page_idx===page-1)?.blocks ?? []);
        receipt.next_region=bound.region;receipt.layout_support=bound.support;
        region=bound.region;
      } catch(error) {
        if(session.signal?.aborted) throw error;
        return {...base,status:'visual_verification_unavailable',reason:error.code ?? 'PIXEL_RENDER_FAILED'};
      }
    }
  }
  const last=new Map(base.attempts.map(a=>[a.page,a]));
  const unresolved=[...last.values()].filter(a=>a.review.needs_recrop||a.review.edge_truncation||a.boundary?.edge_contact||a.review.uncertainty?.length||a.observation_uncertainty?.length).map(a=>a.page);
  return {...base,status:unresolved.length||base.pending_pages.length ? 'visual_review_needs_attention':'visual_review_complete',unresolved_pages:unresolved,
    meaning:'Actual pixel-model observation of listed regions; not an independent guarantee that extracted content is correct.'};
}

/** Review only pixels already returned by read's authorized leaf; never reopen a guessed source path. */
export async function reviewAttachments(result,{source,intent='',signal,host,reviewer}={}) {
  const files=Array.isArray(result.content) ? result.content.filter(p=>p.type==='file'&&p.mime?.startsWith('image/')) : [];
  if(!files.length) return result;
  const attempts=[];
  const sourceEvidence=result.metadata?.image_views ?? result.metadata ?? {};
  let documentSource=null;
  if(typeof source==='string' && path.isAbsolute(source) && path.dirname(source)===path.resolve(RENDER_DIR)) {
    try {
      const metadata=JSON.parse(await fs.readFile(source+'.source.json','utf8'));
      const bytes=await fs.readFile(source);
      if(metadata.schema===1 && metadata.image_sha256===sha256Bytes(bytes)) documentSource=metadata;
    } catch { /* Legacy images lack a verified document locator; never infer one from the filename. */ }
  }
  for(const [index,file] of files.slice(0,4).entries()) {
    checkCancelled(signal);
    const match=/^data:(image\/[\w.+-]+);base64,([A-Za-z0-9+/=]+)$/.exec(file.uri ?? '');
    if(!match||match[2].length>10*1024*1024) {attempts.push({status:'visual_verification_unavailable',reason:'INVALID_PIXEL_ATTACHMENT'});continue;}
    const bytes=Buffer.from(match[2],'base64'),sha=sha256Bytes(bytes);
    const directory=path.join(CAS,'visual-review',sha),target=path.join(directory,match[1]==='image/png'?'pixels.png':'pixels.jpg');
    await mkdirp(directory);await atomicWriteFile(target,bytes);
    const reply=reviewer ? await reviewer({path:target,signal,host,intent}) : {ok:false,code:'VISUAL_REVIEWER_UNAVAILABLE'};
    const page=reply.visual_pages?.[0];
    const boundary=await checkPixelBoundary(target,{stage:async()=>({work:directory}),signal});
    attempts.push({index,source,source_sha256:sourceEvidence.source_sha256 ?? null, source_coordinate_space:sourceEvidence.coordinate_space ?? null, source_dimensions:sourceEvidence.source_width ? [sourceEvidence.source_width,sourceEvidence.source_height] : null,image_sha256:sha,image_path:target,
      view:sourceEvidence.views?.[index] ?? null,remote_job_id:reply.remote_job ?? null,engine:reply.engine ?? null,parser:reply.parser ?? null,model:reply.model ?? null,compute_device:reply.compute_device ?? null,reviewer_session_id:reply.reviewer_session_id ?? null,receipt_id:reply.receipt_id ?? null,native_review:reply.native_review ?? null,
      boundary, observation_uncertainty:page?.uncertainty ?? [],
      status:reply.ok&&page?.pixels_read&&['reviewed','reviewed_native','reviewed_roi_invalid'].includes(page.review_status)?page.review_status:'visual_verification_unavailable',
      review:page?.review ?? null,...(!reply.ok?{reason:reply.code,detail:reply.reason ?? null,native_error_tag:reply.native_error_tag ?? null}: {})});
  }
  const review={source_document:documentSource,status:attempts.some(a=>a.status==='visual_verification_unavailable')?'visual_verification_unavailable':attempts.some(a=>a.status==='reviewed_roi_invalid'||a.boundary?.edge_contact||a.review?.edge_truncation||a.review?.needs_recrop||a.review?.uncertainty?.length)?'visual_review_needs_attention':'visual_pixels_reviewed',attempts,pending_images:Math.max(0,files.length-4),
    meaning:'Actual model observations; inspect uncertainties and boundaries before acceptance.'};
  const text={type:'text',text:'Native visual review of the exact returned pixel attachments:\n'+JSON.stringify(review)};
  return {...result,content:[...(Array.isArray(result.content)?result.content:[]),text],metadata:{...result.metadata,visual_review:review}};
}
