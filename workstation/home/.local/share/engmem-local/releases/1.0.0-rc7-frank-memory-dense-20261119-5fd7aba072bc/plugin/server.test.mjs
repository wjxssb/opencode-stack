import test from 'node:test';
import assert from 'node:assert/strict';
import adapter, { createClient, modelForTool, SOURCE, validFrame, staleOrFrame, unavailable, compactFrame, requestQuery, BRIDGE_POLICY, FRAME_POLICY, FRAME_LIMITS, summarizeStatus } from './server.mjs';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createServer } from 'node:http';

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

// 2026-10-23: the automatic recall missed its deadline on about half the turns of an 860K-token session; every switch
// between a recall frame and an "unavailable" one made the host re-send the whole frame (56 full frames).
test('a deadline miss for the same query re-delivers the previous frame marked stale',()=>{
  const memory=new Map(); const good=frame('partial');
  assert.equal(staleOrFrame(memory,'ses1','same query',good),good);
  for(const reason of ['recall_deadline','memory_deadline']){
    const again=staleOrFrame(memory,'ses1','same query',unavailable(reason));
    assert.equal(again.status,'partial'); assert.equal(again.stale.reason,reason);
    assert.deepEqual(again.relevant_history,good.relevant_history);
  }
});
test('another query, a scope problem or another failure still withdraws explicitly',()=>{
  const memory=new Map(); staleOrFrame(memory,'ses1','same query',frame('partial'));
  assert.equal(staleOrFrame(memory,'ses1','a new request',unavailable('recall_deadline')).status,'unavailable');
  staleOrFrame(memory,'ses1','same query',frame('partial'));
  assert.equal(staleOrFrame(memory,'ses1','same query',unavailable('owner_scope_unavailable')).status,'unavailable');
  // the withdrawal also forgets the frame: a later deadline miss cannot bring the withdrawn recall back
  assert.equal(staleOrFrame(memory,'ses1','same query',unavailable('recall_deadline')).status,'unavailable');
  staleOrFrame(memory,'ses1','same query',frame('partial'));
  assert.equal(staleOrFrame(memory,'ses2','same query',unavailable('recall_deadline')).status,'unavailable');
});

// 2026-10-30 audit (PR-10): frames were 39-45% of long requests; this source restated its policy, binding, scope,
// budget and provenance hashes in every frame and re-sent the session's own history. The host keeps every earlier
// frame and patches later ones, so the frame is a keyed, bounded projection of the validated bridge frame.
const ref = n => String(n).padStart(12, '0');
const ev = n => `ev_${ref(n)}${'f'.repeat(52)}`;
function recallFrame({ own = 0, other = 2, facts = 1, text = 'tool line', revision = 'b'.repeat(64), journal = 7, used = 900, score = 0.3 } = {}) {
  const episode = (i, session) => ({ episode_id: `ep_${session}_${i}`, session, time: `2026-10-2${i % 9}T00:00:00Z`, partial_episode: true,
    omitted_observations: 3, retrieval: { keyword_score: score, semantic_score: 0 }, source_ids: [ev(100 + i + (session === 'ses1' ? 50 : 0))],
    lines: [{ authority: 'TOOL_REPORTED', id: ev(100 + i + (session === 'ses1' ? 50 : 0)), state: 'succeeded', time: '2026-10-20T00:00:00Z', text,
      tool_observation: { assessment: 'CALL_COMPLETED', semantics: 'historical_result_not_live_state', task_success: 'NOT_PROVEN' } }] });
  const history = [...Array.from({ length: other }, (_, i) => episode(i, 'ses_other')), ...Array.from({ length: own }, (_, i) => episode(i, 'ses1'))];
  const current_facts = Array.from({ length: facts }, (_, i) => ({ actor: 'model', authority: 'core_obligation_log', cause: 'tool', kind: 'requirement',
    reason: 'r'.repeat(500), requirement: '要'.repeat(500), recorded_at: `2026-10-1${i}T00:00:00Z`, session: 'ses_old', source_ids: [ev(i + 1)], status: 'open' }));
  const ids = [...current_facts.flatMap(f => f.source_ids), ...history.flatMap(h => h.source_ids)];
  return { type: 'ENGINEERING_MEMORY', version: 1, status: 'partial', policy: BRIDGE_POLICY, intents: ['current_fact'],
    binding: { ...binding, admission_state: 'CURRENT', owner_revision: revision, as_of_journal_revision: journal, privacy_policy: 'engmem-privacy/2', trust_epoch_id: 'memepoch_x' },
    scope, budget: { cap_tokens: 1800, dropped_items: 2, frame_tokens: used, used_tokens: used, tier: 't1', policy: 'complete_serialized_frame; zero-tier carries withdrawal overhead only' },
    temporal: { evidence_as_of: null, semantics: 'historical_evidence_not_live_state' }, warnings: ['history_unavailable:TimeoutError'],
    current_facts, relevant_history: history, verified_procedures: [], current_code_context: [], documentation: [],
    sources: ids.map(id => ({ id, class: 'TOOL_RESULT', independent: true, scope: { ...scope }, session: 'ses_other', source_hash: 'c'.repeat(64),
      content_hash: 'd'.repeat(64), owner_proof_sha256: 'e'.repeat(64), trust_epoch_id: 'memepoch_x', trust_status: 'TRUSTED_POST_T0', revision: '1:x', record: 'r', system: 'opencode_projection', valid_from: null, valid_to: null })) };
}


