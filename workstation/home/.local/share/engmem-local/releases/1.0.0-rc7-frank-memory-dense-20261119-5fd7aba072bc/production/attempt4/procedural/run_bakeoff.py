#!/usr/bin/env python3
"""Explicit-root-GO three SDK bakeoff; same fresh packet and fixed job limits.

Only implementation/library pins are reused. Each SDK gets its own new writable
directory, a read-only shared packet, and a private fixed-job proxy credential.
No production source/config/DB/provider or existing engine workspace is mounted.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import time
import uuid

BASE=Path(__file__).resolve().parent;ROOT=BASE.parents[2]
sys.path.insert(0,str(ROOT))
from engmem import config as C
from engmem.admission import evaluate
from engmem.coordinator import configured_epoch,configured_owner_reader
from engmem.job_budget import JobLedger,JobLimits,JobStopped,payload_hash
from engmem.skills.packet import freeze
from engmem.skills.transport import JobProxy,JobTransport
from engmem.store import Store,digest,jdump

IMAGE='sha256:b59a4a680f859d6a8f6d469ba8014b03a4489e137c0d15afc0d97210123e6b30'
VENV=ROOT/'production/attempt2/procedural/.venv'
SCRIPTROOT='/project/production/attempt4/procedural'

def command(args,timeout=20):
    r=subprocess.run(args,capture_output=True,text=True,timeout=timeout)
    if r.returncode:raise RuntimeError('candidate command failed: '+r.stderr[-600:])
    return r.stdout.strip()

def run_process(args,log,deadline):
    env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8','PYTHONDONTWRITEBYTECODE':'1','OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1'}
    with log.open('w') as out:
        process=subprocess.Popen(args,stdout=out,stderr=subprocess.STDOUT,env=env,start_new_session=True)
        try:return process.wait(timeout=max(.1,deadline-time.time()))
        except subprocess.TimeoutExpired:
            os.killpg(process.pid,signal.SIGTERM)
            try:process.wait(timeout=3)
            except subprocess.TimeoutExpired:os.killpg(process.pid,signal.SIGKILL);process.wait(timeout=3)
            raise TimeoutError('owned_sdk_deadline_exhausted') from None

def bwrap(engine,work,key,proxy_url,mode):
    args=['bwrap','--die-with-parent','--new-session','--unshare-pid','--unshare-uts','--unshare-ipc',
          '--ro-bind','/usr','/usr','--ro-bind','/lib','/lib','--ro-bind','/lib64','/lib64',
          '--proc','/proc','--dev','/dev','--tmpfs','/tmp','--ro-bind',str(VENV),'/venv',
          '--ro-bind',str(ROOT/'engmem'),'/project/engmem',
          '--ro-bind',str(BASE/(engine+'_runner.py')),SCRIPTROOT+'/'+engine+'_runner.py',
          '--ro-bind',str(BASE/'extractor-contract.txt'),SCRIPTROOT+'/extractor-contract.txt',
          '--bind',str(work),'/candidate','--ro-bind',str(work/'shared-episodes.json'),'/candidate/shared-episodes.json',
          '--ro-bind',str(key),'/run/gate.token','--setenv','HOME','/tmp','--setenv','PATH','/usr/bin:/bin',
          '--setenv','PYTHONPATH','/project','--setenv','PYTHONDONTWRITEBYTECODE','1',
          '--setenv','OPENBLAS_NUM_THREADS','1','--setenv','OMP_NUM_THREADS','1','--setenv','DO_NOT_TRACK','1',
          '--chdir','/candidate','/venv/bin/python',SCRIPTROOT+'/'+engine+'_runner.py']
    if engine=='reme':args.extend([mode,'/candidate'])
    else:args.append('/candidate')
    args.extend(['--gate-url',proxy_url,'--key-file','/run/gate.token'])
    return args

class FencedTransport(JobTransport):
    def __init__(self,*args,check,**kwargs):super().__init__(*args,**kwargs);self.check=check
    def complete(self,payload):
        try:self.check()
        except Exception:
            self.ledger.fail(self.job_id,'frozen_source_not_CURRENT_before_call');raise
        answer=super().complete(payload)
        try:self.check()
        except Exception:
            self.ledger.fail(self.job_id,'frozen_source_not_CURRENT_after_call');raise
        return answer

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config',required=True);p.add_argument('--episode-id',action='append',required=True)
    p.add_argument('--run-dir',required=True);p.add_argument('--root-go',action='store_true')
    p.add_argument('--preflight-only',action='store_true')
    p.add_argument('--bank-id',required=True)
    p.add_argument('--engine',action='append',choices=('tencent','reme','custom'))
    p.add_argument('--gate-key-file',help='actual shared candidate gate key; read in memory only')
    a=p.parse_args()
    if not a.root_go and not a.preflight_only:raise ValueError('root_GO_required_for_real_model_bakeoff')
    if not Path(a.config).is_file():raise ValueError('explicit_candidate_config_required')
    cfg=C.load(a.config);state=Path(cfg['state_dir']).resolve();state.relative_to(ROOT/'production/attempt4')
    run=Path(a.run_dir).absolute();run.relative_to(BASE/'runs')
    if run.resolve()!=run or run.exists():raise ValueError('new_owned_bakeoff_directory_required')
    run.mkdir(parents=True,mode=0o700);private=run/'private';private.mkdir(mode=0o700)
    canonical=Store(state/'store.db',readonly=True);epoch=configured_epoch(cfg)
    if canonical.trusted_epoch()!=epoch:raise ValueError('candidate_epoch_not_bound_to_canonical_store')
    reader=configured_owner_reader(cfg);packet=freeze(canonical,a.episode_id)
    logical_hash=payload_hash(packet);raw=jdump(packet)+'\n';packet_file=run/'shared-episodes.json';packet_file.write_text(raw)
    def check():
        if payload_hash(freeze(canonical,a.episode_id))!=logical_hash:raise ValueError('frozen_packet_changed')
        for ep in packet['episodes']:
            admission=evaluate(reader.snapshot(ep['session_id']),canonical.admission(ep['session_id']),packet['scope'],trusted_epoch=epoch)
            if admission.get('allowed') is not True:raise ValueError('native_source_'+admission['state'])
    check()
    gate=cfg['llm_gate'];jobs=None;gate_key=None
    if not a.preflight_only:
        if not a.gate_key_file:raise ValueError('explicit_shared_gate_key_file_required')
        keypath=Path(a.gate_key_file).resolve();keypath.relative_to(ROOT/'production/attempt4')
        if keypath.stat().st_mode&0o077:raise ValueError('private_gate_key_permissions_required')
        gate_key=keypath.read_text().strip()
        jobs=JobLedger(gate['job_ledger_path'],allowed_root=gate['job_ledger_root'])
    gate_url='http://'+gate['listen_host']+':'+str(gate['listen_port'])+'/v1'
    name='engmem-attempt4-bakeoff-'+uuid.uuid4().hex[:12];containers=[];results=[];network=None
    report={'status':'IN_PROGRESS','scope':packet['scope'],'trust_epoch_id':packet['trust_epoch_id'],
            'packet_sha256':hashlib.sha256(raw.encode()).hexdigest(),'episode_ids':a.episode_id,
            'common_limits':{'max_rounds':1,'max_calls':3,'max_prompt_tokens':32768,'max_completion_tokens':9600,'deadline_seconds':600},
            'common_wire_parameters':'gate temperature0/nonthinking, max_tokens<=3200; preserve original SDK tools/JSON mode',
            'mode':'NO_MODEL_PREFLIGHT' if a.preflight_only else 'REAL_LOCAL_QWEN_EXTRACTION','engines':results,
            'holdout':'NOT_TESTED; post-extraction native sessions required','production_mutation':'NONE'}
    try:
        command(['docker','network','create','--internal','--label','owner=engmem-attempt4-bakeoff',name]);network=name
        net=json.loads(command(['docker','network','inspect',network]))[0]
        if net['Internal'] is not True:raise ValueError('candidate_network_not_internal')
        host=net['IPAM']['Config'][0]['Gateway'];report['network']={'id':net['Id'],'internal':True,'gateway':host}
        module_spec=importlib.util.spec_from_file_location('bakeoff_proposal_validation',BASE/'custom_runner.py')
        parser=importlib.util.module_from_spec(module_spec);module_spec.loader.exec_module(parser)
        for engine in a.engine or ('tencent','reme','custom'):
            check();work=run/(engine+'-sandbox');work.mkdir(mode=0o700);(work/'shared-episodes.json').write_text(raw)
            keyfile=private/(engine+'.token');proxy_key=secrets.token_urlsafe(40);keyfile.write_text(proxy_key);os.chmod(keyfile,0o600)
            item={'extractor':engine,'status':'IN_PROGRESS','packet_sha256':report['packet_sha256'],'model_calls':0};results.append(item)
            proxy=None;job_id=None;container=None;deadline=time.time()+600
            try:
                if a.preflight_only:
                    if engine=='custom':item['status']='PREFLIGHT_NO_NETWORK_CLIENT';continue
                    proxy_url='http://'+host+':1/v1'
                else:
                    runner=BASE/(engine+'_runner.ts' if engine=='tencent' else engine+'_runner.py')
                    bound={'packet':packet,'extractor':engine,'contract_sha256':hashlib.sha256((BASE/'extractor-contract.txt').read_bytes()).hexdigest(),
                           'runner_sha256':hashlib.sha256(runner.read_bytes()).hexdigest()}
                    job_id='sop-'+engine+'-'+payload_hash(bound)[:40]
                    try:prior=jobs.get(job_id)
                    except ValueError:prior=None
                    if prior:raise ValueError('existing_fixed_logical_job_cannot_be_reset_or_replayed')
                    jobs.create(job_id,a.bank_id,'sop.extract',JobLimits(1,3,32768,9600,deadline),payload_hash(bound),scope_hash=digest(packet['scope']))
                    round_record=jobs.reserve_round(job_id,'extractor',payload_hash(bound));rid=round_record['round_id']
                    fence=jobs.start_round(job_id,rid,'attempt4-'+engine+'-'+uuid.uuid4().hex)
                    transport=FencedTransport(jobs,job_id,rid,fence,gate_url,gate_key,check=check,timeout=240)
                    proxy=JobProxy(transport,host,proxy_key).start();proxy_url='http://'+host+':'+str(proxy.port)+'/v1';item['job_id']=job_id
                mode='preflight' if a.preflight_only else 'extract'
                if engine=='tencent':
                    container_name=name+'-tencent'
                    container=command(['docker','create','--name',container_name,'--label','owner=engmem-attempt4-bakeoff','--network',network,
                        '--read-only','--cap-drop','ALL','--security-opt','no-new-privileges','--cpus','1','--memory','512m','--pids-limit','128',
                        '--user',str(os.getuid())+':'+str(os.getgid()),'--tmpfs','/tmp:rw,nosuid,nodev,size=64m',
                        '-v',str(work)+':/candidate:rw','-v',str(work/'shared-episodes.json')+':/candidate/shared-episodes.json:ro',
                        '-v',str(BASE/'tencent_runner.ts')+':/scripts/tencent_runner.ts:ro','-v',str(BASE/'extractor-contract.txt')+':/scripts/extractor-contract.txt:ro',
                        '-v',str(BASE/'package.json')+':/scripts/package.json:ro','-v',str(keyfile)+':/run/gate.token:ro',
                        '-e','GATE_URL='+proxy_url,'--workdir','/app','--entrypoint','node',IMAGE,'--import','tsx','/scripts/tencent_runner.ts',mode])
                    containers.append(container);rc=run_process(['docker','start','-a',container],work/'process.log',deadline)
                    observed=json.loads(command(['docker','inspect',container]))[0]
                    item['container']={'id':observed['Id'],'image':observed['Image'],'exit_code':observed['State']['ExitCode'],'memory':observed['HostConfig']['Memory']}
                    if observed['Image']!=IMAGE:raise ValueError('Tencent_candidate_image_changed')
                else:rc=run_process(bwrap(engine,work,keyfile,proxy_url,mode),work/'process.log',deadline)
                check();item['process_exit_code']=rc
                result_path=work/engine/(mode+'-result.json' if engine!='custom' else 'extract-result.json')
                sdk=json.loads(result_path.read_text());item['sdk_status']=sdk['status']
                if not a.preflight_only:
                    candidates=[sdk] if engine=='custom' else sdk.get('assets',[])
                    proposals=[];errors=[]
                    for candidate in candidates:
                        try:
                            if engine=='custom' and sdk['status']!='EXTRACTED_DRAFT':
                                raise ValueError('custom_proposal_rejected:'+str(sdk.get('error_type'))+':'+str(sdk.get('error_message',''))[:200])
                            proposal=json.loads((work/'custom/proposal.json').read_text()) if engine=='custom' else parser.parse(candidate.get('content',candidate.get('text','')))
                            # Custom has already received host bookkeeping; strip only
                            # those fields before identical independent validation.
                            if engine=='custom':proposal={k:v for k,v in proposal.items() if k not in ('skill_id','version','scope','extractor')}
                            proposals.append(parser.validate(proposal,packet,engine))
                        except Exception as exc:errors.append({'type':type(exc).__name__,'reason':str(exc)[:300]})
                    item.update(status='VALID_DRAFT' if proposals else 'NO_VALID_PROPOSAL',schema_errors=errors,proposals=len(proposals))
                    for index,proposal in enumerate(proposals):(work/(f'validated-proposal-{index+1}.json')).write_text(json.dumps(proposal,ensure_ascii=False,indent=2)+'\n')
                    current=jobs.get(job_id)
                    if current['status']=='ACTIVE':
                        jobs.finish_round(job_id,rid,fence);jobs.complete(job_id)
                    item['job_status']=jobs.get(job_id)['status']
                else:item['status']=sdk['status']
            except Exception as exc:
                item.update(status='FAIL',error_type=type(exc).__name__,error=str(exc)[:500])
                if job_id and jobs.get(job_id)['status']=='ACTIVE':jobs.fail(job_id,'owned_extractor_failed')
            finally:
                if proxy:proxy.close()
                if job_id:
                    j=jobs.get(job_id);item.update(job_status=j['status'],model_calls=j['calls'],prompt_charged=j['prompt_charged'],completion_charged=j['completion_charged'],
                        calls=[{k:c.get(k) for k in ('status','request_hash','prompt_reserved','completion_reserved','actual_prompt','actual_completion','created','updated')} for c in j['call_records']])
                keyfile.unlink(missing_ok=True)
                (run/'bakeoff.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        report['status']='COMPLETED_EXTRACTOR_COMPARISON' if not a.preflight_only else 'COMPLETED_NO_MODEL_PREFLIGHT'
    finally:
        for container in containers:
            observed=json.loads(command(['docker','inspect',container]))[0]
            if observed['Image']!=IMAGE or observed['Config']['Labels'].get('owner')!='engmem-attempt4-bakeoff':raise ValueError('owned_container_identity_changed_before_cleanup')
            command(['docker','stop','-t','3',container]);command(['docker','rm',container])
        if network:command(['docker','network','rm',network])
        canonical.close();report['model_calls']=sum(x['model_calls'] for x in results)
        (run/'bakeoff.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps({'status':report['status'],'model_calls':report['model_calls'],'run':str(run),'engines':[{k:i.get(k) for k in ('extractor','status','job_status','model_calls')} for i in results]}))

if __name__=='__main__':main()
