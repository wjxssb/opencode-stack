#!/usr/bin/env node
import { readFile } from 'node:fs/promises';
import { setPriority } from 'node:os';
import { run } from './runtime.js';
import { Store } from './core/store.js';
import { VisualError } from './core/contracts.js';
import { describeError } from './core/errors.js';
import { boundedViews, VIEWS_BYTES } from './views.js';

const controller=new AbortController();
const cancel=()=>controller.abort();process.once('SIGTERM',cancel);process.once('SIGINT',cancel);
// What a result showed or heard (src/views.js) is bounded on its own and kept whatever else is cut: it is how the kernel learns what
// the model was given. The line stays under the 50 KiB of output the native shell keeps (packages/core/src/shell.ts tool_output).
const VIEW_KEYS=['image_views','image_views_also','audio_views'];
function bounded(result){
  if(!result||typeof result!=='object'||!VIEW_KEYS.some(key=>result[key]!==undefined))return boundedResult(result);
  const views=Object.fromEntries(VIEW_KEYS.filter(key=>result[key]!==undefined).map(key=>[key,key==='image_views_also'?result[key].map(boundedViews):boundedViews(result[key])]));
  // At most twice one source's budget in all: other sources go first, whole, and their count stays.
  while(views.image_views_also?.length&&Buffer.byteLength(JSON.stringify(views))>2*VIEWS_BYTES){views.image_views_also=views.image_views_also.slice(0,-1);views.image_views_also_omitted=(views.image_views_also_omitted??0)+1;}
  const rest=Object.fromEntries(Object.entries(result).filter(([key])=>!VIEW_KEYS.includes(key)));
  return {...boundedResult(rest),...views};
}
function boundedResult(result){
  if(Buffer.byteLength(JSON.stringify(result))<=20000)return result;
  const small={...result,details_omitted:true};
  for(const key of ['evidence','findings','pairs','keyframes','motion_segments'])if(Array.isArray(small[key]))small[key]=small[key].slice(0,4);
  if(Buffer.byteLength(JSON.stringify(small))<=20000)return small;
  return {timeline_id:result.timeline_id,job_id:result.job_id,classification:result.classification,...(result.video_coverage?{video_coverage:result.video_coverage}:{}),...(result.verification?{verification:result.verification}:{}),details_omitted:true,note:'Use visual_inspect and visual_evidence for bounded retrieval'};
}
try{
  const args=process.argv.slice(2);let request;
  if(args[0]==='--request'&&args.length===2){if(args[1].length>24000)throw new VisualError('REQUEST_TOO_LARGE','Request exceeds 24 KB');request=JSON.parse(args[1]);}
  else if(args[0]==='--file'&&args.length===2){const bytes=await readFile(args[1]);if(bytes.length>24000)throw new VisualError('REQUEST_TOO_LARGE','Request exceeds 24 KB');request=JSON.parse(bytes);}
  else if(args[0]==='gc'&&args.length===2){const store=await new Store(args[1]).init();console.log('OVR_RESULT:'+JSON.stringify(await store.gc()));process.exit(0);}
  else throw new VisualError('USAGE','Usage: node src/cli.js --request <JSON> | --file <JSON file> | gc <store root>');
  if(!request||typeof request!=='object'||Array.isArray(request))throw new VisualError('INVALID_REQUEST','Request must be an object');
  // A CLI command is an explicit invocation; the embedding API and plugin default off.
  request.features??={browser:true,temporal:true,replay:true,judge:true,reasoner:request.input?.include_image===true};
  // This process counts samples and packets itself, beside the ffmpeg it runs at the same priority.
  if(request.operation==='measure')setPriority(19);
  const result=await run(request,{signal:controller.signal});console.log('OVR_RESULT:'+JSON.stringify(bounded(result)));
}catch(e){console.log('OVR_RESULT:'+JSON.stringify({error:e?.toJSON?.()??{code:e?.code??'INTERNAL',message:describeError(e).text.slice(0,1000),class:'fatal',...(e.terminal_persistence?{terminal_persistence:e.terminal_persistence}:{})},...(e.job_id?{job_id:e.job_id}:{}),...(e.partial_timeline_id?{timeline_id:e.partial_timeline_id,partial:true,replay_allowed:false}:{})}));process.exitCode=1;}
finally{process.removeListener('SIGTERM',cancel);process.removeListener('SIGINT',cancel);}
