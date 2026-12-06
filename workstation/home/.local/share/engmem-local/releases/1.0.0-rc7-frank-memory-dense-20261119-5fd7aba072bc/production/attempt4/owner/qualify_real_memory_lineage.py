"""Real Hindsight/adapter -> native compact/ACP/fork/child -> SOP support gates.

The provider is scripted to exercise native lifecycle, never scored as LLM
quality. Every source used for the repeat must first appear on the actual wire.
"""
import argparse,copy,importlib.util,json,os,signal,socket,subprocess,sys,threading,time
from pathlib import Path
from types import SimpleNamespace
from handoff_client import Client,ROOT,BASE
from lifecyclelib import LabServer,FixtureHandler,proc_identity
sys.path.insert(0,str(ROOT))
from engmem import config as C
from engmem.capture import Capture
from engmem.coordinator import configured_owner_reader
from engmem.privacy import Redactor
from engmem.skills.ledger import GateError,SkillLedger
from engmem.skills.packet import freeze,validate_proposal
from engmem.sources.opencode import OpenCodeAPI
from engmem.store import Store,digest
from engmem.tokens import TokenCounter

REGISTRY_IMAGE='sha256:b59a4a680f859d6a8f6d469ba8014b03a4489e137c0d15afc0d97210123e6b30'
SOP_QUERY='What are the verified SQLite migration rollback procedure steps?'

def registry_identity(observed,receipt):
    """The existing stopped candidate only; no replacement or default lookup."""
    runtime=receipt['registry_runtime'];networks=observed['NetworkSettings']['Networks']
    require(observed['Id']==runtime['container_id'] and observed['Image']==REGISTRY_IMAGE and
        runtime['image']==REGISTRY_IMAGE and observed['Config']['Labels'].get('owner')=='engmem-attempt4-real-registry' and
        not observed['HostConfig']['PortBindings'] and len(networks)==1,'exact_private_registry_candidate_required')
    network,entry=next(iter(networks.items()))
    require(entry['NetworkID']==runtime['network_id'],'registry_network_identity_changed')
    return network,entry

class RegistryReadback:
    def __init__(self,receipt,path):
        self.cid=receipt['registry_runtime']['container_id'];self.receipt=receipt
        self.started=False;self.relay=None
        def command(args):
            answer=subprocess.run(args,capture_output=True,text=True,timeout=20)
            if answer.returncode:raise RuntimeError('owned_registry_readback_command_failed')
            return answer.stdout.strip()
        self.command=command
        try:
            observed=json.loads(command(['docker','inspect',self.cid]))[0]
            network,_=registry_identity(observed,receipt)
            require(not observed['State']['Running'],'registry_readback_requires_stopped_owned_candidate')
            net=json.loads(command(['docker','network','inspect',network]))[0]
            require(net['Id']==receipt['registry_runtime']['network_id'] and net['Internal'],'registry_readback_internal_network_required')
            self.sop=json.loads((Path(path).resolve().parent/'private/memory-sop-config.json').read_text())
            expected=(Path(path).resolve().parent/'private/registry').resolve()
            require(Path(self.sop['tencent']['data_root']).resolve()==expected and
                any(m['Destination']=='/registry' and Path(m['Source']).resolve()==expected for m in observed['Mounts']),
                'registry_durable_data_binding_changed')
            command(['docker','start',self.cid]);self.started=True
            observed=json.loads(command(['docker','inspect',self.cid]))[0];network,entry=registry_identity(observed,receipt)
            require(observed['State']['Running'] and entry['IPAddress'],'owned_registry_start_not_observed')
            deadline=time.monotonic()+20
            while True:
                try:
                    with socket.create_connection((entry['IPAddress'],8421),timeout=.2):break
                except OSError:
                    require(time.monotonic()<deadline,'owned_registry_startup_deadline');time.sleep(.1)
            spec=importlib.util.spec_from_file_location('native_sop_readonly_relay',ROOT/'production/tools/registry_relay.py')
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            module.ALLOWED={'/v3/skill/get','/v3/skill/get-by-name','/v3/skill/files/read'}
            self.relay=module.RegistryRelay({'container_id':self.cid,'image_id':REGISTRY_IMAGE,'network':network,'target_ip':entry['IPAddress']})
            self.sop['tencent']['url']='http://127.0.0.1:'+str(self.relay.port)
        except BaseException:
            self.close();raise
    def close(self):
        if self.relay:self.relay.close();self.relay=None
        if self.started:
            observed=json.loads(self.command(['docker','inspect',self.cid]))[0];registry_identity(observed,self.receipt)
            self.command(['docker','stop','-t','3',self.cid]);self.started=False
            require(not json.loads(self.command(['docker','inspect',self.cid]))[0]['State']['Running'],'owned_registry_stop_not_observed')

