import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { controllerBridge } from './bridge.js'

test('ledger child wait leaves the event loop responsive and carries real identity', async () => {
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'files-bridge-'))
  try {
    const cli=path.join(dir,'controller.py')
    fs.writeFileSync(cli,'import time,json,os,sys\ndata=json.load(sys.stdin)\ntime.sleep(.25)\nprint(json.dumps({"session":os.environ["OPENCODE_WORKSPACE_SESSION"],"input":data}))\n')
    let complete=false
    const result=controllerBridge(cli,dir,'status',{nonce:'actual-payload'},{sessionID:'ses_actual'}).then(value=>{complete=true;return value})
    await new Promise(resolve=>setTimeout(resolve,25))
    assert.equal(complete,false,'timer must run while the controller is still executing')
    assert.deepEqual(await result,{session:'ses_actual',input:{nonce:'actual-payload'}})
    const abort=new AbortController()
    const cancelled=controllerBridge(cli,dir,'status',{}, {},abort.signal)
    abort.abort()
    await assert.rejects(cancelled,/cancelled/)
    fs.writeFileSync(cli,'import sys\nprint("LEDGER_FRAGMENT: retained",file=sys.stderr)\nsys.exit(1)\n')
    await assert.rejects(controllerBridge(cli,dir,'status'),/LEDGER_FRAGMENT: status: LEDGER_FRAGMENT/)
  } finally {fs.rmSync(dir,{recursive:true,force:true})}
})

test('native verbs of one home run in order, so a deadline covers a call\'s own work', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-order-'))
  const cli = path.join(dir, 'slow.py')
  fs.writeFileSync(cli, `import json, sys, time\nwith open(${JSON.stringify(path.join(dir, 'log'))}, 'a') as f:\n    f.write(f'start {sys.argv[3]}\\n')\ntime.sleep(0.2)\nwith open(${JSON.stringify(path.join(dir, 'log'))}, 'a') as f:\n    f.write(f'end {sys.argv[3]}\\n')\nprint(json.dumps({'status': 'OK'}))\n`)
  const results = await Promise.all(['native-prepare', 'native-finish', 'native-prepare'].map(verb => controllerBridge(cli, dir, verb)))
  assert.deepEqual(results.map(r => r.status), ['OK', 'OK', 'OK'])
  const lines = fs.readFileSync(path.join(dir, 'log'), 'utf8').trim().split('\n').map(line => line.split(' ')[0])
  assert.deepEqual(lines, ['start', 'end', 'start', 'end', 'start', 'end'])
  fs.rmSync(dir, { recursive: true, force: true })
})
