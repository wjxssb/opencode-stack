import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import {execFileSync} from 'node:child_process'
import {Effect} from 'effect'
import {withManagedPaths} from './native-lock.js'
import {controllerBridge} from './bridge.js'
const cli=path.resolve('files.py')
test('eight same-file Native transactions serialize prepare, leaf and durable finish without bytes drift',async()=>{
 const home=await fs.mkdtemp(path.join(os.tmpdir(),'files-parallel-'))
 try{
  const pkg=JSON.parse(execFileSync('python3',['-B',cli,'--home',home,'new','parallel'],{encoding:'utf8'}));const file=path.join(pkg.directory,'tmp/result.txt');await fs.writeFile(file,'original\n')
  let active=0,max=0
  const calls=Array.from({length:8},(_,i)=>withManagedPaths([file],Effect.tryPromise(async()=>{
   const id='op_native_test_'+i,identity={sessionID:'ses_same',id:'call_'+i,agent:'build'}
   await controllerBridge(cli,home,'native-prepare',{targets:[file],expected_hashes:{},operation_id:id,correlation:{session_id:identity.sessionID,tool_call_id:identity.id,agent:'build'}},identity)
   active++;max=Math.max(max,active);const text=await fs.readFile(file,'utf8');await new Promise(r=>setTimeout(r,5));await fs.writeFile(file,text+'edit '+i+'\n');active--
   return controllerBridge(cli,home,'native-finish',{operation_id:id,succeeded:true},identity)
  })))
  const receipts=await Effect.runPromise(Effect.all(calls,{concurrency:'unbounded'}));assert.equal(max,1);assert.equal(receipts.length,8)
  const text=await fs.readFile(file,'utf8');for(let i=0;i<8;i++)assert.equal(text.split('edit '+i+'\n').length-1,1)
  const last=receipts.at(-1).artifacts[0];assert.equal(last.revision,8)
  await fs.appendFile(file,'external edit\n')
  await assert.rejects(controllerBridge(cli,home,'native-prepare',{targets:[file],expected_hashes:{},operation_id:'op_native_external',correlation:{}},{}),error=>{const m=error.metadata.files_controller;assert.equal(error.code,'BYTES_DRIFT');assert.equal(m.native_leaf_started,false);assert.notEqual(m.expected_sha256,m.observed_sha256);assert.ok(error.message.includes(m.expected_sha256)&&error.message.includes(m.observed_sha256));assert.ok(error.message.includes(m.recovery_command));assert.match(m.recovery_command,/^opencode-files accept art_\S+ --expect 8 --reason /);assert.match(error.message,/This native edit was not started/);return true})
 }finally{await fs.rm(home,{recursive:true,force:true})}
})
test('opposite multi-path order and a cancelled waiter do not deadlock or release another writer',async()=>{
 const a='/owned/a',b='/owned/b';let release;const hold=new Promise(r=>release=r);let entered=false
 const first=Effect.runPromise(withManagedPaths([a,b],Effect.promise(()=>hold)));await new Promise(r=>setTimeout(r,10))
 const cancel=new AbortController();const second=Effect.runPromise(withManagedPaths([b,a],Effect.sync(()=>{entered=true})),{signal:cancel.signal});cancel.abort();await assert.rejects(second);assert.equal(entered,false)
 release();await first;await Effect.runPromise(withManagedPaths([b,a],Effect.sync(()=>{entered=true})));assert.equal(entered,true)
})