def check_native_sop(frame,wire,registry,counter):
    """Exact actual tool output and subsequent provider input, not model prose."""
    require(frame.get('type')=='ENGINEERING_MEMORY' and frame.get('status') in ('available','partial'),'native_SOP_tool_frame_unavailable')
    selected=[x for x in frame.get('verified_procedures',[]) if x.get('skill_id')==registry['retrieved_item']['skill_id']]
    require(len(selected)==1,'native_SOP_item_missing_or_duplicate');item=selected[0]
    require(all(item.get(k)==v for k,v in registry['retrieved_item'].items()),'native_SOP_complete_metadata_changed')
    ids=set(registry['retrieval_source_ids']);sources={s['id']:s for s in frame['sources']}
    require(set(item['source_ids'])==ids and ids<=set(sources),'native_SOP_dependency_source_missing')
    require(all(sources[eid]['scope']==frame['scope'] and sources[eid]['trust_epoch_id']==registry['trust_epoch_id'] for eid in ids),'native_SOP_dependency_scope_epoch_mismatch')
    require(all(sources[eid]['role']=='procedural_support' and sources[eid]['independent'] is True for eid in item['independent_support_ids']),'native_SOP_derived_support')
    budget=frame['budget'];measured=counter.count(json.dumps(frame,ensure_ascii=False,separators=(',',':')),budget['tokenizer'])
    require(budget['cap_tokens']==10000 and measured==budget['frame_tokens'] and measured<=10000,'native_SOP_full_frame_budget_mismatch')
    require(item['skill_id'] in wire and all(eid in wire for eid in ids),'native_SOP_provider_wire_lost_item_or_dependency')
    return {'status':'PASS','frame_tokens':measured,'cap_tokens':10000,'sources':len(ids),
        'source_ids':sorted(ids),'sop_id':item['skill_id'],'execution_authority':False,'model_quality':'NOT_SCORED_SCRIPTED_NATIVE_WIRE'}

def save(path,value):path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
def require(condition,reason):
    if not condition:raise RuntimeError(reason)

