// One-shot pairing of the already-installed extension in an isolated profile.
// CDP travels only through inherited pipes; the pairing URL arrives only on stdin.
import { spawn } from 'node:child_process';
const [chrome,root,profile,extensionId,port] = process.argv.slice(2);
if (!chrome?.startsWith('/') || !root?.startsWith('/') || !profile || !/^[a-p]{32}$/.test(extensionId || '') || !/^\d+$/.test(port || '')) throw Error('Invalid isolated pairing arguments');
let pairing=''; for await (const c of process.stdin) pairing+=c; pairing=pairing.trim();
const url=new URL(pairing);
if(url.protocol!=='ws:' || url.hostname!=='127.0.0.1' || url.port!==port || !url.hash) throw Error('Invalid private pairing URL');
const expectedEndpoint=new URL(url);expectedEndpoint.hash='';
const args=['--headless=new','--no-first-run','--no-default-browser-check','--mute-audio','--disable-speech-synthesis-api','--password-store=basic','--remote-debugging-pipe','--user-data-dir='+root,'--profile-directory='+profile,'about:blank'];
const child=spawn(chrome,args,{env:process.env,stdio:['ignore','ignore','ignore','pipe','pipe']});
let spawnFailed=false;child.on('error',()=>{spawnFailed=true});
child.stdio[3].on('error',()=>{});child.stdio[4].on('error',()=>{});
const running=()=>Boolean(child.pid)&&child.exitCode===null&&child.signalCode===null;
const wait=ms=>new Promise(r=>setTimeout(r,ms)); let seq=0,buffer=''; const pending=new Map();
child.stdio[4].on('data',b=>{buffer+=b.toString();let end;while((end=buffer.indexOf('\0'))>=0){let s=buffer.slice(0,end);buffer=buffer.slice(end+1);try{let d=JSON.parse(s);if(d.id&&pending.has(d.id)){pending.get(d.id)(d);pending.delete(d.id)}}catch{}}});
const call=(method,params={},sessionId)=>new Promise((resolve,reject)=>{const id=++seq,timer=setTimeout(()=>reject(Error('Private debug pipe did not respond')),15000);pending.set(id,d=>{clearTimeout(timer);d.error?reject(Error('Private debug request rejected')):resolve(d.result)});child.stdio[3].write(JSON.stringify({id,method,params,...(sessionId?{sessionId}:{})})+'\0')});
try {
 let target;const workerUrl=`chrome-extension://${extensionId}/background.js`;
 for(let i=0;i<150;i++){if(spawnFailed||!running())throw Error('Isolated browser exited');let x=await call('Target.getTargets');let worker=x.targetInfos.find(x=>x.type==='service_worker'&&x.url===workerUrl);let page=x.targetInfos.find(x=>x.type==='page');if(worker&&page){target=page.targetId;break}await wait(100)}
 if(!target)throw Error('Installed extension worker was not available');
 const attached=await call('Target.attachToTarget',{targetId:target,flatten:true});const sid=attached.sessionId;
 await call('Page.enable',{},sid);await call('Page.navigate',{url:`chrome-extension://${extensionId}/popup.html`},sid);await wait(1500);
 const probe=await call('Runtime.evaluate',{expression:'typeof chrome.runtime?.sendMessage',returnByValue:true},sid);if(probe.result?.value!=='function')throw Error('Extension popup runtime unavailable');
 let expression=`chrome.runtime.sendMessage({kind:'bsk-remote-authorization',pairing:${JSON.stringify(pairing)}})`;
 const response=await call('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true},sid);pairing='';expression='';
 if(response.exceptionDetails||response.result?.value?.url!==expectedEndpoint.toString())throw Error('Extension authorization failed');
 console.log(JSON.stringify({status:'PAIRED_PRIVATE_PIPE',debug_tcp_configured:false}));
} finally {
 pairing='';if(running()){child.kill('SIGTERM');await new Promise(resolve=>{const timer=setTimeout(resolve,10000);child.once('exit',()=>{clearTimeout(timer);resolve()})});if(running()){child.kill('SIGKILL');await new Promise(r=>child.once('exit',r))}}
}
