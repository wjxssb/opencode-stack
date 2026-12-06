"""Real fresh Tencent SDK container; source/lifecycle inputs explicitly fixtures.

This proves registry wrapper contracts, not post-T0 corpus/holdout qualification.
No existing container/database/namespace is reused and no model is contacted.
"""
import hashlib,http.client,http.server,json,os,secrets,shutil,sqlite3,subprocess,sys,threading,time,uuid
from pathlib import Path
from datetime import datetime,timezone
BASE=Path(__file__).resolve().parent;ROOT=BASE.parents[2]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'tests'))
from test_skills import SkillContracts,SCOPE,EPOCH
from engmem.skills.registry import TencentRegistry,HTTPTransport,SkillProvider,bundle,RegistryError
from engmem.skills.ledger import GateError
from engmem.store import digest
IMAGE='sha256:b59a4a680f859d6a8f6d469ba8014b03a4489e137c0d15afc0d97210123e6b30'

def command(args,*,stdin=None,timeout=15):
    result=subprocess.run(args,input=stdin,capture_output=True,text=True,timeout=timeout)
    if result.returncode:raise RuntimeError('candidate command failed: '+result.stderr[-500:])
    return result.stdout.strip()

def identity(container):
    d=json.loads(command(['docker','inspect',container]))[0]
    return {'container_id':d['Id'],'image':d['Image'],'created':d['Created'],'running':d['State']['Running'],
            'pid':d['State']['Pid'],'labels':d['Config']['Labels'],'network_mode':d['HostConfig']['NetworkMode'],
            'read_only':d['HostConfig']['ReadonlyRootfs'],'cap_drop':d['HostConfig']['CapDrop'],'memory':d['HostConfig']['Memory'],
            'ports':d['NetworkSettings']['Ports'],'exit_code':d['State']['ExitCode'],
            'networks':{k:{'network_id':v['NetworkID'],'ip':v['IPAddress']} for k,v in d['NetworkSettings']['Networks'].items()}}

