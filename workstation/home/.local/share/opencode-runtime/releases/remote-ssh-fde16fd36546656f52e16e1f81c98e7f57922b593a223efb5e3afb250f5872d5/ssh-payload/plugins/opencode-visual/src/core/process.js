import {spawn} from 'node:child_process';
import {VisualError,checkAbort} from './contracts.js';
/** One owned process group, bounded output/deadline, always await close after cancellation. No shell. */
export function runProcess(executable,args,{signal,timeoutMs=30000,maxOutput=4000000,input,cwd,env={},onSpawn}={}){
 checkAbort(signal);if(!Number.isFinite(timeoutMs)||timeoutMs<1||timeoutMs>120000)throw new VisualError('INVALID_TIMEOUT','Process deadline must be 1..120000 ms');
 return new Promise((resolve,reject)=>{
  const child=spawn(executable,args,{cwd,detached:true,stdio:['pipe','pipe','pipe'],env:{PATH:'/usr/bin:/bin',LANG:'C.UTF-8',OPENBLAS_NUM_THREADS:'1',OMP_NUM_THREADS:'1',...env}});
  let stdout=[],stderr='',size=0,failure;const kill=error=>{failure??=error;try{process.kill(-child.pid,'SIGKILL');}catch{child.kill('SIGKILL');}};
  const abort=()=>kill(new VisualError('CANCELLED','Visual worker cancelled','recoverable'));
  const timer=setTimeout(()=>kill(new VisualError('WORKER_TIMEOUT','Visual worker exceeded deadline','recoverable')),timeoutMs);
  signal?.addEventListener('abort',abort,{once:true});if(signal?.aborted)abort();
  const cleanup=()=>{clearTimeout(timer);signal?.removeEventListener('abort',abort);};
  child.on('spawn',()=>onSpawn?.(child.pid));child.on('error',e=>{cleanup();reject(new VisualError('WORKER_START_FAILED',e.message,'recoverable'));});
  child.stdout.on('data',data=>{size+=data.length;if(size>maxOutput)kill(new VisualError('WORKER_OUTPUT_LIMIT','Visual worker output budget exceeded','degraded'));else stdout.push(data);});
  child.stderr.on('data',data=>{if(stderr.length<4000)stderr+=data.toString().slice(0,4000-stderr.length);});
  child.stdin.on('error',e=>{if(e.code!=='EPIPE')kill(e);});
  child.on('close',(code,exitSignal)=>{cleanup();if(failure)return reject(failure);if(code!==0)return reject(new VisualError('WORKER_FAILED','Visual worker exited unsuccessfully','recoverable',{executable,code,signal:exitSignal,stderr}));resolve({stdout:Buffer.concat(stdout),stderr,code,pid:child.pid});});
  child.stdin.end(input);
 });
}
/** Parser sandbox: network/device isolated, only explicit data roots are visible. */
export function sandboxCommand(executable,args,{readOnly=[],writable=[]}={}){
 const flags=['--die-with-parent','--new-session','--unshare-all','--ro-bind','/usr','/usr','--ro-bind','/bin','/bin','--ro-bind','/lib','/lib','--ro-bind','/lib64','/lib64','--proc','/proc','--dev','/dev','--tmpfs','/tmp'];
 for(const p of readOnly)flags.push('--ro-bind',p,p);
 const assets=process.env.OPENCODE_DOCUMENT_ASSETS_ROOT;
 if(assets){const native=assets+'/native';flags.push('--ro-bind',assets,assets,'--ro-bind',native+'/usr','/usr','--ro-bind',native+'/usr/lib','/lib','--ro-bind',native+'/lib64','/lib64','--ro-bind',native+'/usr/bin','/bin','--ro-bind',native+'/etc/fonts','/etc/fonts','--ro-bind',native+'/etc/libreoffice','/etc/libreoffice');}
 for(const p of writable)flags.push('--bind',p,p);
 return {executable:'/usr/bin/bwrap',args:[...flags,'--',executable,...args]};
}