// Every source a frame cites resolves: on the item itself (its only user) or in sources.
const unresolved = out => [
  ...Object.entries(out.current_facts ?? {}).flatMap(([key, f]) => (f.source_ids ?? [key]).filter(id => !(f.source_ids ? out.sources?.[id] : f.class ?? out.sources?.[id]))),
  ...Object.values(out.relevant_history ?? {}).flatMap(h => h.lines.filter(l => !(l.class ?? out.sources?.[l.id])).map(l => l.id)),
];
test('the recall frame keeps cited items and ids, never policy, binding, scope, budget accounting or hashes',()=>{
  const out=compactFrame(recallFrame(),'ses1');const text=JSON.stringify(out);
  for(const gone of ['policy','binding','scope','budget','temporal'])assert.equal(out[gone],undefined,gone);
  assert.doesNotMatch(text,/owner_proof|source_hash|content_hash|trust_epoch|retrieval|tool_observation|historical_result_not_live_state/);
  assert.deepEqual(Object.keys(out.relevant_history),['ep_ses_other_0','ep_ses_other_1']);
  assert.deepEqual(Object.keys(out.current_facts),[ref(1)]);
  assert.ok(out.current_facts[ref(1)].reason.length<=FRAME_LIMITS.reason+1);
  // a source used once is stated on its item; nothing is left for sources
  assert.equal(out.relevant_history.ep_ses_other_0.lines[0].class,'TOOL_RESULT');
  assert.equal(out.current_facts[ref(1)].independent,true);assert.equal(out.current_facts[ref(1)].source_ids,undefined);
  assert.equal(out.sources,undefined);assert.deepEqual(unresolved(out),[]);
  assert.equal(out.current_facts[ref(1)].recorded_at,'2026-10-10T00:00Z');
  // a source two items cite stays in sources
  const shared=recallFrame();shared.relevant_history[1].lines[0].id=ev(100);shared.relevant_history[1].source_ids=[ev(100)];
  const both=compactFrame(shared,'ses1');
  assert.deepEqual(both.sources,{[ref(100)]:{class:'TOOL_RESULT',independent:true}});assert.deepEqual(unresolved(both),[]);
  assert.deepEqual(out.truncated,{items:2});
  assert.ok(FRAME_POLICY.includes(BRIDGE_POLICY));
});

test('a policy the adapter does not know stays in the frame',()=>{
  const out=compactFrame({...recallFrame(),policy:'A newer bridge policy.'},'ses1');
  assert.equal(out.policy,'A newer bridge policy.');
});

test('the current session\'s own history is skipped; only-own recall becomes empty',()=>{
  const out=compactFrame(recallFrame({own:3}),'ses1');
  assert.deepEqual(Object.keys(out.relevant_history),['ep_ses_other_0','ep_ses_other_1']);
  assert.ok(!JSON.stringify(out).includes(ref(150)));
  const only=compactFrame(recallFrame({own:2,other:0,facts:0}),'ses1');
  assert.equal(only.status,'empty');assert.equal(only.relevant_history,undefined);assert.equal(only.sources,undefined);
});

