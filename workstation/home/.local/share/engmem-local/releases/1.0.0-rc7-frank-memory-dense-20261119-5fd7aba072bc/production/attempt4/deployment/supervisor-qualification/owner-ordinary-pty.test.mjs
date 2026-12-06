import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import {ordinaryPtyFence,publicDirectories,processIdentity} from '../owner_handoff.mjs';
import {Service} from '../supervisor-package/node_modules/@opencode/client/dist/promise/service.js';

async function fixture(t,options={}) {
 const root=await fs.mkdtemp(path.join(os.tmpdir(),'owned-ordinary-pty-'));
 const file=root+'/service.json',password='private-loopback-fixture',identity=processIdentity(process.pid);
 let locationReads=0,infoReads=0,activeReads=0;const routes=[];
 const dirs=['/home/frank','/independent/other location'];
 const server=http.createServer((req,res)=>{
  assert.equal(req.method,'GET');assert.equal(req.headers.authorization,'Basic '+Buffer.from('opencode:'+password).toString('base64'));
  const u=new URL(req.url,'http://localhost');routes.push(req.url);let body;
  if(u.pathname==='/api/info'){infoReads++;body={pid:options.ownerRace&&infoReads>2?process.pid+1:process.pid,version:'2.0.22+local.fixture',build:{sha256:identity.exe_sha256}};}
  else if(u.pathname==='/api/session/active'){activeReads++;body={data:options.activeRace&&activeReads>1?{ses_busy:{status:'running'}}:{}};}
  else if(u.pathname==='/api/debug/location'){
   locationReads++;body=dirs.map(directory=>({directory}));
   if(options.locationRace&&locationReads>1)body.push({directory:'/newly-loaded'});
   if(options.workspaceUnknown)body[1].workspaceID='unsupported-workspace';
  }else if(u.pathname==='/api/pty'){
   const directory=u.searchParams.get('location[directory]');assert(dirs.includes(directory));assert(!u.searchParams.has('location[workspaceID]'));
   body={location:{directory:options.scopeMismatch?'/wrong':directory},data:[{id:'pty_fixture',status:options.unknownStatus?'unknown':options.running&&directory===dirs[1]?'running':'exited'}]};
  }else if(u.pathname==='/api/shell'){
   const directory=u.searchParams.get('location[directory]');assert(dirs.includes(directory));
   const present=directory===dirs[1]&&(options.shellRunning||options.shellIncomplete||options.shellUnknown||options.shellTerminal);
   body={location:{directory:options.shellScopeMismatch?'/wrong':directory},data:present?[{id:'sh_fixture',
    status:options.shellRunning?'running':options.shellUnknown?'unknown':'exited',time:options.shellIncomplete?{started:1}:{started:1,completed:2}}]:[]};
  }else throw Error('unapproved_fixture_route');
  res.setHeader('content-type','application/json');res.end(JSON.stringify(body));
 });
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));const url='http://127.0.0.1:'+server.address().port;
 const registration={id:'isolated-native-ordinary-pty',pid:process.pid,version:'2.0.22+local.fixture',url,password};
 await fs.writeFile(file,JSON.stringify(registration),{mode:0o600});
 t.after(async()=>{await new Promise(resolve=>server.close(resolve));await fs.rm(root,{recursive:true,force:true});});
 const discovered=await Service.discover({file});assert.equal(discovered.url,url);
 return {registration,identity,routes,file,dirs};
}

test('actual pinned SDK and authenticated complete directory inventory prove only ordinary PTYs idle',async t=>{
 const f=await fixture(t),result=await ordinaryPtyFence(f.registration,{expectedIdentity:f.identity});
 assert.deepEqual(result.locations,[...f.dirs].sort());assert.equal(result.observed.length,2);assert.deepEqual(result.running_ptys,[]);
 assert.equal(result.persistent_daemon_queried,false);assert.equal(f.routes.filter(r=>r.startsWith('/api/pty?')).length,2);
 assert.equal(f.routes.filter(r=>r.startsWith('/api/shell?')).length,2);assert.deepEqual(result.running_shells,[]);
 assert(!f.routes.some(r=>r.includes('persistent-pty')||r.includes('shutdown')||r.includes('handoff')));
});

