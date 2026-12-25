import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { execFileSync } from 'node:child_process'
import { Effect } from 'effect'
import plugin from './server.js'

const parser='/home/frank/.local/share/opencode-plugins/inline-reviewer/model-authority-51ada28ee4c1/src/vendor/mvdan-sh.cjs'
const cli=path.resolve('files.py')
test('real controller and all request hooks keep one current workspace frame and native skill',async()=>{
  const home=fs.mkdtempSync(path.join(os.tmpdir(),'oc-harness-contract-'))
  const hooks={}, skills=new Map()
  const ctx={options:{home,parser},location:{directory:home},
    skill:{transform:fn=>Effect.sync(()=>fn({add:s=>skills.set(s.id,s)}))},
    shell:{hook:()=>Effect.void},tool:{transform:()=>Effect.void,hook:()=>Effect.void},
    session:{hook:(name,fn)=>Effect.sync(()=>{hooks[name]=fn})}}
  try{
    await Effect.runPromise(plugin.effect(ctx))
    const skill=skills.get('deep-research')
    assert.equal(skill.path,path.resolve('deep-research.md'))
    assert.match(skill.content,/agent: "research"/)
    assert.doesNotMatch(skill.content,/subagent_type|run_in_background|Agent\(/)
    assert.match(skill.content,/read-only role, return the report in the response/)
    const call=(...args)=>JSON.parse(execFileSync('python3',['-B',cli,'--home',home,...args],{encoding:'utf8',env:{...process.env,OPENCODE_FILES_BOUND_HOME:home}}))
    const pkg=call('new','fixture','--session','ses_fixture')
    const event={sessionID:'ses_fixture',agent:'research',system:[{type:'text',text:'other producer'}]}
    for(const name of ['context','generate','compaction','context','generate'])await Effect.runPromise(hooks[name](event))
    assert.equal(event.system.length,3)
    assert.equal(event.system.filter(s=>s.text.startsWith('Work package: ')).length,1)
    assert.match(event.system.find(s=>s.text.startsWith('Workspace: ')).text,/Read-only|read-only/)
    call('finish',pkg.directory,'--state','complete')
    await Effect.runPromise(hooks.context(event))
    assert.equal(event.system.length,3)
    assert.equal(event.system[0].text,'other producer')
    assert.match(event.system.find(s=>s.text.startsWith('Work package: ')).text,/^Work package: none/)
    assert.equal(event.system.find(s=>s.text.startsWith('Work package: ')).metadata.stands,'opencode-files.work-package')
  }finally{fs.rmSync(home,{recursive:true,force:true})}
})

test('a shell command may add to any work package; taking one over makes it the session\'s own',async()=>{
  const home=fs.mkdtempSync(path.join(os.tmpdir(),'oc-files-orderly-'))
  const hooks={}, tools={}, shells={}
  const ctx={options:{home,parser},location:{directory:home},
    skill:{transform:()=>Effect.void},
    shell:{hook:(name,fn)=>Effect.sync(()=>{shells[name]=fn})},
    tool:{transform:()=>Effect.void,hook:(name,fn)=>Effect.sync(()=>{tools[name]=fn})},
    session:{hook:(name,fn)=>Effect.sync(()=>{hooks[name]=fn})}}
  try{
    await Effect.runPromise(plugin.effect(ctx))
    const call=(...args)=>JSON.parse(execFileSync('python3',['-B',cli,'--home',home,...args],{encoding:'utf8',env:{...process.env,OPENCODE_FILES_BOUND_HOME:home}}))
    const mine=call('new','mine','--session','ses_b').directory
    const theirs=call('new','theirs','--session','ses_a').directory
    fs.mkdirSync(path.join(theirs,'acceptance/run-11'),{recursive:true})
    fs.writeFileSync(path.join(theirs,'evidence/old.txt'),'recorded')
    let n=0
    const shell=command=>Effect.runPromise(tools['execute.before']({tool:'shell',input:{command},sessionID:'ses_b',id:'call_'+(++n)}))
    // 2026-11-10: this exact shape was refused and sent to the session's own package.
    await shell(`mkdir -p "${theirs}/acceptance/run-11/evidence" && cd /tmp && cp w/screen.mp4 ${theirs}/acceptance/run-11/evidence/screen.mp4`)
    await shell(`cp /tmp/a.txt ${theirs}/evidence/new.txt`)
    const incoming=path.join(home,'incoming');fs.mkdirSync(incoming)
    fs.writeFileSync(path.join(incoming,'old.txt'),'replacement')
    await assert.rejects(shell(`cp ${incoming}/old.txt ${theirs}/evidence`),/already exists in another work package/)
    await assert.rejects(shell(`cp -t ${theirs}/evidence ${incoming}/old.txt`),/already exists in another work package/)
    assert.equal(fs.readFileSync(path.join(theirs,'evidence/old.txt'),'utf8'),'recorded')
    fs.writeFileSync(path.join(incoming,'fresh.txt'),'addition')
    await shell(`cp ${incoming}/fresh.txt ${theirs}/evidence`)
    await assert.rejects(shell(`cd /tmp && cp -r incoming ${theirs}/evidence`),/is already in another work package/)
    fs.mkdirSync(path.join(incoming,'nested'));fs.writeFileSync(path.join(incoming,'nested/collision.txt'),'replacement')
    fs.mkdirSync(path.join(theirs,'evidence/nested'));fs.writeFileSync(path.join(theirs,'evidence/nested/collision.txt'),'evidence')
    await assert.rejects(shell(`cp -r ${incoming}/nested ${theirs}/evidence`),/already exists in another work package/)
    await assert.rejects(shell(`cp -rT ${incoming}/nested ${theirs}/evidence/nested`),/already exists in another work package/)
    await assert.rejects(shell(`cp -r ${incoming}/nested/. ${theirs}/evidence/nested`),/already exists in another work package/)
    await assert.rejects(shell(`install -t ${theirs}/evidence ${incoming}/old.txt`),/already exists in another work package/)
    await assert.rejects(shell(`cp --parents ${incoming}/old.txt ${theirs}/evidence`),/is already in another work package/)
    assert.equal(fs.readFileSync(path.join(theirs,'evidence/nested/collision.txt'),'utf8'),'evidence')
    const freshTree=path.join(incoming,'fresh-tree');fs.mkdirSync(freshTree)
    fs.writeFileSync(path.join(freshTree,'new.txt'),'new');fs.symlinkSync('new.txt',path.join(freshTree,'shortcut'))
    await shell(`cp -r ${freshTree} ${theirs}/evidence`)
    fs.mkdirSync(path.join(theirs,'evidence/fresh-tree'));fs.symlinkSync('missing',path.join(theirs,'evidence/fresh-tree/shortcut'))
    await assert.rejects(shell(`cp -r ${freshTree} ${theirs}/evidence`),/already exists in another work package/)
    const restricted=path.join(home,'restricted');fs.mkdirSync(restricted);fs.writeFileSync(path.join(restricted,'input.txt'),'privileged source')
    const unmanaged=path.join(home,'unmanaged');fs.mkdirSync(unmanaged);fs.chmodSync(restricted,0)
    try {
      await shell(`sudo cp ${restricted}/input.txt ${unmanaged}`)
      await assert.rejects(shell(`sudo cp ${restricted}/input.txt ${theirs}/evidence`),/is already in another work package/)
    } finally { fs.chmodSync(restricted,0o700) }
    const alias=path.join(home,'alias');fs.symlinkSync(path.join(theirs,'evidence'),alias)
    await assert.rejects(shell(`cp ${incoming}/old.txt ${alias}`),/already exists in another work package/)

    await shell(`rm -rf ${mine}/evidence`)
    await assert.rejects(shell(`rm -rf ${theirs}/acceptance`),/is already in another work package/)
    await assert.rejects(shell(`printf x > ${theirs}/evidence/old.txt`),/already exists in another work package/)
    await assert.rejects(shell(`mkdir -p ${home}/opencode/work/invented-name/evidence`),new RegExp('not inside a work package.*Use yours \\('+mine+'\\).*opencode-files new invented-name$'))
    call('finish',theirs,'--state','complete')
    await assert.rejects(shell(`cp /tmp/a.txt ${theirs}/evidence/later.txt`),/closed work package \(complete\).*opencode-files continue/)
    // Taking it over: both packages are the session's now, and the one taken over is $OPENCODE_WORK.
    const taken=execFileSync('python3',['-B',cli,'--home',home,'continue',theirs],{encoding:'utf8',env:{...process.env,OPENCODE_WORKSPACE_SESSION:'ses_b',OPENCODE_FILES_BOUND_HOME:home}})
    assert.deepEqual(JSON.parse(taken).continued.from_session,'ses_a')
    await shell(`cp /tmp/a.txt ${theirs}/evidence/later.txt`)
    await shell(`printf x > ${theirs}/evidence/old.txt`)
    await shell(`touch ${mine}/logs/still-mine.log`)
    const invocation={env:{OPENCODE_SESSION_ID:'ses_b'}}
    await Effect.runPromise(shells['create.before'](invocation))
    assert.equal(invocation.env.OPENCODE_WORK,theirs)
    const event={sessionID:'ses_b',system:[]}
    await Effect.runPromise(hooks.context(event))
    assert.match(event.system.find(s=>s.text.startsWith('Work package: ')).text,new RegExp('^Work package: '+theirs+' '))
    assert.equal(event.system.find(s=>s.text.startsWith('Work package: ')).metadata.stands,'opencode-files.work-package')
    assert.match(event.system.find(s=>s.text.startsWith('Workspace: ')).text,new RegExp('Details: '+path.resolve('README.md')+'\\.$'))
  }finally{fs.rmSync(home,{recursive:true,force:true})}
})

test('all open folders share one read of the packages, and a write of its own is not followed by another',async()=>{
  const home=fs.mkdtempSync(path.join(os.tmpdir(),'oc-files-shared-'))
  const folder=async()=>{
    const hooks={}, tools={}
    const editor={update:(name,fn)=>{const tool={description:'',input:{type:'object',properties:{}},execute:input=>Effect.sync(()=>{fs.mkdirSync(path.dirname(input.path),{recursive:true});fs.writeFileSync(input.path,input.content);return {content:'written'}})};fn(tool);tools[name]=tool}}
    await Effect.runPromise(plugin.effect({options:{home,parser},location:{directory:home},skill:{transform:()=>Effect.void},shell:{hook:()=>Effect.void},
      tool:{transform:fn=>Effect.sync(()=>fn(editor)),hook:()=>Effect.void},session:{hook:(name,fn)=>Effect.sync(()=>{hooks[name]=fn})}}))
    const line=async sessionID=>{const event={sessionID,system:[]};await Effect.runPromise(hooks.context(event));return event.system.at(-1).text}
    return {line,tools}
  }
  // Every run of the controller is one line here: what it was asked, by whom.
  const log=path.join(home,'runs'), bin=path.join(home,'bin'), real=execFileSync('which',['python3'],{encoding:'utf8'}).trim(), before=process.env.PATH
  fs.mkdirSync(bin);fs.writeFileSync(path.join(bin,'python3'),`#!/bin/sh\necho "$5" >> ${log}\nexec ${real} "$@"\n`,{mode:0o755})
  const runs=()=>{const out=fs.existsSync(log)?fs.readFileSync(log,'utf8').trim().split('\n'):[];fs.rmSync(log,{force:true});return out}
  try{
    const a=await folder(), b=await folder()
    const pkg=JSON.parse(execFileSync('python3',['-B',cli,'--home',home,'new','shared','--session','ses_a'],{encoding:'utf8',env:{...process.env,OPENCODE_FILES_BOUND_HOME:home}})).directory
    process.env.PATH=bin+':'+before
    const lines=await Promise.all([a.line('ses_a'),b.line('ses_a'),a.line('ses_b'),b.line('ses_b')])
    assert.deepEqual(lines.map(l=>l.startsWith('Work package: '+pkg)),[true,true,false,false]);assert.deepEqual(runs(),['status'])
    const target=path.join(pkg,'evidence/a.txt')
    const out=await Effect.runPromise(a.tools.write.execute({path:target,content:'a'},{sessionID:'ses_a',id:'call_1',agent:'build'}))
    assert.match(out.content.at(-1).text,/already registered/);assert.equal(out.metadata.workspace.artifact_ids.length,1);assert.ok(!JSON.stringify(out).includes('"ledger":'))
    await a.line('ses_a');await b.line('ses_b');assert.deepEqual(runs(),['native-prepare','native-finish'])
    // Something another process appended is read, once.
    execFileSync(real,['-B',cli,'--home',home,'finish',pkg],{env:{...process.env,OPENCODE_FILES_BOUND_HOME:home}})
    assert.match(await a.line('ses_a'),/^Work package: none/);assert.match(await b.line('ses_a'),/^Work package: none/);assert.deepEqual(runs(),['status'])
    // A read that failed is asked again.
    const ledger=path.join(home,'opencode/control/operations.jsonl'), kept=fs.readFileSync(ledger);fs.appendFileSync(ledger,'{"cut')
    await assert.rejects(a.line('ses_a'),/LEDGER_FRAGMENT/);fs.writeFileSync(ledger,kept);assert.match(await a.line('ses_a'),/^Work package: none/)
  }finally{process.env.PATH=before;fs.rmSync(home,{recursive:true,force:true})}
})
