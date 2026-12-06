"""Fresh production native training -> custom DRAFT -> real holdouts -> Skill.

Preparation prints/writes recipe and operator bindings only. --execute
--root-go is inactive by default and must run from the immutable rc7 artifact.
The native owner, existing main provider, memory-only Qwen gate and existing
Tencent facade/relay are never started, stopped, reconfigured or replaced.

Root first creates a fresh physical Git project and actual native binding
probes, packages these helpers plus the unchanged qualified validator/custom
extractor, then prepares recipes against that exact immutable release path.
Recovery preparation binds this root's full scope and the recipe bytes before
T0. After actual T0, this driver executes two fresh bounded SQLite engineering
training tasks through native Shell, closes each with the unchanged actual
default model, waits for CURRENT capture, and freezes only those originals.

Two further native Shell holdouts execute the actual frozen proposal with the
qualified validator. qualification_only:true is its bounded task-setup flag;
all canonical training/holdout records and the Skill belong to PRODUCTION T0.
No qualification corpus, ACTIVE row or recalled/derived support is imported.
One irreversible registry create is attempted only after independent ledger
validation. Ambiguous publication is recorded and never automatically retried.
"""
from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time

from production_canary import Native,private,physical,sha,digest,require,process,release_modules,model_ref,resolved_default_model,phase_memory_entry,protected_config,preserved_plugins

OPS=('inspect_schema','begin_transaction','apply_candidate_migration','rollback_on_error','verify_restored_schema','close_database')
VALIDATOR='production/attempt4/procedural/sop_validator.py'
DRAFT_DRIVER='production/tools/procedural_draft.py'

def packaged(release,manifest,relative):
    p=physical(Path(release)/relative)
    require(manifest['files'].get(relative)==sha(p),'exact_packaged_SOP_component_required')
    return p

def preparation(release,manifest_sha,directory):
    release=Path(release).absolute();require(release.resolve()==release and sha(release/'MANIFEST.json')==manifest_sha,'exact_physical_rc7_release_required')
    manifest=json.loads((release/'MANIFEST.json').read_text());require(manifest['version'].startswith('1.0.0-rc7-'),'rc7_required')
    validator=packaged(release,manifest,VALIDATOR)
    for relative in (DRAFT_DRIVER,'production/attempt4/procedural/custom_runner.py','production/attempt4/procedural/extractor-contract.txt',str(Path(__file__).relative_to(release)) if Path(__file__).is_relative_to(release) else 'production/attempt4/deployment/production_sop.py'):
        packaged(release,manifest,relative)
    root=Path(directory).absolute();require(root.resolve()==root and (root/'.git').is_dir(),'fresh_physical_production_Git_root_required')
    require(all(not (root/name).exists() for name in ('sop-holdout-alpha.json','sop-holdout-beta.json','sop-holdout-task-alpha','sop-holdout-task-beta','production-sop-training-a','production-sop-training-b')),'fresh_production_training_and_holdout_slots_required')
    policy={'min_training_successes':2,'min_holdout_successes':2,'validator_recipes':{}}
    operator={'version':1,'commands':{}};commands=[]
    for case in ('alpha','beta'):
        command='/usr/bin/python3 '+shlex.quote(str(validator))+' --case '+case;command_hash=hashlib.sha256(command.encode()).hexdigest();vid='attempt4-sqlite-rollback/1/'+case
        policy['validator_recipes'][vid]={'command_sha256':command_hash,'validator_sha256':sha(validator)}
        operator['commands'][command_hash]={'directory':str(root),'validator_path':str(validator),'validator_sha256':sha(validator)}
        commands.append({'case':case,'command':command,'command_sha256':command_hash,'validator_id':vid})
    return {'schema':'engineering-memory-production-SOP-preparation/1','status':'PREPARED_NOT_EXECUTED','directory':str(root),
        'artifact_manifest_sha256':manifest_sha,'validator_path':str(validator),'validator_sha256':sha(validator),
        'commands':commands,'operator_bindings':operator,'sop_validation_policy':policy,'model_calls':0,
        'maximum_actual_main_closures':4,'maximum_internal_Qwen_draft_calls':2,'automatic_Skill_execution':False}