test('running ordinary PTY in another loaded directory prevents the SDK stop path',async t=>{
 const f=await fixture(t,{running:true});let stopCalls=0;const original=Service.stop;
 Service.stop=async()=>{stopCalls++;throw Error('must_not_reach_sdk_stop');};
 try{await assert.rejects(async()=>{await ordinaryPtyFence(f.registration,{expectedIdentity:f.identity});await Service.stop({file:f.file,pty:'handoff'});},/ordinary_native_pty_running/);}
 finally{Service.stop=original;}
 assert.equal(stopCalls,0);
});

test('loaded location race fails the complete observation instead of certifying a partial list',async t=>{
 const f=await fixture(t,{locationRace:true});await assert.rejects(ordinaryPtyFence(f.registration),/native_location_inventory_changed/);
});

test('scope mismatch, unsupported workspace reference and unknown PTY status fail closed',async t=>{
 for(const [options,error] of [[{scopeMismatch:true},/native_pty_location_response_invalid/],[{workspaceUnknown:true},/native_location_reference_unsupported/],[{unknownStatus:true},/native_pty_inventory_shape_invalid/]]){
  const f=await fixture(t,options);await assert.rejects(ordinaryPtyFence(f.registration),error);
 }
});

test('owner drift and new global active request after per-location reads prevent handoff',async t=>{
 for(const [options,error] of [[{ownerRace:true},/native_owner_changed_during_pty_observation/],[{activeRace:true},/native_requests_active/]]){
  const f=await fixture(t,options);await assert.rejects(ordinaryPtyFence(f.registration),error);
 }
});

test('public directory schema rejects duplicate ambiguous refs and every unknown inventory shape',()=>{
 assert.deepEqual(publicDirectories([{directory:'/b'},{directory:'/a'}]),['/a','/b']);
 for(const value of [null,{},[{}],[{directory:'relative'}],[{directory:'/a',workspaceID:'ignored'}],[{directory:'/a'},{directory:'/a'}],[{directory:'/a\0x'}]])assert.throws(()=>publicDirectories(value));
});

test('non-session background Shell in another loaded directory prevents SDK stop although global sessions are idle',async t=>{
 const f=await fixture(t,{shellRunning:true});let stopCalls=0;const original=Service.stop;
 Service.stop=async()=>{stopCalls++;throw Error('must_not_reach_sdk_stop');};
 try{await assert.rejects(async()=>{await ordinaryPtyFence(f.registration);await Service.stop({file:f.file,pty:'handoff'});},/native_shell_running_or_completion_unproven/);}
 finally{Service.stop=original;}
 assert.equal(stopCalls,0);
});

test('Shell scope/status or incomplete terminal metadata cannot prove idle; settled terminal race remains safe',async t=>{
 for(const [options,error] of [[{shellScopeMismatch:true},/native_shell_location_response_invalid/],[{shellIncomplete:true},/native_shell_running_or_completion_unproven/],[{shellUnknown:true},/native_shell_inventory_shape_invalid/]]){
  const f=await fixture(t,options);await assert.rejects(ordinaryPtyFence(f.registration),error);
 }
 const f=await fixture(t,{shellTerminal:true});const result=await ordinaryPtyFence(f.registration);assert.equal(result.observed.find(s=>s.directory===f.dirs[1]).shells[0].completed,2);
});


import {spawn} from 'node:child_process';
import fsSync from 'node:fs';
import crypto from 'node:crypto';
import {newDatabaseFence,nativeIdentityFence,nativeFence,sameProcess,guardSdkRequest,validPriorGeneration,canonical,sha as handoffSha} from '../owner_handoff.mjs';

