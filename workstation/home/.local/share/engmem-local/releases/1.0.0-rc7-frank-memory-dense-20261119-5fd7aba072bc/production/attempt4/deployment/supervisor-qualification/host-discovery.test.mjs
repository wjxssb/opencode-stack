import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { createHostDiscovery } from '../supervisor-package/src/host-discovery.js'
import { discover as officialDiscover } from '../supervisor-package/node_modules/@opencode/client/dist/promise/service.js'
import { hostInfo } from '../supervisor-package/src/host-contract.js'

async function fixture(t, { pid=process.pid, generationRace=false }={}) {
 const root=await fs.mkdtemp(path.join(os.tmpdir(),'supervisor-discovery-'));await fs.mkdir(root+'/opencode');
 let requests=0;
 const file=root+'/opencode/service.json';const password='isolated-fixture-secret';
 const server=http.createServer(async(req,res)=>{
  assert.equal(req.method,'GET');assert.equal(req.url,'/api/info');assert.equal(req.headers.authorization,'Basic '+Buffer.from('opencode:'+password).toString('base64'));
  requests++;res.setHeader('Content-Type','application/json');res.end(JSON.stringify({pid,version:'fixture',build:{sha256:'fixture-only'}}));
  if(generationRace&&requests===1)await fs.writeFile(file,JSON.stringify({id:'new-generation',pid,version:'fixture',url,password}),{mode:0o600});
 });
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));const url='http://127.0.0.1:'+server.address().port;
 await fs.writeFile(file,JSON.stringify({id:'owned-fixture',pid,version:'fixture',url,password}),{mode:0o600});
 t.after(async()=>{await new Promise(resolve=>server.close(resolve));await fs.rm(root,{recursive:true,force:true});});
 return {root,file,url,requests:()=>requests};
}

test('real pinned SDK authenticates service.json and exact current-process endpoint without legacy alias',async t=>{
 const f=await fixture(t);const lookup=createHostDiscovery({discoverService:officialDiscover,hostInfo,stateRoot:f.root});
 const endpoint=await lookup();assert.equal(endpoint.url,f.url);assert.equal((await hostInfo(endpoint,2000)).pid,process.pid);
 assert.equal(f.requests(),5);await assert.rejects(fs.lstat(f.root+'/opencode/service-local.json'),{code:'ENOENT'});
});

test('real SDK remains compatible with legacy service-local, without new registration writes',async t=>{
 const f=await fixture(t);await fs.rename(f.file,f.root+'/opencode/service-local.json');
 const lookup=createHostDiscovery({discoverService:officialDiscover,hostInfo,stateRoot:f.root});
 assert.equal((await lookup()).url,f.url);await assert.rejects(fs.lstat(f.file),{code:'ENOENT'});
});

test('healthy foreign service and unknown explicit relative path never grant authority',async t=>{
 const f=await fixture(t,{pid:process.pid+100000});const lookup=createHostDiscovery({discoverService:officialDiscover,hostInfo,stateRoot:f.root});
 assert.equal(await lookup(),undefined);await assert.rejects(lookup({file:'relative.json'}),/absolute/);
});

test('registration generation replacement between official reads fails closed',async t=>{
 const f=await fixture(t,{generationRace:true});const lookup=createHostDiscovery({discoverService:officialDiscover,hostInfo,stateRoot:f.root});
 assert.equal(await lookup(),undefined);
});

test('public-readable or symlinked registration is refused before network calls',async t=>{
 const f=await fixture(t);const lookup=createHostDiscovery({discoverService:officialDiscover,hostInfo,stateRoot:f.root});
 await fs.chmod(f.file,0o644);assert.equal(await lookup(),undefined);assert.equal(f.requests(),0);
 await fs.chmod(f.file,0o600);await fs.rename(f.file,f.file+'.actual');await fs.symlink(f.file+'.actual',f.file);
 assert.equal(await lookup(),undefined);assert.equal(f.requests(),0);
});

test('live wrong-PID first channel does not hide owning legacy channel; ambiguity rejected',async()=>{
 const events=[];const endpoints={json:{url:'http://own-1'},local:{url:'http://own-2'}};
 const options={stateRoot:'/private',snapshot:async()=> 'same-inode-generation',
  discoverService:async({file})=>{events.push(file);return file.endsWith('service.json')?endpoints.json:endpoints.local},
  hostInfo:async endpoint=>({pid:endpoint===endpoints.json?999:process.pid,version:'fixture'})};
 assert.equal((await createHostDiscovery(options)()).url,'http://own-2');
 options.hostInfo=async()=>({pid:process.pid,version:'fixture'});
 await assert.rejects(createHostDiscovery(options)(),/ambiguous/);
 assert(events.every(p=>p.startsWith('/private/opencode/')));
});

test('endpoint/auth and live build drift after discovery never grant authority',async()=>{
 for(const mismatch of ['auth','build']){
  let read=0,health=0;
  const lookup=createHostDiscovery({stateRoot:'/private',snapshot:async()=> 'same-generation',
   discoverService:async()=>({url:'http://own',auth:mismatch==='auth'&&++read>1?'changed':'original'}),
   hostInfo:async()=>({pid:process.pid,version:'fixture',build:{sha256:mismatch==='build'&&++health>1?'changed':'original'}})});
  assert.equal(await lookup({file:'/private/opencode/service.json'}),undefined);
 }
});
