// Execute only a fresh private plan against a pinned SDK. No binary/config/T0
// writes occur here. Credentials and persistent-terminal tickets remain private.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { pathToFileURL } from 'node:url';

export const sha = (bytes) => crypto.createHash('sha256').update(bytes).digest('hex');
export const canonical = (x) => x && typeof x === 'object' ? Array.isArray(x) ? x.map(canonical) : Object.fromEntries(Object.keys(x).sort().map(k=>[k,canonical(x[k])])) : x;
const digest = x=>sha(JSON.stringify(canonical(x)));
export function activeCount(value) {if(Array.isArray(value))return value.length;if(value&&typeof value==='object')return Object.keys(value).length;throw Error('native_active_session_shape_invalid');}
const fileSha = p=>{
 const fd=fs.openSync(p,'r'),h=crypto.createHash('sha256'),block=Buffer.alloc(1<<20);
 try{let n;while((n=fs.readSync(fd,block,0,block.length,null))>0)h.update(block.subarray(0,n));return h.digest('hex');}
 finally{fs.closeSync(fd);}
};
const readJSON = p=>JSON.parse(fs.readFileSync(p,'utf8'));
const failureGateCodes=new Set(["T0_must_remain_absent","actual_native_binding_mismatch","artifact_tests_changed","candidate_changed_before_spawn","duplicate_qualified_plugin_source","fresh_plan_required","fresh_receipt_and_uncontended_handoff_required","handoff_observation_not_proven","managed_launcher_link_changed","managed_owner_argv_changed","managed_owner_handoff_failed","managed_service_auth_binding_changed","native_active_session_shape_invalid","native_build_hash_readiness_deadline","native_config_sources_list_required","native_database_readiness_deadline","native_location_inventory_ambiguous","native_location_inventory_changed_during_pty_observation","native_location_inventory_shape_invalid","native_location_reference_unsupported","native_observation_failed","native_owner_changed_during_plugin_activation","native_owner_changed_during_pty_observation","native_plugin_activation_incomplete","native_plugin_shape_invalid","native_plugins_changed","native_pty_inventory_shape_invalid","native_pty_location_response_invalid","native_requests_active","native_routing_changed","native_shell_inventory_shape_invalid","native_shell_location_response_invalid","native_shell_running_or_completion_unproven","new_generation_or_handoff_incomplete","old_owner_changed","old_owner_fence_changed","ordinary_input_required","ordinary_inventory_required","ordinary_native_pty_running","owner_environment_changed","packaged_sdk_pin_required","packaged_tests_required","persistent_daemon_changed","persistent_daemon_instance_mismatch","physical_persistent_daemon_required","plan_changed","preserved_process_changed","private_plan_required","protected_input_changed","protected_link_changed","qualified_binary_not_installed","qualified_memory_plugin_not_active","qualified_memory_plugin_options_changed","qualified_prior_generation_required","qualified_sdk_pin_required","qualified_supervisor_config_options_changed","qualified_supervisor_not_active","qualified_supervisor_not_loaded","qualified_supervisor_package_changed","qualified_supervisor_source_not_installed","release_inventory_changed","release_manifest_changed","release_modes_changed","reviewed_memory_plugin_config_not_installed","runtime_generation_changed","runtime_generation_fence_changed","sdk_inventory_changed","sdk_package_changed","signal_identity_refused","single_preserved_supervisor_required","unapproved_sdk_request","unexpected_new_owner","unreviewed_main_config_changed"]);
function ordinary(p) { const s=fs.lstatSync(p);if(!s.isFile() || fs.realpathSync(p)!==p)throw Error('ordinary_input_required');return s; }
export function processIdentity(pid) {
  const base='/proc/'+pid,stat=fs.readFileSync(base+'/stat','utf8'),fields=stat.slice(stat.lastIndexOf(')')+1).trim().split(/\s+/);
  const db=[];for(const fd of fs.readdirSync(base+'/fd'))try{const p=fs.readlinkSync(base+'/fd/'+fd);if(p.endsWith('.db'))db.push(p);}catch{}
  return {pid,start_ticks:Number(fields[19]),exe_sha256:fileSha(base+'/exe'),db_fds:[...new Set(db)].sort()};
}
export function sameProcess(actual,expected) { return actual.pid===expected.pid && actual.start_ticks===expected.start_ticks && actual.exe_sha256===expected.exe_sha256; }
export function registrationMatches(actual,expected) {return ['id','version','url','pid'].every(k=>actual[k]===expected[k]);}
export function guardSdkRequest(origin,input,init) {
 const u=new URL(typeof input==='string'||input instanceof URL?input:input.url),method=(init?.method??input?.method??'GET').toUpperCase();
 if(u.origin!==new URL(origin).origin || !((u.pathname==='/api/info'&&method==='GET')||(u.pathname==='/api/experimental/persistent-pty/handoff'&&method==='POST')))throw Error('unapproved_sdk_request');
 return {url:u,method};
}
export function atomicRuntimeSwitch(spec) {
 if(!fs.lstatSync(spec.link).isSymbolicLink()||fs.realpathSync(spec.link)!==spec.old_target||fs.realpathSync(spec.new_target)!==spec.new_target||!fs.statSync(spec.new_target).isDirectory())throw Error('runtime_generation_fence_changed');
 const temporary=path.join(path.dirname(spec.link),'.current.owner-handoff.'+crypto.randomUUID());
 try{fs.symlinkSync(spec.new_target,temporary);if(fs.realpathSync(spec.link)!==spec.old_target)throw Error('runtime_generation_changed');fs.renameSync(temporary,spec.link);
  const fd=fs.openSync(path.dirname(spec.link),'r');try{fs.fsyncSync(fd);}finally{fs.closeSync(fd);}}
 finally{if(fs.existsSync(temporary))fs.unlinkSync(temporary);}
}
function inventory(root) {
 const files={},directories=[];
 function walk(p,relative='') {const s=fs.lstatSync(p);if(s.isDirectory()){if(relative)directories.push(relative);for(const n of fs.readdirSync(p))walk(path.join(p,n),relative?relative+'/'+n:n);}else if(s.isFile())files[relative]=fileSha(p);else throw Error('ordinary_inventory_required');}
 walk(root);return {files,directories};
}
export function verifyRelease(plan) {
 ordinary(plan.release+'/MANIFEST.json');if(fileSha(plan.release+'/MANIFEST.json')!==plan.artifact_manifest_sha256)throw Error('release_manifest_changed');
 const m=readJSON(plan.release+'/MANIFEST.json'),tree=inventory(plan.release);delete tree.files['MANIFEST.json'];
 if(!m.version.startsWith('1.0.0-rc7-') || digest(tree.files)!==digest(m.files) || digest(tree.directories.sort())!==digest([...m.directories].sort()))throw Error('release_inventory_changed');
 for(const n of ['',...tree.directories,...Object.keys(m.files),'MANIFEST.json']){
  const mode=fs.lstatSync(path.join(plan.release,n)).mode&0o7777,expected=(!n || tree.directories.includes(n) || m.executables.includes(n))?0o555:0o444;
  if(mode!==expected)throw Error('release_modes_changed');
 }
 ordinary(plan.artifact_tests);if(fileSha(plan.artifact_tests)!==plan.artifact_tests_sha256)throw Error('artifact_tests_changed');
 const t=readJSON(plan.artifact_tests);if(t.status!=='PASS'||t.tested_from_artifact!==true||t.artifact_manifest_sha256!==plan.artifact_manifest_sha256)throw Error('packaged_tests_required');
 if(plan.sdk_pin_sha256){const names=Object.keys(m.files).filter(n=>m.files[n]===plan.sdk_pin_sha256),semantic=x=>({files:x.files,package_json_sha256:x.package_json_sha256});if(names.length!==1||digest(semantic(readJSON(plan.release+'/'+names[0])))!==digest(semantic(plan.sdk)))throw Error('packaged_sdk_pin_required');}
 if(fileSha(plan.candidate_packaged_binary)!==plan.candidate_sha256 || fileSha(plan.installed_binary)!==plan.candidate_sha256)throw Error('qualified_binary_not_installed');
}
export function verifySdk(pin) {
 if(fs.realpathSync(pin.root)!==pin.root || digest(inventory(pin.root).files)!==digest(pin.files))throw Error('sdk_inventory_changed');
 ordinary(pin.package_json);if(fileSha(pin.package_json)!==pin.package_json_sha256)throw Error('sdk_package_changed');
}
function environment(pid) {return Object.fromEntries(fs.readFileSync('/proc/'+pid+'/environ','utf8').split('\0').filter(x=>x.includes('=')).map(x=>{const i=x.indexOf('=');return [x.slice(0,i),x.slice(i+1)];}));}
function protectedInputs(plan,switched=false) {
 for(const [p,target] of Object.entries(plan.protected_links??{}))if(fs.realpathSync(p)!==(switched&&plan.runtime_switch?.link===p?plan.runtime_switch.new_target:target))throw Error('protected_link_changed');
 if(plan.launcher_link&&fs.readlinkSync(plan.launcher_link.path)!==plan.launcher_link.target)throw Error('managed_launcher_link_changed');
 for(const [p,h] of Object.entries({...plan.protected_files,...plan.observer_input_sha256})){ordinary(p);if(fileSha(p)!==h)throw Error('protected_input_changed');}
 if(plan.main_config_transition){const t=plan.main_config_transition;ordinary(t.path);if(![t.old_sha256,t.new_sha256].includes(fileSha(t.path)))throw Error('unreviewed_main_config_changed');}
 if(plan.supervisor_transition){const s=plan.supervisor_transition,files=inventory(s.new_package).files,expected={...s.source_files,...Object.fromEntries(Object.entries(s.dependency_files).map(([n,h])=>['node_modules/'+n,h])),'release-manifest.json':s.source_manifest_sha256};
  ordinary(s.qualification_receipt);if(fileSha(s.qualification_receipt)!==s.qualification_receipt_sha256||digest(files)!==digest(expected))throw Error('qualified_supervisor_package_changed');}
 if(fs.existsSync(plan.observer_environment.OPENCODE_OWNER_EVIDENCE_EPOCH))throw Error('T0_must_remain_absent');
 for(const p of plan.preserved_processes)if(!sameProcess(processIdentity(p.pid),p))throw Error('preserved_process_changed');
}
function oldFence(plan) {
 const r=readJSON(plan.registration_path),live=processIdentity(r.pid);
 if(!registrationMatches(r,plan.registration_generation)||!sameProcess(live,plan.old_owner)||!live.db_fds.includes(plan.native_db))throw Error('old_owner_fence_changed');
 return r;
}
async function get(registration,route,fetcher=globalThis.fetch,timeout=5000) {
 const headers={authorization:'Basic '+Buffer.from('opencode:'+registration.password).toString('base64')};
 const r=await fetcher(new URL(route,registration.url),{headers,signal:AbortSignal.timeout(timeout)});
 if(!r.ok)throw Error('native_observation_failed');return r.json();
}
export function publicDirectories(value) {
 if(!Array.isArray(value)||value.length>128)throw Error('native_location_inventory_shape_invalid');
 const result=value.map(ref=>{
  // Actual latest PublicRef and requestRef expose only directory. Forwarding
  // workspaceID would be silently ignored by the native protocol.
  if(!ref||typeof ref!=='object'||Array.isArray(ref)||Object.keys(ref).length!==1||
     typeof ref.directory!=='string'||!path.isAbsolute(ref.directory)||/[\0\r\n]/.test(ref.directory))throw Error('native_location_reference_unsupported');
  return ref.directory;
 }).sort();
 if(new Set(result).size!==result.length)throw Error('native_location_inventory_ambiguous');
 return result;
}
export async function ordinaryPtyFence(registration,{fetcher=globalThis.fetch,expectedIdentity}={}) {
 const expected=expectedIdentity??processIdentity(registration.pid);
 async function ownerIdle() {
  const info=await get(registration,'/api/info',fetcher),live=processIdentity(registration.pid);
  if(info.pid!==registration.pid||info.build?.sha256!==live.exe_sha256||!sameProcess(live,expected))throw Error('native_owner_changed_during_pty_observation');
  if(activeCount((await get(registration,'/api/session/active',fetcher)).data))throw Error('native_requests_active');
 }
 await ownerIdle();
 const before=publicDirectories(await get(registration,'/api/debug/location',fetcher)),observed=[];
 for(const directory of before){
  const response=await get(registration,'/api/pty?location%5Bdirectory%5D='+encodeURIComponent(directory),fetcher);
  if(digest(response?.location)!==digest({directory})||!Array.isArray(response?.data)||response.data.length>4096)throw Error('native_pty_location_response_invalid');
  const ids=new Set(),ptys=response.data.map(p=>{
   if(!p||typeof p.id!=='string'||!p.id.startsWith('pty')||!['running','exited'].includes(p.status)||ids.has(p.id))throw Error('native_pty_inventory_shape_invalid');
   ids.add(p.id);return {id:p.id,status:p.status};
  });
  if(ptys.some(p=>p.status==='running'))throw Error('ordinary_native_pty_running');
  const shellResponse=await get(registration,'/api/shell?location%5Bdirectory%5D='+encodeURIComponent(directory),fetcher);
  if(digest(shellResponse?.location)!==digest({directory})||!Array.isArray(shellResponse?.data)||shellResponse.data.length>4096)throw Error('native_shell_location_response_invalid');
  const shellIDs=new Set(),shells=shellResponse.data.map(s=>{
   if(!s||typeof s.id!=='string'||!s.id.startsWith('sh_')||!['running','exited','timeout','killed'].includes(s.status)||shellIDs.has(s.id))throw Error('native_shell_inventory_shape_invalid');
   shellIDs.add(s.id);
   if(s.status==='running'||!Number.isFinite(s.time?.started)||!Number.isFinite(s.time?.completed)||s.time.completed<s.time.started)throw Error('native_shell_running_or_completion_unproven');
   return {id:s.id,status:s.status,completed:s.time.completed};
  });
  observed.push({directory,ptys,shells});
 }
 const after=publicDirectories(await get(registration,'/api/debug/location',fetcher));
 if(digest(before)!==digest(after))throw Error('native_location_inventory_changed_during_pty_observation');
 await ownerIdle();
 return {locations:before,locations_sha256:digest(before),observed,running_ptys:[],running_shells:[],persistent_daemon_queried:false};
}
function pluginInventory(plugins) {return plugins.filter(p=>p.id!=='engineering-memory').map(p=>({id:p.id,status:p.state.status,source_type:p.source.type,...(p.source.path?{path:p.source.path,sha256:fileSha(p.source.path)}:{})}));}
async function pluginsReady(registration,route,required) {
 const deadline=Date.now()+10000,identity=processIdentity(registration.pid);
 while(true){if(!sameProcess(processIdentity(registration.pid),identity))throw Error('native_owner_changed_during_plugin_activation');
  const plugins=(await get(registration,route)).data;
  if(!Array.isArray(plugins))throw Error('native_plugin_shape_invalid');
  if(required.every(id=>plugins.some(p=>p.id===id)))return plugins;
  if(Date.now()>=deadline)throw Error('native_plugin_activation_incomplete');
  await new Promise(resolve=>setTimeout(resolve,200));
 }
}
export function normalizedRouting(sources,memory,supervisor) {
 if(!Array.isArray(sources))throw Error('native_config_sources_list_required');const result=structuredClone(sources);let found=0;
 let supervisorFound=0;
 for(const source of result)if(source.info?.plugins){source.info.plugins=source.info.plugins.filter(entry=>{
  if(!memory||entry?.package!==memory.package)return true;if(digest(entry)!==digest(memory))throw Error('qualified_memory_plugin_options_changed');found++;return false;
 }).map(entry=>{
  if(!supervisor||![supervisor.old_package,supervisor.new_package].includes(entry?.package))return entry;
  const expected=entry.package===supervisor.new_package?supervisor.new_entry:supervisor.old_entry;
  if(digest(entry)!==digest(expected))throw Error('qualified_supervisor_config_options_changed');
  if(entry.package===supervisor.new_package)supervisorFound++;return structuredClone(supervisor.old_entry);
 });}
 if(found>1||supervisorFound>1)throw Error('duplicate_qualified_plugin_source');return {sources:result,found,...(supervisor?{supervisor_found:supervisorFound}:{})};
}
// Registration may precede database boot; use only this read-only idle query.
// The native DB fd remains mandatory before the SDK can accept a new owner.
export async function newDatabaseFence(plan,registration,fetcher=globalThis.fetch,parentSignal) {
 const deadline=Date.now()+1500,before=processIdentity(registration.pid);
 function pinned() {
  const live=processIdentity(registration.pid);
  if(!sameProcess(live,before)||live.exe_sha256!==plan.candidate_sha256||
     !registrationMatches(readJSON(plan.registration_path),registration)||
     (plan.registration_generation&&registrationMatches(registration,plan.registration_generation)))throw Error('actual_native_binding_mismatch');
  if(parentSignal?.aborted||Date.now()>=deadline)throw Error('native_database_readiness_deadline');
  return live;
 }
 while(true){
  const live=pinned();if(live.db_fds.includes(plan.native_db))return live;
  const timeout=AbortSignal.timeout(Math.max(1,deadline-Date.now()));
  const signal=parentSignal?AbortSignal.any([parentSignal,timeout]):timeout;
  let response;
  try {
   response=await fetcher(new URL('/api/session/active',registration.url),{
    headers:{authorization:'Basic '+Buffer.from('opencode:'+registration.password).toString('base64')},signal});
   if(response.status!==503){
    if(response.status!==200)throw Error('native_observation_failed');
    if(activeCount((await response.json()).data))throw Error('native_requests_active');
   }
  }catch(error){
   pinned();throw error;
  }
  const after=pinned();if(after.db_fds.includes(plan.native_db))return after;
  await new Promise(resolve=>setTimeout(resolve,Math.min(50,Math.max(1,deadline-Date.now()))));
 }
}
// Actual cold A236 replies encode the pending digest as null; omission is also
// pending. Only a new, continuously pinned owner may wait for the exact hash.
export async function nativeIdentityFence(plan,registration,phase,fetcher=globalThis.fetch) {
 if(!['old','new'].includes(phase))throw Error('actual_native_binding_mismatch');
 const expected=phase==='old'?plan.old_owner.exe_sha256:plan.candidate_sha256;
 const deadline=Date.now()+5000;
 const before=phase==='new'?await newDatabaseFence(plan,registration,fetcher):processIdentity(registration.pid);
 function pinned(live) {
  if(!sameProcess(live,before)||live.exe_sha256!==expected||!live.db_fds.includes(plan.native_db)||
     !registrationMatches(readJSON(plan.registration_path),registration))throw Error('actual_native_binding_mismatch');
 }
 pinned(before);
 while(true){
  const remaining=deadline-Date.now();if(remaining<=0)throw Error('native_build_hash_readiness_deadline');
  let info;
  // The request timeout is the shared deadline's remainder; its abort is that deadline.
  try{info=await get(registration,'/api/info',fetcher,Math.min(5000,remaining));}
  catch(error){if(error?.name==='TimeoutError'||Date.now()>=deadline)throw Error('native_build_hash_readiness_deadline');throw error;}
  const live=processIdentity(registration.pid);pinned(live);
  if(info.pid!==registration.pid||info.version!==registration.version||!info.build||typeof info.build!=='object'||Array.isArray(info.build))throw Error('actual_native_binding_mismatch');
  if(Date.now()>=deadline)throw Error('native_build_hash_readiness_deadline');
  if(info.build.sha256===expected)return live;
  if(phase!=='new'||(info.build.sha256!==undefined&&info.build.sha256!==null))throw Error('actual_native_binding_mismatch');
  const wait=deadline-Date.now();if(wait<=0)throw Error('native_build_hash_readiness_deadline');
  await new Promise(resolve=>setTimeout(resolve,Math.min(50,wait)));
 }
}
// A re-handoff from an earlier qualified memory/Supervisor release generation
// may observe that exact prior generation before stop. The new owner must load
// only the planned generation; prior entries never satisfy the new phase.
export function generations(plan,phase) {
 const t=plan.main_config_transition,s=plan.supervisor_transition,current={memory:t?.entry,memory_server_sha256:t?.server_sha256,supervisor:s};
 const prior=plan.prior_generation;if(!prior||phase!=='old')return [current];
 return [{memory:prior.memory_entry,memory_server_sha256:prior.memory_server_sha256,
  supervisor:{...s,new_package:prior.supervisor_package,new_entry:{...s.old_entry,package:prior.supervisor_package},new_server_sha256:prior.supervisor_server_sha256}},current];
}
export function validPriorGeneration(plan) {
 const p=plan.prior_generation;if(p===undefined||p===null)return true;
 const hex=x=>/^[a-f0-9]{64}$/.test(x??''),absolute=x=>typeof x==='string'&&path.isAbsolute(x)&&!/[\0\r\n]/.test(x);
 return !!(plan.main_config_transition&&plan.supervisor_transition&&typeof p==='object'&&!Array.isArray(p)&&
  p.memory_entry&&typeof p.memory_entry==='object'&&Object.keys(p.memory_entry).sort().join()==='options,package'&&absolute(p.memory_entry.package)&&
  p.memory_entry.package!==plan.main_config_transition.entry.package&&hex(p.memory_server_sha256)&&
  absolute(p.supervisor_package)&&![plan.supervisor_transition.new_package,plan.supervisor_transition.old_package].includes(p.supervisor_package)&&hex(p.supervisor_server_sha256));
}
export async function nativeFence(plan,registration,phase) {
 const live=await nativeIdentityFence(plan,registration,phase);
 if(activeCount((await get(registration,'/api/session/active')).data))throw Error('native_requests_active');
 const location='?location%5Bdirectory%5D='+encodeURIComponent(plan.observation_directory??'/home/frank');
 const required=plan.plugins.map(p=>p.id);if(phase==='new'&&plan.main_config_transition)required.push('engineering-memory');
 // Project configuration initializes the lazy native plugin graph.
 await get(registration,'/api/config'+location);
 const plugins=await pluginsReady(registration,'/api/plugin'+location,required);
 const inventory=pluginInventory(plugins);
 const gens=generations(plan,phase);
 if(plan.supervisor_transition){const s=plan.supervisor_transition,actual=inventory.filter(p=>p.id===s.id);
  if(actual.length!==1)throw Error('single_preserved_supervisor_required');
  const loaded=gens.find(g=>actual[0].path===g.supervisor.new_package+'/server.js');
  if(loaded){
   if(actual[0].status!=='active'||actual[0].sha256!==loaded.supervisor.new_server_sha256)throw Error('qualified_supervisor_not_active');
   inventory[inventory.indexOf(actual[0])]=s.old_plugin;
  }else if(phase==='new')throw Error('qualified_supervisor_not_loaded');
 }
 if(digest(inventory)!==digest(plan.plugins))throw Error('native_plugins_changed');
 let normalized={sources:await get(registration,'/api/config'+location)};
 for(const g of gens)normalized=normalizedRouting(normalized.sources,g.memory,g.supervisor);
 if(digest(normalized.sources)!==plan.routing_sha256 || digest((await get(registration,'/api/provider'+location)).data.map(p=>p.id).sort())!==plan.provider_ids_sha256)throw Error('native_routing_changed');
 if(plan.main_config_transition){
  const loaded=plugins.filter(p=>p.id==='engineering-memory');
  if(loaded.length>1||(phase==='new'&&(normalized.found!==1||loaded.length!==1)))throw Error('qualified_memory_plugin_not_active');
  const g=loaded.length&&gens.find(g=>loaded[0].source.path===g.memory.package+'/server.mjs');
  if(loaded.length&&(!g||loaded[0].state.status!=='active'||fileSha(loaded[0].source.path)!==g.memory_server_sha256))throw Error('qualified_memory_plugin_not_active');
 }
 if(phase==='new'&&plan.supervisor_transition&&normalized.supervisor_found!==1)throw Error('qualified_supervisor_source_not_installed');
 await ordinaryPtyFence(registration,{expectedIdentity:live});
 const final=processIdentity(registration.pid);
 if(!sameProcess(final,live)||!final.db_fds.includes(plan.native_db)||!registrationMatches(readJSON(plan.registration_path),registration))throw Error('actual_native_binding_mismatch');
 return final;
}
export async function run(planFile,expectedPlanSha,output,execute=false) {
 const st=ordinary(planFile);if(st.mode&0o077)throw Error('private_plan_required');if(fileSha(planFile)!==expectedPlanSha)throw Error('plan_changed');
 const plan=readJSON(planFile);if(plan.schema!=='engineering-memory-owner-handoff-plan/1'||!Number.isFinite(plan.created_unix)||!Number.isFinite(plan.expires_after_seconds)||plan.expires_after_seconds<=0||Date.now()/1000-plan.created_unix>Math.min(120,plan.expires_after_seconds)||Date.now()/1000<plan.created_unix-5)throw Error('fresh_plan_required');
 if(!/^[a-f0-9]{64}$/.test(plan.sdk_pin_sha256??''))throw Error('qualified_sdk_pin_required');
 if(!validPriorGeneration(plan))throw Error('qualified_prior_generation_required');
 verifyRelease(plan);verifySdk(plan.sdk);protectedInputs(plan);const initial=oldFence(plan);
 const env=environment(initial.pid);if(digest(env)!==plan.old_environment_sha256)throw Error('owner_environment_changed');
 if(plan.old_argv_sha256&&fileSha('/proc/'+initial.pid+'/cmdline')!==plan.old_argv_sha256)throw Error('managed_owner_argv_changed');
 if(plan.service_config_path&&readJSON(plan.service_config_path).password!==initial.password)throw Error('managed_service_auth_binding_changed');
 await nativeFence(plan,initial,'old');oldFence(plan);
 if(!execute)return {status:'READY_FOR_EXACT_MANAGED_HANDOFF',service_stopped:false,production_t0_set:false,model_calls:0};
 if(fs.existsSync(output)||fs.realpathSync(path.dirname(output))!==path.dirname(output)||fs.existsSync(plan.registration_path+'.pty-handoff'))throw Error('fresh_receipt_and_uncontended_handoff_required');
 if(plan.main_config_transition&&fileSha(plan.main_config_transition.path)!==plan.main_config_transition.new_sha256)throw Error('reviewed_memory_plugin_config_not_installed');
 let fatal,phase='old',stopped=false,stopAttempted=false,persistentDaemon,switched=false;
 const realFetch=globalThis.fetch,realKill=process.kill.bind(process),oldEnv=process.env;
 const publicReceipt={schema:'engineering-memory-owner-handoff/1',status:'STARTED',old_owner:plan.old_owner,plan_sha256:expectedPlanSha,model_calls:0,production_t0_set:false};
 const fd=fs.openSync(output,'wx',0o600);fs.writeSync(fd,JSON.stringify(publicReceipt));fs.fsyncSync(fd);fs.closeSync(fd);
 const safeUpdate=()=>{const f=fs.openSync(output,'w',0o600);fs.writeSync(f,JSON.stringify(publicReceipt,null,2));fs.fsyncSync(f);fs.closeSync(f);};
 try {
  // SDK 404 fallback attempts shutdown; this guard refuses that destructive
  // endpoint. Unsupported handoff therefore fails before terminating the owner.
  globalThis.fetch=async(input,init)=>{
   let request;try{request=guardSdkRequest(initial.url,input,init);}catch{fatal='unapproved_sdk_request';throw Error(fatal);}
   const r=readJSON(plan.registration_path),live=processIdentity(r.pid);
   if(phase==='old'){if(!registrationMatches(r,plan.registration_generation)||!sameProcess(live,plan.old_owner)){fatal='old_owner_changed';throw Error(fatal);}}
   else {
    try{await newDatabaseFence(plan,r,realFetch,init?.signal??input?.signal);}catch(error){fatal=error.message;throw error;}
   }
   const response=await realFetch(input,init);
   if(phase==='new'){
    const after=processIdentity(r.pid);
    if(!sameProcess(after,live)||!after.db_fds.includes(plan.native_db)||!registrationMatches(readJSON(plan.registration_path),r)){fatal='unexpected_new_owner';throw Error(fatal);}
    if(response.ok&&request.url.pathname==='/api/info'){
     const info=await response.clone().json(),reported=info.build?.sha256;
     if(info.pid!==r.pid||info.version!==r.version||!info.build||typeof info.build!=='object'||Array.isArray(info.build)||
        (reported!==undefined&&reported!==null&&reported!==plan.candidate_sha256)){fatal='unexpected_new_owner';throw Error(fatal);}
    }
   }
   if(request.url.pathname==='/api/experimental/persistent-pty/handoff'&&response.ok){
    const body=await response.clone().json(),handoff=body.handoff;
    if(handoff!==null){
     if(!handoff||fs.realpathSync(handoff.directory)!==handoff.directory)throw Error('physical_persistent_daemon_required');
     const filename=handoff.directory+'/service.json',daemon=readJSON(filename);
     if(daemon.instance_id!==handoff.instanceID)throw Error('persistent_daemon_instance_mismatch');
     persistentDaemon={...processIdentity(daemon.pid),instance_id:daemon.instance_id,registration_sha256:fileSha(filename),registration_path:filename};
    }else persistentDaemon=null;
   }
   return response;
  };
  process.kill=(pid,signal)=>{
   if(signal===0)return realKill(pid,signal);
   if(pid!==plan.old_owner.pid||!sameProcess(processIdentity(pid),plan.old_owner)||!registrationMatches(readJSON(plan.registration_path),plan.registration_generation)){fatal='signal_identity_refused';throw Error(fatal);}
   return realKill(pid,signal);
  };
  const {Service}=await import(pathToFileURL(plan.sdk.root+'/promise/service.js').href);
  const {withEnsureTiming}=await import(pathToFileURL(plan.sdk.root+'/service-timing.js').href);
  protectedInputs(plan);const preStop=oldFence(plan);
  // Repeat the complete ordinary-PTY/owner/idle observation immediately before
  // SDK handoff. It uses the original fetch for approved read-only routes while
  // the separate SDK fetch guard remains restricted to info/handoff endpoints.
  publicReceipt.pre_stop_ordinary_ptys=await ordinaryPtyFence(preStop,{fetcher:realFetch,expectedIdentity:plan.old_owner});
  if(Date.now()/1000-plan.created_unix>Math.min(120,plan.expires_after_seconds))throw Error('fresh_plan_required');
  protectedInputs(plan);oldFence(plan);stopAttempted=true;await Service.stop({file:plan.registration_path,pty:'handoff'});
  if(fatal)throw Error(fatal);stopped=true;publicReceipt.service_stopped=true;phase='new';safeUpdate();
  if(plan.runtime_switch){atomicRuntimeSwitch(plan.runtime_switch);switched=true;publicReceipt.runtime_switched=true;safeUpdate();}
  process.env={...env,...plan.observer_environment};
  await Service.ensure(withEnsureTiming({file:plan.registration_path,command:plan.command,env:process.env,
      onStart:()=>{if(fatal)throw Error(fatal);protectedInputs(plan,switched);if(fileSha(plan.installed_binary)!==plan.candidate_sha256)throw Error('candidate_changed_before_spawn');}},
      {promiseTimeout:45000,requestTimeout:2000}));
  if(fatal)throw Error(fatal);
  globalThis.fetch=realFetch;process.kill=realKill;
  const registration=readJSON(plan.registration_path),live=await nativeFence(plan,registration,'new');protectedInputs(plan,switched);
  if(registrationMatches(registration,plan.registration_generation)||fs.existsSync(plan.registration_path+'.pty-handoff'))throw Error('new_generation_or_handoff_incomplete');
  if(persistentDaemon===undefined)throw Error('handoff_observation_not_proven');
  if(persistentDaemon!==null && (!sameProcess(processIdentity(persistentDaemon.pid),persistentDaemon)||fileSha(persistentDaemon.registration_path)!==persistentDaemon.registration_sha256))throw Error('persistent_daemon_changed');
  publicReceipt.persistent_daemon=persistentDaemon;publicReceipt.persistent_daemon_preserved=persistentDaemon!==null;publicReceipt.persistent_handoff_empty=persistentDaemon===null;
  publicReceipt.status='PASS_MANAGED_OWNER_HANDOFF_T0_NOT_SET';publicReceipt.new_owner=live;publicReceipt.new_generation=registration.id;publicReceipt.handoff_completed=true;publicReceipt.routing_plugins_preserved=true;safeUpdate();return publicReceipt;
 }catch(error){publicReceipt.status='FAIL_MANAGED_OWNER_HANDOFF';publicReceipt.stop_attempted=stopAttempted;
  try{publicReceipt.service_stopped=!sameProcess(processIdentity(plan.old_owner.pid),plan.old_owner);}catch{publicReceipt.service_stopped=true;}
  publicReceipt.error_type=error.constructor.name;
  publicReceipt.error_code=failureGateCodes.has(error.message)?error.message:'unclassified_failure';
  publicReceipt.persistent_handoff_observed=persistentDaemon!==undefined;
  if(persistentDaemon!==undefined){publicReceipt.persistent_daemon=persistentDaemon;publicReceipt.persistent_handoff_empty=persistentDaemon===null;}
  safeUpdate();throw Error('managed_owner_handoff_failed');}
 finally{globalThis.fetch=realFetch;process.kill=realKill;process.env=oldEnv;}
}

if(process.argv[1]&&path.resolve(process.argv[1])===path.resolve(new URL(import.meta.url).pathname)){
 const args=process.argv.slice(2),value=k=>args[args.indexOf(k)+1];
 try{const r=await run(value('--plan'),value('--expected-plan-sha256'),value('--output'),args.includes('--execute'));console.log(JSON.stringify({status:r.status,receipt:args.includes('--execute')?value('--output'):undefined,model_calls:0,production_t0_set:false}));}
 catch{console.log(JSON.stringify({status:'FAIL_MANAGED_OWNER_HANDOFF',model_calls:0}));process.exitCode=1;}
}
