"""Real owner deletion -> canonical tombstones -> derived descendants ->
Hindsight document/observation withdrawal -> Bridge and SOP withdrawal.

Zero model calls; destructive for this epoch's corpus, so it runs last. The
deleted sessions are the real gold port_new source (cited by the real lineage
recall chain) and one real SOP training source.
"""
import argparse,copy,json,os,signal,sys,time,uuid
from pathlib import Path
from urllib.parse import quote,urlencode
from handoff_client import Client,ROOT,BASE
sys.path.insert(0,str(ROOT))
from engmem import config as C
from engmem.bridge import Bridge
from engmem.capture import Capture
from engmem.deliver import Deliverer,Hindsight,bank_path,bank_id
from engmem.job_budget import JobLedger
from engmem.privacy import Redactor
from engmem.skills.ledger import SkillLedger,Policy
from engmem.skills.registry import SkillProvider
from engmem.sources.opencode import OpenCodeAPI
from engmem.store import Store

def require(condition,reason):
    if not condition:raise RuntimeError(reason)

def claim_deletes(store,worker='deletion-drill',limit=50):
    """Lease only deletions; unrelated retain rows never enter this worker.

    Store.claim intentionally has no action filter. Selecting and discarding
    its retain results would leave those real jobs leased without execution.
    This qualification-only lease uses the same durable lease fields consumed
    by the unmodified production Deliverer, within one Store transaction.
    """
    now=time.time();claimed=[]
    with store.tx() as db:
        unresolved=db.execute("SELECT delivery_id FROM deliveries WHERE action='delete' AND lane IN ('episodes','claims') AND state IN ('inflight','quarantined','deadletter') LIMIT 1").fetchone()
        require(not unresolved,'delete_delivery_needs_explicit_reconciliation')
        rows=db.execute("SELECT * FROM deliveries WHERE action='delete' AND lane IN ('episodes','claims') AND state IN ('pending','retry') AND available_at<=? ORDER BY created_at,delivery_id LIMIT ?",(now,limit)).fetchall()
        for row in rows:
            token=uuid.uuid4().hex
            db.execute("UPDATE deliveries SET state='inflight',attempts=attempts+1,worker_id=?,lease_token=?,lease_until=?,dispatch_started_at=NULL,updated_at=? WHERE delivery_id=?",(worker,token,now+120,now,row['delivery_id']))
            value=dict(row);value.update(lease_token=token,attempts=row['attempts']+1,body=json.loads(row['body_json']))
            claimed.append(value)
    return claimed

def list_memories(hs,bank,**filters):
    """A bounded complete page walk; a partial listing cannot prove absence."""
    found=[];offset=0;seen=set();total=None
    while True:
        _,page=hs.request('GET',bank_path(bank,'/memories/list?'+urlencode({**filters,'limit':1000,'offset':offset})))
        rows=page.get('items');count=page.get('total')
        require(isinstance(rows,list) and type(count) is int and 0<=count<=10000,'engine_listing_not_bounded_complete')
        require(total is None or total==count,'engine_listing_changed_during_readback');total=count
        for row in rows:
            require(row.get('id') and row['id'] not in seen,'engine_listing_duplicate_or_missing_id')
            seen.add(row['id']);found.append(row)
        require(len(found)<=count,'engine_listing_count_mismatch')
        if len(found)==count:return found
        require(rows,'engine_listing_truncated_without_next_page');offset+=len(rows)

def observation_descendants(units,source_ids):
    """Follow observation ancestry rather than matching only direct sources."""
    reached=set(source_ids);observations=set()
    while True:
        new={unit['id'] for unit in units if set(unit.get('source_memory_ids') or []) & reached}-observations
        if not new:return observations
        observations.update(new);reached.update(new)

