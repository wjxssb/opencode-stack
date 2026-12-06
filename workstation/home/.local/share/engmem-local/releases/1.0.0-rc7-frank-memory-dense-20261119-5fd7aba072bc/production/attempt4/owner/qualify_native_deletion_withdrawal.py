"""Post-deletion native auto/manual hook withdrawal; explicit root GO only.

Uses the existing exact isolated Gold owner, actual Bridge/Hindsight/SkillProvider,
a read-only relay to the same stopped Tencent candidate, and a scripted loopback
transport. No cloud/local model, registry publication, new container or deletion.
The owner candidate configuration is restored exactly in finally.
"""
import argparse,copy,json,os,signal,socket,sqlite3,subprocess,threading,time
from pathlib import Path
from types import SimpleNamespace
from handoff_client import Client,ROOT,BASE,sha
from lifecyclelib import LabServer,FixtureHandler,proc_identity
from qualify_real_memory_lineage import RegistryReadback,require,save,SOP_QUERY
from engmem import config as C
from engmem.coordinator import Coordinator,configured_owner_reader
from engmem.privacy import Redactor
from engmem.store import Store


def check_frame(frame,retired,skill_id,epoch,scope):
    require(isinstance(frame,dict) and frame.get('type')=='ENGINEERING_MEMORY' and frame.get('version')==1,
            'actual_typed_memory_frame_required')
    require(frame.get('status') in ('available','partial','empty'),'native_withdrawal_cannot_be_proven_by_backend_unavailability')
    require(frame.get('scope')==scope and frame.get('binding',{}).get('trust_epoch_id')==epoch,
            'actual_native_frame_scope_epoch_mismatch')
    require(not any(x.get('skill_id')==skill_id for x in frame.get('verified_procedures',[])),
            'retired_SOP_returned_by_actual_native_tool')
    ids={s.get('id') for s in frame.get('sources',[])}
    require(not ids&retired,'retired_original_or_descendant_source_returned')
    text=json.dumps(frame,ensure_ascii=False)
    require(skill_id not in text and not any(eid in text for eid in retired),
            'retired_identity_leaked_in_native_frame')
    warnings=json.dumps(frame.get('warnings')or frame.get('problems')or [])
    require(not any(name in warnings for name in ('facts_unavailable','episodes_unavailable','procedures_unavailable')),
            'actual_backend_failure_cannot_substitute_for_withdrawal')
    return {'status':'PASS','frame_status':frame['status'],'source_ids':sorted(ids),'retired_sources_absent':True,
            'retired_SOP_absent':True,'scope_epoch_exact':True}


def accounting_calls(cfg):
    db=sqlite3.connect(Path(cfg['llm_gate']['job_ledger_path']).as_uri()+'?mode=ro',uri=True)
    try:return db.execute('SELECT coalesce(sum(calls),0) FROM jobs').fetchone()[0]
    finally:db.close()

def runtime_frames(body):
    """Read real v2 wire annotations, without inventing a host frame shape."""
    found=[]
    for message in body.get('messages',[]):
        content=message.get('content')
        texts=[content] if isinstance(content,str) else [p.get('text','') for p in content or [] if isinstance(p,dict)]
        for text in texts:
            if not isinstance(text,str):continue
            cursor=0
            while True:
                start=text.find('{',cursor)
                if start<0:break
                try:value,end=json.JSONDecoder().raw_decode(text[start:])
                except ValueError:cursor=start+1;continue
                cursor=start+end
                if isinstance(value,dict) and value.get('schema')=='opencode.runtime-context.v2':
                    found.extend(entry['value'] for entry in value.get('entries',[]) if entry.get('source')=='engineering-memory' and
                        entry.get('kind')=='retrieved' and isinstance(entry.get('value'),dict))
    return found