test('per-turn bookkeeping changes (revisions, token counts, retrieval scores) produce an identical frame',()=>{
  const a=compactFrame(recallFrame(),'ses1');
  const b=compactFrame(recallFrame({revision:'f'.repeat(64),journal:8,used:950,score:0.9}),'ses1');
  assert.deepEqual(a,b);
});

test('the frame cap drops oldest history first, counts it, and keeps citations closed',()=>{
  const out=compactFrame(recallFrame({other:40,facts:8,text:'行'.repeat(600)}),'ses1');
  assert.ok(Buffer.byteLength(JSON.stringify(out))<=FRAME_LIMITS.bytes);
  assert.ok(out.truncated.items>2);
  assert.deepEqual(unresolved(out),[]);
  const times=Object.values(out.relevant_history??{}).map(h=>h.time);
  assert.ok(times.every(t=>t>='2026-10-20'),'the newest episodes are the ones kept');
});

test('unavailable, empty and stale frames keep their status and reason only',()=>{
  assert.deepEqual(compactFrame(unavailable('recall_deadline'),'ses1'),{status:'unavailable',reason:'recall_deadline'});
  const stale=compactFrame({...recallFrame(),stale:{reason:'memory_deadline',meaning:'Recall for this request missed its deadline.'}},'ses1');
  assert.deepEqual(stale.stale,{reason:'memory_deadline'});
});

test('the hook delivers the compact frame and states the frame policy once in system',async()=>{
  const h=await hooks({autoRecall:false});const i={...input(),system:[]};await h.hook(i);
  assert.deepEqual(i.runtimeContext.entries.find(e=>e.source===SOURCE).value,{status:'empty',reason:'auto_recall_disabled'});
  assert.deepEqual(i.system,[{type:'text',text:FRAME_POLICY}]);
  await h.cleanup();
});

// 2026-10-30 audit EMR-1: Core lowers its notices to role "user" without metadata; on 859 of 2414 steps the last
// user message was such a notice and recall searched it instead of the request.
const notices=[
  '<system-reminder>\nFiles changed on disk (by a command, another session or the user). That is usually deliberate\n\n/tmp/x\n</system-reminder>',
  '<shell id="sh_1" state="completed" command="git status">\nclean\n</shell>',
  '<subagent sessionID="ses_c" state="completed" description="review">\ndone\n</subagent>',
  '<kernel-message id="msg_1" kind="reminder" from="kernel">\nping\n</kernel-message>',
  '<document-index document="doc:1" kind="layout" state="done">\n</document-index>',
  'The host still records unfinished user requests: msg_1. Continue.',
  'Instructions from: /home/frank/AGENTS.md\n# rules',
  '[repeat-guard] This exact tool input was already dispatched 2 times in this session with the same outcome.',
  'OpenCode detected an incomplete response (empty-response); automatic continuation 1/2.',
  'OpenCode has requested recovery of this unfinished execution after its own background server process stopped.',
  'The following shell command was executed by the user:\n\nCommand:\nls\n\nOutput:\n',
  '{"source":"supertask","kind":"task-completion","task":{"id":3}}',
];
test('the recall query is the last real user request, never a host notice lowered to role user',()=>{
  const ask={role:'user',content:[{type:'text',text:'Fix the CGCI index deadline bug'}],metadata:{}};
  const asst={role:'assistant',content:[{type:'text',text:'Working.'}]};
  for(const text of notices){
    assert.equal(requestQuery([ask,asst,{role:'user',content:[{type:'text',text}]}]),'Fix the CGCI index deadline bug',text.slice(0,30));
    assert.equal(requestQuery([ask,asst,{role:'user',content:text}]),'Fix the CGCI index deadline bug',text.slice(0,30));
  }
  // a marked synthetic message is skipped whatever its text; several notices fall back to the previous real request
  const marked={role:'user',content:'Please also update the docs',metadata:{synthetic:true,source:'x'}};
  assert.equal(requestQuery([ask,asst,marked,{role:'user',content:notices[0]},{role:'user',content:notices[1]}]),'Fix the CGCI index deadline bug');
  // the latest real request wins over an earlier one; user text that only mentions a wrapper is still the request
  for(const text of ['second request','[Image 1] 修复','why does <shell id> appear?','OpenCode is slow'])
    assert.equal(requestQuery([ask,asst,{role:'user',content:text},{role:'user',content:notices[2]}]),text);
  // no real request left in the window: the last user message, as before
  assert.equal(requestQuery([{role:'user',content:notices[5]},asst,{role:'user',content:notices[0]}]),notices[0]);
  assert.equal(requestQuery([]),'');
});