// BEGIN MAINTAINED READINESS TEST APPEND
const readinessWorker=String.raw`
import fs from 'node:fs';import http from 'node:http';import crypto from 'node:crypto';
const opts=JSON.parse(process.argv[1]);
const actualSha=crypto.createHash('sha256').update(fs.readFileSync('/proc/self/exe')).digest('hex');
let dbfd=opts.initial_db_open?fs.openSync(opts.native_db,'r'):undefined;
let total=0,active=0,infos=0;
const routes=new Set(['/api/info','/api/session/active','/api/config','/api/plugin','/api/provider','/api/debug/location','/api/pty','/api/shell']);
const server=http.createServer((req,res)=>{
 const u=new URL(req.url,'http://127.0.0.1');
 if(req.method!=='GET'||!routes.has(u.pathname)){res.writeHead(405);res.end();return;}
 total++;let status=200,body;
 if(u.pathname==='/api/session/active'){
  active++;
  if(opts.first_active_503&&active===1){status=503;body={pending:true};}
  else {
   if(opts.open_db_on_active!==false&&dbfd===undefined){dbfd=fs.openSync(opts.native_db,'r');process.send?.({type:'db_opened'});}
   body={data:opts.active_busy?{ses_fixture:{status:'running'}}:{}};
   if(opts.unexpected_active_status)status=opts.unexpected_active_status;
  }
 }else if(u.pathname==='/api/info'){
  infos++;const build={commit:'fixture'};
  if(opts.mode==='wrong_hash')build.sha256='0'.repeat(64);
  else if(opts.mode==='wrong_type')build.sha256=opts.reported_type;
  else if(opts.mode==='forever_null'||(opts.mode==='null_then_exact'&&infos===1))build.sha256=null;
  else if(opts.mode==='forever_missing'||(opts.mode==='missing_then_exact'&&infos===1)){}
  else build.sha256=actualSha;
  body={version:opts.mode==='wrong_version'?'other-fixture':'2.0.0-fixture',pid:opts.mode==='wrong_pid'?process.pid+1:process.pid,
   build:opts.mode==='array_build'?[]:build,urls:[],paths:{tmp:opts.tmp}};
 }else if(u.pathname==='/api/config')body=opts.config??[];
 else if(u.pathname==='/api/plugin')body={data:opts.plugins??[]};
 else if(u.pathname==='/api/provider')body={data:[]};
 else if(u.pathname==='/api/debug/location')body=[{directory:opts.tmp}];
 else body={location:{directory:u.searchParams.get('location[directory]')},data:[]};
 process.send?.({type:'request',count:total,method:req.method,pathname:u.pathname,status,infos,active});
 const delay=u.pathname==='/api/config'?(opts.config_delay_ms??0):u.pathname==='/api/info'?(opts.info_delay_ms??0):u.pathname==='/api/session/active'?(opts.active_delay_ms??0):0;
 setTimeout(()=>{if(res.destroyed)return;res.writeHead(status,{'content-type':'application/json'});res.end(JSON.stringify(body));},delay);
});
server.listen(0,'127.0.0.1',()=>process.send?.({type:'ready',pid:process.pid,port:server.address().port,exe_sha256:actualSha}));
function close(){server.closeAllConnections();server.close(()=>{if(dbfd!==undefined)fs.closeSync(dbfd);process.exit(0);});}
process.on('message',m=>{if(m?.type==='quit')close();});process.on('disconnect',close);
`;

