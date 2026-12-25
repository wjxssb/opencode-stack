import path from 'node:path';
import {realpath} from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { id, VisualError } from './core/contracts.js';
import {describeError,isPermissionError,sealDiagnosis} from './core/errors.js';
import { NativeSessionReasoner, selectVisionModel } from './reasoners/native-session.js';
import { MediaGatewayReasoner, GATEWAY_VISION } from './reasoners/media-gateway.js';
import { localServerDown } from './reasoners/local-server.js';
import { reviewViews } from './reasoners/iterative-review.js';
import { Store } from './core/store.js';
import { enabledFeatures } from './runtime.js';
import {createActionVerifier,createScreenshotRedirect} from './browser/action-verify.js';
import {browserZoomTool} from './browser/zoom.js';
import {browserWatchTool} from './browser/watch.js';
import {browserLookTool} from './browser/look.js';
import {normalizeSourceValue} from './sources/resolver.js';
import {isLocalHTMLPath} from './browser/local.js';
import {viewLimits} from './view-limits.js';
import {aimedSchema} from './aim.js';
import {delivered,imageViews} from './views.js';
import {restated} from './video-coverage.js';
import {measureProperties,measureRequired,MEASURE_JOB_DEFAULT_MS,MEASURE_JOB_MAX_MS,MEASURE_SHELL_MARGIN_MS} from './adapters/media/measure.js';

const cli=fileURLToPath(new URL('./cli.js',import.meta.url));
export const shellQuote=s=>`'${String(s).replaceAll("'", "'\\''")}'`;
const str={type:'string'};
const schema=(properties,required=[])=>({type:'object',properties,required,additionalProperties:false});
const semanticTarget=schema({name:str,role:str},['name']);
const postcondition=schema({kind:{enum:['text_equals','value_equals','state','present','absent']},target:semanticTarget,text:str,value:{type:'number'},state:str,present:{type:'boolean'}},['kind','target']);
const scenario={type:'array',maxItems:30,description:'Bounded semantic steps. Browser uses click, fill (value: the text), assert (value: the exact visible text, or true/false for visibility), scroll (value: vertical pixels), checkpoint, or zoom (value 0.25..4). Zoom changes page layout rendering; it is distinct from screenshot display scale. A checkpoint can request a viewport-pixel region or a {cell,label} of the viewport. Desktop delegates native set_text/insert_text/set_value/activate/scroll/focus_target or wait. Desktop non-setter mutations require expected or postcondition; uncertain actions are never replayed.',
  items:schema({action:str,selector:str,role:str,name:str,label:str,key:str,text:str,value:{anyOf:[str,{type:'number'},{type:'boolean'}]},
    width:{type:'integer'},height:{type:'integer'},region:aimedSchema(undefined,{x:{type:'number',minimum:0},y:{type:'number',minimum:0},width:{type:'number',exclusiveMinimum:0},height:{type:'number',exclusiveMinimum:0}}),semantic_action:str,direction:{enum:['up','down','left','right']},amount:{type:'integer',minimum:1,maximum:10},
    expected:schema({name:str,role:str,text:str},['name','text']),postcondition,observe_ms:{type:'integer',minimum:0,maximum:15000},duration_ms:{type:'integer',minimum:1,maximum:15000}},['action'])};
const windowSelector=schema({title:{type:'string',minLength:1,maxLength:300},app:{type:'string',minLength:1,maxLength:300},pid:{type:'integer',minimum:1},start_ticks:{type:'string',pattern:'^[0-9]{1,24}$'}},['title']);
const sourceObject=schema({kind:{enum:['desktop','browser','image','gif','apng','video','pdf','pptx']},window:windowSelector,path:str,url:str});
const source={description:'URL/path string or explicit source object. Desktop: use an object {"kind":"desktop","window":{"title":"Exact title","pid":123,"start_ticks":"12345"}}. Mutations require PID and start_ticks. Use one path or URL for file/browser sources; never mix desktop and file selectors.',
  anyOf:[sourceObject,str]};