test('notices between steps keep the recall query, so a deadline miss re-delivers the same-query frame',async()=>{
  const dir=mkdtempSync(join(tmpdir(),'engmem-query-'));const token=join(dir,'bridge.token');writeFileSync(token,'fixture',{mode:0o600});
  const sent=[];let reply=()=>frame('partial');const previous=globalThis.fetch;
  globalThis.fetch=async(url,init)=>{if(String(url).endsWith('/core'))return new Response(JSON.stringify({text:''}));sent.push(JSON.parse(init.body).query);return new Response(JSON.stringify(reply()));};
  let hook;
  try{
    const cleanup=await adapter.setup({options:{bridgeURL:'http://127.0.0.1:18891',bridgeTokenFile:token,autoRecall:true,deadlineMs:40},
      location:{directory:'/candidate'},session:{hook:async(name,fn)=>{hook=fn;return{dispose(){}};}},tool:{transform:async()=>({dispose(){}})}});
    const ask={role:'user',content:[{type:'text',text:'same query'}],metadata:{}};const asst={role:'assistant',content:'Working.'};
    const step=async messages=>{const i={sessionID:'ses1',messages,runtimeContext:{version:1,entries:[]},system:[]};await hook(i);
      return i.runtimeContext.entries.find(e=>e.source===SOURCE).value;};
    assert.equal((await step([ask])).status,'partial');
    reply=()=>({...frame('unavailable'),reason:'recall_deadline'});
    const stale=await step([ask,asst,{role:'user',content:notices[0]}]);
    assert.equal(stale.status,'partial');assert.deepEqual(stale.stale,{reason:'recall_deadline'});
    await step([ask,asst,{role:'user',content:notices[0]},asst,{role:'user',content:notices[1]}]);
    assert.deepEqual(sent,['same query','same query','same query']);
    await cleanup();
  }finally{globalThis.fetch=previous;rmSync(dir,{recursive:true,force:true});}
});

// 2026-10-30 audit EMR-7: the projection dropped who recorded a requirement, and the bridge's fixed outcome text took most of
// the tool-line cap (auto-q02 ended at 'code_overview (call 1 of 1) failed: NON_GIT_WORKSPA…').
test('facts keep actor and cause; a tool line states its outcome in a field and the text cap applies to tool, target and output',()=>{
  const f=recallFrame();const out=compactFrame(f,'ses1');
  assert.equal(out.current_facts[ref(1)].actor,'model');assert.equal(out.current_facts[ref(1)].cause,'tool');
  const output='tools.code-intelligence.code_overview (call 1 of 1) failed: NON_GIT_WORKSPACE_REQUIRES_EXPLICIT_BINDING The script stopped because this failure was not caught.';
  const line=f.relevant_history[0].lines[0];
  line.tool_observation={assessment:'CALL_COMPLETED',authority:'tool_reported',host_status:'completed',reason:'No structured task outcome was reported.',
    reported_status:null,semantics:'historical_result_not_live_state',task_success:'NOT_PROVEN'};
  line.text='execute:  -> call=unknown: reported=None assessment=CALL_COMPLETED reason=No structured task outcome was reported.; task_success=NOT_PROVEN; historical tool report. '+output;
  const other=f.relevant_history[1].lines[0];
  other.tool_observation={assessment:'PARTIAL',reason:'Tool reported partial: 2 of 3 files.',reported_status:'partial',task_success:'NOT_PROVEN'};
  other.text='shell: make test -> call=failed (exit 2): reported=partial assessment=PARTIAL reason=Tool reported partial: 2 of 3 files.; task_success=NOT_PROVEN; historical tool report. FAIL x';
  const got=compactFrame(f,'ses1').relevant_history;
  assert.equal(got.ep_ses_other_0.lines[0].text,'execute:  -> call=unknown: '+output);
  assert.deepEqual(got.ep_ses_other_0.lines[0].outcome,{assessment:'CALL_COMPLETED'});
  assert.equal(got.ep_ses_other_1.lines[0].text,'shell: make test -> call=failed (exit 2): FAIL x');
  assert.deepEqual(got.ep_ses_other_1.lines[0].outcome,{assessment:'PARTIAL',reported:'partial',reason:'Tool reported partial: 2 of 3 files.'});
  assert.ok(!JSON.stringify(got).includes('historical tool report'));
  // a text that does not carry exactly the rendering of its observation is left as the bridge sent it
  other.text='shell: make test -> call=failed (exit 2): reported=partial assessment=NOT_PROVEN reason=x; task_success=NOT_PROVEN; historical tool report. FAIL x';
  const kept=compactFrame(f,'ses1').relevant_history.ep_ses_other_1.lines[0];
  assert.equal(kept.text,other.text);assert.equal(kept.outcome,undefined);
  assert.match(FRAME_POLICY,/outcome is the call assessment/);assert.match(FRAME_POLICY,/actor model/);
});


