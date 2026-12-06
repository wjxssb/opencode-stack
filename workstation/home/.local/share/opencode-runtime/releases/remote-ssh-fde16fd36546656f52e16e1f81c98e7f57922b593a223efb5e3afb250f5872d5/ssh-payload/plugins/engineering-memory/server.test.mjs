import test from 'node:test';
import assert from 'node:assert/strict';
import adapter, { createClient, modelForTool, SOURCE, validFrame } from './server.mjs';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const binding = { directory: '/candidate', session_id: 'ses1' };
const scope = { account_id:'a', project_id:'p', workspace_id:'w', repo_id:null, branch:null, worktree_id:'wt', trust_domain:'host' };
function frame(status='available') {
  const active = ['available', 'partial'].includes(status);
  return { type:'ENGINEERING_MEMORY',version:1,status,binding,scope,current_facts:[],
    relevant_history:active?[{source_ids:['one'],lines:[{text:'old evidence'}]}]:[],verified_procedures:[],current_code_context:[],documentation:[],warnings:[],
    sources:active?[{id:'one',source_hash:'a'.repeat(64),scope:{...scope}}]:[],budget:{frame_tokens:500, cap_tokens:1200} };
}
const client = fetcher => createClient({bridgeURL:'http://127.0.0.1:18891',token:'test',directory:'/candidate',fetcher,deadlineMs:40});
const recall = c => c.recall({query:'why fail',sessionID:'ses1'});

test('valid frame rejects foreign session, duplicate provenance, and unvalidated SOP',()=>{
  const opts = {directory:'/candidate',sessionID:'ses1'};
  assert.equal(validFrame(frame(),opts),true);
  const bad=frame(); bad.binding={...binding,session_id:'other'};
  assert.equal(validFrame(bad,opts),false);
  const dup=frame(); dup.sources.push(dup.sources[0]);
  assert.equal(validFrame(dup,opts),false);
  const sop=frame();sop.verified_procedures=[{source_ids:['one'],status:'ACTIVE',validated:false}];
  assert.equal(validFrame(sop,opts),false);
});

test('each source scope dimension is bound to frame scope',()=>{
  for (const key of Object.keys(scope)) {
    const f=frame(); f.sources[0].scope[key]='foreign';
    assert.equal(validFrame(f,{directory:'/candidate',sessionID:'ses1'}),false,key);
  }
});

test('SOP support is independent while native closure dependencies stay attributed',()=>{
  const f=frame();Object.assign(f.sources[0],{independent:true,class:'TOOL_RESULT',role:'procedural_support'});
  f.sources.push({id:'holdout',source_hash:'c'.repeat(64),scope:{...scope},independent:true,class:'TOOL_RESULT',role:'procedural_support'});
  f.sources.push({id:'closure',source_hash:'b'.repeat(64),scope:{...scope},independent:false,class:'STATE_PROJECTION',role:'dependency'});
  f.verified_procedures=[{source_ids:['one','holdout','closure'],source_evidence_ids:['one'],validation_receipts:['holdout'],
    independent_support_ids:['one','holdout'],status:'ACTIVE',validated:true,execution_authority:false}];
  const opts={directory:'/candidate',sessionID:'ses1'};
  assert.equal(validFrame(f,opts),true);
  for (const independent_support_ids of [[],['closure'],['missing'],['one','one'],['one']])
    assert.equal(validFrame({...f,verified_procedures:[{...f.verified_procedures[0],independent_support_ids}]},opts),false);
  delete f.verified_procedures[0].independent_support_ids;
  assert.equal(validFrame(f,opts),false);
});

test('procedure roles and epoch provenance cannot promote dependency claims',()=>{
  const epoch='memepoch_'+'a'.repeat(64);
  const f=frame();f.relevant_history=[];
  f.binding={...binding,trust_epoch_id:epoch,admission_state:'CURRENT',owner_revision:'b'.repeat(64)};
  f.sources=['one','holdout','closure'].map((id,i)=>({id,session:'ses-source',source_hash:'c'.repeat(64),scope:{...scope},
    independent:i<2,class:i<2?'TOOL_RESULT':'MEMORY_RECALL',role:i<2?'procedural_support':'dependency',
    trust_epoch_id:epoch,trust_status:'TRUSTED_POST_T0',owner_proof_sha256:'d'.repeat(64)}));
  f.verified_procedures=[{source_ids:['one','holdout','closure'],source_evidence_ids:['one'],validation_receipts:['holdout'],
    independent_support_ids:['one','holdout'],status:'ACTIVE',validated:true,execution_authority:false}];
  const opts={directory:'/candidate',sessionID:'ses1',trustedEpochID:epoch};
  assert.equal(validFrame(f,opts),true);
  for(const patch of [{role:'execution_authority'},{role:'procedural_support',independent:true,class:'MODEL_CLAIM'},
      {trust_epoch_id:'memepoch_'+'e'.repeat(64)},{trust_status:'LEGACY_UNVERIFIED'},{owner_proof_sha256:'missing'},
      {role:'dependency'}]){
    const bad=structuredClone(f);Object.assign(bad.sources[0],patch);
    assert.equal(validFrame(bad,opts),false,JSON.stringify(patch));
  }
  const bad=structuredClone(f);bad.sources[2].role='arbitrary';
  assert.equal(validFrame(bad,opts),false);
});