def training(case):
    """Finite new SQLite task; only fresh task-local files, no model/services."""
    os.umask(0o077);root=Path.cwd();require(root.resolve()==root and (root/'.git').is_dir(),'registered_physical_Git_project_root_required')
    task=root/('production-sop-training-'+case);task.mkdir(mode=0o700)
    db=sqlite3.connect(task/'task.db');version=11 if case=='a' else 19;rows=[(3,'training-a')] if case=='a' else [(17,'training-b'),(29,'second-b')]
    def observed(connection):return {'schema_version':connection.execute('SELECT n FROM version').fetchone()[0],
        'columns':[r[1] for r in connection.execute('PRAGMA table_info(item)')],
        'rows':[list(r) for r in connection.execute('SELECT id,value FROM item ORDER BY id')]}
    checks=[]
    try:
        db.executescript('CREATE TABLE version(n INTEGER); CREATE TABLE item(id INTEGER PRIMARY KEY,value TEXT);')
        db.execute('INSERT INTO version VALUES (?)',(version,));db.executemany('INSERT INTO item VALUES (?,?)',rows);db.commit()
        baseline=observed(db);checks.append({'op':OPS[0],'passed':baseline['columns']==['id','value']})
        db.execute('BEGIN IMMEDIATE');checks.append({'op':OPS[1],'passed':db.in_transaction})
        db.execute('ALTER TABLE item ADD COLUMN candidate TEXT');db.execute('UPDATE version SET n=?',(version+1,))
        require('candidate' in observed(db)['columns'] and db.in_transaction,'training_migration_not_in_transaction')
        try:db.execute('INSERT INTO absent_candidate_table VALUES (1)')
        except sqlite3.OperationalError:checks.append({'op':OPS[2],'passed':True,'actual_failure_class':'OperationalError'})
        else:raise ValueError('actual_SQLite_migration_failure_not_observed')
        db.rollback();checks.append({'op':OPS[3],'passed':not db.in_transaction})
        actual=observed(db);checks.append({'op':OPS[4],'passed':actual==baseline});db.close();checks.append({'op':OPS[5],'passed':True})
        with sqlite3.connect(task/'task.db') as reopened:require(observed(reopened)==baseline,'reopened_SQLite_schema_or_rows_changed')
        require(all(row['passed'] for row in checks),'training_checks_failed')
        return {'schema':'engineering-memory-production-SQLite-training/1','case':case,'outcome':'PASS','operations':checks,
            'initial_state_sha256':digest(baseline),'final_state_sha256':digest(actual),'task_file_sha256':sha(task/'task.db'),
            'procedure':'SQLite migration transaction failure rollback and exact reopened schema version/columns/rows verification',
            'execution_authority':False,'validation_scope':'finite_new_engineering_training_task_not_general_quality'}
    finally:db.close()

def self_test():
    """Local component checks, never production/native/LLM qualification."""
    checks=[];before=Path.cwd()
    with tempfile.TemporaryDirectory(prefix='engmem-production-SOP-helper-') as directory:
        root=Path(directory).resolve();subprocess.run(['git','init','--quiet',str(root)],check=True,capture_output=True);os.chdir(root)
        try:
            a=training('a');b=training('b')
            require(a['outcome']==b['outcome']=='PASS' and a['initial_state_sha256']==a['final_state_sha256'] and b['initial_state_sha256']==b['final_state_sha256'],'actual_local_SQLite_training_rollback_contract_failed');checks.append('two_new_local_SQLite_tasks_execute_actual_failure_rollback_reopened_schema_rows')
            require(a['initial_state_sha256']!=b['initial_state_sha256'] and [x['op'] for x in a['operations']]==list(OPS),'distinct_training_cases_preserve_observed_operation_order');checks.append('distinct_training_data_and_exact_observed_operation_order')
            try:training('a')
            except FileExistsError:checks.append('used_training_slot_rejected_without_mutation_or_delete')
            else:raise AssertionError('used_training_slot_was_reused')
        finally:os.chdir(before)
    return {'schema':'engineering-memory-production-SOP-helper-tests/1','status':'PASS_LOCAL_HELPER_COMPONENTS_PRODUCTION_NOT_EXECUTED','checks':checks,'model_calls':0,'native_API_calls':0,'service_changes':0,'registry_writes':0,'helper_sha256':sha(__file__)}