test('pure continuation keeps the genuine topic; a new task or cancellation resets it',()=>{
  const user=text=>({role:'user',content:text});
  for (const tail of ['继续','顺便优化','继续修复优化','continue']) {
    const query=requestQuery([user('Audit PDF column whitespace with pixels'),user(tail)]);
    assert.match(query,/PDF column/);assert.ok(query.includes(tail));
  }
  for (const task of ['Stop. New task: inspect audio','取消这个，检查浏览器','继续检查音频'])
    assert.equal(requestQuery([user('old PDF task'),user(task)]),task);
});

test('both pure reading tools declare their readonly contract',async()=>{
  const tools=[];
  const dispose=await adapter.setup({options:{},location:{directory:'/fixture'},
    session:{hook:async()=>({dispose:async()=>{}})},
    tool:{transform:async fn=>{fn({add:t=>tools.push(t)});return{dispose:async()=>{}}}}});
  try {assert.equal(tools.length,2);for(const tool of tools)assert.equal(tool.options.readOnly,true);}
  finally {await dispose();}
});

test('manual status uses manual budget without extending automatic recall',async()=>{
  const c=createClient({bridgeURL:'http://127.0.0.1:18891',token:'fixture',directory:'/candidate',deadlineMs:5,manualDeadlineMs:200,
    fetcher:async()=>{await new Promise(r=>setTimeout(r,30));return new Response(JSON.stringify({hindsight_healthy:true}));}});
  assert.equal((await c.status()).hindsight_healthy,true);
});

test('healthy backend does not conceal capture gaps, quarantines or deadletters',()=>{
  const value=summarizeStatus({hindsight_healthy:true,components:{capture:{counts:{gaps_open:{owner_scope_unavailable:2},deliveries:{'episodes:deadletter':3,'episodes:quarantined':4}}}}});
  assert.equal(value.status,'healthy');assert.equal(value.capture_coverage,'partial');
  assert.equal(value.outbox_deadletter,3);assert.equal(value.open_capture_gaps,2);assert.equal(value.outbox_quarantined,4);
  assert.equal(summarizeStatus({hindsight_healthy:true}).capture_coverage,'unknown');
});

test('a compacted frame keeps the path of a recorded image or recording, not its bytes',()=>{
  const line=(media)=>({id:'one',authority:'USER_DECLARED',time:'2026-11-05T00:00:00+00:00',text:'see the attached clip',...(media?{media}:{})});
  const history=(media)=>[{session:'ses_other',time:'2026-11-05T00:00:00+00:00',title:'clip',turn_outcome:'succeeded',source_ids:['one'],lines:[line(media)]}];
  const withMedia=compactFrame({...frame(),relevant_history:history([
    {name:'a.mp4',mime:'video/mp4',path:'/archive/a.mp4',bytes:9},
    {name:'b.png',mime:'image/png',path:'/archive/b.png'},
    {name:'c.png',mime:'image/png',path:'/archive/c.png'},
  ])},'ses1');
  const text=JSON.stringify(withMedia);
  assert.match(text,/\/archive\/a\.mp4/);
  assert.match(text,/\/archive\/b\.png/);
  assert.doesNotMatch(text,/\/archive\/c\.png/);
  assert.doesNotMatch(JSON.stringify(compactFrame({...frame(),relevant_history:history()},'ses1')),/"media"/);
});