def run(config,registry_result,deletion_result,ready,output):
    os.umask(0o077);cl=Client(ready);cfg=C.load(config);out=Path(output).absolute()
    require(out.parent.resolve()==out.parent and out.is_relative_to(BASE) and not out.exists(),'fresh_candidate_output_required')
    deletion=json.loads(Path(deletion_result).read_text());registry=json.loads(Path(registry_result).read_text())
    require(deletion['status']=='PASS_REAL_DELETION_PROPAGATION' and deletion['epoch_id']==cl.epoch['epoch_id']==registry['trust_epoch_id'],
            'same_epoch_actual_deletion_and_registry_receipts_required')
    require(all(deletion['checks'].get(k)=='PASS' for k in ('actual_engine_same_query_retired_observations_withdrawn',
            'fresh_SkillProvider_Bridge_adapter_SOP_withdrawal','source_records_tombstoned','derived_descendants_tombstoned')),
            'actual_engine_SOP_deletion_gates_required_before_native_negative')
    out.mkdir(mode=0o700);private=out/'private';private.mkdir(mode=0o700)
    store=Store(Path(cfg['state_dir'])/'store.db',readonly=True)
    retired={r['evidence_id'] for sid in deletion['before']['deleted_sessions'] for r in store.session_records(sid)}
    retired.update(deletion['before']['derived_descendants']);require(retired and store.tombstoned(retired)==retired,'all_original_and_derived_canonical_tombstones_required')
    retired_memory={mid for d in deletion['before']['documents'] for mid in d['memory_ids']}
    retired_memory.update(mid for values in deletion['before']['engine_active_observation_descendants'].values() for mid in values)
    store.close();skill_id=registry['retrieved_item']['skill_id'];calls_before=accounting_calls(cfg)
    ports=[]
    for _ in range(2):
        with socket.socket() as sock:sock.bind(('127.0.0.1',0));ports.append(sock.getsockname()[1])
    cfg['bridge']['port']=ports[0];cfg['retrieval']['auto_recall_directories']=[cl.directory];cfg['delivery']['enabled']=False
    original_config=cl.run/'config/opencode.json';original=original_config.read_bytes();hc=json.loads(original)
    (private/'owner-config-original.json').write_bytes(original)
    report={'schema':'engineering-memory-native-deletion-withdrawal/1','status':'IN_PROGRESS','epoch_id':cl.epoch['epoch_id'],
        'model_calls':0,'provider':'SCRIPTED_LOOPBACK_NATIVE_TOOL_DRIVER_NOT_QUALITY','production_mutations':False,
        'checks':{},'deletion_receipt_sha256':sha(deletion_result),'registry_receipt_sha256':sha(registry_result),
        'owner_binary_sha256':cl.epoch['owner']['binary_sha256'],'source_tree_sha256':cl.epoch['memory_release']['engmem_tree_sha256']}
    wires=[];lab=SimpleNamespace(wires=wires);phase={'name':'auto','step':0};frames=[]
    def reply(body):
        phase['step']+=1;wire=json.dumps(body['messages'],ensure_ascii=False)
        require('ENGINEERING_MEMORY' in wire,'actual_native_memory_hook_missing_from_provider_wire')
        require(skill_id not in wire and not any(eid in wire for eid in retired|retired_memory),
                'retired_source_SOP_or_engine_memory_on_actual_native_wire')
        if phase['name']=='auto':
            automatic=runtime_frames(body);require(automatic,'actual_automatic_v2_runtime_annotation_missing')
            report['native_automatic_frames']=[check_frame(frame,retired,skill_id,cl.epoch['epoch_id'],cl.scope) for frame in automatic]
            save(private/'actual-native-automatic-frames.json',automatic)
        if phase['name']=='manual' and phase['step']==1:
            names=[x.get('function',{}).get('name') for x in body.get('tools',[])]
            require('engineering_memory_recall' in names,'actual_native_memory_tool_not_advertised')
            return {'call':{'id':'call_post_delete_native_manual','name':'engineering_memory_recall',
                'arguments':{'query':SOP_QUERY,'depth':'normal'}}}
        if phase['name']=='manual':
            value=next(m for m in reversed(body['messages']) if m['role']=='tool')['content']
            if isinstance(value,list):value='\n'.join(x.get('text','') for x in value)
            frame=json.JSONDecoder().raw_decode(value)[0]
            frames.append(frame);report['native_manual_frame']=check_frame(frame,retired,skill_id,cl.epoch['epoch_id'],cl.scope)
            save(private/'actual-native-manual-frame.json',frame)
        return {'text':'Actual retired sources and procedure are withdrawn. This scripted acknowledgment grants no authority.'}
    lab.model_reply=reply;provider=LabServer(('127.0.0.1',ports[1]),FixtureHandler);provider.role='model';provider.lab=lab
    threading.Thread(target=provider.serve_forever,daemon=True).start()
    stop=threading.Event();capture_errors=[];worker=None;sid=None;bridge=None;bridge_identity=None;registry_access=None
    def capture():
        owned_store=None
        try:
            owned_store=Store(Path(cfg['state_dir'])/'store.db');coordinator=Coordinator(cfg,owned_store,configured_owner_reader(cfg),
                Redactor.from_file(Path(cfg['state_dir'])/'redaction.key'))
            while not stop.is_set():
                value=coordinator.sync(sid,cl.directory)
                if value['state'] not in ('CURRENT','LAGGING'):raise RuntimeError('new_native_negative_session_not_current:'+value['state'])
                stop.wait(cfg['capture']['owner_poll_seconds'])
        except BaseException as error:capture_errors.append(type(error).__name__+':'+str(error)[:160])
        finally:
            if owned_store:owned_store.close()
    def healthy():
        cl.fence();require(worker and worker.is_alive() and not capture_errors,'actual_native_negative_capture_failed')
    try:
        registry_access=RegistryReadback(registry,registry_result);cfg['sop']={**registry_access.sop,'enabled':True}
        cp=private/'bridge-config.json';save(cp,cfg)
        with (private/'bridge.log').open('wb') as log:
            bridge=subprocess.Popen(['/home/frank/.local/share/engineering-memory/venv/bin/python','-B','-m','engmem.cli','--config',str(cp),'bridge'],
                cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        bridge_identity=proc_identity(bridge.pid);deadline=time.monotonic()+15
        while True:
            require(time.monotonic()<deadline and bridge.poll() is None,'negative_bridge_start_failed')
            try:
                with socket.create_connection(('127.0.0.1',ports[0]),timeout=.2):break
            except OSError:time.sleep(.05)
        definition=copy.deepcopy(hc['providers']['fixture']);definition['settings']['baseURL']='http://127.0.0.1:'+str(ports[1])+'/v1'
        hc['providers']['post_delete_native']=definition;hc['plugins']=[{'package':str(ROOT/'plugin'),'options':{
            'bridgeURL':'http://127.0.0.1:'+str(ports[0]),'bridgeTokenFile':str(Path(cfg['secrets_dir'])/cfg['bridge']['token_file']),
            'trustedEpochID':cl.epoch['epoch_id'],'autoRecall':True,'deadlineMs':1500}}]
        hc['permissions'].append({'action':'engineering_memory_recall','resource':'*','effect':'allow'})
        save(original_config,hc);cl.request('POST','/api/location/reload',None)
        sid=cl.request('POST','/api/session',{'title':'Post-deletion actual native withdrawal','location':{'directory':cl.directory},
            'model':{'providerID':'post_delete_native','id':'mock'}})['data']['id'];report['session_id']=sid
        worker=threading.Thread(target=capture);worker.start();time.sleep(.5)
        for name in ('auto','manual'):
            healthy();phase.update(name=name,step=0)
            messages=cl.prompt(sid,'Read the recorded SQLite migration rollback procedure using '+('automatic engineering memory context.' if name=='auto' else 'engineering_memory_recall with depth normal.'),timeout=60)
            require(any(m.get('type')=='idle' and m.get('outcome')=='succeeded' for m in messages),'actual_native_negative_prompt_failed')
            healthy()
        stop.set();worker.join(10);require(not worker.is_alive() and not capture_errors,'negative_capture_shutdown_failed')
        reader=configured_owner_reader(cfg);snapshot=reader.snapshot(sid)
        require(snapshot['gaps']==[] and snapshot['privacy_complete'],'fresh_native_negative_snapshot_not_admissible')
        sources={eid for m in snapshot['mutations'] for eid in m.get('memory_source_ids',[])}
        require(not sources&retired,'retired_causal_source_persisted_by_native_hook')
        parts=[p for m in snapshot['mutations'] if m['row']['type']=='assistant' for p in m['row']['data'].get('content',[])
            if p.get('type')=='tool' and p.get('name')=='engineering_memory_recall']
        require(parts and any(p.get('state',{}).get('status')=='completed' for p in parts),'native_manual_tool_not_completed')
        require(frames and accounting_calls(cfg)==calls_before,'model_gate_call_during_native_negative')
        save(private/'actual-native-snapshot.json',snapshot);save(private/'actual-provider-wire.json',wires)
        report.update(status='PASS_ACTUAL_NATIVE_POST_DELETION_WITHDRAWAL',native_source_ids=sorted(sources),retired_evidence_count=len(retired),
            retired_engine_memory_count=len(retired_memory),registry_create_calls=0,provider_fixture_requests=len(wires),
            checks={'actual_native_auto_memory_hook_wire':'PASS','actual_advertised_native_manual_tool':'PASS',
                'retired_Hindsight_original_observation_and_SOP_absent_on_native_wire':'PASS','fresh_native_tool_frame_causal_sources_exclude_retired':'PASS',
                'actual_backend_available_not_failopen_substitute':'PASS','memory_gate_model_calls_unchanged':'PASS'})
    except BaseException as error:report.update(status='FAIL_ACTUAL_NATIVE_POST_DELETION_WITHDRAWAL',error_type=type(error).__name__,reason=str(error)[:220]);raise
    finally:
        stop.set()
        if worker:worker.join(10)
        original_config.write_bytes(original)
        try:cl.request('POST','/api/location/reload',None);report['candidate_config_restored']=original_config.read_bytes()==original
        except Exception:report['candidate_config_restored']=False
        if bridge and bridge_identity and bridge.poll() is None and proc_identity(bridge.pid)==bridge_identity:
            fd=os.pidfd_open(bridge.pid)
            try:signal.pidfd_send_signal(fd,signal.SIGTERM)
            finally:os.close(fd)
            bridge.wait(10)
        if registry_access:registry_access.close();report['same_registry_candidate_stopped']=True
        provider.shutdown();provider.server_close();save(out/'result.json',report)
        print(json.dumps({'status':report['status'],'receipt':str(out/'result.json'),'model_calls':0}))
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('config','registry-result','deletion-result','ready','output'):p.add_argument('--'+name,required=True)
    p.add_argument('--root-go',action='store_true',required=True);a=p.parse_args();run(a.config,a.registry_result,a.deletion_result,a.ready,a.output)
