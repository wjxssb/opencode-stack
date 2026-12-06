"""Bounded custom DRAFT generation from current original canonical episodes.

This driver has no nominee, validator, registry publish, activation or execution
capability. It uses the same qualified custom parser/contract and one durable
job for generation plus at most one schema repair. Raw model answers are never
persisted; invalid/private proposals retain only an error type in the receipt.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time

ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT))
from engmem import config as C
from engmem.admission import evaluate
from engmem.coordinator import configured_epoch,configured_owner_reader
from engmem.job_budget import JobLedger,JobStopped,payload_hash
from engmem.skills.packet import freeze
from engmem.skills.transport import JobTransport
from engmem.store import Store,jdump,digest

def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def save(path,value):
    with open(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as out:
        json.dump(value,out,ensure_ascii=False,indent=2);out.flush();os.fsync(out.fileno())

def generate(config,episode_ids,output,required_mode='PRODUCTION'):
    os.umask(0o077);cfg=C.load(config);epoch=configured_epoch(cfg)
    if not epoch or epoch['mode']!=required_mode:raise ValueError('explicit_trusted_epoch_mode_required')
    out=Path(output).absolute();state=Path(cfg['state_dir']).absolute()
    if out.parent.resolve()!=out.parent or out.exists() or not out.is_relative_to(state/'sop-drafts'):
        raise ValueError('fresh_owned_draft_output_required')
    store=Store(state/'store.db',readonly=True);store.bind_trusted_epoch(epoch,verify_only=True)
    reader=configured_owner_reader(cfg);packet=freeze(store,episode_ids,required_mode=required_mode)
    contract=ROOT/'production/attempt4/procedural/extractor-contract.txt'
    runner=ROOT/'production/attempt4/procedural/custom_runner.py'
    pins={'contract_sha256':sha(contract),'runner_sha256':sha(runner),'driver_sha256':sha(__file__)}
    request_hash=payload_hash({'packet':packet,**pins});job_id='custom-draft:'+request_hash
    def fence():
        if sha(contract)!=pins['contract_sha256'] or sha(runner)!=pins['runner_sha256']:
            raise ValueError('qualified_extractor_changed')
        if freeze(store,episode_ids,required_mode=required_mode)!=packet:raise ValueError('canonical_packet_changed')
        for ep in packet['episodes']:
            proof=evaluate(reader.snapshot(ep['session_id']),store.admission(ep['session_id']),packet['scope'],trusted_epoch=epoch)
            if not proof['allowed']:raise ValueError('original_source_not_CURRENT')
    fence();out.mkdir(mode=0o700,parents=True)
    g=cfg['llm_gate'];jobs=JobLedger(g['job_ledger_path'],allowed_root=g['job_ledger_root'])
    limits={'max_rounds':1,'max_calls':2,'max_prompt_tokens':32768,'max_completion_tokens':6400,'deadline':time.time()+600}
    # A deterministic existing job is never reopened, extended or refunded.
    jobs.create(job_id,'procedural:'+epoch['epoch_id'],'custom_draft',limits,request_hash,scope_hash=digest(packet['scope']))
    rid=jobs.reserve_round(job_id,'generation-and-schema-repair',request_hash)['round_id']
    lease=jobs.start_round(job_id,rid,'custom-production-driver',lease_seconds=120)
    transport=JobTransport(jobs,job_id,rid,lease,'http://'+g['listen_host']+':'+str(g['listen_port'])+'/v1',
                           C.secret(cfg,g['token_file']),timeout=240)
    stop=threading.Event();heartbeat=threading.Thread(target=transport.heartbeat,args=(stop,),daemon=True);heartbeat.start()
    report={'schema':'engineering-memory-custom-draft/1','status':'IN_PROGRESS','trust_epoch_id':epoch['epoch_id'],
        'scope':packet['scope'],'packet_sha256':payload_hash(packet),'job_id':job_id,**pins,
        'execution_authority':False,'registry_publish_calls':0,'lifecycle':'DRAFT_ONLY','errors':[],
        'model':g['model'],'endpoint_kind':'private_OpenAI_compatible_durable_job_gate',
        'parameters':{'max_tokens':3200,'temperature':0,'stream':False,'enable_thinking':False,
                      'response_format':'json_object'},'requests':[]}
    spec=importlib.util.spec_from_file_location('qualified_custom_runner',runner)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    messages=[{'role':'system','content':contract.read_text()+'\nReturn only the JSON object. No lifecycle fields.'},
              {'role':'user','content':jdump(packet)}]
    try:
        for attempt in range(2):
            fence()
            began=time.monotonic()
            answer=transport.complete({'model':g['model'],'messages':messages,'max_tokens':3200,'temperature':0,
                'stream':False,'chat_template_kwargs':{'enable_thinking':False},'response_format':{'type':'json_object'}})
            usage=answer.get('usage') or {}
            report['requests'].append({'attempt':attempt+1,'latency_ms':round((time.monotonic()-began)*1000,2),
                'usage':{key:value for key,value in usage.items() if key in ('prompt_tokens','completion_tokens','total_tokens')
                         and isinstance(value,int) and not isinstance(value,bool)},
                'finish_reason':answer['choices'][0].get('finish_reason')})
            fence();text=answer['choices'][0]['message']['content']
            try:
                sop=module.validate(module.parse(text),packet,'custom')
            except (ValueError,KeyError,TypeError) as error:
                report['errors'].append({'attempt':attempt+1,'type':type(error).__name__})
                if attempt==1:break
                messages.extend([{'role':'assistant','content':text},{'role':'user','content':
                    'Correct only schema and provenance against the immutable packet. Follow every contract field; '
                    'environment must contain only database_type, scope and transaction. Return complete JSON.'}])
                continue
            save(out/'proposal.json',{'sop':sop,'sop_hash':digest(sop),'lifecycle':'DRAFT_ONLY'})
            report.update(status='PASS_CANONICAL_CUSTOM_DRAFT',sop_hash=digest(sop));break
        if report['status']=='IN_PROGRESS':report['status']='NO_VALID_DRAFT'
        jobs.finish_round(job_id,rid,lease);jobs.complete(job_id)
    except BaseException as error:
        report.update(status='FAIL_DRAFT_JOB',error_type=type(error).__name__)
        if jobs.get(job_id)['status']=='ACTIVE':jobs.fail(job_id,'bounded_custom_draft_failed')
        raise
    finally:
        stop.set();heartbeat.join(2);store.close()
        job=jobs.get(job_id);report.update(job_status=job['status'],model_calls=job['calls'],
            charged_prompt_tokens=job['prompt_charged'],charged_completion_tokens=job['completion_charged'])
        save(out/'result.json',report)
    return report

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--config',required=True);p.add_argument('--episode-id',action='append',required=True)
    p.add_argument('--output',required=True);p.add_argument('--mode',choices=('PRODUCTION','QUALIFICATION'),default='PRODUCTION')
    p.add_argument('--allow-model-calls',required=True,action='store_true');a=p.parse_args()
    result=generate(a.config,a.episode_id,a.output,a.mode)
    print(json.dumps({'status':result['status'],'model_calls':result['model_calls'],'execution_authority':False}))
    raise SystemExit(0 if result['status']=='PASS_CANONICAL_CUSTOM_DRAFT' else 1)