// 2026-11-05: the compacted frame kept a path but not its host or how many references it left out, and an archive path
// costs about 83 tokens against a handle's 16. The bridge checked the file exists; the adapter only states it shorter.
test('a compacted frame names an archived original by its handle, with its host and what was left out',()=>{
  const sha='ab12cd34ef56'+'0'.repeat(52);
  const line=(media,extra={})=>({id:'one',authority:'USER_DECLARED',time:'2026-11-05T00:00:00+00:00',text:'see it',media,...extra});
  const compact=l=>compactFrame({...frame(),relevant_history:[{session:'ses_other',time:'2026-11-05T00:00:00+00:00',title:'t',turn_outcome:'succeeded',source_ids:['one'],lines:[l]}]},'ses1')
    .relevant_history['one'].lines[0];
  const long=[`/home/frank/.local/share/opencode/media-archive/${sha}.png`,`~/.local/share/opencode/media-archive/${sha}.png`,`OpenCode media-archive/${sha}.png`,
    `file:///home/frank/.local/share/opencode/media-archive/${sha}.png`,'media:ab12cd34ef56',`media:${sha}`];
  for(const path of long)assert.deepEqual(compact(line([{name:'a.png',mime:'image/png',path}])).media,[{name:'a.png',mime:'image/png',path:'media:ab12cd34ef56'}],path);
  // anything else is not ours to shorten
  for(const path of ['/tmp/a.png','file:///tmp/a.png',`/other/${sha}.png`,'/w/media-archive/short.png','media:short'])
    assert.equal(compact(line([{path}])).media[0].path,path);
  // the host holding it stays, and a path the bridge found gone leaves name and type
  assert.deepEqual(compact(line([{name:'a',host:'controller',path:long[0],note:'n',origin:'o',kind:'kept',original_bytes:9}])).media,[{name:'a',host:'controller',path:'media:ab12cd34ef56'}]);
  assert.deepEqual(compact(line([{name:'gone.png',mime:'image/png',note:'not in the media archive'}])).media,[{name:'gone.png',mime:'image/png'}]);
  // what the adapter and the bridge left out is counted
  const three=[{path:'/a'},{path:'/b'},{path:'/c'}];
  assert.equal(compact(line(three)).media_omitted,1);
  assert.equal(compact(line(three,{media_omitted:5})).media_omitted,6);
  assert.equal(compact(line(three.slice(0,2),{media_omitted:5})).media_omitted,5);
  assert.equal(compact(line(three.slice(0,2))).media_omitted,undefined);
  assert.match(FRAME_POLICY,/media:/);
});

// 2026-11-05: frames told the model to cite ids nothing accepted, about 69 tokens each against 16. The bridge frame keeps the
// full id where machines read it (validFrame's binding, capture's deletion lineage); what the model reads is the short one.
test('a compacted frame states every source by its short id, from a full or an already short bridge line',()=>{
  const full=recallFrame({facts:2});
  const short=structuredClone(full);for(const h of short.relevant_history)for(const l of h.lines)l.id=l.id.slice(3,15);
  for(const f of [full,short]){
    const out=compactFrame(f,'ses1');const text=JSON.stringify(out);
    assert.doesNotMatch(text,/ev_[0-9a-f]{64}/);
    assert.equal(out.relevant_history.ep_ses_other_0.lines[0].id,ref(100));
    assert.equal(out.relevant_history.ep_ses_other_0.source_ids,undefined);
    assert.equal(out.relevant_history.ep_ses_other_0.lines[0].class,'TOOL_RESULT');
    assert.deepEqual(Object.keys(out.current_facts),[ref(1),ref(2)]);
    assert.deepEqual(unresolved(out),[]);
  }
  // a source two items cite is stated once, under the id they both show
  const shared=recallFrame();
  shared.relevant_history[1].lines[0].id=ev(100).slice(3,15);shared.relevant_history[1].source_ids=[ev(100)];
  const out=compactFrame(shared,'ses1');
  assert.deepEqual(out.sources,{[ref(100)]:{class:'TOOL_RESULT',independent:true}});assert.deepEqual(unresolved(out),[]);
  // a fact with several sources lists them, and is keyed by them, short
  const several=recallFrame();several.current_facts[0].source_ids=[ev(1),ev(2)];several.sources.push({...several.sources[0],id:ev(2)});
  const fact=compactFrame(several,'ses1').current_facts[`${ref(1)}+${ref(2)}`];
  assert.deepEqual(fact.source_ids,[ref(1),ref(2)]);
  // a procedure's ids too, and an id that is not evidence's own form stays whole
  const sop=recallFrame();sop.verified_procedures=[{id:'sop1',status:'ACTIVE',source_ids:[ev(1),'code:file.ts'],independent_support_ids:[ev(1)]}];
  const item=compactFrame(sop,'ses1').verified_procedures.sop1;
  assert.deepEqual(item.source_ids,[ref(1),'code:file.ts']);assert.deepEqual(item.independent_support_ids,[ref(1)]);
});

