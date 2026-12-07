// Actual private cache/PDF/background/notifier flow. MinerU is replaced with
// a failing owned stub: no GPU, provider, production cache or existing jobs.
import assert from 'node:assert/strict';
import { test, after } from 'node:test';
import fs from 'node:fs/promises';
import fsSync from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';

const ROOT=fsSync.mkdtempSync(path.join(os.tmpdir(),'doc-background-coverage-'));
process.env.OPENCODE_DOCUMENT_ROOT=ROOT;
process.env.OPENCODE_DOCUMENT_FLASH_TIMEOUT_MS='2000';
const failingStub=path.join(ROOT,'failing-mineru.py');
await fs.writeFile(failingStub,'import sys\nsys.stderr.write("PRIVATE_FIXTURE_PARSE_FAILURE\\n")\nsys.exit(2)\n');
process.env.OPENCODE_DOCUMENT_FAKE_MINERU=failingStub;
const { startLayoutIndex,layoutKeys,completionNotice }=await import('../src/background.js');
const { writeShardFile,writeFailedMarker,readFailedMarker }=await import('../src/cache.js');
const { setBackgroundNotifier,waitBackground }=await import('../src/scheduler.js');
const { detectFormat }=await import('../src/format.js');
const notices=[];
setBackgroundNotifier((sessionID,task)=>notices.push({sessionID,task,text:completionNotice(task)}));
after(async()=>{await waitBackground();setBackgroundNotifier(null);await fs.rm(ROOT,{recursive:true,force:true});});