def choose_sop_source(store,registry,gold):
    support=set(registry['retrieved_item']['source_evidence_ids']);choices=[]
    for eid in sorted(registry['retrieved_item']['source_episode_ids']):
        ep=store.episode(eid)
        require(ep and ep['status']=='current','SOP_training_episode_unavailable')
        members=support & set(ep['member_ids'])
        if members:
            require(all(store.get(mid)['canonical_session_id']==ep['session_id'] for mid in members),'SOP_source_episode_session_mismatch')
            choices.append((ep['session_id'],eid,sorted(members)))
    require(choices,'SOP_has_no_actual_original_training_source')
    preferred=gold['cases']['migration_rollback']['session_id']
    sid,eid,members=min(choices,key=lambda value:(value[0]!=preferred,value[1],value[0]))
    return sid,{'session_id':sid,'episode_id':eid,'support_evidence_ids':members,
        'gold_case':next((name for name,value in gold['cases'].items() if value['session_id']==sid),None)}

def run(config,gold_result,lineage_result,registry_result,output,ready=None):
    os.umask(0o077);cl=Client(ready);cfg=C.load(config);out=Path(output).resolve()
    require(out.is_relative_to(BASE) and not out.exists(),'fresh_candidate_output_required');out.mkdir(mode=0o700)
    gold,lineage,registry=(json.loads(Path(p).read_text()) for p in (gold_result,lineage_result,registry_result))
    epoch=cl.epoch['epoch_id']
    require(gold['status'].startswith('PASS_FINITE_EIGHT_CASE_FULL_CHAIN') and gold['trust_epoch_id']==epoch,'same_epoch_gold_required')
    require(lineage['status']=='PASS_REAL_MEMORY_NATIVE_LINEAGE_AND_SOP_SUPPORT' and lineage['epoch_id']==epoch,'same_epoch_lineage_required')
    require(registry['status']=='PASS_REAL_CANONICAL_NATIVE_HOLDOUT_TENCENT_ACTIVE_READBACK' and registry['trust_epoch_id']==epoch,'same_epoch_registry_required')
    positive=registry.get('bridge_adapter_positive') or {}
    require(positive.get('status')=='PASS_ACTUAL_SOP_BRIDGE_ADAPTER_POSITIVE','real_positive_SOP_bridge_adapter_required_before_deletion')
    proof=json.loads(Path(positive['receipt']).read_text())
    require(proof['status']==positive['status'] and proof['sop_id']==registry['retrieved_item']['skill_id'] and
            proof['trust_epoch_id']==epoch,'positive_adapter_receipt_mismatch')
    sop_config=json.loads((Path(registry_result).parent/'private/memory-sop-config.json').read_text())
    cfg=copy.deepcopy(cfg);cfg['sop']={**sop_config,'enabled':True}
    # The zero-call proof must read the ledger this configuration's model calls are charged to.
    jobs=JobLedger(cfg['llm_gate']['job_ledger_path'],allowed_root=cfg['llm_gate']['job_ledger_root']);calls_before=jobs.summary()['calls']
    report={'kind':'REAL_OWNER_DELETION_PROPAGATION','status':'IN_PROGRESS','epoch_id':epoch,'model_calls':0,'production_mutation':'NONE','checks':{}}
    store=Store(Path(cfg['state_dir'])/'store.db')
    hs=Hindsight(cfg['hindsight']['url'],C.secret(cfg,cfg['hindsight']['token_file']),timeout=15)
    cap=Capture(cfg,store,OpenCodeAPI.from_registry(cfg['opencode']['registry']),Redactor.from_file(Path(cfg['state_dir'])/'redaction.key'))
    registry_readback=None
    def terminated(*_):raise SystemExit(143)
    signal.signal(signal.SIGTERM,terminated)
    try:
        # Keep the exact upstream reachable throughout both sides of the
        # withdrawal check. A stopped registry cannot prove quarantine caused
        # an empty answer. Reopen reads only; never republish the ACTIVE version.
        from qualify_real_memory_lineage import RegistryReadback
        registry_readback=RegistryReadback(registry,registry_result)
        cfg['sop']={**registry_readback.sop,'enabled':True}
        port=gold['cases']['port_new'];sop_session,selected_sop_source=choose_sop_source(store,registry,gold)
        deleted={port['session_id'],sop_session}
        derived_sessions=list(lineage['sessions'].values())
        require(not deleted & set(derived_sessions),'drill_targets_must_differ_from_derivations')
        deleted_ids={r['evidence_id'] for sid in deleted for r in store.session_records(sid)}
        runtime=set(lineage['runtime_source_ids'])
        require(runtime & deleted_ids,'lineage_recall_did_not_cite_deleted_source')
        reached=set()
        for sid in deleted:
            reached.update(row[0] for row in store.q('WITH RECURSIVE descendants(ref) AS (SELECT ? UNION SELECT l.child_ref FROM lineage l JOIN descendants d ON l.parent_ref=d.ref) SELECT ref FROM descendants',('session:'+sid,)))
        derived=sorted(reached & {r['evidence_id'] for sid in derived_sessions for r in store.session_records(sid)})
        require(derived,'no_derived_descendant_to_withdraw')
        require(not store.tombstoned(derived),'derived_already_tombstoned_before_drill')
        original_episodes={row[0] for sid in deleted for row in store.q('SELECT episode_id FROM episodes WHERE session_id=?',(sid,))}
        affected_episodes=set(original_episodes)
        for row in store.q('SELECT episode_id,member_ids_json,closing_ref FROM episodes'):
            if (set(json.loads(row[1]))|{row[2]}) & reached:affected_episodes.add(row[0])
        documents=[];deleted_units={};observations_before={}
        for eid in sorted(affected_episodes):
            ep=store.episode(eid);closing=store.get(ep['closing_ref'])
            require(closing,'episode_document_scope_unresolved')
            scope={key:closing[key] for key in registry['retrieved_item']['scope']}
            for lane,document in (('episodes',eid),('claims',eid+':claim')):
                bank=bank_id(cfg['hindsight']['service_instance_id'],scope,lane,2,trust_epoch_id=epoch)
                status,_=hs.request('GET',bank_path(bank,'/documents/'+quote(document,safe='')),allow=(200,404))
                units=list_memories(hs,bank,document_id=document) if status==200 else []
                deleted_units.setdefault(bank,set()).update(unit['id'] for unit in units)
                documents.append({'bank_id':bank,'document_id':document,'lane':lane,'episode_id':eid,
                    'original':eid in original_episodes,'present_before':status==200,'memory_ids':[unit['id'] for unit in units]})
        require(sum(document['present_before'] and document['original'] for document in documents)>=2,'two_retained_original_source_documents_required')
        for bank,unit_ids in deleted_units.items():
            if not unit_ids:continue
            observations_before[bank]=observation_descendants(list_memories(hs,bank,type='observation',state='valid'),unit_ids)
        clean=cl.request('POST','/api/session',{'title':'Deletion qualification fresh SOP recall','location':{'directory':cl.directory},
            'model':{'providerID':'fixture','id':'mock'}})['data']['id']
        require(cap.coordinator.sync(clean,cl.directory)['state']=='CURRENT','fresh_withdrawal_requester_not_CURRENT')
        sys.path.insert(0,str(ROOT/'production/attempt4/procedural'))
        from qualify_sop_adapter import qualify
        before_adapter=qualify(cfg,clean,cl.directory,registry['retrieved_item']['skill_id'],
            out/'adapter-before-deletion',expect_active=True)
        report['live_positive_before_deletion']={'status':before_adapter['status'],
            'receipt':str(out/'adapter-before-deletion/result.json'),'same_upstream_reachable':True}
        report['before']={'deleted_sessions':sorted(deleted),'deleted_evidence':len(deleted_ids),'derived_descendants':derived,
            'selected_SOP_source':selected_sop_source,'original_episode_ids':sorted(original_episodes),
            'documents':documents,'engine_active_observation_descendants':{bank:sorted(ids) for bank,ids in observations_before.items()},
            'fresh_same_scope_requester':clean}
        for sid in sorted(deleted):cl.request('DELETE',f'/api/session/{sid}')
        deadline=time.monotonic()+30
        while True:
            cap.cycle()
            states={sid:(store.admission(sid) or {}).get('reason') for sid in deleted}
            if all(v=='owner_session_deleted' for v in states.values()):break
            require(time.monotonic()<deadline,'deletion_not_captured:'+json.dumps(states))
            time.sleep(cfg['capture']['owner_poll_seconds'])
        report['checks']['owner_deletion_quarantined']='PASS'
        require(store.tombstoned(['session:'+sid for sid in deleted])=={'session:'+sid for sid in deleted},'session_tombstone_missing')
        require(store.tombstoned(deleted_ids)==deleted_ids,'source_record_not_tombstoned');report['checks']['source_records_tombstoned']='PASS'
        require(store.tombstoned(derived)==set(derived),'derived_descendant_not_tombstoned');report['checks']['derived_descendants_tombstoned']='PASS'
        live=[e[0] for sid in [*deleted,*derived_sessions] for e in store.q("SELECT episode_id,member_ids_json FROM episodes WHERE session_id=? AND status='current'",(sid,))
              if set(json.loads(e[1])) & (deleted_ids|set(derived))]
        require(not live,'episode_with_withdrawn_member_still_current');report['checks']['episodes_withdrawn']='PASS'
        dv=Deliverer(cfg,store,hs);results=[]
        while True:
            claimed=claim_deletes(store)
            if not claimed:break
            results.extend(dv.deliver_one(d) for d in claimed)
        require(results and all(r=='deleted' for r in results),'engine_delete_not_acknowledged')
        for document in documents:
            status,_=hs.request('GET',bank_path(document['bank_id'],'/documents/'+quote(document['document_id'],safe='')),allow=(200,404))
            require(status==404,'engine_document_survived_deletion:'+document['document_id'])
            document['absent_after']=True
        report['checks']['all_original_and_derived_documents_absent']='PASS'
        active_residue={};archived={}
        for bank,unit_ids in deleted_units.items():
            if not unit_ids:continue
            active=list_memories(hs,bank,type='observation',state='valid')
            active_residue[bank]=sorted(observation_descendants(active,unit_ids|observations_before[bank])|
                ({unit['id'] for unit in active}&observations_before[bank]))
            archived[bank]=sorted(observation_descendants(list_memories(hs,bank,type='observation',state='invalidated'),unit_ids))
        report['after']={'engine_delete_acks':len(results),'engine_active_observation_residue':active_residue,
            'engine_invalidated_audit_observation_residue':archived}
        require(not any(active_residue.values()),'live_engine_observation_descendant_survived')
        report['checks']['engine_live_observation_cache_withdrawal']='PASS'
        report['checks']['engine_invalidated_audit_history']='RETAINED_INVALIDATED_ARCHIVE' if any(archived.values()) else 'ABSENT'
        engine_recalls={}
        for bank,unit_ids in deleted_units.items():
            if not unit_ids:continue
            queries=['What port and revision is Aurora using now?','What are the verified SQLite migration rollback procedure steps?']
            rows=[]
            for query in queries:
                _,response=hs.request('POST',bank_path(bank,'/memories/recall'),{
                    'query':query,'types':['world','experience','observation'],'budget':'mid','max_tokens':4096,
                    'include':{'entities':None},'trace':False})
                results=response.get('results');require(isinstance(results,list),'actual_engine_recall_results_missing')
                retired=unit_ids|observations_before[bank]
                require(not retired & {unit.get('id') for unit in results},'actual_engine_recall_returned_retired_memory')
                require(not any(retired & set(unit.get('source_memory_ids') or []) for unit in results),'actual_engine_recall_returned_retired_descendant')
                if bank==port['bank_id']:
                    require(not any('19358' in unit.get('text','') for unit in results),'actual_engine_recall_retained_deleted_port_text')
                rows.append({'query':query,'returned_memory_ids':[unit.get('id') for unit in results],
                    'retired_memory_ids_absent':True,'retired_source_memory_ids_absent':True})
            engine_recalls[bank]=rows
        report['after']['actual_engine_same_query_recalls']=engine_recalls
        report['checks']['actual_engine_same_query_retired_observations_withdrawn']='PASS'
        bridge=Bridge(cfg)
        try:
            frames={}
            for sid in derived_sessions:
                frame,_=bridge.recall({'directory':cl.directory,'session_id':sid,'query':'What port and revision is Aurora using now?','mode':'manual','budget':10000})
                cited={s['id'] for s in frame.get('sources',[])}
                require(not cited & (deleted_ids|set(derived)),'bridge_cited_withdrawn_evidence:'+sid)
                require('19358' not in json.dumps(frame),'bridge_retained_deleted_port_text:'+sid)
                frames[sid]={'status':frame['status'],'sources':sorted(cited),'mentions_19358':'19358' in json.dumps(frame)}
            report['bridge_after']=frames;report['checks']['bridge_withdrawn']='PASS'
        finally:
            bridge.router.pool.shutdown(wait=True,cancel_futures=True);bridge.store.close()
        recipe=json.loads((ROOT/'production/attempt4/procedural/validator-recipe.json').read_text())
        policy=Policy(min_holdout_successes=2,validator_recipes={x['validator_id']:{'command_sha256':x['command_sha256'],'validator_sha256':recipe['validator_sha256']} for x in recipe['commands']})
        ledger=SkillLedger(Path(registry_result).parent/'private/sop.db',store,policy=policy)
        try:
            sweep=ledger.invalidate_deleted_sources(limit=128);summary=ledger.summary()
        finally:ledger.close()
        report['sop_after']={'sweep':sweep,'summary':summary}
        require(not summary['states'].get('ACTIVE') and summary['states'].get('QUARANTINED'),'sop_still_active_after_source_deletion')
        report['checks']['sop_quarantined']='PASS'
        fresh_provider=SkillProvider(cfg,store)
        try:
            require(not any(item['skill_id']==registry['retrieved_item']['skill_id'] for item,_ in fresh_provider.search(cl.scope,'SQLite migration rollback schema verify')),
                    'fresh_SkillProvider_returned_quarantined_SOP')
        finally:fresh_provider.ledger.close()
        sys.path.insert(0,str(ROOT/'production/attempt4/procedural'))
        from qualify_sop_adapter import qualify
        negative=qualify(cfg,clean,cl.directory,registry['retrieved_item']['skill_id'],out/'adapter-withdrawal',
            expect_active=False,withdrawn_ids=deleted_ids|set(derived))
        report['adapter_withdrawal']={'status':negative['status'],'receipt':str(out/'adapter-withdrawal/result.json'),
            'native_host_hook':negative['native_host_hook']}
        report['checks']['fresh_SkillProvider_Bridge_adapter_SOP_withdrawal']='PASS'
        require(jobs.summary()['calls']==calls_before,'model_call_during_deletion_drill')
        report['status']='PASS_REAL_DELETION_PROPAGATION'
    except BaseException as exc:
        report.update(status='FAIL_REAL_DELETION_PROPAGATION',error_type=type(exc).__name__,error=str(exc)[:300]);raise
    finally:
        report['model_calls']=jobs.summary()['calls']-calls_before
        if registry_readback:registry_readback.close()
        if cap.skill_ledger:cap.skill_ledger.close()
        store.close()
        (out/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps({'status':report['status'],'receipt':str(out/'result.json'),'model_calls':report['model_calls']}))

if __name__=='__main__':
    p=argparse.ArgumentParser();[p.add_argument(a,required=True) for a in ('--config','--gold-result','--lineage-result','--registry-result','--output')]
    p.add_argument('--ready',help='gold-ready.json of the epoch to drill (default: owner/evidence pointer)')
    p.add_argument('--root-go',action='store_true',required=True);a=p.parse_args()
    run(a.config,a.gold_result,a.lineage_result,a.registry_result,a.output,a.ready)
