"""Actual native source/holdout -> lifecycle -> pinned Tencent SDK readback."""
import argparse,importlib.util,json,os,secrets,shutil,sqlite3,subprocess,sys,time,uuid
from pathlib import Path
BASE=Path(__file__).resolve().parent;ROOT=BASE.parents[2];sys.path.insert(0,str(ROOT))
from engmem import config as C
from engmem.coordinator import configured_owner_reader,configured_epoch,owner_admission
from engmem.skills.ledger import SkillLedger,Policy
from engmem.skills.registry import TencentRegistry,HTTPTransport,SkillProvider
from engmem.store import Store,digest
spec=importlib.util.spec_from_file_location('registry_relay',ROOT/'production/tools/registry_relay.py');relay_module=importlib.util.module_from_spec(spec);spec.loader.exec_module(relay_module)
IMAGE='sha256:b59a4a680f859d6a8f6d469ba8014b03a4489e137c0d15afc0d97210123e6b30'
def command(args,timeout=20):return subprocess.check_output(args,stderr=subprocess.PIPE,text=True,timeout=timeout).strip()
def inspect(cid):return json.loads(command(['docker','inspect',cid]))[0]
def private(p,v):
    with open(os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:json.dump(v,f,indent=2)
def save(p,v):p.write_text(json.dumps(v,ensure_ascii=False,indent=2)+'\n')

def run(config,winner,holdouts,output):
    os.umask(0o077);cfg=C.load(config);sop=json.loads(Path(winner).read_text())['sop'];holds=json.loads(Path(holdouts).read_text())
    out=Path(output).resolve();out.relative_to(BASE)
    if out.exists():raise ValueError('fresh_registry_run_required')
    out.mkdir(mode=0o700);pr=out/'private';pr.mkdir(mode=0o700);runtime=out/'runtime';runtime.mkdir()
    for name in ('registry_server.ts','package.json'):shutil.copyfile(BASE/name,runtime/name)
    recipe=json.loads((BASE/'validator-recipe.json').read_text());policy=Policy(min_holdout_successes=2,
        validator_recipes={x['validator_id']:{'command_sha256':x['command_sha256'],'validator_sha256':recipe['validator_sha256']} for x in recipe['commands']})
    store=Store(Path(cfg['state_dir'])/'store.db');ledger=SkillLedger(pr/'sop.db',store,policy=policy)
    epoch=configured_epoch(cfg);reader=configured_owner_reader(cfg)
    for sid in {store.episode(eid)['session_id'] for eid in sop['source_episode_ids']+holds['holdout_episode_ids']}:
        info=next((x for x in json.loads((ROOT/'production/attempt4/owner/evidence/gold-ready.json').read_text()).get('sessions',[]) if x['session_id']==sid),None)
        directory=info['directory'] if info else json.loads((ROOT/'production/attempt4/owner/evidence/gold-ready.json').read_text())['project_partitions']['train']
        proof=owner_admission(reader,store,sid,sop['scope'],epoch)
        if not proof['allowed']:raise ValueError('actual_source_not_CURRENT')
    sid,version=sop['skill_id'],sop['version'];ledger.draft(sop);ledger.nominate(sid,version)
    receipts=[x['tool_result_evidence_id'] for x in holds['results']]
    ledger.validate(sid,version,receipts,holdout_episode_ids=holds['holdout_episode_ids'])
    rid=uuid.uuid4().hex[:12];network='engmem-attempt4-real-registry-'+rid;name=network;data=pr/'registry';data.mkdir(mode=0o700)
    token=secrets.token_urlsafe(40);keyfile=pr/'registry.token';keyfile.write_text(token);os.chmod(keyfile,0o600)
    regcfg={'instance_id':name,'service_id':'service-'+rid,'trust_epoch_id':epoch['epoch_id'],'scope':sop['scope'],
            'identity':{'team_id':'team-'+rid,'agent_id':'agent-'+rid,'user_id':'user-'+rid}}
    cf=pr/'registry-config.json';private(cf,regcfg);report={'status':'IN_PROGRESS','source_fixture_only':False,'model_calls':0,'execution_authority':False,
        'trust_epoch_id':epoch['epoch_id'],'sop_hash':digest(sop),'holdout_receipts':receipts,'holdout_episode_ids':holds['holdout_episode_ids']}
    cid=None;relay=None
    try:
        command(['docker','network','create','--internal','--label','owner=engmem-attempt4-real-registry',network])
        cid=command(['docker','run','-d','--name',name,'--label','owner=engmem-attempt4-real-registry','--network',network,
            '--read-only','--cap-drop','ALL','--security-opt','no-new-privileges','--cpus','1','--memory','512m','--pids-limit','128',
            '--user',str(os.getuid())+':'+str(os.getgid()),'--tmpfs','/tmp:rw,nosuid,nodev,size=64m','-v',str(runtime)+':/scripts:ro',
            '-v',str(data)+':/registry:rw','-v',str(cf)+':/run/registry-config.json:ro','-v',str(keyfile)+':/run/registry.token:ro',
            '--workdir','/app','--entrypoint','node',IMAGE,'--import','tsx','/scripts/registry_server.ts'])
        obs=inspect(cid);assert obs['Image']==IMAGE
        identity={'container_id':cid,'image_id':IMAGE,'network':network,'target_ip':obs['NetworkSettings']['Networks'][network]['IPAddress']}
        relay=relay_module.RegistryRelay(identity)
        registry=TencentRegistry(instance_id=name,service_id=regcfg['service_id'],bindings=[{'scope':sop['scope'],**regcfg['identity']}],
            transport=HTTPTransport('http://127.0.0.1:'+str(relay.port),token,regcfg['service_id'],timeout=2))
        # Confirm this newly owned server accepts connections before the single
        # mutating publish. A refused startup connection is not a publish retry.
        import socket
        deadline=time.monotonic()+20
        while True:
            if not inspect(cid)['State']['Running']:raise RuntimeError('candidate_registry_exited')
            try:
                with socket.create_connection((identity['target_ip'],8421),timeout=.2):break
            except OSError:
                if time.monotonic()>deadline:raise TimeoutError('candidate_registry_startup_deadline')
                time.sleep(.1)
        binding=registry.publish(sop);ledger.bind_registry(sid,version,binding);ledger.activate(sid,version)
        provider=SkillProvider({'sop':{'enabled':True,'deadline_seconds':3}},store,ledger=ledger,registry=registry)
        found=provider.search(sop['scope'],'SQLite migration rollback schema verify')
        assert len(found)==1 and found[0][0]['status']=='ACTIVE' and found[0][0]['execution_authority'] is False
        assert set(receipts)<=set(found[0][0]['validation_receipts'])
        report.update(status='REGISTRY_READBACK_PASS_BRIDGE_ADAPTER_PENDING',binding=binding,
            lifecycle=ledger.summary(),retrieved_item=found[0][0],retrieval_source_ids=[s['evidence_id'] for s in found[0][1]],
            registry_runtime={'container_id':cid,'image':obs['Image'],'network_id':obs['NetworkSettings']['Networks'][network]['NetworkID'],
                'private_only':True,'runtime_mount_files':sorted(p.name for p in runtime.iterdir())})
        sop_config={'ledger_path':str(pr/'sop.db'),'validation_policy':{'min_holdout_successes':2,'validator_recipes':policy.validator_recipes},
            'tencent':{'url':'http://127.0.0.1:'+str(relay.port),'instance_id':name,'service_id':regcfg['service_id'],'token_file':str(keyfile),
                'data_root':str(data),'bindings':[{'scope':sop['scope'],**regcfg['identity']}]}}
        private(pr/'memory-sop-config.json',sop_config)
        from qualify_sop_adapter import qualify
        import copy
        live=copy.deepcopy(cfg);live['sop']={**sop_config,'enabled':True}
        training=store.episode(sorted(sop['source_episode_ids'])[0])
        source=store.get(training['closing_ref'])
        directory=next(x['directory'] for x in json.loads((ROOT/'production/attempt4/owner/evidence/gold-ready.json').read_text())['sessions']
                       if x['session_id']==source['canonical_session_id'])
        positive=qualify(live,source['canonical_session_id'],directory,sid,pr/'adapter-positive',expect_active=True)
        report['bridge_adapter_positive']={k:positive[k] for k in ('status','kind','model_calls','native_host_hook','adapter_sha256')}
        report['bridge_adapter_positive']['receipt']=str(pr/'adapter-positive/result.json')
        report['status']='PASS_REAL_CANONICAL_NATIVE_HOLDOUT_TENCENT_ACTIVE_READBACK'
        # Close only the candidate server after a real readback. Backup/restore
        # service reopening is performed from this exact durable data later.
    except BaseException as exc:
        report.update(status='FAIL_REAL_CANONICAL_NATIVE_HOLDOUT_REGISTRY_OR_ADAPTER',error_type=type(exc).__name__,error=str(exc)[:200])
        raise
    finally:
        if relay:relay.close()
        if cid:
            obs=inspect(cid)
            if obs['Image']!=IMAGE or obs['Config']['Labels'].get('owner')!='engmem-attempt4-real-registry':raise RuntimeError('candidate_identity_changed')
            command(['docker','stop','-t','3',cid]);report['candidate_stopped']=not inspect(cid)['State']['Running']
        ledger.close();store.close();save(out/'result.json',report)
        print(json.dumps({'status':report['status'],'receipt':str(out/'result.json'),'model_calls':0}))

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--config',required=True);p.add_argument('--winner',required=True);p.add_argument('--holdouts',required=True);p.add_argument('--output',required=True);p.add_argument('--root-go',required=True,action='store_true');a=p.parse_args();run(a.config,a.winner,a.holdouts,a.output)
