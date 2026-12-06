import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { executeHostReviewPrompt, ReviewTimeoutError, ReviewCancelledError, getSessionStorageDir } from '../src/host-session.js';

test('host JSONL reasoning and tools keep live order, round identity and cleanup', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'review-live-'));
  const oldPath = process.env.PATH;
  t.after(async () => { process.env.PATH = oldPath; await fs.rm(dir, { recursive: true, force: true }); });
  process.env.PATH = `${dir}:${oldPath}`;
  await fs.writeFile(path.join(dir, 'opencode'), `#!/usr/bin/env node
if (process.argv[2] === 'api') process.exit(['v2.session.wait','experimental.session.wait'].includes(process.argv[3]) ? 0 : 4);
if (!process.argv.includes('--thinking')) process.exit(3);
const emit = (type, part) => console.log(JSON.stringify({type, part}));
emit('reasoning', {text:'first thought',time:{start:1,end:12}});
setTimeout(() => emit('tool_use', {id:'tool1',partID:'part1',messageID:'assistant1',sessionID:'ses_reviewer',tool:'read',state:{status:'completed',input:{path:'a.js'},output:'exact result',metadata:{metadata:{receipt:'blob_exact'},content:[{type:'text',text:'exact result'}]},time:{start:13,end:20}}}), 30);
setTimeout(() => emit('reasoning', {text:'second thought',time:{start:21,end:32}}), 60);
setTimeout(() => emit('text', {text:'final answer'}), 650);
`, { mode: 0o700 });
  const pending = executeHostReviewPrompt({model:"fixture/reviewer", sessionID:'ses_reviewer',workerSessionID:'ses_worker',reviewID:'review_1',callID:'call_1',prompt:'review fixture',timeoutMs:3000 });
  const live = path.join(path.dirname(getSessionStorageDir()),'live','ses_worker.json');
  await new Promise(resolve => setTimeout(resolve, 450));
  const snapshot = JSON.parse(await fs.readFile(live,'utf8'));
  assert.equal(snapshot.callID,'call_1');
  assert.equal(snapshot.reviewID,'review_1');
  assert.equal(snapshot.workerSessionID,'ses_worker');
  assert.deepEqual(snapshot.timeline.map(x=>x.kind), ['thought','tool','thought']);
  assert.equal(snapshot.timeline[1].value.state.output,'exact result');
  assert.equal(snapshot.timeline[1].value.callID,'tool1');
  assert.equal(snapshot.timeline[1].value.partID,'part1');
  assert.equal(snapshot.timeline[1].value.state.metadata.metadata.receipt,'blob_exact');
  assert.deepEqual(snapshot.timeline[1].value.time,{start:13,end:20});
  const result = await pending;
  assert.deepEqual(result.reasoning.map(x=>x.text), ['first thought','second thought']);
  assert.equal(result.text,'final answer');
  assert.equal(result.tools[0].state.metadata.content[0].text,'exact result');
  await new Promise(resolve => setTimeout(resolve, 250));
  await assert.rejects(fs.stat(live), {code:'ENOENT'});
});

test('large native API response survives immediate CLI exit without pipe truncation', async t => {
  const { execOpencode } = await import('../src/host-session.js');
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'review-api-fixture-'));
  const oldPath = process.env.PATH;
  t.after(async () => { process.env.PATH = oldPath; await fs.rm(dir, {recursive:true,force:true}); });
  process.env.PATH = `${dir}:${oldPath}`;
  await fs.writeFile(path.join(dir, 'opencode'), `#!/usr/bin/env node
console.log(JSON.stringify({data:[{id:'large',text:'证据😀'.repeat(200000)}]}));
process.exit(0);
`, {mode:0o700});
  const result = await execOpencode(['api','v2.message.list'], {timeoutMs:3000});
  assert.equal(result.code,0);
  assert.equal(JSON.parse(result.stdout).data[0].text, '证据😀'.repeat(200000));
});

test('large review context is delivered exactly on stdin, not an oversized argv', async t => {
 const dir=await fs.mkdtemp(path.join(os.tmpdir(),'review-stdin-'));const oldPath=process.env.PATH;
 t.after(async()=>{process.env.PATH=oldPath;await fs.rm(dir,{recursive:true,force:true});});
 process.env.PATH=`${dir}:${oldPath}`;
 const prompt='review 背景\n'.repeat(50000);
 await fs.writeFile(path.join(dir,'opencode'),`#!/usr/bin/env node
if(process.argv[2]==='api')process.exit(['v2.session.wait','experimental.session.wait'].includes(process.argv[3])?0:4);
let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',chunk=>input+=chunk);process.stdin.on('end',()=>{
 const crypto=require('node:crypto');console.log(JSON.stringify({type:'text',part:{text:crypto.createHash('sha256').update(input).digest('hex')}}));
});
`,{mode:0o700});
 const {createHash}=await import('node:crypto');
 const result=await executeHostReviewPrompt({model:"fixture/reviewer",sessionID:'reviewer',prompt,timeoutMs:3000});
 assert.equal(result.text,createHash('sha256').update(prompt).digest('hex'));
});

const ok = stdout => ({code:0,stdout:stdout ?? '',stderr:''});
const failure = message => ({code:1,stdout:'',stderr:message});
const operationOf = args => args[0] === 'api' ? args[1] : args[0];

