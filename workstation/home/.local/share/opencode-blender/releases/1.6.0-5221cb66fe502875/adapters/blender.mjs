// Blender-specific names and bpy capabilities end at this adapter.
import { BlenderRuntime } from '../lib/runtime.mjs'
import { TOOLS } from '../lib/tools.mjs'
const rewrite = v => typeof v==='string'?v.replace(/blender_/g,'model_'):Array.isArray(v)?v.map(rewrite):v&&typeof v==='object'?Object.fromEntries(Object.entries(v).map(([k,x])=>[k,rewrite(x)])):v
export const descriptor = {schema:1,id:'blender',version:'1',representation:'mesh',visualReview:'kernel_ack',
  capabilities:{revision:true,checkpoint:true,operationRecovery:true,measurements:true,frames:true},
  rollback:'checkpoint_and_supported_undo',nativeLanguage:'python-bpy'}
export const tools = TOOLS.map(t=>({...rewrite(t),description:rewrite(t.description)+' Operation contract: application ACCEPTED verifies application checks; operation_feedback remains VERIFYING until you inspect current-revision frames and acknowledge model_verify visual_verdict. An UNKNOWN outcome is resolved with model_job status; never replay it blind.'}))
class BlenderAdapter extends BlenderRuntime {
 async call(tool,args,ctx) {const res=await super.call(tool.replace(/^model_/,'blender_'),args,ctx);return {...res,text:String(res.text??'').replace(/\bblender_(inspect|see|edit|verify|txn|history|job|control|lookup|audit|target)\b/g,'model_$1')}}
}
export async function createAdapter(options={}) {return new BlenderAdapter(options)}
