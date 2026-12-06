#!/usr/bin/env node
import { readFile } from 'node:fs/promises';
import { run } from './runtime.js';
import { Store } from './core/store.js';
import { VisualError } from './core/contracts.js';

const controller=new AbortController();
const cancel=()=>controller.abort();process.once('SIGTERM',cancel);process.once('SIGINT',cancel);
function bounded(result){
  if(Buffer.byteLength(JSON.stringify(result))<=20000)return result;
  const small={...result,details_omitted:true};
  for(const key of ['evidence','findings','pairs','keyframes','motion_segments'])if(Array.isArray(small[key]))small[key]=small[key].slice(0,4);
  if(Buffer.byteLength(JSON.stringify(small))<=20000)return small;
  return {timeline_id:result.timeline_id,job_id:result.job_id,classification:result.classification,details_omitted:true,note:'Use visual_inspect and visual_evidence for bounded retrieval'};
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
  const result=await run(request,{signal:controller.signal});console.log('OVR_RESULT:'+JSON.stringify(bounded(result)));
}catch(e){console.log('OVR_RESULT:'+JSON.stringify({error:e.toJSON?.()??{code:e.code??'INTERNAL',message:String(e.message).slice(0,1000),class:'fatal',...(e.terminal_persistence?{terminal_persistence:e.terminal_persistence}:{})},...(e.job_id?{job_id:e.job_id}:{}),...(e.partial_timeline_id?{timeline_id:e.partial_timeline_id,partial:true,replay_allowed:false}:{})}));process.exitCode=1;}
finally{process.removeListener('SIGTERM',cancel);process.removeListener('SIGINT',cancel);}