test('qualified adapter requires the exact epoch and current owner revision',()=>{
  const trustedEpochID='memepoch_'+ 'a'.repeat(64);
  const opts={directory:'/candidate',sessionID:'ses1',trustedEpochID};
  assert.equal(validFrame(frame(),opts),false);
  const f=frame();f.binding={...binding,trust_epoch_id:trustedEpochID,admission_state:'CURRENT',owner_revision:'b'.repeat(64)};
  assert.equal(validFrame(f,opts),true);
  for(const patch of [{trust_epoch_id:'memepoch_'+ 'c'.repeat(64)},{admission_state:'LAGGING'},{owner_revision:'unproven'}])
    assert.equal(validFrame({...f,binding:{...f.binding,...patch}},opts),false);
  assert.equal(validFrame(frame('empty'),opts),true);
});

test('exact frame stays unchanged after real streamed response',async()=>{
  const expected=frame();const c=client(async()=>new Response(JSON.stringify(expected)));
  assert.deepEqual(await recall(c),expected);
});

test('oversized chunked response is canceled before unbounded buffering',async()=>{
  let cancelled=false;
  const c=client(async()=>new Response(new ReadableStream({start(controller){controller.enqueue(new Uint8Array(192001));},cancel(){cancelled=true;}})));
  assert.equal((await recall(c)).status,'unavailable');
  assert.equal(cancelled,true);
});

test('infinite slow body and never-returning fetch fail within deadline',async()=>{
  for(const f of [async()=>new Response(new ReadableStream({start(){}})),async()=>new Promise(()=>{})]){
    const start=Date.now();const got=await recall(client(f));
    assert.equal(got.status,'unavailable');assert.ok(Date.now()-start<200);
  }
});

test('invalid origins and traversal are refused before request',()=>{
  for(const bridgeURL of ['https://example.com','http://user@127.0.0.1:5','http://127.0.0.1:5/sub','http://127.0.0.1:5?x=1'])
    assert.throws(()=>createClient({bridgeURL,token:'test',directory:'/candidate'}));
});

async function hooks(options){
  let hook;let disposed=0;
  const cleanup=await adapter.setup({options,location:{directory:'/candidate'},
    session:{hook:async(name,fn)=>{hook=fn;return{dispose:()=>{disposed++;}};}},
    tool:{transform:async(fn)=>{fn({add(){}});return{dispose:()=>{disposed++;}};}}});
  return{hook,cleanup,disposed:()=>disposed};
}
const input=()=>({sessionID:'ses1',messages:[{role:'user',content:'same query'}],runtimeContext:{version:1,entries:[
  {source:SOURCE,kind:'retrieved',value:frame()}, {source:'other',kind:'state',value:{keep:true}}]}});

test('disabled automatic recall explicitly withdraws old host frame',async()=>{
  const h=await hooks({autoRecall:false}); const i=input(); await h.hook(i);
  assert.equal(i.runtimeContext.entries.find(e=>e.source===SOURCE).value.status,'empty');
  assert.equal(i.runtimeContext.entries.find(e=>e.source==='other').value.keep,true);
  await h.cleanup();assert.equal(h.disposed(),2);
});

test('adapter failure explicitly replaces old evidence',async()=>{
  const h=await hooks({autoRecall:true});const i=input();await h.hook(i);
  const rows=i.runtimeContext.entries.filter(e=>e.source===SOURCE);
  assert.equal(rows.length,1); assert.equal(rows[0].value.status,'unavailable');
  assert.equal(rows[0].value.relevant_history,undefined);
  await h.cleanup();
});

const toolHost=()=>({sessionID:'ses1',messageID:'msg_invoking',id:'call_memory',agent:'build',model:{providerID:'spoofed',id:'wrong'}});
const invoking=()=>({id:'msg_invoking',type:'assistant',agent:'build',model:{providerID:'provider-a',id:'model-a'},
  content:[{type:'tool',id:'call_memory',name:'engineering_memory_recall'}]});

test('manual model comes from exact invoking assistant, independently for each turn',async()=>{
  let current=invoking();const calls=[];
  const ctx={session:{context:async(input,...extra)=>{calls.push(input);assert.equal(extra.length,0);return [
    {id:'another',type:'assistant',agent:'build',model:{providerID:'later',id:'later'},content:[]},current];}}};
  assert.deepEqual(await modelForTool(ctx,toolHost()),current.model);
  current={...invoking(),model:{providerID:'provider-b',id:'model-b'}};
  assert.deepEqual(await modelForTool(ctx,toolHost()),current.model);
  assert.deepEqual(calls,[{sessionID:'ses1'},{sessionID:'ses1'}]);
});

