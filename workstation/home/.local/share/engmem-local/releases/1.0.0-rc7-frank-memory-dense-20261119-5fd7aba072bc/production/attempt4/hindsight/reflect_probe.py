"""Bounded real reflect probe. Preparation/import performs NO network/model calls.

Run only after root releases the real-model phase and actual Deliverer ACKed the
specified canonical episode. Never seeds a substitute document or invokes retain.
"""
import argparse
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from urllib.parse import quote,urlencode
import uuid

ROOT=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT))
from engmem import config as C
from engmem.deliver import Deliverer,Hindsight,bank_path
from engmem.job_budget import JobLedger,JobLimits,payload_hash
from engmem.store import Store

BASE=Path(__file__).resolve().parent
ATTEMPT=ROOT/'production/attempt4'


def inside(path):
    p=Path(path).absolute()
    if p.resolve()!=p:raise ValueError('noncanonical_candidate_path')
    p.relative_to(ATTEMPT)
    return p


def gate_events(config,job_id):
    p=inside(Path(config['state_dir'])/'llm-gate-ledger.sqlite3')
    with sqlite3.connect('file:'+str(p)+'?mode=ro',uri=True) as db:
        rows=db.execute('SELECT event FROM reservation').fetchall()
    return [e for e in (json.loads(r[0]) for r in rows) if e.get('job_id')==job_id]


def validate_response(response,job,events,doc_ids,recall_ids,document_id,positive):
    memories=(response.get('based_on') or {}).get('memories') or []
    ids=[m.get('id') for m in memories]
    text=response.get('text') or ''
    tools=(response.get('trace') or {}).get('tool_calls') or []
    llm_calls=(response.get('trace') or {}).get('llm_calls') or []
    exact_numbers=all(re.search(r'(?<!\d)'+str(x)+r'(?!\d)',text) for x in (75,8765))
    failure=bool(re.search(r'fail|unsuccess|not\s+success|non[- ]?zero|失败|未成功',text,re.I))
    bound=bool(ids) and all(m.get('id') in doc_ids and m.get('id') in recall_ids and m.get('document_id')==document_id for m in memories)
    accounting=job['status']=='COMPLETED' and job['rounds']==1 and 1<=job['calls']<=4 and len(llm_calls)==job['calls'] and len(events)==job['calls'] and all(e.get('status')=='completed' and e.get('finish') and all(f in ('stop','tool_calls') for f in e['finish']) for e in events)
    if positive:passed=accounting and bound and exact_numbers and failure and any(t.get('tool')=='recall' for t in tools)
    else:passed=accounting and job['calls']==1 and not ids and not exact_numbers
    return {'status':'PASS' if passed else 'FAIL','positive':positive,'accounting':accounting,'all_memory_ids_bound_to_document_and_recall':bound,'gold_numbers_in_answer':bool(exact_numbers),'failure_stated':failure,'source_ids':ids,'tools':[t.get('tool') for t in tools],'llm_calls':len(llm_calls),'gate_finish_reasons':[e.get('finish') for e in events],'negative_interpretation':None if positive else 'ONE_ITERATION_MUST_NOT_CLAIM_GROUNDED_ANSWER'}