const readinessDigest=value=>crypto.createHash('sha256').update(JSON.stringify(value)).digest('hex');
async function readinessFixture(t,options={}) {
 const root=await fs.mkdtemp(path.join(os.tmpdir(),'isolated-native-readiness-'));await fs.chmod(root,0o700);
 const native_db=root+'/native.db';await fs.writeFile(native_db,'',{mode:0o600});
 const child=spawn(process.execPath,['--input-type=module','-e',readinessWorker,JSON.stringify({native_db,tmp:root,...options})],{stdio:['ignore','ignore','pipe','ipc']});
 const requests=[];let stderrBytes=0;child.stderr.on('data',b=>{stderrBytes+=b.length;});
 child.on('message',m=>{if(m?.type==='request')requests.push(m);});
 const exited=new Promise(resolve=>child.once('exit',()=>resolve()));let kernel;
 t.after(async()=>{
  if(child.connected)child.send({type:'quit'});
  let timer;const timeout=new Promise(resolve=>{timer=setTimeout(()=>resolve(false),1000);});
  const completed=await Promise.race([exited.then(()=>true),timeout]);clearTimeout(timer);
  if(!completed&&kernel&&sameProcess(processIdentity(child.pid),kernel)){child.kill('SIGKILL');await exited;}
  await fs.rm(root,{recursive:true,force:true});
  assert.equal(stderrBytes,0);
  for(const r of requests)assert.equal(r.method,'GET');
  assert(!requests.some(r=>r.pathname.includes('shutdown')||r.pathname.includes('handoff')));
  t.diagnostic(JSON.stringify({label:'native_readiness_fixture',mode:options.mode??'exact',request_count:requests.length,info_requests:requests.filter(r=>r.pathname==='/api/info').length,active_requests:requests.filter(r=>r.pathname==='/api/session/active').length,config_requests:requests.filter(r=>r.pathname==='/api/config').length,status_counts:Object.fromEntries([...new Set(requests.map(r=>r.status))].map(s=>[s,requests.filter(r=>r.status===s).length]))}));
 });
 const ready=await new Promise((resolve,reject)=>{
  const timeout=setTimeout(()=>reject(Error('isolated_fixture_start_timeout')),3000);
  const listener=m=>{if(m?.type==='ready'){clearTimeout(timeout);child.off('message',listener);resolve(m);}};
  child.on('message',listener);child.once('error',reject);
 });
 kernel=processIdentity(child.pid);assert.equal(kernel.pid,ready.pid);assert.equal(kernel.exe_sha256,ready.exe_sha256);
 assert.equal(kernel.db_fds.includes(native_db),options.initial_db_open===true);
 const registration={id:'readiness-fixture-generation',pid:child.pid,url:'http://127.0.0.1:'+ready.port,version:'2.0.0-fixture'};
 const registration_path=root+'/service.json';await fs.writeFile(registration_path,JSON.stringify(registration),{mode:0o600});
 const plan={native_db,registration_path,candidate_sha256:kernel.exe_sha256,old_owner:kernel,plugins:[],routing_sha256:readinessDigest([]),provider_ids_sha256:readinessDigest([]),observation_directory:root};
 return {root,child,kernel,registration,plan,requests,
  infoRequests:()=>requests.filter(r=>r.pathname==='/api/info').length,
  changeGeneration:()=>fsSync.writeFileSync(registration_path,JSON.stringify({...registration,id:'readiness-next-generation'}),{mode:0o600})};
}
const readinessMismatch=error=>error.message==='actual_native_binding_mismatch';

