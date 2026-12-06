"""Live SkillProvider -> production Bridge HTTP -> actual v2 adapter client.

No model generation or native host configuration changes. This qualifies the
adapter's real HTTP/read-only recall path, not a native runtimeContext hook.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request

ROOT=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT))
from engmem.bridge import Bridge
from engmem import config as C

QUERY='What are the verified SQLite migration rollback procedure steps?'
SOP_FRAME_CAP=10000

def require(condition,reason):
    if not condition:raise RuntimeError(reason)

def process_identity(pid):
    raw=Path(f'/proc/{pid}/stat').read_text().split(') ',1)[1].split()
    return {'pid':pid,'start_ticks':int(raw[19]),'exe':os.readlink(f'/proc/{pid}/exe')}

def close_bridge(bridge):
    bridge.router.pool.shutdown(wait=True,cancel_futures=True)
    if bridge.sop is not None:bridge.sop.ledger.close()
    bridge.store.close()

def qualify(cfg,session_id,directory,sop_id,output,*,expect_active,withdrawn_ids=()):
    out=Path(output).resolve()
    require(out.is_relative_to(ROOT/'production/attempt4') and not out.exists(),'fresh_qualification_output_required')
    out.mkdir(mode=0o700)
    live=copy.deepcopy(cfg)
    live['sop']['enabled']=True
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    live['bridge'].update(host='127.0.0.1',port=port)
    config=out/'bridge-config.json';live['_path']=str(config)
    with open(os.open(config,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as stream:
        json.dump(live,stream,ensure_ascii=False,indent=2)
    body={'directory':directory,'session_id':session_id,'query':QUERY,'mode':'manual','budget':SOP_FRAME_CAP}
    b=Bridge(live);process=None;identity=None
    report={'kind':'ACTUAL_SOP_BRIDGE_HTTP_V2_ADAPTER_CLIENT','status':'IN_PROGRESS',
        'model_calls':0,'native_host_hook':'NOT_EXERCISED_BY_THIS_RECEIPT',
        'expect_active':expect_active,'sop_id':sop_id,'query':QUERY,
        'declared_manual_sop_frame_cap':SOP_FRAME_CAP,
        'adapter_sha256':hashlib.sha256((ROOT/'plugin/server.mjs').read_bytes()).hexdigest()}
    require(b.epoch and b.epoch.get('mode')=='QUALIFICATION','qualified_isolated_epoch_required')
    report['trust_epoch_id']=b.epoch['epoch_id']
    def check(frame,label):
        # Preserve the exact real frame before a failing assertion, including
        # dropped-item accounting and owner admission withdrawal diagnostics.
        (out/(label+'-frame.json')).write_text(json.dumps(frame,ensure_ascii=False,indent=2)+'\n')
        report[label]={'status':frame.get('status'),'binding':frame.get('binding'),
            'frame_tokens':frame.get('budget',{}).get('frame_tokens'),'budget':frame.get('budget'),
            'verified_procedure_ids':[item.get('skill_id') for item in frame.get('verified_procedures',[])],
            'sources':frame.get('sources',[]),'warnings':frame.get('warnings',[]),
            'reason':frame.get('reason'),'verified_procedures':frame.get('verified_procedures',[])}
        require(frame.get('binding',{}).get('admission_state')=='CURRENT',label+'_requester_not_CURRENT')
        items=frame.get('verified_procedures') or []
        selected=[item for item in items if item.get('skill_id')==sop_id]
        require(bool(selected)==expect_active,label+'_SOP_presence_mismatch')
        require(not set(withdrawn_ids) & {s['id'] for s in frame.get('sources',[])},label+'_withdrawn_source_survived')
        require(not any('procedures_unavailable' in w for w in frame.get('warnings',[])),label+'_procedure_provider_unavailable')
        budget=frame.get('budget') or {}
        require(budget.get('cap_tokens')==SOP_FRAME_CAP and budget.get('frame_tokens',SOP_FRAME_CAP+1)<=SOP_FRAME_CAP,label+'_complete_frame_exceeds_declared_SOP_cap')
        measured=b.counter.count(json.dumps(frame,ensure_ascii=False,separators=(',',':')),budget['tokenizer'])
        require(measured==budget['frame_tokens'],label+'_whole_frame_token_mismatch')
        if selected:
            item=selected[0];sources={s['id']:s for s in frame['sources']}
            require(item.get('execution_authority') is False and item.get('validated') is True,label+'_unsafe_SOP')
            require(set(item['source_ids'])<=set(sources),label+'_dependency_source_missing')
            require(all(sources[eid].get('independent') is True for eid in item['independent_support_ids']),label+'_derived_support')
            require(all(sources[eid].get('role')=='procedural_support' for eid in item['independent_support_ids']),label+'_support_role_missing')
            require(all(sources[eid].get('scope')==frame['scope'] for eid in item['source_ids']),label+'_dependency_scope_missing')
        report[label]={'status':frame['status'],'frame_tokens':measured,'budget':budget,
            'verified_procedure_ids':[item.get('skill_id') for item in items],
            'sources':frame.get('sources',[]),'warnings':frame.get('warnings',[]),
            'verified_procedures':items}
    try:
        require(b.sop is not None,'real_skill_provider_not_configured')
        from engmem.scope import resolve
        found=b.sop.search(resolve(live['account_id'],directory),QUERY)
        require(any(item.get('skill_id')==sop_id for item,_ in found)==expect_active,'fresh_skill_provider_presence_mismatch')
        frame,metrics=b.recall(body);report['bridge_metrics']=metrics;check(frame,'bridge')
        with (out/'bridge.log').open('wb') as log:
            process=subprocess.Popen([sys.executable,'-B','-m','engmem.cli','--config',str(config),'bridge'],
                cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        identity=process_identity(process.pid)
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline=time.monotonic()+15
        while True:
            require(time.monotonic()<deadline and process.poll() is None,'actual_HTTP_bridge_start_failed')
            try:
                with opener.open(f'http://127.0.0.1:{port}/healthz',timeout=.2) as response:
                    if response.status==200:break
            except OSError:time.sleep(.05)
        javascript='''
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
const input=JSON.parse(readFileSync(0,'utf8'));
const { createClient }=await import(pathToFileURL(input.module));
const client=createClient({bridgeURL:input.url,token:readFileSync(input.tokenFile,'utf8').trim(),
  directory:input.directory,trustedEpochID:input.epoch,manualDeadlineMs:28000});
const result=await client.recall({query:input.query,sessionID:input.sessionID,mode:'manual',budget:input.budget});
process.stdout.write(JSON.stringify(result));
'''
        node=shutil.which('node');require(node,'actual_node_runtime_unavailable')
        token_file=Path(live['secrets_dir'])/live['bridge']['token_file']
        result=subprocess.run([node,'--input-type=module','--eval',javascript],input=json.dumps({
            'module':str(ROOT/'plugin/server.mjs'),'url':f'http://127.0.0.1:{port}','tokenFile':str(token_file),
            'directory':directory,'epoch':b.epoch['epoch_id'],'query':QUERY,'sessionID':session_id,'budget':SOP_FRAME_CAP}),
            text=True,capture_output=True,timeout=32,check=True)
        require(len(result.stdout.encode())<=192000,'actual_adapter_response_bound')
        check(json.loads(result.stdout),'adapter')
        report['status']='PASS_ACTUAL_SOP_BRIDGE_ADAPTER_'+('POSITIVE' if expect_active else 'WITHDRAWAL')
    except BaseException as exc:
        report.update(status='FAIL_ACTUAL_SOP_BRIDGE_ADAPTER',error_type=type(exc).__name__,error=str(exc)[:200]);raise
    finally:
        if process and process.poll() is None and process_identity(process.pid)==identity:
            fd=os.pidfd_open(process.pid)
            try:signal.pidfd_send_signal(fd,signal.SIGTERM)
            finally:os.close(fd)
            process.wait(10)
        close_bridge(b)
        (out/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    return report
