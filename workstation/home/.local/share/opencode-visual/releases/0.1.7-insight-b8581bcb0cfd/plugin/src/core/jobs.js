import { readFile } from 'node:fs/promises';
import { id, VisualError } from './contracts.js';
const terminal=new Set(['completed','failed','cancelled','timeout']);
const allowed={queued:['starting','cancelled','failed'],starting:['capturing','replaying','analyzing','verifying','failed','cancelled','timeout'],capturing:['analyzing','completed','failed','cancelled','timeout'],replaying:['analyzing','completed','failed','cancelled','timeout'],analyzing:['reasoning','verifying','completed','failed','cancelled','timeout'],reasoning:['verifying','completed','failed','cancelled','timeout'],verifying:['completed','failed','cancelled','timeout']};
export async function processIdentity(pid=process.pid){
  try {const stat=await readFile(`/proc/${pid}/stat`,'utf8');return {pid,start_ticks:stat.slice(stat.lastIndexOf(')')+2).split(' ')[19],boot_id:(await readFile('/proc/sys/kernel/random/boot_id','utf8')).trim()};}catch{return null;}
}
export async function createJob(store,owner,operation,jobID){const job={schema:1,id:jobID??id('vj'),owner,operation,state:'queued',created_at:new Date().toISOString(),process:await processIdentity(),history:[{state:'queued',at:new Date().toISOString()}]};
  return store.saveJob(job,{exclusive:true});
}
export async function transition(store,job,state,extra={}){
  if(terminal.has(job.state)||!allowed[job.state]?.includes(state))throw new VisualError('INVALID_JOB_TRANSITION',`${job.state} -> ${state}`);
  const updated_at=new Date().toISOString();
  const next={...job,...extra,state,updated_at,history:[...job.history,{state,at:updated_at}]};
  await store.saveJob(next,{expectedState:job.state});
  Object.assign(job,next);return job;
}
export async function jobStatus(store,id,owner){const job=await store.getJob(id,owner);if(!terminal.has(job.state)){const live=await processIdentity(job.process?.pid);if(!live||live.start_ticks!==job.process?.start_ticks||live.boot_id!==job.process?.boot_id)return {...job,liveness:'OWNER_PROCESS_LOST',outcome:'UNKNOWN',replay_allowed:false};}return {...job,liveness:terminal.has(job.state)?'TERMINAL':'RUNNING',...(job.operation==='measure'&&job.result?.verification?{verification:job.result.verification}:{})};}