test('new DB fence opens a real canonical fd only through the read-only idle route',async t=>{
 const f=await readinessFixture(t);const actual=await newDatabaseFence(f.plan,f.registration);
 assert(sameProcess(actual,f.kernel));assert(actual.db_fds.includes(f.plan.native_db));
 assert.equal(f.requests.length,1);assert.equal(f.requests[0].pathname,'/api/session/active');
});
test('boot 503 is bounded pending until a later idle response opens the real canonical fd',async t=>{
 const f=await readinessFixture(t,{first_active_503:true});const actual=await newDatabaseFence(f.plan,f.registration);
 assert(actual.db_fds.includes(f.plan.native_db));assert.equal(f.requests.length,2);assert.equal(f.requests[0].status,503);assert.equal(f.requests[1].status,200);
});
test('a non-200 warming response cannot admit the opened real canonical fd',async t=>{
 const f=await readinessFixture(t,{unexpected_active_status:201});
 await assert.rejects(newDatabaseFence(f.plan,f.registration),e=>e.message==='native_observation_failed');
 assert.equal(f.requests.length,1);assert.equal(f.requests[0].status,201);assert(processIdentity(f.child.pid).db_fds.includes(f.plan.native_db));
});
test('exact process without canonical fd fails closed at the 1500ms DB deadline',async t=>{
 const f=await readinessFixture(t,{open_db_on_active:false});const start=performance.now();
 await assert.rejects(newDatabaseFence(f.plan,f.registration),e=>e.message==='native_database_readiness_deadline');
 const elapsed=performance.now()-start;assert(elapsed>=1450&&elapsed<2000);assert(!processIdentity(f.child.pid).db_fds.includes(f.plan.native_db));
});
test('already aborted parent prevents every native DB initialization request',async t=>{
 const f=await readinessFixture(t),controller=new AbortController();controller.abort();
 await assert.rejects(newDatabaseFence(f.plan,f.registration,globalThis.fetch,controller.signal),e=>e.message==='native_database_readiness_deadline');assert.equal(f.requests.length,0);
});
test('parent abort during actual native DB HTTP wait cannot become a late successful fd admission',async t=>{
 const f=await readinessFixture(t,{active_delay_ms:300}),controller=new AbortController();
 const abort=m=>{if(m?.type==='request'&&m.pathname==='/api/session/active')controller.abort();};f.child.on('message',abort);
 await assert.rejects(newDatabaseFence(f.plan,f.registration,globalThis.fetch,controller.signal),e=>e.message==='native_database_readiness_deadline');
 f.child.off('message',abort);assert.equal(f.requests.length,1);assert(controller.signal.aborted);
});
test('new absent digest can become exact only after actual canonical fd initialization',async t=>{
 const f=await readinessFixture(t,{mode:'missing_then_exact'});const actual=await nativeIdentityFence(f.plan,f.registration,'new');
 assert(sameProcess(actual,f.kernel));assert(actual.db_fds.includes(f.plan.native_db));assert.equal(f.infoRequests(),2);assert.equal(f.requests[0].pathname,'/api/session/active');
});
test('actual cold wire literal null digest can become exact on the pinned new owner',async t=>{
 const f=await readinessFixture(t,{mode:'null_then_exact'});const actual=await nativeIdentityFence(f.plan,f.registration,'new');
 assert(sameProcess(actual,f.kernel));assert(actual.db_fds.includes(f.plan.native_db));assert.equal(f.infoRequests(),2);
});
test('wrong non-null digest string is rejected after the first actual info response',async t=>{
 const f=await readinessFixture(t,{mode:'wrong_hash'});await assert.rejects(nativeIdentityFence(f.plan,f.registration,'new'),readinessMismatch);assert.equal(f.infoRequests(),1);
});
test('wrong digest value types and an array build object are rejected without polling',async t=>{
 for(const opts of [{mode:'wrong_type',reported_type:17},{mode:'wrong_type',reported_type:false},{mode:'wrong_type',reported_type:{}},{mode:'array_build'}]){
  const f=await readinessFixture(t,opts);await assert.rejects(nativeIdentityFence(f.plan,f.registration,'new'),readinessMismatch);assert.equal(f.infoRequests(),1);
 }
});
test('wrong API pid is refused using the real expected process, without querying a claimed pid',async t=>{
 const f=await readinessFixture(t,{mode:'wrong_pid'});await assert.rejects(nativeIdentityFence(f.plan,f.registration,'new'),readinessMismatch);assert.equal(f.infoRequests(),1);
});
test('wrong API version is rejected on the first response',async t=>{
 const f=await readinessFixture(t,{mode:'wrong_version'});await assert.rejects(nativeIdentityFence(f.plan,f.registration,'new'),readinessMismatch);assert.equal(f.infoRequests(),1);
});
test('old owner cannot treat either an absent or null digest as pending',async t=>{
 for(const mode of ['forever_missing','forever_null']){
  const f=await readinessFixture(t,{mode,initial_db_open:true});await assert.rejects(nativeIdentityFence(f.plan,f.registration,'old'),readinessMismatch);assert.equal(f.infoRequests(),1);
 }
});
test('a permanently pending new digest never passes the shared five second readiness deadline',async t=>{
 // Both encodings of pending are exercised; the process and real DB fd remain healthy.
 for(const mode of ['forever_missing','forever_null']){
  const f=await readinessFixture(t,{mode});const start=performance.now();
  await assert.rejects(nativeIdentityFence(f.plan,f.registration,'new'),e=>e.message==='native_build_hash_readiness_deadline');
  const elapsed=performance.now()-start;assert(elapsed>=4900&&elapsed<5700);assert(f.infoRequests()>1);assert(processIdentity(f.child.pid).db_fds.includes(f.plan.native_db));
 }
});
test('exact response processed after the shared deadline cannot claim readiness',async t=>{
 const f=await readinessFixture(t,{initial_db_open:true});
 // The response and kernel identity are real. Only its synchronous post-read
 // processing is stressed, so the timer callback cannot itself rescue the gate.
 const fetcher=async(input,init)=>{
  const response=await globalThis.fetch(input,init),body=await response.text(),until=performance.now()+5050;
  while(performance.now()<until){}
  return new Response(body,{status:response.status,headers:{'content-type':'application/json'}});
 };
 await assert.rejects(nativeIdentityFence(f.plan,f.registration,'new',fetcher),e=>e.message==='native_build_hash_readiness_deadline');assert.equal(f.infoRequests(),1);
});
test('registration changed before DB initialization is refused before any HTTP request',async t=>{
 const f=await readinessFixture(t);f.changeGeneration();await assert.rejects(newDatabaseFence(f.plan,f.registration),readinessMismatch);assert.equal(f.requests.length,0);
});
test('old registration generation cannot be reused as a new DB owner',async t=>{
 const f=await readinessFixture(t);f.plan.registration_generation={...f.registration};await assert.rejects(newDatabaseFence(f.plan,f.registration),readinessMismatch);assert.equal(f.requests.length,0);
});
test('registration change during actual DB touch is refused even when the fd has opened',async t=>{
 const f=await readinessFixture(t,{active_delay_ms:150});
 const change=m=>{if(m?.type==='request'&&m.pathname==='/api/session/active')f.changeGeneration();};f.child.on('message',change);
 await assert.rejects(newDatabaseFence(f.plan,f.registration),readinessMismatch);f.child.off('message',change);assert.equal(f.requests.length,1);
});
test('registration change during actual SHA response wait cannot admit an exact digest',async t=>{
 const f=await readinessFixture(t,{initial_db_open:true,info_delay_ms:150});
 const change=m=>{if(m?.type==='request'&&m.pathname==='/api/info')f.changeGeneration();};f.child.on('message',change);
 await assert.rejects(nativeIdentityFence(f.plan,f.registration,'new'),readinessMismatch);f.child.off('message',change);assert.equal(f.infoRequests(),1);
});
test('active request discovered by DB initialization prevents SDK owner acceptance',async t=>{
 const f=await readinessFixture(t,{active_busy:true});await assert.rejects(newDatabaseFence(f.plan,f.registration),e=>e.message==='native_requests_active');assert.equal(f.requests.length,1);
});
test('complete native fence passes the real isolated owner with unchanged config and idle inventories',async t=>{
 const f=await readinessFixture(t);const actual=await nativeFence(f.plan,f.registration,'new');assert(sameProcess(actual,f.kernel));assert(actual.db_fds.includes(f.plan.native_db));
 assert(f.requests.some(r=>r.pathname==='/api/config'));assert(f.requests.some(r=>r.pathname==='/api/shell'));
});
test('late registration change during config is refused by the final complete native fence',async t=>{
 const f=await readinessFixture(t,{config_delay_ms:150});let changed=false;
 const change=m=>{if(m?.type==='request'&&m.pathname==='/api/config'&&!changed){changed=true;f.changeGeneration();}};f.child.on('message',change);
 await assert.rejects(nativeFence(f.plan,f.registration,'new'),readinessMismatch);f.child.off('message',change);
 assert(changed);assert(f.requests.some(r=>r.pathname==='/api/shell')); // reaches the final registration check
});
test('SDK request allowlist still rejects shutdown, other origin and mutating info',()=>{
 const origin='http://127.0.0.1:1';guardSdkRequest(origin,origin+'/api/info',{method:'GET'});
 assert.throws(()=>guardSdkRequest(origin,origin+'/api/experimental/persistent-pty/shutdown',{method:'POST'}));
 assert.throws(()=>guardSdkRequest(origin,'http://127.0.0.1:2/api/info',{method:'GET'}));
 assert.throws(()=>guardSdkRequest(origin,origin+'/api/info',{method:'POST'}));
});