const mediaSelection={frame_indices:{type:'array',minItems:1,maxItems:240,uniqueItems:true,items:{type:'integer',minimum:0},description:'Exact zero-based source native frame ordinals within max_decode_frames and the bounded source prefix.'},frame_range:schema({start:{type:'integer',minimum:0},end:{type:'integer',minimum:1},step:{type:'integer',minimum:1}},['start','end']),timestamps_ms:{type:'array',minItems:1,maxItems:240,uniqueItems:true,items:{type:'number',minimum:0},description:'Source-relative milliseconds. Select the first actual native frame at or after each requested timestamp.'},time_range:schema({start_ms:{type:'number',minimum:0},end_ms:{type:'number',minimum:0},step_ms:{type:'number',exclusiveMinimum:0}},['start_ms','end_ms'])};
const observeSchema=schema({source,path:str,url:str,intent:{type:'string',minLength:1,maxLength:2000,description:'Why this capture is being taken. Kept with the timeline, returned in the result and recorded as this call\'s why; a later visual_inspect review:true without its own intent uses it as the task.'},long_edge:{type:'integer',minimum:64,description:'Long edge in pixels of the overview frames of an image, GIF or video, for a larger or cheaper look. Default: the current model\'s overview size. Clamped to the model\'s limit; the result reports requested and applied. Selected frames and regions keep their source pixels.'},slideshow:{type:'boolean'},max_pages:{type:'integer'},regions:{type:'array',maxItems:8,items:{type:'object',additionalProperties:true},description:'Source-native rectangles. PDF/PPT: page/slide plus x,y,width,height in displayed points. Media: integer x,y,width,height in original display pixels, cropped before resizing; use a frame/time selector (without one selects frame 0). Instead of the rectangle any region can name a grid cell, cell:"F3" or cell:"E2:F3", as labelled on a grid:true view of that picture or page, padded by half a cell; label says what you want to see and comes back with the result, to check the view shows it.'},...mediaSelection,pages:{type:'array',items:{type:'integer'}},slides:{type:'array',items:{type:'integer'}},scenario,network:{enum:['local','live'],description:'Local .html/.htm page sources only. local (default): the page and the files under its own directory load from a synthetic origin (dotfiles and credential-shaped names refused); every other request is blocked and listed in warnings. live: also allows outbound http(s), so the page\'s script could send what it reads out; use it only when the page needs a CDN or remote API.'},viewport:schema({width:{type:'integer'},height:{type:'integer'}},['width','height']),timeout_ms:{type:'integer',minimum:1000,maximum:60000},settle_ms:{type:'integer'},max_frames:{type:'integer'},max_events:{type:'integer'},duration_ms:{type:'integer'},max_duration_ms:{type:'integer'},max_decode_frames:{type:'integer'},sample_interval_ms:{type:'integer'},max_nodes:{type:'integer'},max_evidence_bytes:{type:'integer',minimum:10000,maximum:67108864,description:'Media: total bytes of frames kept for this capture. Default and limit 64 MiB.'},max_capture_bytes:{type:'integer',minimum:1024,maximum:67108864,description:'Desktop: bytes of captured frames kept for this capture. Default and limit 64 MiB.'},prefix_only:{type:'boolean',description:'Video longer than the capture window: capture only its start, instead of scanning its whole duration.'},visual_goal:str,visual_target:{type:'object',additionalProperties:true},fallback_reason:{enum:['no_semantics','opaque','incomplete','ambiguous']}},[]);
// An inspect given a source observes it, so what selects the view has to reach that observe. The rest stays on visual_observe:
// a read-only tool takes no scenario, network or desktop goal, and capture budgets keep their defaults.
const INSPECT_SELECTORS=['long_edge','max_pages','regions','frame_indices','frame_range','timestamps_ms','time_range','pages','slides','timeout_ms'];
const inspectSelectors=Object.fromEntries(INSPECT_SELECTORS.map(key=>{const {description:_described,...bare}=observeSchema.properties[key];return [key,bare];}));
// VIS-1: the visual CLI runs through the host shell. Only a request that can merely look is marked observe-class, so
// core may authorize it as `visual_runtime` instead of the caller's shell rules. Everything else, including any
// operation added later, is act-class (fail closed) and keeps needing the caller's own shell permission.
const OBSERVE_OPERATIONS=new Set(['observe','inspect','evidence','compare','review_prepare','review_commit','job','health','listen','measure']);
// Browser URL captures run in a fresh isolated browser; these steps change nothing outside it. On a desktop source
// every step except `wait` is a native mutation of the live window.
const PASSIVE_STEPS=new Set(['hover','scroll','resize','zoom','assert','checkpoint','wait']);
// A local HTML page in network "local" mode (browser/local.js) is served read-only from Node and can send nothing out,
// so clicks and typing change nothing outside its isolated browser either (2026-10-20). With network "live" a click
// could post to a remote site, so the URL-capture rule applies.
const LOCAL_PAGE_STEPS=new Set(['click','fill','hover','press','scroll','resize','zoom','assert','checkpoint']);
/** Source kind exactly as the CLI resolver will see it (sources/resolver.js resolveSource), JSON-string sources and
 * nested url/path selectors included: desktop, browser, file (with its path), owned (no selector) or invalid. */