test('the bridge frame a manual recall returns keeps full ids for validation and lineage, and the policy matches the bridge',()=>{
  const f=recallFrame();
  assert.equal(f.sources[0].id,ev(1));
  assert.match(BRIDGE_POLICY,/Cite a source by its short id/);assert.match(BRIDGE_POLICY,/engineering_memory_recall with that id returns the record/);
  assert.doesNotMatch(BRIDGE_POLICY,/Cite source ids/);
  assert.equal(compactFrame(f,'ses1').policy,undefined);
});

test('the recall tool says it takes a short id',async()=>{
  const tools=[];
  const dispose=await adapter.setup({options:{},location:{directory:'/fixture'},session:{hook:async()=>({dispose:async()=>{}})},
    tool:{transform:async fn=>{fn({add:t=>tools.push(t)});return{dispose:async()=>{}}}}});
  try{assert.match(tools.find(t=>t.name==='engineering_memory_recall').description,/short id/);}finally{await dispose();}
});

test("an exact lookup and what was not searched reach the model, and an exact hit is dropped last", () => {
  const item = (id, exact, time) => ({ episode_id: id, session: "ses_other", time, lines: [{ id: `ev_${"a".repeat(64)}`, authority: "TOOL_REPORTED", text: "x".repeat(450), tool: "shell" }], source_ids: [`ev_${"a".repeat(64)}`], ...(exact ? { exact: "TOKEN_1" } : {}) });
  const frame = { status: "available", relevant_history: [item("ep_exact", true, "2020-01-01T00:00:00Z"), ...Array.from({ length: 80 }, (_, n) => item(`ep_${n}`, false, "2026-01-01T00:00:00Z"))],
    exact: [{ term: "TOKEN_1", total: 9, sessions: 2, shown: 1, next_page: 1 }], coverage: { sessions: 3, not_searched: { GAP: 1 } }, sources: [], warnings: [] };
  const out = compactFrame(frame, "ses_me");
  assert.deepEqual(out.exact, frame.exact);
  assert.deepEqual(out.coverage, frame.coverage);
  assert.ok(out.relevant_history.ep_exact, "the exact hit stays though it is the oldest");
  assert.equal(out.relevant_history.ep_exact.exact, "TOKEN_1");
  assert.equal(out.relevant_history.ep_exact.lines[0].tool, "shell");
  assert.ok(out.truncated.items > 0);
  assert.ok(Buffer.byteLength(JSON.stringify(out)) <= FRAME_LIMITS.bytes);
});

test("coverage is said on a miss, and left out of a healthy hit so it is no patch on every request", () => {
  const hit = { status: "available", relevant_history: [{ episode_id: "ep_1", session: "ses_other", lines: [], source_ids: [] }], coverage: { sessions: 3 }, sources: [], warnings: [] };
  assert.equal(compactFrame(hit, "ses_me").coverage, undefined);
  const miss = { status: "empty", relevant_history: [], coverage: { sessions: 3 }, sources: [], warnings: [] };
  assert.deepEqual(compactFrame(miss, "ses_me").coverage, { sessions: 3 });
});

test("a recall deadline can be set far above what automatic recall used to allow, and stays bounded", () => {
  const make = (deadlineMs, manualDeadlineMs) => createClient({ bridgeURL: "http://127.0.0.1:1/", token: "t", directory: "/d", deadlineMs, manualDeadlineMs });
  assert.ok(make(20000, 120000));
  assert.throws(() => make(600000, 600000), /invalid_deadline/);
  assert.throws(() => make(20000, 600000), /invalid_manual_deadline/);
});