test('manual model refuses unbound, duplicate, foreign and malformed native assistant rows',async()=>{
  for(const rows of [[],[invoking(),invoking()],[{...invoking(),id:'other'}],[{...invoking(),type:'user'}],
    [{...invoking(),agent:'other'}],[{...invoking(),sessionID:'other'}],[{...invoking(),content:[]}],
    [{...invoking(),content:[{type:'tool',id:'call_other',name:'engineering_memory_recall'}]}],
    [{...invoking(),content:[{type:'tool',id:'call_memory',name:'other'}]}],
    [{...invoking(),model:{providerID:'p'}}],{data:[invoking()]}]){
    await assert.rejects(modelForTool({session:{context:async()=>rows}},toolHost()),/native_tool_model_unavailable/);
  }
  await assert.rejects(modelForTool({session:{}},toolHost()),/native_tool_model_unavailable/);
});

test('native context resolution bounds the caller and observes host cancellation',async()=>{
  const start=performance.now();
  await assert.rejects(modelForTool({session:{context:async()=>new Promise(()=>{})}},toolHost(),20),/native_tool_model_unavailable/);
  assert.ok(performance.now()-start<200);
  const controller=new AbortController();controller.abort();let calls=0;
  await assert.rejects(modelForTool({session:{context:async()=>{calls++;return [invoking()];}}},
    {...toolHost(),signal:controller.signal},20),/native_tool_model_unavailable/);
  assert.equal(calls,0);
});

async function manualAdapter(context,fetcher,options={}){
  const dir=mkdtempSync(join(tmpdir(),'engmem-manual-model-'));const token=join(dir,'bridge.token');writeFileSync(token,'fixture', {mode:0o600});
  const tools=[];const previous=globalThis.fetch;globalThis.fetch=fetcher;
  try{
    const cleanup=await adapter.setup({options:{bridgeURL:'http://127.0.0.1:18891',bridgeTokenFile:token,deadlineMs:40,manualDeadlineMs:80,...options},
      location:{directory:'/candidate'},session:{context,hook:async()=>({dispose(){}})},
      tool:{transform:async(fn)=>{fn({add:t=>tools.push(t)});return{dispose(){}};}}});
    return{tool:tools.find(t=>t.name==='engineering_memory_recall'),cleanup:async()=>{await cleanup();rmSync(dir,{recursive:true,force:true});}};
  }catch(error){rmSync(dir,{recursive:true,force:true});throw error;}finally{globalThis.fetch=previous;}
}

test('manual tool serializes the native assistant model in the bridge request body',async()=>{
  let observed;const h=await manualAdapter(async()=>[invoking()],async(_url,init)=>{observed=JSON.parse(init.body);return new Response(JSON.stringify(frame()));});
  try{
    const result=await h.tool.execute({query:'source lookup',depth:'brief',page:2},toolHost());
    assert.equal(result.output.status,'available');assert.deepEqual(observed.model,invoking().model);
    assert.equal(observed.mode,'manual');assert.equal(observed.budget,1200);assert.equal(observed.page,2);
    assert.equal(result.metadata.independent_corroboration,false);
  }finally{await h.cleanup();}
});

test('missing native assistant model withdraws manual recall before any bridge request',async()=>{
  let calls=0;const h=await manualAdapter(async()=>[],async()=>{calls++;throw Error('must not request');});
  try{const result=await h.tool.execute({query:'source'},toolHost());assert.equal(result.output.status,'unavailable');assert.equal(calls,0);}
  finally{await h.cleanup();}
});

test('context lookup and bridge share the whole manual wall deadline',async()=>{
  const h=await manualAdapter(async()=>{await new Promise(r=>setTimeout(r,25));return [invoking()];},async()=>new Promise(()=>{}),{manualDeadlineMs:60});
  try{const start=performance.now();const result=await h.tool.execute({query:'source'},toolHost());
    assert.equal(result.output.status,'unavailable');assert.ok(performance.now()-start<100);}
  finally{await h.cleanup();}
});

test('cancelled context lookup returns promptly and cannot dispatch a late bridge request',async()=>{
  let finish;let calls=0;const controller=new AbortController();
  const h=await manualAdapter(async()=>new Promise(resolve=>{finish=resolve;}),async()=>{calls++;throw Error('late bridge dispatch');});
  try{
    const result=h.tool.execute({query:'source'},{...toolHost(),signal:controller.signal});
    await new Promise(resolve=>setImmediate(resolve));controller.abort();
    assert.equal((await result).output.status,'unavailable');
    finish([invoking()]);await new Promise(resolve=>setImmediate(resolve));
    assert.equal(calls,0);
  }finally{await h.cleanup();}
});
