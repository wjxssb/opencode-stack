import {spawn} from 'node:child_process';
import {VisualError,checkAbort} from './contracts.js';
/** One owned process group, bounded output/deadline, always await close after cancellation. No shell. */
export function runProcess(executable,args,{signal,timeoutMs=30000,maxDeadlineMs=120000,maxOutput=4000000,maxStderr=4000,input,cwd,env={},onSpawn,onStdout}={}){
 checkAbort(signal);if(!Number.isFinite(timeoutMs)||timeoutMs<1||timeoutMs>maxDeadlineMs)throw new VisualError('INVALID_TIMEOUT',`Process deadline must be 1..${maxDeadlineMs} ms`);
 return new Promise((resolve,reject)=>{
  const child=spawn(executable,args,{cwd,detached:true,stdio:['pipe','pipe','pipe'],env:{PATH:'/usr/bin:/bin',LANG:'C.UTF-8',OPENBLAS_NUM_THREADS:'1',OMP_NUM_THREADS:'1',...env}});
  let stdout=[],stderr='',size=0,failure;const kill=error=>{failure??=error;try{process.kill(-child.pid,'SIGKILL');}catch{child.kill('SIGKILL');}};
  const abort=()=>kill(new VisualError('CANCELLED','Visual worker cancelled','recoverable'));
  const timer=setTimeout(()=>kill(new VisualError('WORKER_TIMEOUT','Visual worker exceeded deadline','recoverable')),timeoutMs);
  signal?.addEventListener('abort',abort,{once:true});if(signal?.aborted)abort();
  const cleanup=()=>{clearTimeout(timer);signal?.removeEventListener('abort',abort);};
  child.on('spawn',()=>onSpawn?.(child.pid));child.on('error',e=>{cleanup();reject(new VisualError('WORKER_START_FAILED',e.message,'recoverable'));});
  // With onStdout the caller consumes the stream and nothing is held here.
  child.stdout.on('data',data=>{if(onStdout){try{onStdout(data);}catch(error){kill(error);}return;}size+=data.length;if(size>maxOutput)kill(new VisualError('WORKER_OUTPUT_LIMIT','Visual worker output budget exceeded','degraded'));else stdout.push(data);});
  child.stderr.on('data',data=>{if(stderr.length<maxStderr)stderr+=data.toString().slice(0,maxStderr-stderr.length);});
  child.stdin.on('error',e=>{if(e.code!=='EPIPE')kill(e);});
  child.on('close',(code,exitSignal)=>{cleanup();if(failure)return reject(failure);if(code!==0)return reject(new VisualError(executable==='/usr/bin/bwrap'&&/^bwrap:/m.test(stderr)?'PARSER_SANDBOX_UNAVAILABLE':'WORKER_FAILED',executable==='/usr/bin/bwrap'&&/^bwrap:/m.test(stderr)?'Parser isolation could not start; the source has not been decoded':'Visual worker exited unsuccessfully','recoverable',{executable,code,signal:exitSignal,stderr}));resolve({stdout:Buffer.concat(stdout),stderr,code,pid:child.pid});});
  child.stdin.end(input);
 });
}
/** Parser sandbox: network/device isolated, only explicit data roots are visible. */
export function sandboxCommand(executable,args,{readOnly=[],writable=[]}={}){
 const flags=['--die-with-parent','--new-session','--unshare-all','--ro-bind','/usr','/usr','--ro-bind','/bin','/bin','--ro-bind','/lib','/lib','--ro-bind','/lib64','/lib64','--proc','/proc','--dev','/dev','--tmpfs','/tmp'];
 for(const p of readOnly)flags.push('--ro-bind',p,p);
 for(const p of writable)flags.push('--bind',p,p);
 return {executable:'/usr/bin/bwrap',args:[...flags,'--',executable,...args]};
}