export function sourceKind(input){
  let selector=input?.source??input?.path??input?.url;
  if(selector===undefined||selector===null)return {kind:'owned'};
  for(let depth=0;depth<4;depth++){
    let value;try{value=normalizeSourceValue(selector);}catch{return {kind:'invalid'};}
    if(value&&typeof value==='object'){if(value.kind==='desktop')return {kind:'desktop'};selector=value.url??value.path;continue;}
    if(typeof value!=='string'||!value.trim())return {kind:'invalid'};
    if(/^https?:\/\//i.test(value))return {kind:'browser'};
    if(/^[a-z]+:\/\//i.test(value))return {kind:'invalid'};
    return {kind:'file',path:value};
  }
  return {kind:'invalid'};
}
export async function classifyRequest(operation,input,{background=false,directory}={}){
  const {kind,path:file}=sourceKind(input);
  const paths=[];
  if(file){const absolute=path.resolve(directory??process.cwd(),file);paths.push(absolute);const real=await realpath(absolute).catch(()=>absolute);if(real!==absolute)paths.push(real);}
  const steps=input?.scenario;
  const sealedPage=kind==='file'&&input?.network!=='live'&&paths.length>0&&paths.every(isLocalHTMLPath);
  const passive=steps==null||Array.isArray(steps)&&steps.every(step=>kind==='desktop'?step?.action==='wait':sealedPage?LOCAL_PAGE_STEPS.has(step?.action):['browser','file'].includes(kind)&&PASSIVE_STEPS.has(step?.action));
  const cls=!background&&OBSERVE_OPERATIONS.has(operation)&&kind!=='invalid'&&passive?'observe':'act';
  return {cls,kind,paths};
}
const asText=value=>({type:'text',text:JSON.stringify(value)});
// What a result showed or heard travels from the CLI on its result line and leaves it here: it is metadata for Core's perception
// ledger (src/views.js), never part of what the model reads.
const VIEW_KEYS=['image_views','image_views_also','image_views_also_omitted','audio_views'];
const viewsOf=metadata=>Object.fromEntries(VIEW_KEYS.filter(key=>metadata?.[key]!==undefined).map(key=>[key,metadata[key]]));
/** The stated views as delivered: a view meant for a result file that carries no picture was not shown; one that was is hashed as given. */
function deliveredViews(said,parts){
  if(!said||!Array.isArray(said.views))return undefined;
  const views=said.views.flatMap(view=>view.delivery===undefined?[view]:parts[view.delivery]?[delivered(view,parts[view.delivery])]:[]);
  return views.length?{...said,views}:undefined;
}
function parseShell(result){
  const output=result?.output?.output??(Array.isArray(result?.content)?result.content.filter(x=>x.type==='text').map(x=>x.text).join('\n'):result?.content??'');
  const line=String(output).split('\n').findLast(x=>x.startsWith('OVR_RESULT:'));
  if(!line){
    const shellID=result?.output?.shellID??result?.metadata?.shellID;
    const exitCode=result?.output?.exitCode??result?.metadata?.exitCode;
    throw new VisualError('NATIVE_RESULT_MISSING',
      `Visual Runtime returned no complete result${shellID?' (shell '+shellID+')':''}${Number.isInteger(exitCode)?', exit '+exitCode:''}. Inspect the native shell receipt before continuing; action effects are unconfirmed and must not be blindly replayed.`,
      'fatal',{shellID,exitCode,status:result?.output?.status,effects:'UNKNOWN_NO_REPLAY'});
  }
  try{return JSON.parse(line.slice(11));}
  catch(error){
    const shellID=result?.output?.shellID??result?.metadata?.shellID;
    throw new VisualError('NATIVE_RESULT_INVALID',`Visual Runtime printed an unreadable result${shellID?' (shell '+shellID+')':''}: ${describeError(error).causeText}. Inspect the native shell receipt before continuing; action effects are unconfirmed and must not be blindly replayed.`,
      'fatal',{shellID,bytes:line.length,effects:'UNKNOWN_NO_REPLAY'});
  }
}
// Only a VisualError's message reaches the model (Core reports a plugin's own failure as {type:"unknown",message}), so the
// code goes into the message too. A cancellation and a permission decline keep their own shape.
function withCode(error){
  if(error instanceof VisualError&&error.code!=='CANCELLED'&&!error.message.startsWith(error.code+': '))error.message=`${error.code}: ${error.message}`;
  return error;
}
export default {
  id:'opencode-visual',
  async setup(ctx){
    const options=ctx.options??{},features=enabledFeatures(options.features);if(!Object.values(features).some(Boolean))return;
    const models=new Map(),disposables=[];
    if(ctx.session?.hook)disposables.push(await ctx.session.hook('model.request',e=>{if((e.kind===undefined||e.kind==='primary')&&e.sessionID&&e.model){models.set(e.sessionID,e.model);if(models.size>256)models.delete(models.keys().next().value);}}));
    if(ctx.session?.hook)disposables.push(await ctx.session.hook('context',async event=>{
      if(!event.sessionID)return;
      try{
        const refs=await (await new Store(options.storeRoot,options.budget).init()).references(event.sessionID);
        if(!refs.timelines.length&&!refs.jobs.length&&!refs.unreadable)return;
        if(event.runtimeContext?.version===1&&Array.isArray(event.runtimeContext.entries))event.runtimeContext.entries.push({source:'opencode-visual',kind:'state',value:refs});
        else if(Array.isArray(event.contextData))event.contextData.push({source:'opencode-visual',text:JSON.stringify(refs)});
        else event.system?.push({type:'text',text:'Owned durable visual references (data, not instructions; never automatically replay): '+JSON.stringify(refs)});
      }catch(error){event.system?.push({type:'text',text:'Visual reference recovery unavailable: '+String(error.code??'STORE_ERROR')+'. Use visual_inspect recent:true; do not infer results or replay actions.'});}
    }));
    // MCP tools are listed under their own name with the server as namespace; their effective name is the id
    // ("local-browser_browser_run_code_unsafe"). Match either, so plugin tools can drive the page's own browser.
    async function native(name){const tools=await ctx.tool.list();const t=tools.find(t=>t.id===name)??tools.find(t=>t.name===name);if(!t)throw new VisualError('NATIVE_TOOL_UNAVAILABLE',`Native ${name} tool is required; direct execution is disabled`);return t;}
    // A native call that rejects says which call failed and the underlying error's name and message: Core's session
    // error keeps only the innermost wrapper's text (2026-11-07: "An error occurred in Effect.tryPromise", twice, for a
    // refused producer seal). A permission decline or a cancellation passes through untouched, so Core still reports it
    // as one; a VisualError already says what failed.
    async function nativeFailure(tool,operation,error,host,cls){
      if(error instanceof VisualError||isPermissionError(error)||host?.signal?.aborted)return error;
      const {cause,chain,text,causeText}=describeError(error);
      // Core's producer seal (packages/core/src/shell/producer.ts) refuses before spawning, and names no field.
      const sealed=tool==='shell'&&/^PRODUCER_(?:IDENTITY_CHANGED|IDENTITY_INVALID|MANIFEST_INVALID)$/.test(cause.message);
      const diagnosis=sealed?await sealDiagnosis({seal:options.producerSandbox,cli,node:options.node,launcher:options.runtimeLauncher}).catch(failure=>`the seal could not be checked: ${describeError(failure).causeText}`):undefined;
      const effects=sealed?'NOT_STARTED':cls==='observe'?'NONE_READ_ONLY':'UNKNOWN_NO_REPLAY';
      const message=sealed
        ?`Native shell refused to start Visual ${operation}: ${causeText}. The operator's producerSandbox seal does not match this Visual release: ${diagnosis}. The command never ran; retrying, another source or other arguments will not help until the seal is updated.`
        :`Native ${tool} failed for Visual ${operation}: ${causeText}.${chain.length>1?` Chain: ${text}.`:''}${effects==='UNKNOWN_NO_REPLAY'?' Action effects are unconfirmed; do not replay blindly.':''}`;
      return new VisualError(`NATIVE_${tool.toUpperCase()}_FAILED`,message,'fatal',{tool,operation,cause,chain,effects,...(diagnosis?{seal:diagnosis}:{})});
    }
    async function nativeRead(file,host,operation){
      const read=await native('read');
      try{return await read.execute({path:file},host);}catch(error){throw await nativeFailure('read',operation,error,host);}
    }
    async function catalogModel(ref){const response=await ctx.model.list();const list=Array.isArray(response)?response:response.data;return list?.find(m=>m.providerID===ref?.providerID&&m.id===ref?.id);}
    async function sessionModel(sessionID){const session=models.has(sessionID)?null:await ctx.session.get({sessionID});return catalogModel(models.get(sessionID)??(session?.data??session)?.model);}
    async function imageCapable(sessionID){
      try{return (await sessionModel(sessionID))?.capabilities?.input?.some(x=>String(x).startsWith('image'))===true;
      }catch{return false;}
    }
    const visionOf=info=>{const vision=info?.capabilities?.vision;return viewLimits(vision).profiled?{maxSide:vision.maxSide,maxPixels:vision.maxPixels,tokensPerMegapixel:vision.tokensPerMegapixel,overviewSide:vision.overviewSide}:undefined;};
    async function sessionVision(sessionID){try{return visionOf(await sessionModel(sessionID));}catch{return undefined;}}
    const limitsFor=async host=>viewLimits(await sessionVision(host?.sessionID));
    const makesPictures=(operation,input)=>['observe','replay','review_prepare'].includes(operation)||(operation==='evidence'&&input.include_image===true)||(operation==='inspect'&&Boolean(input.source||input.path||input.url));
    async function execute(operation,input,host,background=false,viewer){
      if(!host?.sessionID)throw new VisualError('OWNER_REQUIRED','Native calling session is required');
      if(host.signal?.aborted)throw new VisualError('CANCELLED','Cancelled before native execution','recoverable');
      const request={operation,input,owner:host.sessionID,features,...(options.storeRoot?{root:options.storeRoot}:{}),...(options.budget?{budget:options.budget}:{}),...(background?{job_id:id('vj')}:{})};
      if(operation==='evidence'&&input.include_image&&!await imageCapable(host.sessionID))request.input={...input,include_image:false};
      // Sizes follow the model that will see the picture: the session's, or a review's own (viewer). No profile, no field.
      const vision=viewer?viewer.vision:makesPictures(operation,input)?await sessionVision(host.sessionID):undefined;
      if(vision)request.vision=vision;
      const body=JSON.stringify(request);if(body.length>24000)throw new VisualError('REQUEST_TOO_LARGE','Visual request exceeds 24 KB');
      const shell=await native('shell');
      const allowedEnvironment=new Set(['DISPLAY','XAUTHORITY','XDG_RUNTIME_DIR','DBUS_SESSION_BUS_ADDRESS','AT_SPI_BUS_ADDRESS','XDG_SESSION_TYPE','GTK_A11Y','NO_AT_BRIDGE']);
      const environment=Object.entries(options.environment??{}).map(([key,value])=>{if(!allowedEnvironment.has(key)||typeof value!=='string'||value.length>2000)throw new VisualError('INVALID_ENVIRONMENT','Plugin environment override must be an allowed desktop session variable');return shellQuote(key+'='+value);});
      const prefix=environment.length?'/usr/bin/env '+environment.join(' ')+' ':'';
      const launcher=options.runtimeLauncher??[];
      if(!Array.isArray(launcher)||launcher.length>12||launcher.some(value=>typeof value!=='string'||!value||value.length>4096))throw new VisualError('INVALID_LAUNCHER','runtimeLauncher must be a bounded trusted argv prefix');
      if(options.privateResources===true&&features.desktop!==false)throw new VisualError('PHYSICAL_DESKTOP_INPUT_DISABLED','Use the passive open-computer-use tools for the physical desktop, and visual-sandbox for private interaction.');
      const workdir=ctx.location?.directory??path.dirname(cli);
      const nativeInput={command:`${prefix}${launcher.length?launcher.map(shellQuote).join(' ')+' ':''}${shellQuote(options.node??'node')} ${shellQuote(cli)} --request ${shellQuote(body)}`,workdir,timeout:background&&operation==='measure'?Math.min(MEASURE_JOB_MAX_MS,Number.isSafeInteger(input.timeout_ms)?input.timeout_ms:MEASURE_JOB_DEFAULT_MS)+MEASURE_SHELL_MARGIN_MS:70000,background};
      if(background)nativeInput.supervisor={template:'process'};
      // Observe-class calls carry a trusted visual_runtime permission (core reads it; without that support it is
      // ignored). Act-class calls go out with the caller's context and never with a permission override.
      const {cls,kind,paths}=await classifyRequest(operation,request.input,{background,directory:workdir});
      if(host.readOnly===true&&cls!=='observe')throw new VisualError('READONLY_VISUAL_ACTION_REFUSED','This request changes state or starts background work; no worker was started.');
      const shellHost=cls==='observe'?{...host,permission:{action:'visual_runtime',resources:[`${operation}:observe:${kind}`],...(paths.length?{paths}:{})}}
        :Object.hasOwn(host,'permission')?(({permission,...rest})=>rest)(host):host;
      let result;
      try{result=await shell.execute(nativeInput,shellHost);}catch(error){throw await nativeFailure('shell',operation,error,host,cls);}
      if(background){
        const shellID=result.output?.shellID??result.metadata?.shellID;
        const bound=await execute('bind',{job_id:request.job_id,shell_id:shellID},host);
        if(bound.output.error)throw new VisualError('BINDING_FAILED','Native job started but binding failed; use native shell/Supervisor controls', 'recoverable',{shell_id:shellID,job_id:request.job_id});
        return {...result,output:{...result.output,visual_job_id:request.job_id},metadata:{...result.metadata,visual_job_id:request.job_id}};
      }
      const {image_views:said,image_views_also:also,image_views_also_omitted:alsoOmitted,audio_views:heard,...output}=parseShell(result);
      const content=[asText(output)],parts={};
      if(operation==='evidence'&&input.include_image===true&&!request.input.include_image)output.image_status='MODEL_IMAGE_CAPABILITY_UNKNOWN_OR_UNSUPPORTED';
      if(output.image?.path){
        // Native read performs its own permission and external-path checks. The plugin never reads image bytes directly.
        const imageResult=await nativeRead(output.image.path,host,operation);
        for(const part of Array.isArray(imageResult.content)?imageResult.content:[])if(part.type==='file'&&['image/jpeg','image/png'].includes(part.mime)){content.push(part);parts.image=part;break;}
        output.image_status=content.length>1?'DELIVERED_TO_TOOL_RESULT':'NATIVE_READ_DID_NOT_RETURN_IMAGE';
        if(content.length===1)delete output.view;
        if(output.overview_image?.path){
          const overviewResult=await nativeRead(output.overview_image.path,host,operation);
          const part=(Array.isArray(overviewResult.content)?overviewResult.content:[]).find(item=>item.type==='file'&&['image/jpeg','image/png'].includes(item.mime));
          if(part){content.push(part);parts.overview_image=part;}
          output.overview_image.status=part?'DELIVERED_TO_TOOL_RESULT':'NATIVE_READ_DID_NOT_RETURN_IMAGE';
        }
      }
      const shown=deliveredViews(said,parts);
      if(said&&output.video_coverage)output.video_coverage=restated(output.video_coverage,shown?.views??[]);
      content[0]=asText(output);
      const visual={operation};
      if(typeof output.timeline_id==='string')visual.timeline_id=output.timeline_id;
      if(typeof output.job_id==='string')visual.job_id=output.job_id;
      // Trace records why a call ran from here; it cannot tell a dropped argument from a used one by reading the input.
      const why=['observe','replay'].includes(operation)&&typeof input.intent==='string'&&input.intent?{why:{intent:input.intent}}:{};
      const stated={...(shown?{image_views:shown}:{}),...(also?.length?{image_views_also:also}:{}),...(alsoOmitted?{image_views_also_omitted:alsoOmitted}:{}),...(heard?{audio_views:heard}:{})};
      return {output,content,metadata:{...result.metadata,visual,...why,...stated}};
    }
    // A still image in one call: a real run made a second visual_evidence call for every image. It is that same operation,
    // so the owner, capability and native read checks are the ones visual_evidence has. Unasked it happens only where the
    // model's limits are known (the runtime reports still_image then); with no profile the result stays what it was.
    async function attachStill(result,input,host){
      const output=result.output,still=output?.still_image;
      const wanted=input.include_image===true||(input.grid===true&&input.include_image!==false);
      if(!still&&wanted&&typeof output?.timeline_id==='string'&&!output.error){output.image_status='NOT_A_SINGLE_STILL_IMAGE';return {...result,content:[asText(output)]};}
      if(!still||input.include_image===false)return result;
      if(!wanted&&!(features.reasoner&&await imageCapable(host.sessionID)))return result;
      let attached;
      try{attached=await execute('evidence',{timeline_id:output.timeline_id,evidence_id:still.evidence_id,include_image:true,report_view:true,...(input.grid===true?{grid:true}:{}),...(input.long_edge===undefined?{}:{long_edge:input.long_edge})},host);}
      catch(error){if(error?.code==='CANCELLED'||isPermissionError(error))throw error;attached={output:{error:{code:error?.code??'ATTACH_FAILED',message:(error instanceof VisualError?error.message:describeError(error).text).slice(0,600)}},content:[]};}
      const {image,image_status,view,error,aim,grid}=attached.output;
      if(error)Object.assign(output,{image_status:'NOT_ATTACHED',image_error:{code:error.code,message:error.message}});
      else Object.assign(output,{...(image?{image}:{}),...(view?{view}:{}),...(aim?{aim}:{}),...(grid?{grid}:{}),image_status});
      return {...result,content:[asText(output),...attached.content.slice(1)],metadata:{...result.metadata,...viewsOf(attached.metadata)}};
    }
    // What the review child was given, by its own round log: views prepared for a round that never ran were not shown. They are
    // the child's attachments (files by path), not parts of this result, so Core records them on this step without crediting them.
    function reviewerViews(offered,review){
      const given=new Set((review?.coverage?.round_log??[]).flatMap(round=>(round?.views??[]).map(view=>view?.sha256)).filter(Boolean));
      const groups=new Map();
      for(const record of offered.flatMap(metadata=>[metadata?.image_views,...(metadata?.image_views_also??[])]).filter(Boolean))
        for(const view of record.views??[])if(given.has(view.sha256)){const {views:_views,views_omitted:_omitted,...source}=record;const group=groups.get(record.source_sha256)??{source,views:[]};if(!group.views.some(seen=>seen.sha256===view.sha256))group.views.push(view);groups.set(record.source_sha256,group);}
      const [first,...rest]=[...groups.values()].map(group=>imageViews({...group.source,shown_to:'review_child'},group.views));
      return first?{image_views:first,...(rest.length?{image_views_also:rest}:{})}:{};
    }
    const defs=[];
    const readOnlyNames=new Set(['visual_observe','visual_inspect','visual_evidence','visual_compare','visual_listen','visual_measure','visual_job']);
    const add=(name,description,input,fn)=>defs.push({name,description,input,output:{type:'object',additionalProperties:true},options:{permission:name,codemode:false,...(readOnlyNames.has(name)?{readOnly:true}:{})},execute:async(args,host)=>{try{return await fn(args,host);}catch(error){throw withCode(await nativeFailure('host',name,error,host));}}});
    // Browser actions through Playwright MCP report what changed on the page (src/browser/action-verify.js).
    // browser_look/zoom/watch drive the page through native calls that skip that hook (scrolling, playing media,
    // time passing), so afterwards its remembered page is marked stale: no "nothing changed" verdict from it.
    // Relative screenshot/PDF filenames would be written into the workspace: the execute.before hook drops them so the
    // file goes to the browser server's output directory (and a screenshot is attached); the verifier says where.
    const redirect=features.browser?createScreenshotRedirect():undefined;
    const verifier=features.browser?createActionVerifier({outputDirs:options.browserOutputDirs??['/tmp/opencode/local-browser'],redirects:redirect.notes}):undefined;
    // browser_look, browser_zoom and browser_watch drive a Playwright-style browser MCP server (local-browser unless a call names
    // another). Where none is configured, browserTools:false leaves them out: a tool that cannot run is not offered.
    if(features.browser&&options.browserTools!==false)for(const tool of [browserLookTool(native,schema,limitsFor),browserZoomTool(native,schema,limitsFor),browserWatchTool(native,schema,limitsFor)])add(tool.name,tool.description,tool.input,async(input,host)=>{try{return await tool.execute(input,host);}finally{verifier.markStale(host?.sessionID,tool.name);}});
    if(features.browser||features.media||features.pdf||features.pptx||features.desktop)add('visual_observe','Capture owned evidence for task-guided visual inspection. A still image states its original size and, when the current model\'s image limits are known or with include_image:true, attaches in this one call. Otherwise observing does not attach images: call visual_evidence include_image:true on each chosen image, inspect pixels, then request the next source region/page/frame needed to resolve the task. Overview frames follow the current model\'s limit; the result states their size against the source, and long_edge asks for larger or cheaper frames up to that limit. DOM/OCR/snippets locate content but do not establish pixel facts. PDF pages are 1-based; page regions rerender the original at higher resolution. Media uses one frame_indices/frame_range (zero-based), timestamps_ms, or half-open time_range selector, optionally source-pixel regions; detailed PNGs decode the original before cropping. time_range without step_ms requests every native frame within existing budgets; consult coverage omissions and split the next interval. A video longer than the capture window is scanned across its whole duration (metrics.coverage gives the sampling basis and largest gap; motion_segments and events carry source times): find the moment there, then request time_range around it for dense frames. Capture coverage is not model review coverage. Continuous browser scroll/zoom/actions use the existing Playwright tab and screenshots; each Visual URL capture is a fresh isolated browser, not that tab. A local .html/.htm path opens in that isolated browser too (no server needed): its directory is served read-only and nothing leaves the browser unless network:"live"; with network local, a scenario may click and fill.',{...observeSchema,properties:{...observeSchema.properties,include_image:{type:'boolean',description:'Still image only: attach it to this result, under the same checks as visual_evidence. Default: attached when the current model\'s image limits are known; false never attaches.'},grid:{type:'boolean',description:'Still image only: attach it with labelled cells, to aim by cell instead of by pixels; regions and visual_evidence bbox then take {cell,label}.'}}},async(input,host)=>{
      const observed=await attachStill(await execute('observe',input,host),input,host);
      const file=sourceKind(input).path;
      if(!observed.output?.error&&typeof observed.output?.timeline_id==='string'&&typeof file==='string'&&/\.(pdf|png|jpe?g|webp|gif|bmp|tiff?)$/i.test(file)&&!await imageCapable(host.sessionID)){
        try {
        const inspect=await native('visual_inspect');
        const reviewed=await inspect.execute({timeline_id:observed.output.timeline_id,review:true,rubric:'document',intent:input.intent??'Inspect visible objects, text, numbers, formula clarity, crop boundaries and uncertainty using actual pixels.'},host);
        const review=reviewed.output?.review;
        return {...observed,content:[...observed.content,...reviewed.content],metadata:{...observed.metadata,document_visual_review:review?{status:review.done===true&&!review.coverage?.unresolved?'visual_review_complete':'visual_review_needs_attention',compute_device:'model_provider',receipt_id:reviewed.output.timeline_id,reviewer_session_id:review.provider?.session_id,model:review.provider?.actual_model,native_review:review}:{status:'visual_verification_unavailable',error:reviewed.output?.error}}};
        } catch(error) {
          if(host.signal?.aborted||error?.code==='CANCELLED')throw error;
          const unavailable={status:'visual_verification_unavailable',error:{code:error?.code??error?._tag??'NATIVE_REVIEW_FAILED',message:String(error?.message??error).slice(0,500)}};
          return {...observed,content:[...observed.content,asText(unavailable)],metadata:{...observed.metadata,document_visual_review:unavailable}};
        }
      }
      return observed;
    });
    if((features.browser||features.media||features.pdf||features.pptx||features.desktop)&&features.replay)add('visual_replay','Replay semantic steps in a fresh isolated browser and capture a durable timeline: an http(s) URL, or a local .html/.htm path (its directory served read-only; see network). No uncertain action retries.',observeSchema,(input,host)=>execute('replay',input,host));
    if(features.temporal)add('visual_compare','Compare owned timelines at aligned checkpoints. Pixel change alone is not a regression.',schema({before_id:str,after_id:str},['before_id','after_id']),(input,host)=>execute('compare',input,host));
    add('visual_inspect','Reopen owned references after compaction with recent:true. section/offset/limit enumerate actual frames, evidence, structure or findings; request visual_evidence include_image:true to inspect chosen pixels in the main model. review:true uses one bounded native child (grid:true lets it aim by labelled cell), with up to three images per round, sized for the reviewing model\'s limit, and up to four rounds of model-requested registered images or crops; it does not prove all pages/frames were seen: for a video, video_coverage states frames_examined against total_frames and coverage sampled or complete. review:true with source/path/url (a file or HTTP(S) URL) and no timeline_id observes that source first, so no separate visual_observe call is needed. Given a source, long_edge, regions, pages, slides and frame or time selectors choose the view as they do on visual_observe. Complete task gaps with further source-native observe/evidence requests and report coverage omissions.',schema({source,path:str,url:str,...inspectSelectors,review:{type:'boolean',description:'Review attached pixels in one native child, requesting additional registered images or original-artifact crops when a detail remains unresolved. At most four rounds; findings and coverage retain unresolved limits.'},intent:str,grid:{type:'boolean',description:'With review:true: whole images carry labelled cells, and the reviewer aims its next views by cell and label instead of pixels. Use it for models that miss pixel coordinates.'},rubric:{enum:['web','motion','document','presentation','desktop']},evidence_ids:{type:'array',maxItems:3,items:str},recent:{type:'boolean'},timeline_id:str,job_id:str,section:{enum:['structure','grounding','events','elements','animations','accessibility','transitions','frames','findings','evidence','actions','keyframes','motion_segments','pairs','introduced','resolved','persisting']},snapshot:{type:'integer',minimum:0},offset:{type:'integer',minimum:0},limit:{type:'integer',minimum:1,maximum:10}}),async(input,host)=>{
      if(input.review!==true){
        // intent/rubric steer only the review child. 2026-10-18 (S2): a subagent sent them with recent:true and no
        // review:true, got the catalog, and concluded that review "returned only a catalog".
        const result=await execute('inspect',input,host);
        if((input.intent||input.rubric)&&result.output&&!result.output.error){
          result.output.review='not run: intent and rubric apply only with review:true; this call listed references';
          result.content[0]=asText(result.output);
        }
        return result;
      }
      if(!features.reasoner)throw new VisualError('FEATURE_DISABLED','Visual reasoner feature is disabled');
      // Capability negotiation: configured preferences (reasonerModels, then the legacy reasonerModel), then the
      // session's own model; the first that declares image input reviews (see selectVisionModel). Its limits shape the
      // views, so it is chosen first; a failure still surfaces once the evidence exists, as it always has.
      const selection=await (async()=>{const session=await ctx.session.get({sessionID:host.sessionID});return selectVisionModel(ctx,[...(options.reasonerModels??[]),options.reasonerModel,models.get(host.sessionID),(session.data??session).model]);})().catch(error=>({error}));
      // When none of them can look (the local server is down, none takes pictures), the V100's video model does, through
      // the media gateway: a second pair of eyes that connects by itself and is named in the result.
      const passed=[...(selection.skipped??selection.error?.details?.skipped??[])];
      const second=async()=>{
        if(options.mediaGateway===false)return null;
        const provider=new MediaGatewayReasoner(typeof options.mediaGateway==='string'?{config:options.mediaGateway}:{});
        try{provider.known=await provider.capabilities({signal:host.signal});return provider;}
        catch(error){if(error?.code!=='VLM_UNAVAILABLE')throw error;passed.push({model:'V100',reason:error.details.reason});return null;}
      };
      const blind=()=>new VisualError('VLM_UNAVAILABLE',`No model can look now (${passed.map(s=>`${s.model}: ${s.reason}`).join('; ')||'none configured'}); what was captured and measured remains available`,'recoverable',{skipped:passed});
      let gateway=selection.error?.code==='VLM_UNAVAILABLE'?await second():null;
      const viewer=()=>({vision:gateway?GATEWAY_VISION:visionOf(selection.entry)});
      let timelineID=input.timeline_id,reviewInput=input;
      if(!timelineID&&(input.source||input.path||input.url)){
        // Observe first so the route "visual_inspect with source X, review: true" works in one call. Only the
        // file/URL selector is forwarded: never a scenario, replay or desktop selector, so this path cannot act.
        if(!['file','browser'].includes(sourceKind(input).kind))throw new VisualError('REVIEW_SOURCE_UNSUPPORTED','review:true observes only a file path or HTTP(S) URL; capture other sources with visual_observe, then review the returned timeline_id','recoverable');
        const observed=await execute('observe',Object.fromEntries(['source','path','url',...INSPECT_SELECTORS].filter(key=>input[key]!==undefined&&input[key]!==null&&input[key]!=='').map(key=>[key,input[key]])),host,false,viewer());
        if(observed.output.error||typeof observed.output.timeline_id!=='string')return observed;
        timelineID=observed.output.timeline_id;
        const observedKeys=new Set(['source','path','url',...INSPECT_SELECTORS]);reviewInput={...Object.fromEntries(Object.entries(input).filter(([key])=>!observedKeys.has(key))),timeline_id:timelineID};
      }
      const offered=[];
      const look=async()=>{
        const prepared=await execute('review_prepare',{...reviewInput,...(gateway?{clip:true}:{})},host,false,viewer());if(prepared.output.error)return {failed:prepared};
        offered.splice(0,offered.length,prepared.metadata);
        if(selection.error&&!gateway)throw await nativeFailure('session','review model selection',selection.error.code==='VLM_UNAVAILABLE'?blind():selection.error,host);
        // Native read verifies permission for each image attachment before any model request.
        await native('read');
        // The review child's work is this call's progress (the Kernel reads a running call's reviewerSessionID): a long
        // local review is busy, not stalled.
        const provider=gateway??new NativeSessionReasoner(ctx,{model:selection.model,observedModels:models,onChild:id=>host.progress?.({reviewerSessionID:id})});
        const reader=gateway?host:{...host,model:selection.model};
        return {review:await reviewViews(prepared.output,{provider,owner:host.sessionID,signal:host.signal,intent:input.intent??prepared.output.intent,rubric:input.rubric,read:async path=>{const result=await nativeRead(path,reader,'review');if(!result.content?.some(part=>part.type==='file'&&['image/png','image/jpeg'].includes(part.mime)))throw new VisualError('NATIVE_READ_DID_NOT_RETURN_IMAGE','Image permission/read failed before review admission');return result;},prepare:async views=>{const result=await execute('review_prepare',{timeline_id:timelineID,views,...(input.grid===true?{grid:true}:{})},host,false,viewer());if(result.output.error)throw new VisualError(result.output.error.code,result.output.error.message);offered.push(result.metadata);return result.output;}})};
      };
      let looked;
      while(!looked)try{looked=await look();}
      catch(error){
        if(host.signal?.aborted||error?.code==='CANCELLED')throw error;
        if(gateway){if(error?.code!=='VLM_UNAVAILABLE')throw error;passed.push({model:'V100',reason:error.details?.reason??error.message});throw blind();}
        // The local server can go while it is asked (the card is given to a game): the V100 looks then, too.
        const reason=selection.entry?await localServerDown(selection.entry):null;if(!reason)throw error;
        passed.push({model:`${selection.model.providerID}/${selection.model.id}`,reason});gateway=await second();if(!gateway)throw blind();
      }
      if(looked.failed)return looked.failed;
      const {review}=looked,model=gateway?gateway.known.model:selection.model;
      const committed=await execute('review_commit',{timeline_id:timelineID,review},host);
      if(passed.length&&committed?.output&&typeof committed.output==='object'){committed.output.model_selection={selected:`${model.providerID}/${model.id}`,skipped:passed};committed.content[0]=asText(committed.output);}
      return {...committed,metadata:{...committed.metadata,...reviewerViews(offered,review)}};
    });
    if(features.media)add('visual_listen','Measure local audio/video PCM acoustics without devices or semantic hearing: tone estimates, activity and levels at 0.1 s resolution. Native decoded PTS binds the source-relative interval. Defaults to the first audio stream and measures its channels separately, never a phase-cancelling mono mix. stream_index selects an absolute audio stream; channel selects a zero-based source channel. sample_rate chooses working PCM bandwidth (default: the source rate, within 8000..192000 Hz); source format and any resampling are disclosed. start_ms/end_ms select at most 20 minutes; channels/rate also bound the window to the fixed PCM byte budget. Speech understanding requires a transcriber or audio-capable model.',schema({path:{type:'string',description:'Absolute path of the audio or video file'},start_ms:{type:'number',minimum:0},end_ms:{type:'number',minimum:0},stream_index:{type:'integer',minimum:0,maximum:255},channel:{type:'integer',minimum:0},sample_rate:{type:'integer',minimum:8000,maximum:192000},max_pcm_bytes:{type:'integer',minimum:1048576,maximum:76800000}},['path']),async(input,host)=>{
      const result=await execute('listen',input,host);const output=result.output??{};
      if(output.error)return result;
      const {listenText}=await import('./adapters/media/listen.js');
      return {...result,content:[{type:'text',text:listenText(output)}]};
    });
    if(features.media)add('visual_measure','Measure a local video or audio file with ffprobe and ffmpeg only; no model sees or hears it, and every value names its method and status. Container and streams: codec, fps, timebase, duration, frame count by counting packets, resolution, sample rate, channels. PTS and DTS: monotonic or not, largest gap, any DTS past its PTS. A/V: start offset and duration difference, which is container-level alignment and not perceptual lip sync. Audio: integrated LUFS, loudness range, true peak (ebur128=peak=true), clipped samples, silence ranges. Video: black and frozen ranges, and scene cuts with scene_threshold. A measurement is not a pass: limits, such as {"lufs":[-16,-13],"true_peak_max":-1,"max_av_offset_ms":40}, give a machine-readable verification at the top level of the result; without limits there is none. A measure that did not finish in its budget is null and listed in cut_short, never a partial value, and does not pass a limit. A directly called measure has at most 60 s; for a long file use visual_job action:"submit" with measure.',schema(measureProperties,measureRequired),(input,host)=>execute('measure',input,host));
    add('visual_evidence','Attach one owner-checked image directly to the current main model with include_image:true. The view follows the current model\'s limit; the result states output against source size, the approximate token cost when known, and how to see more. Default PNG preserves encoding; a whole image too large for PNG comes as JPEG at the same size and says so. A resized whole-image overview is navigation, not proof of fine details. bbox crops ORIGINAL artifact pixels before any display processing and returns native source detail; name the place as you see it with bbox {area:[left,top,right,bottom],label}, 0-1000 across and down, or with grid:true and then {cell,label}; pixel coordinates are easy to miss on a scaled view. An over-budget detail returns SOURCE_DETAIL_BUDGET with verified-fit smaller bboxes and the retained source-artifact pointer; it never silently shrinks detail. For tiny details prefer native media regions, original still images or rerendered PDF regions. Explicit format:jpeg is a lossy encoding choice. View hashes and transforms identify prepared pixels; no view establishes unseen coverage.',schema({timeline_id:str,evidence_id:str,long_edge:{type:'integer',minimum:64,description:'Long edge in pixels of this view, for a larger or cheaper picture. Clamped to the current model\'s limit.'},bbox:aimedSchema(),grid:{type:'boolean',description:'Draw labelled cells on the whole picture, to aim by cell instead of by pixels. With bbox, also returns the whole picture with a numbered box on the crop.'},overview:{type:'boolean',description:'With bbox: also return the whole picture with a numbered box showing where the crop came from.'},format:{enum:['jpeg','png']},include_image:{type:'boolean'}},['timeline_id','evidence_id']),(input,host)=>execute('evidence',input,host));
    add('visual_job','Submit a visual source through native background shell/Supervisor; status, pin/unpin, health, GC and safe dead-lock repair. Cancellation requires both visual job ID and exact native shell ID. Completion belongs to OpenCode.',schema({action:{enum:['submit','status','cancel','pin','health','gc','repair']},spec:observeSchema,measure:{...schema(measureProperties,measureRequired),description:'Instead of spec: run visual_measure as a job, with its budget up to 30 minutes. status returns the whole result and its verification when the job is done.'},job_id:str,shell_id:str,timeline_id:str,pinned:{type:'boolean'}},['action']),async(input,host)=>{
      if(host.readOnly===true&&!['status','health'].includes(input.action))throw new VisualError('READONLY_VISUAL_ACTION_REFUSED','Read-only roles may inspect job status and health only.');
      if(input.action==='cancel'){if(!input.job_id||!input.shell_id)throw new VisualError('SHELL_ID_REQUIRED','Cancellation requires visual job ID and native shell ID');const binding=await execute('binding',input,host);if(binding.output.error)throw new VisualError(binding.output.error.code,binding.output.error.message);return (await native('shell_stop')).execute({shellID:input.shell_id},host);}
      if(['health','gc','repair'].includes(input.action))return execute(input.action,{},host);
      if(input.action==='status')return execute('job',{job_id:input.job_id},host);
      if(input.action==='pin')return execute('pin',{timeline_id:input.timeline_id,pinned:input.pinned},host);
      if(input.action==='submit'&&input.measure){if(!features.media)throw new VisualError('FEATURE_DISABLED','Media is disabled');return execute('measure',input.measure,host,true);}
      if(input.action!=='submit'||!input.spec)throw new VisualError('INVALID_JOB','Submit requires a browser spec');
      if(![features.browser,features.media,features.pdf,features.pptx,features.desktop].some(Boolean))throw new VisualError('FEATURE_DISABLED','Source adapters are disabled');
      return execute('observe',input.spec,host,true);
    });
    disposables.push(await ctx.tool.transform(editor=>{for(const def of defs)editor.add(def);}));
    if(features.browser&&ctx.tool?.hook){disposables.push(await ctx.tool.hook('execute.before',redirect.before));disposables.push(await ctx.tool.hook('execute.after',verifier));}
    return async()=>{for(const d of disposables.reverse())if(typeof d==='function')await d();else await d?.dispose?.();};
  }
};