async function doc(tag) {
  const file=path.join(ROOT,tag+'.pdf');
  // Tiny valid three-page electronic PDF built only from private test text.
  // Keep the qualified installed test self-contained; releases omit fixtures.
  const objects=['<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Count 3 /Kids [4 0 R 6 0 R 8 0 R] >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>'];
  for(let i=0;i<3;i++){
    const content=`BT /F1 12 Tf 30 200 Td (Private ${tag} page ${i+1}) Tj ET`;
    objects.push(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 3 0 R >> >> /Contents ${5+i*2} 0 R >>`,
      `<< /Length ${Buffer.byteLength(content)} >>\nstream\n${content}\nendstream`);
  }
  let pdf='%PDF-1.4\n';const offsets=[0];
  for(let i=0;i<objects.length;i++){offsets.push(Buffer.byteLength(pdf));pdf+=`${i+1} 0 obj\n${objects[i]}\nendobj\n`;}
  const xref=Buffer.byteLength(pdf);
  pdf+=`xref\n0 ${objects.length+1}\n0000000000 65535 f \n`;
  for(const offset of offsets.slice(1))pdf+=`${String(offset).padStart(10,'0')} 00000 n \n`;
  pdf+=`trailer\n<< /Size ${objects.length+1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  const bytes=Buffer.from(pdf);
  await fs.writeFile(file,bytes);
  const value={realpath:file,filename:path.basename(file),format:detectFormat(bytes,file,bytes),sha256:createHash('sha256').update(bytes).digest('hex'),pageCount:3,sessionID:'owned-'+tag};
  return {value,key:(await layoutKeys(value.sha256)).flash};
}

test('cached failed pages are attempted coverage, never successfully completed layout',async()=>{
  const {value,key}=await doc('cached-failure');
  await writeShardFile(key,0,{page_idx:0,blocks:[]});
  await writeFailedMarker(key,1,'owned prior parse failure');
  await writeFailedMarker(key,2,'owned prior parse failure');
  const task=startLayoutIndex(value);await task.promise;
  assert.equal(task.state,'done','the indexing invocation settled normally');
  assert.equal(task.done,1);
  assert.equal(task.coverage.status,'partial');
  assert.deepEqual(task.coverage.parsed_pages,[1]);
  assert.deepEqual(task.coverage.failed_pages,[2,3]);
  assert.equal(task.coverage.attempted,3);
  const text=completionNotice(task);
  assert.match(text,/partial.*1\/3 pages/);
  assert.match(text,/failed pages 2-3/);
  assert.doesNotMatch(text,/cover the whole document|is complete/);
  assert.ok(await readFailedMarker(key,1),'saved failure evidence remains');
});

test('actual failing parser shard finishes with partial evidence and correct-session notice',async()=>{
  const {value,key}=await doc('real-failed-chunk');
  await writeShardFile(key,0,{page_idx:0,blocks:[]});
  await writeFailedMarker(key,1,'owned prior parse failure');
  const task=startLayoutIndex(value);await task.promise;
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(task.done,1);
  assert.equal(task.coverage.status,'partial');
  assert.deepEqual(task.coverage.failed_pages,[2,3]);
  assert.equal(task.coverage.attempted,3);
  assert.ok(await readFailedMarker(key,2),'router persisted the actual failed shard');
  const records=await fs.readdir(path.join(ROOT,'jobs'));
  const executed=[];
  for(const name of records){
    const record=JSON.parse(await fs.readFile(path.join(ROOT,'jobs',name),'utf8'));
    if(record.pages==='3')executed.push(record);
  }
  assert.ok(executed.some(record=>record.exit_code!==0 && record.started_at && record.finished_at && record.tier==='flash'),'actual owned runner invocation failed and was recorded');
  const sent=notices.filter(n=>n.sessionID===value.sessionID);
  assert.equal(sent.length,1);
  assert.match(sent[0].text,/failed pages 2-3/);
  const again=startLayoutIndex(value);await again.promise;
  assert.equal(again.done,1);
  assert.deepEqual(again.coverage.failed_pages,[2,3],'reopen keeps failed pages separate from success');
});

test('unrecorded route failure remains pending rather than invented failed or analyzed pages',async()=>{
  const {value}=await doc('changed-before-route');
  await fs.appendFile(value.realpath,'\n%changed after source binding\n');
  const task=startLayoutIndex(value);await task.promise;
  assert.equal(task.done,0);
  assert.equal(task.coverage.status,'partial');
  assert.deepEqual(task.coverage.failed_pages,[]);
  assert.deepEqual(task.coverage.pending_pages,[1,2,3]);
  assert.equal(task.coverage.attempted,3);
  assert.match(completionNotice(task),/pending pages 1-3/);
  assert.doesNotMatch(completionNotice(task),/cover the whole document/);
});

test('fully parsed cached layout retains complete status and precise auxiliary meaning',async()=>{
  const {value,key}=await doc('all-success');
  for(let i=0;i<3;i++)await writeShardFile(key,i,{page_idx:i,blocks:[]});
  const task=startLayoutIndex(value);await task.promise;
  assert.equal(task.done,3);
  assert.equal(task.coverage.status,'complete');
  assert.deepEqual(task.coverage.failed_pages,[]);
  assert.match(completionNotice(task),/is complete: 3\/3 pages/);
  assert.match(completionNotice(task),/Auxiliary layout index/);
});

test('legacy done without layout coverage stays unknown, not whole-document success',()=>{
  const text=completionNotice({kind:'layout',state:'done',done:3,total:3,filename:'legacy.pdf',document_id:'doc:legacy'});
  assert.match(text,/coverage unknown/);
  assert.doesNotMatch(text,/cover the whole document|is complete/);
});

test('stopped layout reports known success and failed coverage without promising retry of cached failures',()=>{
  const text=completionNotice({kind:'layout',state:'failed',done:1,total:3,filename:'stopped.pdf',document_id:'doc:stopped',error:'private read failure',coverage:{status:'partial',parsed:1,failed_pages:[2],pending_pages:[3],attempted:2}});
  assert.match(text,/stopped.*1\/3/);
  assert.match(text,/failed pages 2/);
  assert.match(text,/pending pages 3/);
  assert.doesNotMatch(text,/cover the whole document/);
});
