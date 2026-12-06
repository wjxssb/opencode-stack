
import fs from 'node:fs';import path from 'node:path';import{createHash}from'node:crypto';import{execFileSync}from'node:child_process';import{pathToFileURL}from'node:url';
const hash=b=>createHash('sha256').update(b).digest('hex');
function hashFile(file){const digest=createHash('sha256'),fd=fs.openSync(file,'r'),block=Buffer.alloc(1024*1024);try{for(let n;(n=fs.readSync(fd,block,0,block.length,null))>0;)digest.update(block.subarray(0,n));}finally{fs.closeSync(fd);}return digest.digest('hex');}
const [planPath,planSHA,selfSHA]=process.argv.slice(2);
if(hash(fs.readFileSync(process.argv[1]))!==selfSHA||hash(fs.readFileSync(planPath))!==planSHA)throw Error('DURABLE_BOOTSTRAP_OR_PLAN_CHANGED');
const c=JSON.parse(fs.readFileSync(planPath,'utf8'));
if(c.unit!=='agy-native-provider.service'||hashFile(process.execPath)!==c.nodeSHA256)throw Error('DURABLE_UNIT_OR_NODE_CHANGED');
for(const[n,row]of Object.entries(c.files)){const p=path.join(c.directory,n),s=fs.lstatSync(p);if(!s.isFile()||s.isSymbolicLink()||s.uid!==process.getuid()||hash(fs.readFileSync(p))!==row.sha256)throw Error('PACKAGE_CHANGED')}
fs.mkdirSync(c.state,{mode:0o700,recursive:true});if((fs.statSync(c.state).mode&0o777)!==0o700||fs.statSync(c.state).uid!==process.getuid())throw Error('PRIVATE_STATE_REQUIRED');
const{createRuntime}=await import(pathToFileURL(c.directory+'/runtime.mjs'));const{createGateway}=await import(pathToFileURL(c.directory+'/agy-gateway.mjs'));
function admit(){const v=Object.fromEntries(fs.readFileSync('/proc/meminfo','utf8').split('\n').filter(x=>x.includes(':')).map(x=>[x.split(':')[0],Number(x.split(/\s+/)[1])*1024]));if(v.MemAvailable<(1664+2048)*1024**2||v.SwapFree<4096*1024**2)throw Object.assign(Error('Production provider resource reserve unavailable'),{statusCode:503,type:'resource_reserve_error'})}
const runtime=createRuntime({state:c.state+'/requests-state',binary:c.binary,token:c.token,source:c.directory+'/agy-gateway.mjs',node:process.execPath,memoryMiB:1024,timeoutMs:600000});
const app=createGateway({runtime:{health:runtime.health,catalog:async s=>{admit();return runtime.catalog(s)},run:async(...args)=>{admit();return runtime.run(...args)}},concurrency:1,queue:32,requestTimeoutMs:600000});
app.server.listen(18201,'127.0.0.1');await new Promise((resolve,reject)=>{app.server.once('listening',resolve);app.server.once('error',reject)});
const a=Object.fromEntries(execFileSync('/usr/bin/systemctl',['--user','show',c.unit,'-p','MainPID','-p','ControlGroup','-p','InvocationID','-p','MemoryMax','-p','MemoryHigh','-p','MemorySwapMax','-p','TasksMax','-p','NoNewPrivileges'],{encoding:'utf8',timeout:5000}).trim().split('\n').map(x=>x.split(/=(.*)/s).slice(0,2)));
const cg=fs.readFileSync('/proc/self/cgroup','utf8').trim().split('::')[1],st=fs.statSync('/sys/fs/cgroup'+cg),ticks=fs.readFileSync('/proc/self/stat','utf8').split(') ').slice(1).join(') ').split(' ')[19];
if(a.MainPID!==String(process.pid)||a.ControlGroup!==cg||a.MemoryMax!=='536870912'||a.MemoryHigh!=='469762048'||a.MemorySwapMax!=='67108864'||a.TasksMax!=='128'||a.NoNewPrivileges!=='yes')throw Error('EXACT_PRODUCTION_GATEWAY_CAPS_REQUIRED');
const owner={unit:c.unit,pid:process.pid,startTicks:ticks,uid:process.getuid(),cgroup:cg,invocationID:a.InvocationID,cgroupDevice:st.dev,cgroupInode:st.ino,bootID:fs.readFileSync('/proc/sys/kernel/random/boot_id','utf8').trim(),packageTreeDigest:c.tree,actualCaps:a};
fs.writeFileSync(c.state+'/gateway-owner-'+a.InvocationID+'.private.json',JSON.stringify(owner)+'\n',{flag:'wx',mode:0o600});