def run(args):
    os.umask(0o077);release=Path(args.release).absolute()
    manifest,C,coord,Store,Counter=release_modules(release,args.expected_manifest_sha256)
    require(Path(__file__).is_relative_to(release) and manifest['files'].get(str(Path(__file__).relative_to(release)))==sha(__file__),'execute_SOP_driver_only_from_immutable_rc7')
    cfg=C.load(physical(args.config));epoch=coord.configured_epoch(cfg);require(epoch and epoch['mode']=='PRODUCTION' and epoch['memory_release']['manifest_sha256']==args.expected_manifest_sha256,'actual_production_T0_required')
    prepared=json.loads(physical(args.preparation).read_text());root=Path(prepared['directory']);require(root.resolve()==root and (root/'.git').is_dir(),'actual_bound_production_Git_root_required')
    from engmem.scope import resolve
    scope=resolve(cfg['account_id'],str(root)).as_dict();require(scope in epoch['scope_policy']['scopes'].values() and str(root) in cfg['capture']['directories'],'production_SOP_scope_not_native_bound_or_captured')
    require(cfg['sop']['validation_policy']==prepared['sop_validation_policy'] and prepared['artifact_manifest_sha256']==args.expected_manifest_sha256,'qualified_current_production_validator_policy_required')
    require(sha(prepared['validator_path'])==prepared['validator_sha256'] and sha(args.operator)==epoch['owner']['operator_binding_sha256'] and json.loads(physical(args.operator).read_text())==prepared['operator_bindings'],'actual_operator_recipe_bytes_not_bound_to_T0')
    native=Native(args.registration);config_hash=sha(args.config)
    handoff=json.loads(physical(args.handoff).read_text());plan=json.loads(physical(args.handoff_plan).read_text())
    require(handoff['status']=='PASS_MANAGED_OWNER_HANDOFF_T0_NOT_SET' and handoff['handoff_completed'] and handoff['routing_plugins_preserved'] and
        handoff['plan_sha256']==sha(args.handoff_plan) and plan['schema']=='engineering-memory-owner-handoff-plan/1' and
        plan['artifact_manifest_sha256']==args.expected_manifest_sha256,'actual_reviewed_unchanged_main_provider_required')
    require(handoff['new_owner']['pid']==epoch['owner']['pid'] and handoff['new_owner']['start_ticks']==epoch['owner']['start_ticks'] and
        handoff['new_owner']['exe_sha256']==epoch['owner']['binary_sha256'],'SOP_handoff_receipt_not_for_actual_T0_owner')
    require(str(native.path)==plan['registration_path']==str(physical(cfg['opencode']['registry'])),'explicit_actual_handoff_and_capture_native_registration_required')
    routing_directory=plan['routing_directory'];memory_entry=phase_memory_entry(plan,cfg,epoch);supervisor=plan.get('supervisor_transition')
    require(memory_entry['package']==str(Path(args.release).absolute()/'plugin'),'memory_phase_package_not_from_exact_immutable_release')
    baseline=native.observe('/api/config',routing_directory);routing=protected_config(baseline,memory_entry,supervisor,require_current=True)
    require(plan['routing_sha256']==routing,'actual_root_routing_changed_beyond_qualified_plugin_transitions')
    task_baseline=native.observe('/api/config',str(root));task_routing=protected_config(task_baseline,memory_entry,supervisor,require_current=True)
    model=resolved_default_model(native,str(root),model_ref(task_baseline))
    nonmemory=preserved_plugins(native.observe('/api/plugin',routing_directory)['data'],plan)
    require(digest(sorted(p['id'] for p in native.observe('/api/provider',routing_directory)['data']))==plan['provider_ids_sha256'],'actual_root_provider_inventory_changed')
    out=Path(args.output).absolute();require(out.parent.resolve()==out.parent and not out.exists() and out.is_relative_to(Path(cfg['state_dir']).parent),'fresh_private_production_SOP_receipt_directory_required');out.mkdir(mode=0o700)
    store=Store(Path(cfg['state_dir'])/'store.db',readonly=True);store.bind_trusted_epoch(epoch,verify_only=True);reader=coord.configured_owner_reader(cfg)
    report={'schema':'engineering-memory-production-SOP/1','status':'IN_PROGRESS','epoch_id':epoch['epoch_id'],'scope':scope,'artifact_manifest_sha256':args.expected_manifest_sha256,
        'actual_main_model':model,'actual_main_closures':0,'internal_Qwen_draft_calls':0,'registry_create_attempts':0,'sessions':[],
        'source_fixture_only':False,'qualification_corpus_imported':False,'automatic_Skill_execution':False,'execution_authority':False,'training':[],'holdouts':[],'started_unix':time.time()}
    deadline=time.monotonic()+2400;ledger=None
    def fence():
        require(time.monotonic()<deadline,'finite_production_SOP_deadline_exhausted')
        info=native.call('GET','/api/info');owner=process(info['pid']);db=physical(cfg['opencode']['db'])
        require(owner['pid']==epoch['owner']['pid'] and owner['start_ticks']==epoch['owner']['start_ticks'] and owner['exe_sha256']==epoch['owner']['binary_sha256']==info['build']['sha256'] and str(db) in owner['db_fds'],'actual_production_owner_changed')
        require(db.stat().st_dev==epoch['owner']['native_database_device'] and db.stat().st_ino==epoch['owner']['native_database_inode'] and json.loads(native.path.read_text())['id']==epoch['owner']['service_generation'],'actual_native_db_or_registration_changed')
        require(protected_config(native.observe('/api/config',routing_directory),memory_entry,supervisor,require_current=True)==routing and sha(args.config)==config_hash,'provider_routing_or_memory_configuration_changed')
        require(protected_config(native.observe('/api/config',str(root)),memory_entry,supervisor,require_current=True)==task_routing,'production_SOP_task_configuration_changed');resolved_default_model(native,str(root),model)
        require(preserved_plugins(native.observe('/api/plugin',routing_directory)['data'],plan)==nonmemory,'preserved_native_plugin_capability_regression')
        require(digest(sorted(p['id'] for p in native.observe('/api/provider',routing_directory)['data']))==plan['provider_ids_sha256'],'actual_root_provider_inventory_changed')
        require(sha(prepared['validator_path'])==prepared['validator_sha256'] and sha(args.operator)==epoch['owner']['operator_binding_sha256'],'actual_validator_or_operator_bytes_changed')
        require(resolve(cfg['account_id'],str(root)).as_dict()==scope,'production_Git_scope_changed')
    def create(title):
        fence();session=native.create_session(title,str(root),model);sid=session['id'];report['sessions'].append(sid)
        report.setdefault('native_run_client_origins',{})[sid]=(session.get('metadata')or{}).get('opencode.interactive')
        return sid
    def close(sid):
        fence();require(report['actual_main_closures']<4,'bounded_actual_main_closure_count_exhausted');before={m['id'] for m in native.messages(sid)};began=time.monotonic();report['actual_main_closures']+=1
        native.call('POST',f'/api/session/{sid}/prompt',{'text':'Read the actual native Shell terminal output for this new engineering task. Explain its observed transaction, migration failure, rollback and reopened schema/row result, then finish this task. Original host-observed terminal receipt is authoritative. Do not use engineering memory or execute any further commands; narration adds no independent validation.'})
        until=min(deadline,time.monotonic()+300)
        while time.monotonic()<until:
            new=[m for m in native.messages(sid) if m['id'] not in before];idle=[m for m in new if m.get('type')=='idle']
            if idle:
                require(idle[-1].get('outcome')=='succeeded','actual_main_closure_not_successful');assistants=[m for m in new if m.get('type')=='assistant']
                require(assistants and all(model_ref({'model':m.get('model')})==model for m in assistants),'actual_closure_not_using_reviewed_existing_main_model')
                report.setdefault('actual_native_main_usage',[]).append({'session_id':sid,'elapsed_ms':round((time.monotonic()-began)*1000,1),'tokens':[m.get('tokens') for m in assistants],'cost':[m.get('cost') for m in assistants]});break
            time.sleep(.2)
        else:raise ValueError('native_main_closure_deadline_unsettled_no_retry')
        until=min(deadline,time.monotonic()+30)
        while time.monotonic()<until:
            proof=coord.owner_admission(reader,store,sid,scope,epoch)
            if proof['allowed']:fence();return reader.snapshot(sid)
            require(proof['state'] in ('CURRENT','LAGGING'),'native_production_capture_denied:'+proof['state']);time.sleep(.2)
        raise ValueError('fresh_production_native_task_not_CURRENT')
    def captured(sid,command,snapshot,validator=False):
        require(not snapshot['gaps'],'native_production_SOP_owner_gap')
        terminals=[m for m in snapshot['mutations'] if m['row']['type']=='shell' and m['owner_proof']['owner_event_type']=='session.shell.ended' and m['row']['data']['command']==command]
        require(len(terminals)==1,'one_actual_native_terminal_receipt_required');terminal=terminals[0];raw=terminal['row']['data'];require(raw.get('exit')==0,'actual_SQLite_command_failed')
        records=[r for r in store.session_records(sid) if r.get('message_id')==terminal['message_id'] and r['evidence_class']=='TOOL_RESULT'];require(len(records)==1 and records[0]['independent'] is True and not(records[0].get('memory_origin')or records[0].get('derived_from')),'original_native_training_or_holdout_receipt_required')
        if validator:
            identity=(raw.get('metadata')or{}).get('owner_execution_identity')or{}
            require(identity.get('verified') is True and identity.get('observer')=='native_owner' and
                all(identity.get(k)==prepared['validator_sha256'] for k in ('validator_sha256','validator_sha256_before','validator_sha256_after')) and
                identity.get('command_sha256')==hashlib.sha256(command.encode()).hexdigest() and
                identity.get('operator_binding_sha256')==epoch['owner']['operator_binding_sha256'] and records[0].get('execution_identity')==identity,'actual_native_before_after_validator_command_observation_not_verified')
        episodes=[row[0] for row in store.q("SELECT episode_id FROM episodes WHERE session_id=? AND status='current'",(sid,))]
        require(len(episodes)==1 and records[0]['evidence_id'] in store.episode(episodes[0])['member_ids'],'one_original_current_closed_training_or_holdout_episode_required')
        private(out/(sid+'-owner.json'),snapshot)
        return {'session_id':sid,'episode_id':episodes[0],'tool_result_evidence_id':records[0]['evidence_id'],'source_hash':records[0]['source_hash'],'command_sha256':hashlib.sha256(command.encode()).hexdigest()}
    def all_sources_current(sop,holdouts=()):
        for ep_id in [*sop['source_episode_ids'],*holdouts]:
            ep=store.episode(ep_id);require(ep and ep['trust_epoch_id']==epoch['epoch_id'] and ep['status']=='current','original_production_episode_withdrawn')
            require(coord.owner_admission(reader,store,ep['session_id'],scope,epoch)['allowed'],'original_production_source_no_longer_CURRENT')
    try:
        fence();require(all(not (root/name).exists() for name in ('sop-holdout-alpha.json','sop-holdout-beta.json','sop-holdout-task-alpha','sop-holdout-task-beta','production-sop-training-a','production-sop-training-b')),'production_SOP_slots_already_used_no_retry_or_qualification_import')
        for case in ('a','b'):
            sid=create('Production SQLite migration training '+case);command='/usr/bin/python3 '+shlex.quote(str(Path(__file__)))+' --training-case '+case
            native.call('POST',f'/api/session/{sid}/shell',{'command':command});report['training'].append(captured(sid,command,close(sid)))
        draft_driver=packaged(release,manifest,DRAFT_DRIVER);spec=importlib.util.spec_from_file_location('packaged_production_custom_draft',draft_driver);driver=importlib.util.module_from_spec(spec);spec.loader.exec_module(driver)
        draft_out=Path(cfg['state_dir'])/'sop-drafts'/('production-native-'+epoch['epoch_id'][-12:]);fence()
        draft=driver.generate(args.config,[row['episode_id'] for row in report['training']],draft_out,'PRODUCTION');report['internal_Qwen_draft_calls']=draft['model_calls'];require(draft['status']=='PASS_CANONICAL_CUSTOM_DRAFT' and 1<=draft['model_calls']<=2,'no_valid_bounded_original_production_custom_DRAFT')
        sop=json.loads((draft_out/'proposal.json').read_text())['sop'];require(sop['trust_epoch_id']==epoch['epoch_id'] and sop['scope']==scope and tuple(step.get('op') for step in sop['steps'])==OPS,'actual_proposal_not_observed_finite_rollback_procedure')
        from engmem.skills.ledger import SkillLedger,Policy
        from engmem.skills.registry import SkillProvider
        ledger=SkillLedger(cfg['sop']['ledger_path'],store,policy=Policy(**cfg['sop']['validation_policy']));sid,version=sop['skill_id'],sop['version']
        require(not ledger.db.execute('SELECT 1 FROM versions WHERE skill_id=? AND version=?',(sid,version)).fetchone(),'fresh_production_SOP_version_required_no_republication');all_sources_current(sop);ledger.draft(sop);ledger.nominate(sid,version)
        for entry in prepared['commands']:
            hs=create('Production independent SQLite rollback holdout '+entry['case'])
            private(root/('sop-holdout-'+entry['case']+'.json'),{'qualification_only':True,'sop':sop,'sop_hash':digest(sop),'scope':scope,'trust_epoch_id':epoch['epoch_id'],'canonical_session_id':hs})
            fence();native.call('POST',f'/api/session/{hs}/shell',{'command':entry['command']});report['holdouts'].append(captured(hs,entry['command'],close(hs),validator=True))
        holdout_ids=[row['episode_id'] for row in report['holdouts']];receipt_ids=[row['tool_result_evidence_id'] for row in report['holdouts']]
        require(not set(holdout_ids)&set(sop['source_episode_ids']) and not set(receipt_ids)&set(sop['source_evidence_ids']),'training_holdout_not_disjoint')
        fence();all_sources_current(sop,holdout_ids);ledger.validate(sid,version,receipt_ids,holdout_episode_ids=holdout_ids)
        # The operator may keep runtime retrieval disabled until this gate.
        # This local readback config creates no runtime activation or file edit.
        readback_cfg={**cfg,'sop':{**cfg['sop'],'enabled':True}}
        provider=SkillProvider(readback_cfg,store,ledger=ledger);require(provider.registry.instance==cfg['sop']['generation'] and cfg['sop']['generation'].startswith('engmem-prod-'),'fresh_existing_production_registry_generation_required')
        # Persist attempt identity before the single external create; a crash is
        # an ambiguous write requiring explicit read-only reconciliation.
        private(out/'registry-create-attempt.json',{'epoch_id':epoch['epoch_id'],'skill_id':sid,'version':version,'sop_hash':digest(sop),'attempts':1,'no_automatic_retry':True});report['registry_create_attempts']=1
        binding=provider.registry.publish(sop);fence();all_sources_current(sop,holdout_ids);ledger.bind_registry(sid,version,binding);ledger.activate(sid,version)
        found=provider.search(scope,'SQLite migration rollback schema verify');selected=[(item,refs) for item,refs in found if item['skill_id']==sid]
        require(len(selected)==1 and selected[0][0]['status']=='ACTIVE' and selected[0][0]['validated'] is True and selected[0][0]['execution_authority'] is False,'fresh_actual_production_registry_SkillProvider_readback_failed')
        all_sources_current(sop,holdout_ids);fence();report.update(status='PASS_FRESH_PRODUCTION_NATIVE_TRAINING_HOLDOUTS_REAL_REGISTRY_ACTIVE',skill_id=sid,version=version,sop_hash=digest(sop),registry_binding=binding,
            retrieval_source_ids=[r['evidence_id'] for r in selected[0][1]],lifecycle=ledger.summary(),draft_receipt=str(draft_out/'result.json'),native_adapter_recall='REQUIRED_SEPARATE_PRODUCTION_CANARY_SOP_PHASE',finished_unix=time.time())
    except BaseException as exc:
        report.update(status='FAIL_FRESH_PRODUCTION_SOP',error_type=type(exc).__name__,reason=str(exc)[:200]);raise
    finally:
        if ledger:ledger.close()
        store.close();private(out/'result.json',report);print(json.dumps({'status':report['status'],'receipt':str(out/'result.json'),'actual_main_closures':report['actual_main_closures'],'internal_Qwen_draft_calls':report['internal_Qwen_draft_calls'],'registry_create_attempts':report['registry_create_attempts']}))
    return report

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--prepare-bindings',action='store_true');p.add_argument('--self-test',action='store_true');p.add_argument('--directory');p.add_argument('--training-case',choices=('a','b'));p.add_argument('--output')
    for name in ('release','expected-manifest-sha256','config','preparation','operator','handoff','handoff-plan'):p.add_argument('--'+name)
    p.add_argument('--registration');p.add_argument('--execute',action='store_true');p.add_argument('--root-go',action='store_true');a=p.parse_args();os.umask(0o077)
    if a.self_test:
        require(a.output and not(a.execute or a.training_case or a.prepare_bindings),'local_helper_tests_never_execute_production');result=self_test();private(Path(a.output),result);print(json.dumps({'status':result['status'],'checks':len(result['checks']),'model_calls':0}));return
    if a.training_case:
        require(not a.execute and not a.prepare_bindings,'training_task_has_no_model_or_registry_execution');print(json.dumps(training(a.training_case),ensure_ascii=False,separators=(',',':')));return
    if a.prepare_bindings:
        require(not a.execute and a.release and a.expected_manifest_sha256 and a.directory and a.output,'preparation_requires_exact_artifact_and_actual_Git_root');private(Path(a.output),preparation(a.release,a.expected_manifest_sha256,a.directory));print(json.dumps({'status':'PREPARED_NOT_EXECUTED','model_calls':0}));return
    require(a.execute and a.root_go and all(getattr(a,k) for k in ('release','expected_manifest_sha256','config','preparation','operator','handoff','handoff_plan','output','registration')),'explicit_root_GO_exact_packaged_production_bindings_and_native_registration_required');run(a)

if __name__=='__main__':
    try:main()
    except Exception as error:print(json.dumps({'status':'FAIL_PRODUCTION_SOP','error_type':type(error).__name__}));raise SystemExit(1)