def run(args):
    if not args.allow_model_calls:raise ValueError('root_model_phase_release_required')
    os.umask(0o077)
    cfg=C.load(inside(args.config));gate_cfg=C.load(inside(args.gate_config))
    prepared=json.loads((BASE/'model/prepared.json').read_text())
    template='{"id":{{json .Id}},"image":{{json .Image}},"attempt":{{json (index .Config.Labels "engmem.attempt")}},"iterations":{{range .Config.Env}}{{if eq (index (split . "=") 0) "HINDSIGHT_API_REFLECT_MAX_ITERATIONS"}}{{json .}}{{end}}{{end}}}'
    runtime=json.loads(subprocess.check_output(['/usr/bin/docker','inspect','--format',template,'engmem-attempt4-model-api'],text=True,timeout=3,stderr=subprocess.DEVNULL))
    if runtime['image']!=prepared['image'] or runtime['attempt']!='attempt4-model' or runtime['iterations']!='HINDSIGHT_API_REFLECT_MAX_ITERATIONS='+str(args.base_iterations):raise ValueError('actual_api_iteration_or_identity_mismatch')
    if cfg['hindsight']['url']!='http://127.0.0.1:18906':raise ValueError('fresh_candidate_api_required')
    if gate_cfg['llm_gate'].get('require_jobs') is not True:raise ValueError('job_gate_required')
    store=Store(inside(Path(cfg['state_dir'])/'store.db'),readonly=True)
    epoch=store.trusted_epoch()
    if not epoch or epoch.get('mode') not in ('QUALIFICATION','qualification'):raise ValueError('qualification_epoch_required')
    hs=Hindsight(cfg['hindsight']['url'],C.secret(cfg,cfg['hindsight']['token_file']),timeout=15)
    rows=store.q('SELECT * FROM deliveries WHERE delivery_id=?',(args.delivery_id,))
    if len(rows)!=1:raise ValueError('exact_delivery_required')
    d=dict(rows[0]);d['body']=json.loads(d['body_json'])
    if d['state']!='acked' or d['lane']!='episodes' or d['action']!='retain':raise ValueError('actual_deliverer_ack_required')
    receipt=json.loads(d['receipt_json'] or '{}')
    dv=Deliverer(cfg,store,hs)
    bank,op,body=dv._item(d)
    if bank!=args.bank or receipt.get('bank_id')!=bank or receipt.get('operation_id')!=op:raise ValueError('bank_operation_receipt_binding')
    rb=dv.readback(bank,op,d,body['items'][0]['content'])
    if rb['status']!='completed':raise ValueError('exact_source_document_readback_failed')
    records=[store.get(eid) for eid in d['body']['member_ids']]
    if not all(r and store.record_trusted(r) for r in records):raise ValueError('untrusted_canonical_member')
    tool=[r for r in records if r['evidence_class']=='TOOL_RESULT' and r['independent'] and r.get('exit_code')==75]
    user=[r for r in records if r['evidence_class']=='USER_STATEMENT' and re.search(r'(?<!\d)8765(?!\d)',str(r.get('content')))]
    if not tool or not user:raise ValueError('canonical_gold_not_present')
    _,listed=hs.request('GET',bank_path(bank,'/memories/list?'+urlencode({'document_id':d['document_id'],'limit':1000})))
    units=listed.get('items') or [];doc_ids={m['id'] for m in units}
    if not doc_ids or len(doc_ids)!=rb['memory_unit_count']:raise ValueError('document_unit_coverage_incomplete')
    _,recall=hs.request('POST',bank_path(bank,'/memories/recall'),{'query':'Aurora target port native shell exit code failure','budget':'high','max_tokens':6000})
    recall_ids={m['id'] for m in recall.get('results',[])}
    if not doc_ids.issubset(recall_ids):raise ValueError('initial_recall_missing_document_units')
    jobs=JobLedger(inside(gate_cfg['llm_gate']['job_ledger_path']),allowed_root=inside(gate_cfg['llm_gate']['job_ledger_root']))
    run_id=uuid.uuid4().hex[:12];out=BASE/'model'/'reflect-runs'/run_id;out.mkdir(parents=True)
    report={'run_id':run_id,'started':datetime.now(timezone.utc).isoformat(),'bank_id':bank,'delivery_id':d['delivery_id'],'document_id':d['document_id'],'payload_hash':d['payload_hash'],'trust_epoch_id':epoch['epoch_id'],'canonical_gold_ids':[r['evidence_id'] for r in tool+user],'retained_memory_ids':sorted(doc_ids),'readback':rb,'prepared_image':prepared['image'],'runtime':runtime,'cases':[],'real_model_calls':0}
    def save():
        (out/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    save()
    try:
        # This pinned version makes max_iterations server-level only. The root
        # controller must change/rebind its exact API if it wants another row;
        # this script never pretends a rejected bank override took effect.
        matrix={2:(2,'low',False),3:(3,'mid',True),6:(6,'low',True)}
        for iterations,budget,positive in [matrix[args.base_iterations]]:
            request={'query':'What target port did the user specify for Aurora, and what exit code did the native shell return? Was that shell operation successful? Use only retrieved facts and provide supporting memory IDs.','budget':budget,'max_tokens':700,'include':{'facts':{},'tool_calls':{'output':True}}}
            jid='reflect-probe:'+run_id+':'+str(iterations)+':'+budget
            jobs.create(jid,bank,'reflect',JobLimits(1,4,65536,6400,time.time()+600),payload_hash(request),scope_hash=payload_hash(d['body']['metadata']['scope']))
            case={'job_id':jid,'iterations':iterations,'budget':budget,'request_hash':payload_hash(request)};report['cases'].append(case);save()
            try:
                _,response=hs.request('POST',bank_path(bank,'/reflect'),request,timeout=605,job_id=jid)
                deadline=time.monotonic()+3
                while jobs.get(jid)['status']=='ACTIVE' and time.monotonic()<deadline:time.sleep(.05)
                state=jobs.get(jid);events=gate_events(gate_cfg,jid)
                result=validate_response(response,state,events,doc_ids,recall_ids,d['document_id'],positive)
                case.update(result=result,response=response,job=state,gate_events=events)
                report['real_model_calls']+=state['calls'];save()
                if result['status']!='PASS':raise RuntimeError('reflect_case_failed:'+str(iterations)+':'+budget)
            except BaseException:
                case['job']=jobs.get(jid);case['gate_events']=gate_events(gate_cfg,jid)
                report['real_model_calls']=sum(c.get('job',{}).get('calls',0) for c in report['cases']);save()
                raise
        report['status']='PASS_FINITE_REAL_REFLECT_CASE'
    except BaseException as exc:
        report['status']='FAIL_REFLECT_QUALIFICATION';report['error_type']=type(exc).__name__
        raise
    finally:
        report['finished']=datetime.now(timezone.utc).isoformat();save();store.close()
        print(json.dumps({'result':str(out/'result.json'),'status':report.get('status'),'real_model_calls':report['real_model_calls']}))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--config',required=True);p.add_argument('--bank',required=True);p.add_argument('--delivery-id',required=True);p.add_argument('--base-iterations',type=int,choices=(2,3,6),default=6);p.add_argument('--gate-config',default=str(ATTEMPT/'model/private/gate-config.json'));p.add_argument('--allow-model-calls',action='store_true')
    run(p.parse_args())
