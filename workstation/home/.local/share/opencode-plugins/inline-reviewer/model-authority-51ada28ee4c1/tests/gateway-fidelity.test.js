import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import { execFileSync } from 'node:child_process';
import { createGateway } from '../src/gateway.js';
import { SessionIdentityRegistry } from '../src/identity.js';
import { captureWorkspaceEvidence } from '../src/workspace-evidence.js';
import { getSessionTranscript } from '../src/host-session.js';
const reviewerOf = effect => ({calls:[], model:'fixture/semantic', async review(request){this.calls.push(request);await effect?.(request);return {executionState:'completed',verdict:'looks_good',reason:'fixture reviewer result'};}});

test('nonempty current hook context cannot suppress full-history retrieval', async () => {
 const reviewer=reviewerOf();let called=false;
 const gateway=createGateway({identity:new SessionIdentityRegistry(),reviewer,
  transcriptLoader:async()=>{called=true;return [{id:'original',type:'user',text:'preserve zero'},{id:'latest',type:'user',text:'continue'}];},
  effectiveContextLoader:async()=>[]});
 await gateway.executeReview({sessionID:'worker',messages:[{id:'latest',type:'user',text:'continue'}],gitState:{isGit:false}});
 assert.equal(called,true);
 assert.deepEqual(reviewer.calls[0].contextPack.userMessages.map(m=>m.messageID),['original','latest']);
});

test('fallback current messages do not claim full historical coverage when loader fails', async () => {
 const reviewer=reviewerOf();const gateway=createGateway({identity:new SessionIdentityRegistry(),reviewer,transcriptLoader:async()=>null});
 await gateway.executeReview({sessionID:'worker',messages:[{id:'latest',type:'user',text:'continue'}],gitState:{isGit:false}});
 assert.ok(reviewer.calls[0].contextPack.coverageGaps.some(g=>g.includes('complete durable worker transcript unavailable')));
});

test('same-HEAD changes during review mark the current verdict stale, stable next round can be fresh', async () => {
 let n=0;const snapshots=['before','changed','changed','changed'];const reviewer=reviewerOf();
 const gateway=createGateway({identity:new SessionIdentityRegistry(),reviewer,workspaceSnapshot:async()=>({available:true,fingerprint:snapshots[n++],head:'same'})});
 const request={sessionID:'worker',messages:[{id:'user',type:'user',text:'inspect'}],gitState:{isGit:true,head:'same'}};
 const first=await gateway.executeReview(request);assert.equal(first.stale,true);assert.equal(first.checkpointComparison.changed,true);
 const second=await gateway.executeReview(request);assert.equal(second.stale,undefined);assert.equal(second.previousReview.stale,true);
 assert.ok(reviewer.calls[1].contextPack.coverageGaps.some(g=>g.includes('worktree contents changed')));
});

test('real checkpoint detects untracked content changes with unchanged HEAD and stat shape', async t => {
 const dir=await fs.mkdtemp(path.join(os.tmpdir(),'review-checkpoint-'));t.after(()=>fs.rm(dir,{recursive:true,force:true}));
 execFileSync('git',['init','-q',dir]);await fs.writeFile(path.join(dir,'tracked'),'base');
 execFileSync('git',['-C',dir,'add','tracked']);execFileSync('git',['-C',dir,'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','base']);
 await fs.writeFile(path.join(dir,'newfile'),'alpha');const first=await captureWorkspaceEvidence(dir);
 await fs.writeFile(path.join(dir,'newfile'),'bravo');const second=await captureWorkspaceEvidence(dir);
 assert.equal(first.available,true);assert.equal(second.available,true);assert.equal(first.head,second.head);assert.notEqual(first.fingerprint,second.fingerprint);
});

test('malformed, repeated and empty intermediate host pages never become complete history', async () => {
 for(const response of [{data:[{id:'a'}]}, {data:[],cursor:{next:'more'}}, {data:[{id:'a'},{id:'a'}],cursor:{}}, {data:[],cursor:[]}, {data:[{id:""}],cursor:{}}, ...[false,0,""] .map(next=>({data:[],cursor:{next}}))]){
  const result=await getSessionTranscript('worker',{execute:async()=>({code:0,stdout:JSON.stringify(response)})});assert.equal(result,null);
 }
});

test('git-hidden tracked content is an explicit checkpoint gap, never verified unchanged', async t => {
 const dir=await fs.mkdtemp(path.join(os.tmpdir(),'review-hidden-checkpoint-'));t.after(()=>fs.rm(dir,{recursive:true,force:true}));
 const git=(...args)=>execFileSync('git',['-C',dir,...args]);
 execFileSync('git',['init','-q',dir]);await fs.writeFile(path.join(dir,'tracked'),'1');
 git('add','tracked');git('-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','base');
 for(const flag of ['assume-unchanged','skip-worktree']) {
   git('update-index','--'+flag,'tracked');await fs.writeFile(path.join(dir,'tracked'),'2');
   const snapshot=await captureWorkspaceEvidence(dir);
   assert.equal(snapshot.available,false);assert.match(snapshot.reason,/git diff cannot verify/);
   git('update-index','--no-'+flag,'tracked');
 }
});
