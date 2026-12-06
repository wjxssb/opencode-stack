import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { SwitchManager, validateConfig, resolveModel, parseBody, GatewayError } from '../gateway/gateway.mjs';
const config=JSON.parse(fs.readFileSync(new URL('../gateway/config.json',import.meta.url)));
const N='qwen38-27b-dense',F='qwen38-flash-next-reap320';
function fixture(current=N) {
 const root=fs.mkdtempSync(path.join(os.tmpdir(),'dual-gateway-'));fs.mkdirSync(path.join(root,'state'));
 let active=current;const events=[];
 const host={
  ready:async m=>active===m?{pid:m===N?101:102}:null,
  unit:async s=>({ActiveState:active && config.models[active].service===s?'active':'inactive'}),
  live:u=>u.ActiveState==='active',busy:async()=>false,
  stop:async m=>{events.push(['stop',m]);if(active===m)active=null;},
  releaseGate:async()=>{assert.equal(active,null);events.push(['release']);},
  start:async m=>{assert.equal(active,null);events.push(['start',m]);active=m;return {pid:m===N?101:102};}
 };
 return {root,host,events,forget:()=>{active=null;},manager:new SwitchManager(config,host,()=>{},root),cleanup:()=>fs.rmSync(root,{recursive:true,force:true})};
}
test('aliases identify real distinct backends and preserve request payload',()=>{
 validateConfig(config);assert.equal(resolveModel(config,'flash-next'),F);assert.equal(resolveModel(config,'nvidia/Qwen3.8-27B-NVFP4'),N);
 const raw=Buffer.from('{"model":"flash-next", "messages":[], "tools":[], "temperature":0.000}');
 assert.equal(parseBody(raw,config).body.toString(),raw.toString().replace('flash-next',F));
});
test('Flash admission failure restores NVIDIA and clears automatic Flash retry intent',async()=>{
 const f=fixture();try {
  f.manager.activeModel=N;f.manager.state='ready';const original=f.host.start;
  f.host.start=async m=>{if(m===F)throw new GatewayError('target_model_start_failed');return original(m);};
  await assert.rejects(f.manager.acquire(F));
  assert.equal(f.manager.activeModel,N);assert.equal(f.manager.desiredModel,N);assert.equal(f.manager.state,'ready');
  assert.equal(JSON.parse(fs.readFileSync(path.join(f.root,'state/desired-model.json'))).model,N);
  await f.manager.recover();assert.equal(f.events.filter(e=>e[0]==='start').length,1);
 }finally{f.cleanup();}
});
test('startup always chooses NVIDIA even when previous desired model was Flash',async()=>{
 const f=fixture(F);try {
  fs.writeFileSync(path.join(f.root,'state/desired-model.json'),JSON.stringify({model:F}));
  await f.manager.restore();assert.equal(f.manager.activeModel,N);assert.equal(f.manager.desiredModel,N);
  assert.ok(f.events.find(e=>e[0]==='stop'&&e[1]===F));
 }finally{f.cleanup();}
});
test('hardware release failure prevents any target startup',async()=>{
 const f=fixture();try {
  f.manager.activeModel=N;f.host.releaseGate=async()=>{throw new GatewayError('hardware_recovery_blocked');};
  await assert.rejects(f.manager.acquire(F));assert.equal(f.events.filter(e=>e[0]==='start').length,0);
 }finally{f.cleanup();}
});
test('ready instance appearing during drain is adopted without duplicate takeover',async()=>{
 const f=fixture();try {
  let calls=0;f.host.ready=async m=>m===N&&++calls>1?{pid:101}:null;
  await f.manager.acquire(N).then(x=>x.release());assert.deepEqual(f.events,[]);
 }finally{f.cleanup();}
});
test('an admitted request drains before the other backend can stop or start',async()=>{
 const f=fixture();try {
  const first=await f.manager.acquire(N);const second=f.manager.acquire(F);
  await new Promise(r=>setTimeout(r,20));assert.deepEqual(f.events,[]);
  first.release();const next=await second;next.release();assert.equal(f.manager.activeModel,F);
 }finally{f.cleanup();}
});
test('automatic recovery bursts cool down and resume without a permanent failure latch',async()=>{
 const f=fixture();try {
  const first=await f.manager.acquire(N);first.release();
  for(let i=0;i<4;i++){f.forget();await f.manager.recover();}
  assert.equal(f.events.filter(e=>e[0]==='start').length,3);
  f.manager.recoveryAttempts.forEach(x=>x.at-=300001);
  f.manager.failures.set(N,{count:99,retryAt:0});
  await f.manager.recover();assert.equal(f.events.filter(e=>e[0]==='start').length,4);
 }finally{f.cleanup();}
});
test('an already starting default backend gets the startup timeout while being adopted',async()=>{
 const f=fixture();try {
  const started=Date.now();f.manager.config={...config,drainTimeoutMs:5,startupTimeoutMs:100};
  f.host.ready=async()=>Date.now()-started>=25?{pid:101}:null;
  f.host.busy=async m=>m===N && Date.now()-started<25;
  const admitted=await f.manager.acquire(N);admitted.release();assert.deepEqual(f.events,[]);
 }finally{f.cleanup();}
});
test('hardware release failure does not cause exponential model lockout or burn recovery budget',async()=>{
 const f=fixture();try {
  f.manager.activeModel=N;f.host.releaseGate=async()=>{throw new GatewayError('hardware_recovery_blocked');};
  let err;
  try { await f.manager.acquire(F); } catch (e) { err = e; }
  assert.equal(err?.code,'hardware_recovery_blocked');
  assert.equal(err?.retryAfter,5);
  assert.equal(f.manager.failures.has(F),false);
  f.forget();
  try { await f.manager.recover(); } catch {}
  assert.equal(f.manager.recoveryAttempts.filter(x=>x.model===N).length,0);
 }finally{f.cleanup();}
});