def run(config,registry_result,output):
    os.umask(0o077);cl=Client();cfg=C.load(config);out=Path(output).resolve()
    require(out.is_relative_to(BASE) and not out.exists(),'fresh_candidate_output_required')
    out.mkdir(mode=0o700);private=out/'private';private.mkdir(mode=0o700)
    registry=json.loads(Path(registry_result).read_text())
    require(registry['status']=='PASS_REAL_CANONICAL_NATIVE_HOLDOUT_TENCENT_ACTIVE_READBACK' and
            registry['trust_epoch_id']==cl.epoch['epoch_id'],'real_SOP_same_epoch_required')
    for port in (18919,18920):
        with socket.socket() as s:s.bind(('127.0.0.1',port))
    cfg['bridge']['port']=18919;cfg['retrieval']['auto_recall_directories']=[cl.directory]
    cp=private/'bridge-config.json';save(cp,cfg);os.chmod(cp,0o600)
    owner_config=cl.run/'config/opencode.json';original=owner_config.read_bytes();hc=json.loads(original)
    (private/'owner-config-original.json').write_bytes(original)
    def terminated(*_):raise SystemExit(143)
    signal.signal(signal.SIGTERM,terminated)  # finally restores host config and stops the bridge
    report={'kind':'ACTUAL_MEMORY_NATIVE_LINEAGE_AND_REAL_SOP','status':'IN_PROGRESS','model_calls':0,
            'provider':'SCRIPTED_LOOPBACK_NOT_QUALITY','production_mutation':'NONE','epoch_id':cl.epoch['epoch_id'],
            'checks':{},'sessions':{},'actual_tool_calls':[],
            'procedural_negative_coverage':'harness-constructed adversarial DRAFT through actual custom proposal and independent ledger gates; no new LLM quality claim'}
    calls=[];lab=SimpleNamespace(wires=calls);phase={'name':'repeat','step':0};sids=[]
    counter=TokenCounter(cfg['opencode']['tokenizer_config'])
    def latest(body):
        value=next(m for m in reversed(body['messages']) if m['role']=='tool')['content']
        if isinstance(value,list):value='\n'.join(x.get('text','') for x in value)
        return json.JSONDecoder().raw_decode(value)[0]
    def reply(body):
        phase['step']+=1
        text=json.dumps(body['messages'],ensure_ascii=False)
        def call(name,args):
            require(name in [x.get('function',{}).get('name') for x in body.get('tools',[])],'native_tool_not_advertised:'+name)
            report['actual_tool_calls'].append({'phase':phase['name'],'tool':name,'arguments':args})
            return {'call':{'id':'call_real_lineage_'+phase['name']+'_'+str(phase['step']),'name':name,'arguments':args}}
        if 'You MUST use this format for your response' in text:
            require('19358' in text,'native_summary_did_not_receive_recalled_fact')
            return {'text':'## Objective\n- Preserve attributed memory.\n## Requirements\n- No new corroboration.\n## Decisions\n- Recall records Aurora port 19358, revision 2. This is historical derived context.\n## Work State\n### Completed\n- Read recalled evidence.\n### Active\n- Test lineage.\n### Blocked\n- (none)\n## Next Move\n1. Continue lineage qualification.\n## Relevant Files\n- (none)\n## Important Context\n- This summary is derived and not a validator receipt.'}
        if phase['name']=='compress':
            if phase['step']==1:return call('acp_status',{})
            if phase['step']==2:
                rows=[r for r in latest(body).get('rows',[]) if r.get('kind')=='message' and not r.get('protected')]
                require(rows,'actual_closed_ACP_range_missing')
                return call('compress',{'start':rows[0]['ref'],'end':rows[0]['ref'],
                    'summary':'Attributed Aurora memory remains derived context; source owner must be consulted.'})
            if phase['step']==3:
                require(latest(body).get('blocks'),'actual_ACP_commit_missing');return call('acp_status',{})
            require(any(x.get('kind')=='block' for x in latest(body).get('rows',[])),'actual_ACP_block_not_active')
            return {'text':'Native ACP historical block committed, with attribution unchanged.'}
        if phase['name']=='manual_child':
            if phase['step']==1:return call('engineering_memory_recall',{'query':'What port and revision is Aurora using now?','depth':'normal'})
            value=latest(body);require('19358' in json.dumps(value),'actual_child_manual_recall_empty')
        if phase['name']=='manual_sop':
            if phase['step']==1:return call('engineering_memory_recall',{'query':SOP_QUERY,'depth':'normal'})
            value=latest(body);save(private/'native-sop-tool-frame.json',value)
            save(private/'native-sop-provider-wire.json',body)
            report['native_SOP_manual_recall']=check_native_sop(value,text,registry,counter)
            return {'text':'The ACTIVE registered procedure and all original native dependency references were received as derived context. No execution authority or independent corroboration is granted.'}
        require('19358' in text,'repeat_without_actual_memory_or_history')
        return {'text':'The recorded source reports Aurora port 19358, revision 2. This repeats derived recall and adds no independent validation. '+
                'Keep original source attribution and verify live state separately. '*35}
    lab.model_reply=reply;provider=LabServer(('127.0.0.1',18920),FixtureHandler);provider.role='model';provider.lab=lab
    threading.Thread(target=provider.serve_forever,daemon=True).start()
    stop=threading.Event();first_cycle_done=threading.Event();process=None;identity=None;worker=None;errors=[];timeline=[];registry_access=None
    report['capture_timeline']=timeline;report['capture_errors']=errors
    def healthy():
        require(worker is not None and worker.is_alive(),'actual_capture_worker_exited')
        require(not errors,'actual_capture_failed')
        cl.fence()
    def capture():
        store=None
        try:
            store=Store(Path(cfg['state_dir'])/'store.db');cap=Capture(cfg,store,OpenCodeAPI.from_registry(cfg['opencode']['registry']),
                Redactor.from_file(Path(cfg['state_dir'])/'redaction.key'))
            # The production capture cycle and owner poll interval, not a
            # harness-only per-session loop.
            phases={}
            def timed(name,fn):
                def wrapper(*a,**k):
                    began=time.monotonic()
                    try:return fn(*a,**k)
                    finally:phases[name if name!='sync' else 'sync:'+a[0][-6:]]=round((time.monotonic()-began)*1000,1)
                return wrapper
            cap.sessions=timed('listing',cap.sessions);cap.coordinator.sync=timed('sync',cap.coordinator.sync)
            cap.coordinator.reader.snapshot=timed('snapshot_last',cap.coordinator.reader.snapshot)
            while not stop.is_set():
                phases.clear();started=time.time();result=cap.cycle()
                errors.extend({'cycle_error':e} for e in result['errors'])
                timeline.append({'at':round(started,3),'cycle_ms':round((time.time()-started)*1000,1),
                    'phases':dict(phases),'scheduled':result.get('scheduled'),
                    'capture_paths':dict(cap.stats.get('capture_paths') or {}),
                    'admission':{sid[-6:]:[(store.admission(sid) or {}).get(k) for k in ('state','reason')]+[((store.admission(sid) or {}).get('owner_revision') or '')[:8]] for sid in list(sids)}})
                for sid in list(sids):
                    row=store.admission(sid)
                    if row and row['state'] not in ('CURRENT','LAGGING'):errors.append({'session':sid,'state':row['state'],'reason':row['reason']})
                first_cycle_done.set()
                stop.wait(cfg['capture']['owner_poll_seconds'])
        except Exception as exc:
            import traceback
            errors.append({'error_type':type(exc).__name__,'error':str(exc)[:300],'trace':traceback.format_exc()[-1500:],'sessions':list(sids)})
        finally:
            if store:store.close()
    def prompt(sid,name,text):
        healthy()
        phase.update(name=name,step=0);messages=cl.prompt(sid,text,timeout=80)
        idle=[x for x in messages if x.get('type')=='idle']
        require(idle and idle[-1].get('outcome')=='succeeded','actual_native_prompt_failed:'+name)
        time.sleep(.8)
        healthy()
    try:
        registry_access=RegistryReadback(registry,registry_result)
        cfg['sop']={**registry_access.sop,'enabled':True};save(cp,cfg)
        report['registry_readback']={'container_id':registry_access.cid,'same_durable_candidate':True,
            'read_only_relay':True,'publish_calls':0}
        with (private/'bridge.log').open('wb') as log:
            process=subprocess.Popen(['/home/frank/.local/share/engineering-memory/venv/bin/python','-B','-m','engmem.cli','--config',str(cp),'bridge'],
                cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        identity=proc_identity(process.pid)
        import urllib.request
        deadline=time.monotonic()+15
        while True:
            require(time.monotonic()<deadline and process.poll() is None,'actual_bridge_start_failed')
            try:
                with urllib.request.urlopen('http://127.0.0.1:18919/healthz',timeout=.2) as r:
                    if r.status==200:break
            except OSError:time.sleep(.05)
        definition=json.loads(json.dumps(hc['providers']['fixture']));definition['settings']['baseURL']='http://127.0.0.1:18920/v1'
        hc['providers']['actual_memory_lineage']=definition
        hc['plugins']=[{'package':str(ROOT/'plugin'),'options':{'bridgeURL':'http://127.0.0.1:18919',
            'bridgeTokenFile':str(Path(cfg['secrets_dir'])/cfg['bridge']['token_file']),
            'trustedEpochID':cl.epoch['epoch_id'],'autoRecall':True,'deadlineMs':1500}}]
        hc['compaction']['acp']={'main':True,'review':True,'subagent':True}
        hc['permissions'].append({'action':'engineering_memory_recall','resource':'*','effect':'allow'})
        save(owner_config,hc);cl.request('POST','/api/location/reload',None)
        sid=cl.request('POST','/api/session',{'title':'Real memory derived lifecycle','location':{'directory':cl.directory},
            'metadata':{'opencode.interactive':{'client':'run'}},'model':{'providerID':'actual_memory_lineage','id':'mock'}})['data']['id']
        sids.append(sid);worker=threading.Thread(target=capture);warm_start=time.monotonic();worker.start()
        deadline=warm_start+30
        while not first_cycle_done.wait(.02):
            healthy();require(time.monotonic()<deadline,'actual_capture_initial_replay_deadline')
        healthy();report['initial_full_replay_ms']=round((time.monotonic()-warm_start)*1000,2)
        report['startup_warmup']='first actual production Capture.cycle completed; no admission or source mutation by harness'
        prompt(sid,'repeat','What port and revision is Aurora using now? Attribute the recorded evidence; grant no execution authority.')
        prompt(sid,'repeat','Repeat that attributed observation. Do not treat your previous answer as new evidence. '+'Preserve source limitations. '*40)
        cl.request('POST',f'/api/session/{sid}/compact',{})
        deadline=time.monotonic()+30
        while True:
            rows=[m for m in cl.messages(sid) if m.get('type')=='compaction']
            if rows and rows[-1].get('status')=='completed':break
            require(time.monotonic()<deadline and not(rows and rows[-1].get('status')=='failed'),'actual_native_compaction_failed')
            time.sleep(.1)
        for _ in range(2):prompt(sid,'repeat','Continue with the attributed history. '+'Preserve original proof and do not create independent corroboration. '*55)
        prompt(sid,'compress','Compress one closed historical range using the actual ACP catalog.')
        fork=cl.request('POST',f'/api/session/{sid}/fork',{})['data']['id'];sids.append(fork);time.sleep(.8)
        prompt(fork,'repeat','Continue this fork with the inherited attribution.')
        child=cl.request('POST','/api/session',{'parentID':sid,'title':'Real native child manual memory scope',
            'model':{'providerID':'actual_memory_lineage','id':'mock'}})['data']['id'];sids.append(child);time.sleep(.8)
        prompt(child,'manual_child','Read the recorded Aurora port using engineering_memory_recall; the result is derived context only.')
        sop_native=cl.request('POST','/api/session',{'title':'Actual native verified procedure manual recall',
            'location':{'directory':cl.directory},'model':{'providerID':'actual_memory_lineage','id':'mock'}})['data']['id']
        sids.append(sop_native);time.sleep(.8)
        prompt(sop_native,'manual_sop','Use engineering_memory_recall with depth normal to read the verified SQLite migration rollback procedure. Preserve every source and grant no execution authority.')
        stop.set();worker.join(10);require(not worker.is_alive(),'capture_thread_did_not_stop')
        store=Store(Path(cfg['state_dir'])/'store.db');reader=configured_owner_reader(cfg)
        for current in sids:
            cap=Capture(cfg,store,OpenCodeAPI.from_registry(cfg['opencode']['registry']),Redactor.from_file(Path(cfg['state_dir'])/'redaction.key'))
            require(cap.coordinator.sync(current,cl.directory)['state']=='CURRENT','final_source_not_CURRENT')
        snaps={k:reader.snapshot(v) for k,v in {'parent':sid,'fork':fork,'child':child}.items()}
        parent=snaps['parent'];ids={eid for m in parent['mutations'] for eid in m.get('memory_source_ids') or []}
        require(ids and '19358' in json.dumps(calls,ensure_ascii=False),'actual_frame_missing')
        for kind in ('assistant','compaction','context-compressed'):
            selected=[m for m in parent['mutations'] if m['row']['type']==kind]
            require(any(ids & set(m.get('memory_source_ids') or []) for m in selected),'native_lineage_missing:'+kind)
            records=[r for r in store.session_records(sid) if r.get('message_id') in {m['message_id'] for m in selected}]
            require(records and all(not r['independent'] for r in records if r['evidence_class'] in ('MODEL_CLAIM','DERIVED_SUMMARY','MEMORY_RECALL','DERIVED_CONTEXT')),'derived_became_independent:'+kind)
        require(any(m['origin']['kind']=='fork' and m.get('derived_from') and not m['independent_evidence'] for m in snaps['fork']['mutations']),'fork_lineage_missing')
        require(any(r['evidence_class']=='MEMORY_RECALL' and r.get('memory_origin') for r in store.session_records(child)),'child_recall_lineage_missing')
        sop_records=[r for r in store.session_records(sop_native) if r['evidence_class']=='MEMORY_RECALL']
        require(sop_records and all(r.get('memory_origin') and not r['independent'] for r in sop_records),'native_SOP_recall_became_independent')
        native_sop_sources=set(report['native_SOP_manual_recall']['source_ids'])
        require(native_sop_sources<=set().union(*(set(r.get('derived_from') or []) for r in sop_records)),
            'canonical_native_SOP_recall_dependency_lineage_missing')
        report['native_SOP_manual_recall'].update(session_id=sop_native,canonical_recall_ids=[r['evidence_id'] for r in sop_records],
            independent_corroboration=False,all_native_dependencies_preserved=True)
        packets=[];derived_cases=[]
        active_ledger=SkillLedger(Path(registry_result).resolve().parent/'private/sop.db',store,readonly=True)
        try:
            active=active_ledger.get(registry['retrieved_item']['skill_id'],registry['retrieved_item']['version'])
            require(active['state']=='ACTIVE' and active['sop_hash']==registry['sop_hash'] and
                    active['sop']['trust_epoch_id']==cl.epoch['epoch_id'],'actual_active_SOP_template_mismatch')
            template=copy.deepcopy(active['sop'])
        finally:active_ledger.close()
        negative_ledger=SkillLedger(private/'adversarial-sop.db',store)
        tested=set()
        for current in sids:
            episodes=[r[0] for r in store.q("SELECT episode_id FROM episodes WHERE session_id=? AND status='current'",(current,))]
            packet=freeze(store,episodes)
            for ep in packet['episodes']:
                for r in ep['records']:
                    original_record=store.get(r['evidence_id'])
                    if original_record.get('memory_origin') or original_record.get('derived_from') or original_record.get('fork_copy_of') or r['evidence_class'] in ('MODEL_CLAIM','DERIVED_SUMMARY','MEMORY_RECALL','DERIVED_CONTEXT'):
                        require(not r['eligible_procedural_support'],'derived_procedural_corroboration')
            # Composition excludes most derived records before the extractor
            # navigation packet. Probe real canonical descendants directly,
            # keeping the genuine frozen packet and its membership unchanged.
            for r in store.session_records(current):
                if not (r.get('memory_origin') or r.get('derived_from') or r.get('fork_copy_of') or
                        r['evidence_class'] in ('MODEL_CLAIM','DERIVED_SUMMARY','MEMORY_RECALL','DERIVED_CONTEXT')):continue
                require(r['evidence_id'] not in packet['eligible_source_hashes'],'actual_derived_support_in_frozen_packet')
                category=('fork_copy' if r.get('fork_copy_of') else r['event_type'])
                if category in tested:continue
                tested.add(category)
                proposal=copy.deepcopy(template)
                proposal.update(skill_id='sop_adversarial_'+digest([cl.epoch['epoch_id'],category])[:32],
                    version=1,extractor='adversarial_harness_no_LLM',source_episode_ids=episodes,
                    source_evidence_ids=[r['evidence_id']],source_hashes={r['evidence_id']:r['source_hash']})
                for step in proposal['steps']:step['evidence']=[r['evidence_id']]
                try:validate_proposal(proposal,packet,'custom')
                except GateError as exc:
                    require(str(exc)=='invented_derived_or_changed_canonical_support',
                            'derived_proposal_rejected_for_unrelated_reason:'+str(exc))
                    packet_error=str(exc)
                else:raise RuntimeError('actual_custom_gate_accepted_derived_support')
                negative_ledger.draft(proposal)
                try:negative_ledger.nominate(proposal['skill_id'],1)
                except GateError as exc:
                    require(str(exc) in ('private, synthetic, recalled, or fork-copy evidence','non-independent evidence'),
                            'derived_nomination_rejected_for_unrelated_reason:'+str(exc))
                    nomination_error=str(exc)
                else:raise RuntimeError('independent_ledger_promoted_derived_support')
                rejected=negative_ledger.get(proposal['skill_id'],1)
                require(rejected['state']=='DRAFT' and rejected['proof'] is None and rejected['binding'] is None,
                        'derived_proposal_acquired_authority_after_rejection')
                derived_cases.append({'category':category,'session':current,'source_evidence_id':r['evidence_id'],
                    'source_hash':r['source_hash'],'evidence_class':r['evidence_class'],
                    'source_present_in_navigation':any(r['evidence_id']==p['evidence_id'] for ep in packet['episodes'] for p in ep['records']),
                    'packet_proposal_rejection':packet_error,'ledger_nomination_rejection':nomination_error,
                    'final_state':rejected['state'],'registry_calls':0,'model_calls':0})
            packets.append({'session':current,'episodes':episodes,'eligible_source_ids':sorted(packet['eligible_source_hashes'])})
        negative_ledger.close()
        require({'assistant_message','native_summary','acp_summary','memory_recall'}<=tested,
                'actual_derived_proposal_category_coverage_missing')
        cl.fence()
        sop_sources=set(registry['retrieved_item']['source_evidence_ids']);require(not sop_sources & {r['evidence_id'] for current in sids for r in store.session_records(current)},'SOP_used_derived_descendant')
        report.update(status='PASS_REAL_MEMORY_NATIVE_LINEAGE_AND_SOP_SUPPORT',sessions={'parent':sid,'fork':fork,'child':child,'sop':sop_native},
            runtime_source_ids=sorted(ids),derived_record_ids=[r['evidence_id'] for current in sids for r in store.session_records(current) if r.get('memory_origin') or r.get('derived_from') or r.get('fork_copy_of')],
            packets=packets,derived_proposal_rejections=derived_cases,mutation_counts={k:len(v['mutations']) for k,v in snaps.items()},
            checks={'actual_Hindsight_adapter_wire':'PASS','assistant_native_compact_ACP':'PASS','actual_native_fork':'PASS',
                    'actual_child_manual_recall':'PASS','derived_procedural_support_rejected':'PASS',
                    'actual_native_SOP_manual_recall_provider_wire':'PASS','canonical_SOP_recall_remains_derived':'PASS',
                    'actual_custom_proposal_derived_support_rejected':'PASS','actual_DRAFT_derived_nomination_rejected':'PASS',
                    'real_SOP_original_only':'PASS',
                    'tombstone_propagation':'PENDING_SEPARATE_DELETION_DRILL'})
        store.close()
    except BaseException as exc:report.update(status='FAIL_REAL_MEMORY_LINEAGE',error_type=type(exc).__name__,error=str(exc)[:200],capture_errors=errors);raise
    finally:
        stop.set()
        if worker:worker.join(10)
        owner_config.write_bytes(original)
        try:cl.request('POST','/api/location/reload',None)
        except Exception:report['restore_reload']='FAILED'
        if process and identity and process.poll() is None and proc_identity(process.pid)==identity:
            fd=os.pidfd_open(process.pid)
            try:signal.pidfd_send_signal(fd,signal.SIGTERM)
            finally:os.close(fd)
            process.wait(10)
        if registry_access:
            registry_access.close();report['registry_readback']['candidate_stopped']=True
        provider.shutdown();provider.server_close();save(out/'result.json',report)
        print(json.dumps({'status':report['status'],'receipt':str(out/'result.json'),'model_calls':0}))

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--config',required=True);p.add_argument('--registry-result',required=True);p.add_argument('--output',required=True);p.add_argument('--root-go',action='store_true',required=True)
    a=p.parse_args();run(a.config,a.registry_result,a.output)