// Re-handoff from a prior qualified memory/Supervisor release generation.
async function generationFixture(t,loaded,configured,{prior=true}={}) {
 const root=await fs.mkdtemp(path.join(os.tmpdir(),'handoff-generation-'));t.after(()=>fs.rm(root,{recursive:true,force:true}));
 const pkg={};for(const n of ['original-supervisor','prior-supervisor','new-supervisor','prior-memory','new-memory']){pkg[n]=root+'/'+n;await fs.mkdir(pkg[n]);}
 for(const n of ['original-supervisor','prior-supervisor','new-supervisor'])await fs.writeFile(pkg[n]+'/server.js','export default {};\n');
 for(const n of ['prior-memory','new-memory'])await fs.writeFile(pkg[n]+'/server.mjs','export default {};\n');
 const supSha=handoffSha(fsSync.readFileSync(pkg['new-supervisor']+'/server.js')),memSha=handoffSha(fsSync.readFileSync(pkg['new-memory']+'/server.mjs'));
 const options={retain:true},old_entry={package:pkg['original-supervisor'],options},memory=x=>({package:pkg[x],options:{autoRecall:false,deadlineMs:1500}});
 const old_plugin={id:'opencode-supervisor-task-003b',status:'active',source_type:'file',path:pkg['original-supervisor']+'/server.js',sha256:supSha};
 const supervisor_transition={id:old_plugin.id,old_package:pkg['original-supervisor'],new_package:pkg['new-supervisor'],old_entry,new_entry:{...old_entry,package:pkg['new-supervisor']},old_plugin,new_server_sha256:supSha};
 const main_config_transition={entry:memory('new-memory'),server_sha256:memSha};
 const original=[{type:'document',info:{plugins:[old_entry]}}];
 const configSources=gen=>[{type:'document',info:{plugins:[{...old_entry,package:pkg[gen+'-supervisor']},memory(gen+'-memory')]}}];
 const pluginInventory=gen=>[{id:old_plugin.id,state:{status:'active'},source:{type:'file',path:pkg[gen+'-supervisor']+'/server.js'}},
  {id:'engineering-memory',state:{status:'active'},source:{type:'file',path:pkg[gen+'-memory']+'/server.mjs'}}];
 const f=await readinessFixture(t,{initial_db_open:true,config:configSources(configured),plugins:pluginInventory(loaded)});
 Object.assign(f.plan,{plugins:[old_plugin],routing_sha256:handoffSha(JSON.stringify(canonical(original))),supervisor_transition,main_config_transition});
 if(prior)f.plan.prior_generation={memory_entry:memory('prior-memory'),memory_server_sha256:memSha,supervisor_package:pkg['prior-supervisor'],supervisor_server_sha256:supSha};
 return f;
}
test('old phase admits the exact prior qualified memory and Supervisor generation',async t=>{
 const f=await generationFixture(t,'prior','prior');const live=await nativeFence(f.plan,f.registration,'old');assert(sameProcess(live,f.kernel));
});
test('old phase also admits the reviewed new config written before the prior owner stops',async t=>{
 const f=await generationFixture(t,'prior','new');await nativeFence(f.plan,f.registration,'old');
});
test('prior generation is unknown without an explicit qualified prior binding',async t=>{
 const f=await generationFixture(t,'prior','prior',{prior:false});await assert.rejects(nativeFence(f.plan,f.registration,'old'),e=>e.message==='native_plugins_changed');
});
test('new owner still loading the prior generation is refused',async t=>{
 const f=await generationFixture(t,'prior','new');await assert.rejects(nativeFence(f.plan,f.registration,'new'),e=>e.message==='qualified_supervisor_not_loaded');
});
test('new owner with prior config entries cannot pass routing or memory activation',async t=>{
 const f=await generationFixture(t,'new','prior');await assert.rejects(nativeFence(f.plan,f.registration,'new'),e=>['native_routing_changed','qualified_memory_plugin_not_active'].includes(e.message));
});
test('new owner loading exactly the planned generation passes',async t=>{
 const f=await generationFixture(t,'new','new');const live=await nativeFence(f.plan,f.registration,'new');assert(sameProcess(live,f.kernel));
});
test('prior generation binding must be complete and distinct from the planned generation',()=>{
 const base={main_config_transition:{entry:{package:'/r2/plugin',options:{}}},supervisor_transition:{new_package:'/r2/sup',old_package:'/orig/sup'}};
 const good={memory_entry:{package:'/r1/plugin',options:{}},memory_server_sha256:'a'.repeat(64),supervisor_package:'/r1/sup',supervisor_server_sha256:'b'.repeat(64)};
 assert(validPriorGeneration({...base}));assert(validPriorGeneration({...base,prior_generation:good}));
 for(const bad of [{...good,memory_entry:{package:'/r2/plugin',options:{}}},{...good,supervisor_package:'/r2/sup'},{...good,supervisor_package:'/orig/sup'},
   {...good,memory_server_sha256:'x'},{...good,supervisor_package:'relative'},{...good,memory_entry:{package:'/r1/plugin'}},[]])
  assert(!validPriorGeneration({...base,prior_generation:bad}));
 assert(!validPriorGeneration({prior_generation:good}));
});
// END MAINTAINED READINESS TEST APPEND