class CandidateRelay:
    """Bounded loopback relay to one observed private candidate IP and port."""
    def __init__(self,ip):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                conn=None
                try:
                    self.connection.settimeout(2)
                    if self.path not in ('/v3/skill/create','/v3/skill/get','/v3/skill/get-by-name','/v3/skill/files/read','/v3/skill/update','/v3/skill/delete','/v3/skill/export','/v3/skill/execute'):
                        self.send_error(404);return
                    size=int(self.headers.get('Content-Length','0'))
                    if size<1 or size>128000:
                        self.send_error(413);return
                    body=self.rfile.read(size)
                    if len(body)!=size:raise ValueError('incomplete request')
                    conn=http.client.HTTPConnection(ip,8421,timeout=2)
                    headers={k:self.headers[k] for k in ('Authorization','x-tdai-service-id','Content-Type') if k in self.headers}
                    conn.request('POST',self.path,body,headers)
                    response=conn.getresponse();data=response.read(192001)
                    if len(data)>192000:raise ValueError('response bound exceeded')
                    self.send_response(response.status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
                except (OSError,ValueError,http.client.HTTPException):
                    self.send_error(502)
                finally:
                    if conn:conn.close()
        self.server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.server.daemon_threads=True
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.port=self.server.server_address[1]
    def close(self):self.server.shutdown();self.server.server_close();self.thread.join(2)

def start(run,network,name,data,cfgfile,keyfile):
    data.mkdir(parents=True,exist_ok=True,mode=0o700)
    return command(['docker','run','-d','--name',name,'--label','owner=engineering-memory-attempt4-registry-component',
        '--network',network,'--read-only','--cap-drop','ALL','--security-opt','no-new-privileges','--cpus','1','--memory','512m','--pids-limit','128',
        '--user',str(os.getuid())+':'+str(os.getgid()),'--tmpfs','/tmp:rw,nosuid,nodev,size=64m',
        '-v',str(BASE)+':/scripts:ro','-v',str(data)+':/registry:rw','-v',str(cfgfile)+':/run/registry-config.json:ro',
        '-v',str(keyfile)+':/run/registry.token:ro','--workdir','/app','--entrypoint','node',IMAGE,'--import','tsx','/scripts/registry_server.ts'])

def registry(cfg,key,port):
    return TencentRegistry(instance_id=cfg['instance_id'],service_id=cfg['service_id'],bindings=[{'scope':cfg['scope'],**cfg['identity']}],
        transport=HTTPTransport('http://127.0.0.1:'+str(port),key,cfg['service_id'],timeout=2))

def raw(port,path,body,headers):
    c=http.client.HTTPConnection('127.0.0.1',port,timeout=2)
    try:
        c.request('POST',path,json.dumps(body),headers);r=c.getresponse();return r.status,json.loads(r.read())
    finally:c.close()

def stopped(container):
    observed=identity(container)
    if observed['labels'].get('owner')!='engineering-memory-attempt4-registry-component' or observed['image']!=IMAGE:
        raise RuntimeError('candidate identity changed before stop')
    command(['docker','stop','-t','3',container],timeout=8)
    return identity(container)

def main():
    runid=uuid.uuid4().hex[:12];run=BASE/'runs'/('registry-component-'+runid);private=run/'private';private.mkdir(parents=True,mode=0o700)
    cfg={'instance_id':'attempt4-registry-component-'+runid,'service_id':'attempt4-service-'+runid,
         'trust_epoch_id':EPOCH,'qualification_component_only':True,'scope':SCOPE.as_dict(),
         'identity':{'team_id':'component-team-'+runid,'agent_id':'component-agent-'+runid,'user_id':'component-user-'+runid}}
    cfgfile=private/'config.json';cfgfile.write_text(json.dumps(cfg));os.chmod(cfgfile,0o600)
    key=secrets.token_urlsafe(40);keyfile=private/'registry.token';keyfile.write_text(key);os.chmod(keyfile,0o600)
    network='engmem-attempt4-registry-component-'+runid;containers=[];relays=[];checks=[];f=SkillContracts('test_tombstone_and_episode_revision_invalidate_active');f.setUp()
    result={'status':'IN_PROGRESS','model_calls':0,'source_fixture_only':True,'post_t0_corpus_and_holdout':'NOT_TESTED',
            'execution_authority':False,'run_id':runid,'source_image':IMAGE,'source_commit':'8b86874a2daea49e3ff0fb53d699203146c5c77d',
            'instance_id':cfg['instance_id'],'service_id':cfg['service_id'],'checks':checks}
    try:
        assert command(['docker','image','inspect','--format','{{.Id}}',IMAGE])==IMAGE
        command(['docker','network','create','--internal','--label','owner=engineering-memory-attempt4-registry-component',network])
        net=json.loads(command(['docker','network','inspect',network]))[0];assert net['Internal'] is True
        result['network']={'id':net['Id'],'name':network,'internal':True}
        container=start(run,network,'engmem-attempt4-registry-component-'+runid,run/'data',cfgfile,keyfile);containers.append(container)
        observed=identity(container);candidate_ip=observed['networks'][network]['ip']
        if not candidate_ip:raise RuntimeError('candidate private IP unavailable')
        relay=CandidateRelay(candidate_ip);relays.append(relay);port=relay.port;r=registry(cfg,key,port);f.registry=r
        until=time.monotonic()+12
        while True:
            try:
                # Authenticated unknown name: readiness probes contain no corpus.
                status,answer=raw(port,'/v3/skill/get-by-name',{'skill_name':'unknown','scope_hash':digest(cfg['scope']),**cfg['identity'],
                    'trust_epoch_id':EPOCH,'expected_status':'active'},{'Authorization':'Bearer '+key,'x-tdai-service-id':cfg['service_id']})
                if status!=200 or answer.get('code')!=40401:raise OSError('candidate not ready')
                break
            except (OSError,ValueError):
                if not identity(container)['running']:raise RuntimeError('candidate exited during startup')
                if time.monotonic()>until:raise
                time.sleep(.15)
        result['candidate_identity']=identity(container)
        source_paths=['core/skill/skill-extractor.ts','core/skill/skill-core.ts','core/skill/skill-tools.ts','adapters/standalone/llm-runner.ts']
        source_program="const fs=require('fs'),crypto=require('crypto');console.log(JSON.stringify(Object.fromEntries("+json.dumps(source_paths)+".map(p=>[p,crypto.createHash('sha256').update(fs.readFileSync('/app/src/'+p)).digest('hex')]))))"
        result['loaded_source_files']=json.loads(command(['docker','exec',container,'node','-e',source_program]))
        # Fixtures exercise the genuine storage/facade; their holdout is not real.
        f.candidate();receipt=f.holdout();f.ledger.validate('sop_candidate',1,[receipt])
        binding=r.publish(f.sop);f.ledger.bind_registry('sop_candidate',1,binding);f.ledger.activate('sop_candidate',1)
        provider=SkillProvider({'sop':{'enabled':True,'deadline_seconds':3}},f.c,ledger=f.ledger,registry=r)
        assert len(provider.search(SCOPE,'candidate recovery 批次恢复'))==1
        checks.append({'case':'real_sdk_publish_readback_and_fixture_lifecycle','status':'PASS','lifecycle_evidence':'FIXTURE_ONLY'})
        # CURRENT admission remains mandatory when canonical source metadata exists.
        current={'state':'CURRENT','privacy_epoch':2,'scope':SCOPE.as_dict(),'trust_epoch_id':EPOCH}
        f.c.admission=lambda session:dict(current)
        assert len(provider.search(SCOPE,'candidate recovery 批次恢复'))==1
        for label,field,value in [('lagging','state','LAGGING'),('foreign_admission_epoch','trust_epoch_id','foreign'),('old_privacy','privacy_epoch',1)]:
            saved=current[field];current[field]=value
            assert provider.search(SCOPE,'candidate recovery 批次恢复')==[],label
            current[field]=saved
            checks.append({'case':'stored_'+label+'_denies_actual_sdk_lookup','status':'PASS','canonical_admission':'FIXTURE_ONLY'})
        # Same durable DB reopens only with a newly generated private credential.
        stopped(container);relay.close();relays.remove(relay)
        backup=run/'backup';backup.mkdir(mode=0o700)
        with sqlite3.connect(run/'data'/'skills.db') as source,sqlite3.connect(backup/'skills.db') as dest:source.backup(dest)
        shutil.copytree(run/'data'/'resources',backup/'resources')
        backup_hashes={str(p.relative_to(backup)):hashlib.sha256(p.read_bytes()).hexdigest() for p in backup.rglob('*') if p.is_file()}
        result['backup']={'method':'quiescent_SQLite_backup_plus_resources','files':backup_hashes,'source_fixture_only':True}
        oldkey=key;key=secrets.token_urlsafe(40);keyfile=private/'registry-restarted.token';keyfile.write_text(key);os.chmod(keyfile,0o600)
        container=start(run,network,'engmem-attempt4-registry-restarted-'+runid,run/'data',cfgfile,keyfile);containers.append(container)
        relay=CandidateRelay(identity(container)['networks'][network]['ip']);relays.append(relay);port=relay.port
        time.sleep(.5);r=registry(cfg,key,port);provider.registry=r;r.verify(f.sop,binding)
        assert len(provider.search(SCOPE,'candidate recovery 批次恢复'))==1
        status,_=raw(port,'/v3/skill/get',{}, {'Authorization':'Bearer '+oldkey,'x-tdai-service-id':cfg['service_id']});assert status==403
        checks.append({'case':'real_sdk_durable_restart_new_credential_old_credential_rejected','status':'PASS'})
        result['restart_identity']=identity(container)
        stopped(container);relay.close();relays.remove(relay)
        restore=run/'restored';shutil.copytree(backup,restore)
        assert backup_hashes=={str(p.relative_to(restore)):hashlib.sha256(p.read_bytes()).hexdigest() for p in restore.rglob('*') if p.is_file()}
        key=secrets.token_urlsafe(40);keyfile=private/'registry-restored.token';keyfile.write_text(key);os.chmod(keyfile,0o600)
        container=start(run,network,'engmem-attempt4-registry-restored-'+runid,restore,cfgfile,keyfile);containers.append(container)
        relay=CandidateRelay(identity(container)['networks'][network]['ip']);relays.append(relay);port=relay.port
        time.sleep(.5);r=registry(cfg,key,port);provider.registry=r;r.verify(f.sop,binding)
        assert len(provider.search(SCOPE,'candidate recovery 批次恢复'))==1
        checks.append({'case':'real_sdk_SQLite_backup_resources_restore_exact_binding','status':'PASS'})
        result['restore_identity']=identity(container)
        headers={'Authorization':'Bearer '+key,'x-tdai-service-id':cfg['service_id']}
        valid={**cfg['identity'],'scope_hash':digest(cfg['scope']),'trust_epoch_id':EPOCH,'expected_version':binding['registry_version'],'expected_status':'active','skill_id':binding['registry_skill_id']}
        negatives=[('anonymous',{},valid),('identityless',headers,{'skill_id':binding['registry_skill_id']}),
            ('foreign_owner',headers,{**valid,'agent_id':'foreign'}),('foreign_scope',headers,{**valid,'scope_hash':'a'*64}),
            ('foreign_epoch',headers,{**valid,'trust_epoch_id':'legacy'}),('missing_version',headers,{k:v for k,v in valid.items() if k!='expected_version'}),
            ('wrong_version',headers,{**valid,'expected_version':99}),('missing_status',headers,{k:v for k,v in valid.items() if k!='expected_status'}),
            ('wrong_status',headers,{**valid,'expected_status':'archived'}),('missing_service',{'Authorization':'Bearer '+key},valid)]
        for label,hs,body in negatives:
            status,answer=raw(port,'/v3/skill/get',body,hs);assert status in (403,409) and answer.get('data') is None,(label,status)
            checks.append({'case':label,'status':'PASS','http_status':status,'asset_returned':False})
        for path in ['/v3/skill/update','/v3/skill/delete','/v3/skill/export','/v3/skill/execute']:
            status,answer=raw(port,path,valid,headers);assert status==404 and answer.get('data') is None
            checks.append({'case':'unexposed_'+path.split('/')[-1],'status':'PASS'})
        # No persistent lookup may outlive training/closure/holdout invalidation.
        f.c.dead.add(receipt);assert provider.search(SCOPE,'candidate recovery 批次恢复')==[]
        assert f.ledger.invalidate_deleted_sources()['quarantined']==1
        f.c.dead.clear();assert provider.search(SCOPE,'candidate recovery 批次恢复')==[]
        checks.append({'case':'holdout_tombstone_persistent_quarantine','status':'PASS','canonical_evidence':'FIXTURE_ONLY'})
        # Change the genuine backend head with exact current identity; old binding must fail.
        _,md=bundle(f.sop)
        mutation={'action':'append_version','skill_id':binding['registry_skill_id'],'expected_version':binding['registry_version'],'expected_content_sha256':hashlib.sha256(md.encode()).hexdigest()}
        m=json.loads(command(['docker','exec','-i',container,'node','--import','tsx','/scripts/registry_mutation.ts'],stdin=json.dumps(mutation),timeout=12))
        assert m['version']==2
        try:r.verify(f.sop,binding)
        except (RegistryError,GateError):pass
        else:raise AssertionError('stale registry version returned')
        checks.append({'case':'actual_sdk_version_change_invalidates_binding','status':'PASS','backend_version':2})
        current_content=md+'\nQualification adversary version change.\n'
        mutation={'action':'archive_status','skill_id':binding['registry_skill_id'],'expected_version':2,'expected_content_sha256':hashlib.sha256(current_content.encode()).hexdigest()}
        archived=json.loads(command(['docker','exec','-i',container,'node','--import','tsx','/scripts/registry_mutation.ts'],stdin=json.dumps(mutation),timeout=12));assert archived['status']=='archived'
        status,answer=raw(port,'/v3/skill/get',{**valid,'expected_version':2},headers)
        assert status in (200,403,409) and answer.get('data') is None and answer.get('code')!=0,(status,answer.get('code'))
        checks.append({'case':'actual_backend_archived_head_status_denies_asset','status':'PASS','native_status':'archived','http_status':status,'response_code':answer.get('code'),'mutation_authority':'isolated_qualification_adversary_only'})
        mutation={'action':'restore_qualification_status','skill_id':binding['registry_skill_id'],'expected_version':2,'expected_content_sha256':hashlib.sha256(current_content.encode()).hexdigest()}
        restored=json.loads(command(['docker','exec','-i',container,'node','--import','tsx','/scripts/registry_mutation.ts'],stdin=json.dumps(mutation),timeout=12));assert restored['status']=='active'
        mutation={'action':'delete','skill_id':binding['registry_skill_id'],'expected_version':2,'expected_content_sha256':hashlib.sha256(current_content.encode()).hexdigest()}
        deleted=json.loads(command(['docker','exec','-i',container,'node','--import','tsx','/scripts/registry_mutation.ts'],stdin=json.dumps(mutation),timeout=12));assert deleted['deleted']
        try:r.verify(f.sop,binding)
        except (RegistryError,GateError):pass
        else:raise AssertionError('deleted registry artifact returned')
        checks.append({'case':'actual_sdk_delete_invalidates_binding','status':'PASS'})
        with sqlite3.connect(restore/'skills.db') as sql:
            counts={}
            for (table,) in sql.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
                quoted='"'+table.replace('"','""')+'"'
                if 'skill_id' in [row[1] for row in sql.execute('PRAGMA table_info('+quoted+')')]:
                    counts[table]=sql.execute('SELECT COUNT(*) FROM '+quoted+' WHERE skill_id=?',(binding['registry_skill_id'],)).fetchone()[0]
        result['native_delete_storage_observation']={'skill_rows_per_table':counts,'remaining_resource_files':len([p for p in (restore/'resources').rglob('*') if p.is_file()]),
            'api_result':deleted,'asset_readback':'DENIED'}
        result['status']='PASS_REAL_SDK_WRAPPER_CONTRACTS'
        result['not_claimed']=['Real post-T0 SOP quality','Real independent holdout','Production namespace activation','Production ACTIVE evidence']
    except Exception as exc:
        result.update(status='FAIL',error_type=type(exc).__name__,error=str(exc)[:700]);
        if containers:
            logs=subprocess.run(['docker','logs','--tail','30',containers[-1]],capture_output=True,text=True,timeout=5)
            result['candidate_diagnostic']=(logs.stdout+logs.stderr).replace(key,'[REDACTED]')[-4000:]
        raise
    finally:
        for relay in relays:relay.close()
        result['stopped_candidates']=[]
        for container in containers:
            result['stopped_candidates'].append(stopped(container))
        if containers:
            command(['docker','rm',*containers],timeout=8)
            command(['docker','network','rm',network],timeout=8)
        f.tearDown();result['observed_utc']=datetime.now(timezone.utc).isoformat()
        result['facade_sha256']=hashlib.sha256((BASE/'registry_server.ts').read_bytes()).hexdigest()
        (run/'qualification.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
        (BASE/'registry-component-latest.json').write_text(json.dumps({'run':str(run),'result':str(run/'qualification.json'),'status':result['status'],'checks':len(checks),'model_calls':0},indent=2)+'\n')
        print(json.dumps({'status':result['status'],'checks':len(checks),'model_calls':0,'run':str(run)}))

if __name__=='__main__':main()