test('nonzero CLI exit cannot be rescued by a previously emitted valid verdict', async () => {
  const calls=[];
  const execute=async(args,options)=>{
    calls.push(operationOf(args));
    assert.ok(options.timeoutMs > 0 && options.timeoutMs <= 15000);
    if(args[0]==='api'){
      assert.ok(args.includes('sessionID=ses_exact_reviewer'));
      return ok(args[1]==='v2.session.interrupt' ? JSON.stringify({interrupted:false}) : '');
    }
    const line=JSON.stringify({type:'text',part:{text:'REVIEW_VERDICT: {"verdict":"looks_good","reason":"premature"}'}});
    options.onStdoutLine(line);
    options.onStdoutLine(JSON.stringify({type:'error',error:{type:'provider',message:'execution failed after text'}}));
    return {code:1,stdout:line,stderr:'execution failed after text'};
  };
  await assert.rejects(executeHostReviewPrompt({model:"fixture/reviewer",sessionID:'ses_exact_reviewer',prompt:'inspect',timeoutMs:3000,execute}), error=>{
    assert.match(error.message,/Reviewer execution failed \(exit 1\)/);
    assert.deepEqual(error.cleanup,{sessionID:'ses_exact_reviewer',interrupted:false,idleConfirmed:true,errors:[]});
    return true;
  });
  assert.deepEqual(calls,['v2.session.wait','run','v2.session.interrupt','v2.session.wait']);
});

test('timeout and abort clean up the exact remote reviewer session with an independent bounded signal', async () => {
  for(const kind of ['timeout','abort']){
    const controller=new AbortController();
    const original=kind==='timeout' ? new ReviewTimeoutError('run timed out after 3000ms',{timeoutMs:3000,command:'run'}) : new ReviewCancelledError();
    const calls=[];
    const execute=async(args,options)=>{
      calls.push(operationOf(args));
      if(args[0]==='run'){
        if(kind==='abort')controller.abort();
        throw original;
      }
      assert.ok(args.includes('sessionID=ses_cleanup'));
      assert.ok(Number.isFinite(options.timeoutMs) && options.timeoutMs>0 && options.timeoutMs<=15000);
      if(calls.length>1)assert.equal(options.signal,null);
      return ok(args[1]==='v2.session.interrupt'?JSON.stringify({interrupted:true}):'');
    };
    await assert.rejects(executeHostReviewPrompt({model:"fixture/reviewer",sessionID:'ses_cleanup',prompt:'inspect',signal:controller.signal,timeoutMs:3000,execute}), error=>{
      assert.equal(error,original);
      assert.equal(error.cleanup.idleConfirmed,true);
      return true;
    });
    assert.deepEqual(calls,['v2.session.wait','run','v2.session.interrupt','v2.session.wait']);
  }
});

test('preflight failures and cancellation before dispatch never interrupt a pre-existing turn', async () => {
  for(const kind of ['busy','aborted','aborted-during-preflight']){
    const controller=new AbortController();
    if(kind==='aborted')controller.abort();
    const calls=[];
    const execute=async args=>{
      calls.push(operationOf(args));
      if(kind==='aborted-during-preflight')controller.abort();
      return kind==='busy'?failure('reviewer still busy'):ok();
    };
    await assert.rejects(executeHostReviewPrompt({model:"fixture/reviewer",sessionID:'ses_existing',prompt:'inspect',signal:controller.signal,execute}));
    assert.deepEqual(calls,kind==='aborted'?[]:['v2.session.wait']);
  }
});

test('failed cleanup remains visible and the next preflight cannot steer into the old turn', async () => {
  const calls=[];
  let waits=0;
  const execute=async args=>{
    calls.push(operationOf(args));
    if(args[0]==='run')throw new ReviewTimeoutError('run timed out after 3000ms',{timeoutMs:3000,command:'run'});
    if(args[1]==='v2.session.interrupt')return failure('interrupt unavailable');
    return ++waits===1?ok():failure('still active');
  };
  const request={sessionID:'ses_busy',prompt:'inspect',timeoutMs:3000,execute};
  await assert.rejects(executeHostReviewPrompt({model:"fixture/reviewer",...request}),error=>{
    assert.match(error.message,/reviewer cleanup failed: interrupt:.*wait:.*idleConfirmed=false/);
    assert.equal(error.cleanup.errors.length,2);
    assert.equal(error.cleanup.idleConfirmed,false);
    return true;
  });
  await assert.rejects(executeHostReviewPrompt({model:"fixture/reviewer",...request}),/reviewer session wait failed/);
  assert.deepEqual(calls,['v2.session.wait','run','v2.session.interrupt','v2.session.wait','v2.session.wait']);
});

test('native MiniToolPart metadata, structured content and unknown status survive normalization', async () => {
  const native={id:'native-tool',partID:'native-part',sessionID:'ses_native',messageID:'native-assistant',tool:'read',state:{
    input:{path:'fixture'},metadata:{metadata:{exitCode:7},content:[{type:'resource',uri:'file:///fixture'}]},
    content:[{type:'text',text:'native content fallback'}],time:{start:12,end:17},
  }};
  const execute=async(args,options)=>{
    if(args[0]==='api')return ok();
    options.onStdoutLine(JSON.stringify({type:'tool_use',part:native}));
    options.onStdoutLine(JSON.stringify({type:'text',part:{text:'review output'}}));
    return ok();
  };
  const result=await executeHostReviewPrompt({model:"fixture/reviewer",sessionID:'ses_native',prompt:'inspect',execute});
  assert.equal(result.tools[0].state.status,'unknown');
  assert.deepEqual(result.tools[0].state.metadata,native.state.metadata);
  assert.deepEqual(result.tools[0].state.content,native.state.content);
  assert.equal(result.tools[0].callID,'native-tool');
  assert.equal(result.tools[0].partID,'native-part');
  assert.deepEqual(result.tools[0].time,{start:12,end:17});
  assert.deepEqual(result.events[0].part,native);
});