test("L3 goes in system, in the bytes the bridge gave, and is not asked for on every request", async () => {
  const dir = mkdtempSync(join(tmpdir(), "core-"));
  const token = join(dir, "t"); writeFileSync(token, "tok");
  let asked = 0;
  const server = createServer((req, res) => {
    let body = ""; req.on("data", d => body += d); req.on("end", () => {
      res.setHeader("content-type", "application/json");
      if (req.url === "/core") { asked++; res.end(JSON.stringify({ text: "CORE BYTES" })); return; }
      res.end(JSON.stringify({ type: "ENGINEERING_MEMORY", version: 1, status: "empty", binding: { directory: "/d", session_id: "ses_1" }, current_facts: [], relevant_history: [], verified_procedures: [], current_code_context: [], documentation: [], sources: [], warnings: [] }));
    });
  });
  await new Promise(r => server.listen(0, "127.0.0.1", r));
  try {
    const hooks = {};
    const dispose = await adapter.setup({ options: { bridgeURL: `http://127.0.0.1:${server.address().port}/`, bridgeTokenFile: token, autoRecall: true }, location: { directory: "/d" },
      session: { hook: async (name, fn) => { hooks[name] = fn; return { dispose() {} }; } }, tool: { transform: async () => ({ dispose() {} }) } });
    for (let n = 0; n < 2; n++) {
      const input = { sessionID: "ses_1", messages: [{ role: "user", content: "hello there friend" }], model: {}, runtimeContext: { version: 1, entries: [] }, system: [] };
      await hooks.context(input);
      assert.equal(input.system.at(-1).text, "CORE BYTES");
      assert.equal(input.system.at(-2).text, FRAME_POLICY);
    }
    assert.equal(asked, 1);
    await dispose();
  } finally { server.closeAllConnections?.(); server.close(); rmSync(dir, { recursive: true, force: true }); }
});

test("L3: the bridge's empty answer replaces what was held, its silence holds it only a while, and the call carries what fences it", async () => {
  const dir = mkdtempSync(join(tmpdir(), "core-"));
  const token = join(dir, "t"); writeFileSync(token, "tok");
  let reply = { text: "CORE BYTES" }, seen, clock = 0, hook;
  const previous = globalThis.fetch, now = performance.now;
  performance.now = () => clock * 1000;
  globalThis.fetch = async (url, init) => {
    if (String(url).endsWith("/core")) { seen = JSON.parse(init.body); if (reply === null) throw new Error("down"); return new Response(JSON.stringify(reply)); }
    return new Response(JSON.stringify({ type: "ENGINEERING_MEMORY", version: 1, status: "empty", binding: { directory: "/d", session_id: "ses_1" }, current_facts: [], relevant_history: [], sources: [] }));
  };
  const text = async () => {
    const input = { sessionID: "ses_1", messages: [{ role: "user", content: "hello there friend" }], model: {}, acpContext: { binding: { scope: "main" } }, runtimeContext: { version: 1, entries: [] }, system: [] };
    await hook(input);
    return input.system.at(-1).text;
  };
  try {
    const dispose = await adapter.setup({ options: { bridgeURL: "http://127.0.0.1:18892/", bridgeTokenFile: token, autoRecall: true }, location: { directory: "/d" },
      session: { hook: async (name, fn) => { hook = fn; return { dispose() {} }; } }, tool: { transform: async () => ({ dispose() {} }) } });
    assert.equal(await text(), "CORE BYTES");
    assert.deepEqual([seen.directory, seen.acp_scope], ["/d", "main"]);
    reply = null; clock = 40;
    assert.equal(await text(), "CORE BYTES");
    clock = 400;
    assert.equal(await text(), FRAME_POLICY);
    reply = { text: "CORE BYTES" }; clock = 440;
    assert.equal(await text(), "CORE BYTES");
    reply = { text: "" }; clock = 480;
    assert.equal(await text(), FRAME_POLICY);
    reply = null; clock = 520;
    assert.equal(await text(), FRAME_POLICY);
    await dispose();
  } finally { globalThis.fetch = previous; performance.now = now; rmSync(dir, { recursive: true, force: true }); }
});
