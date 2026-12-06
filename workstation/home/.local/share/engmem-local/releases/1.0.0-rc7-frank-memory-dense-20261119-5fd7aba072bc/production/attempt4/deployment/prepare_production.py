"""Prepare reviewed, fresh production state after immutable artifact gates.

Default writes a private workspace review only. --materialize --execute creates
the fresh production tree and preserves existing accounting rows after exact
source shutdown. --provision --execute creates (never starts) fresh owned
containers/network from the reviewed plan. --finalize-epoch fills the Tencent
binding only after actual T0. No main provider/model/owner configuration changes.
"""
from __future__ import annotations
import argparse
import copy
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time

import container_service as L
import readiness as R
from prepare_owner_handoff import jsonc

BASE=Path(__file__).resolve().parent
REPO=BASE.parents[2]
sys.path.insert(0,str(REPO))
from engmem import config as C,epoch as E
from engmem.scope import resolve,FIELDS

PINNED_PG='pgvector/pgvector@sha256:cd4ccfdaf62cbfeb5c6ee19ef0dd663406d4ed740c320b324d016a90e85385b3'
PRODUCTION=Path.home()/'.local/share/engineering-memory/production'


def load_tool(name,path):
    spec=importlib.util.spec_from_file_location(name,path);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def write(path,value):
    path=Path(path)
    with open(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:
        f.write(value if isinstance(value,str) else json.dumps(value,indent=2)+'\n');f.flush();os.fsync(f.fileno())


def sqlite_rows(path):
    return load_tool('production_snapshot',REPO/'production/tools/full_snapshot.py').sql_fingerprint(L.ordinary(path))


def artifact(path,release,manifest,expected=None):
    p=L.ordinary(path);relative=str(p.relative_to(release))
    actual=L.sha(p)
    if actual!=manifest['files'].get(relative) or (expected is not None and actual!=expected):raise ValueError('qualified_artifact_binding_required')
    return p


def release_archive(path,release,manifest,expected_sha256,manifest_sha256):
    """Bind a post-build external archive to every byte of this exact rc7."""
    p=L.ordinary(path)
    if p.is_relative_to(release):raise ValueError('complete_rc7_archive_must_be_external_to_release')
    if not isinstance(expected_sha256,str) or not re.fullmatch('[a-f0-9]{64}',expected_sha256):
        raise ValueError('explicit_complete_rc7_archive_sha256_required')
    bootstrap_path=artifact(release/'production/tools/restore_runtime.py',release,manifest)
    bootstrap=load_tool('qualified_rc7_archive_bootstrap',bootstrap_path)
    before=bootstrap.identity(p.stat());actual=L.sha(p)
    if actual!=expected_sha256:raise ValueError('complete_rc7_archive_sha256_mismatch')
    if L.sha(release/'MANIFEST.json')!=manifest_sha256:raise ValueError('selected_rc7_manifest_changed')
    details=bootstrap.inspect_archive(p)
    if (details['kind']!='RC7_ARCHIVED_BYTES_ONLY_QUALIFICATION_NOT_REEXECUTED'
            or details['manifest_name']!='MANIFEST.json'
            or details['digests'].get('MANIFEST.json')!=manifest_sha256
            or details['manifest']!=manifest
            or {name:item['sha256'] for name,item in details['files'].items()}!=manifest['files']
            or details['directories']!=set(manifest['directories'])
            or details['executables']!=set(manifest['executables'])
            or details['members']!=(set(manifest['files'])|set(manifest['directories'])|{'MANIFEST.json'})
            or details['manifest'].get('version')!=manifest['version']
            or details['manifest'].get('source_commit')!=manifest['source_commit']
            or any(details['sizes'][name]!=(release/name).stat().st_size for name in manifest['files'])):
        raise ValueError('archive_must_be_complete_exact_selected_rc7')
    if (bootstrap.identity(L.ordinary(p).stat())!=before or L.sha(p)!=actual
            or L.sha(release/'MANIFEST.json')!=manifest_sha256):
        raise ValueError('complete_rc7_archive_changed_during_inspection')
    return {'path':str(p),'sha256':actual,'manifest_sha256':manifest_sha256,
        'version':manifest['version'],'source_commit':manifest['source_commit'],
        'files':len(manifest['files']),'directories':len(manifest['directories']),
        'executables':sorted(details['executables']),'kind':details['kind']}


def recovery_artifacts(spec,release,manifest):
    for name in ('bun','owner-helper.js','opencode','registry_server.ts','package.json','release-archive','restore_runtime.py','restore_postgres_bundle.py'):
        if name not in spec['artifacts']:raise ValueError('complete_actual_recovery_and_registry_artifacts_required')
    for name,path in spec['artifacts'].items():
        if name!='release-archive':artifact(path,release,manifest,spec['artifact_sha256'][name])
    return release_archive(spec['artifacts']['release-archive'],release,manifest,
        spec['artifact_sha256']['release-archive'],spec['artifact_manifest_sha256'])


def validate_release(spec):
    release=Path(spec['release']).absolute();manifest=L.ordinary(release/'MANIFEST.json')
    if L.sha(manifest)!=spec['artifact_manifest_sha256']:raise ValueError('exact_rc7_manifest_required')
    m=json.loads(manifest.read_text())
    tool=load_tool('production_release',release/'production/tools/release.py');tool.REL=release.parent
    import contextlib,io
    with contextlib.redirect_stdout(io.StringIO()):valid=tool.verify(release.name)
    if not valid or not m['version'].startswith('1.0.0-rc7-'):raise ValueError('verified_immutable_rc7_required')
    tests=json.loads(L.ordinary(spec['artifact_tests']).read_text())
    if tests.get('status')!='PASS' or tests.get('tested_from_artifact') is not True or tests.get('artifact_manifest_sha256')!=spec['artifact_manifest_sha256']:
        raise ValueError('actual_packaged_artifact_tests_required')
    return release,m


def runtime_environment(inventory,python_path,required_packages,expected_sha256=None):
    candidates=[item for item in inventory.get('runtimes',[]) if item.get('executable')==str(Path(python_path).absolute())]
    if len(candidates)!=1:raise ValueError('unique_qualified_python_environment_required')
    runtime=candidates[0];p=Path(python_path).absolute()
    if (p.parent.resolve()!=p.parent or not p.is_file()
            or runtime.get('executable_sha256')!=L.sha(p)
            or (expected_sha256 is not None and runtime['executable_sha256']!=expected_sha256)
            or str(p.resolve())!=runtime.get('real_executable')):
        raise ValueError('qualified_python_interpreter_changed')
    roots=runtime.get('site_package_roots',[]);controls=runtime.get('venv_files',{})
    if (not isinstance(roots,list) or not roots or len(set(roots))!=len(roots)
            or not isinstance(controls,dict) or not controls):raise ValueError('complete_python_environment_roots_required')
    venv=p.parent.parent
    if str(venv/'pyvenv.cfg') not in controls:raise ValueError('qualified_python_venv_control_required')
    for value in roots:
        root=Path(value)
        if not root.is_absolute() or root.resolve()!=root or not root.is_dir() or not root.is_relative_to(venv):raise ValueError('physical_python_site_package_root_required')
    observed_controls={str(venv/'pyvenv.cfg')}
    for root in map(Path,roots):
        observed_controls.update(str(p) for p in root.glob('*.pth'))
        observed_controls.update(str(root/name) for name in ('sitecustomize.py','usercustomize.py') if (root/name).exists() or (root/name).is_symlink())
    if set(controls)!=observed_controls:raise ValueError('qualified_python_environment_control_inventory_changed')
    for path,digest in controls.items():
        if not Path(path).is_relative_to(venv):raise ValueError('qualified_python_environment_control_scope_required')
        if L.sha(L.ordinary(path))!=digest:raise ValueError('qualified_python_environment_control_changed')
    packages=runtime.get('packages',{})
    if not all(name in packages and packages[name].get('files') and packages[name].get('version') for name in required_packages):
        raise ValueError('qualified_python_required_dependencies_missing')
    for name,package in packages.items():
        if package.get('status')=='NOT_INSTALLED':continue
        files=package.get('files');location=package.get('location')
        if (not isinstance(files,dict) or not files or package.get('file_count')!=len(files)
                or package.get('files_sha256')!=hashlib.sha256(json.dumps(files,sort_keys=True).encode()).hexdigest()
                or location not in roots):raise ValueError('complete_qualified_python_package_inventory_required')
        for relative,digest in files.items():
            dependency=Path(relative)
            if dependency.is_absolute() or '..' in dependency.parts or dependency.as_posix()!=relative or relative in ('','.'):raise ValueError('qualified_python_relative_dependency_path_required')
            if L.sha(L.ordinary(Path(location)/dependency))!=digest:raise ValueError('qualified_python_dependency_changed')
    return runtime


def validate_counter(spec,release,manifest,source):
    counter=spec['backend_tokenizer'];frame=spec['frame_tokenizer']
    if not counter.get('files') or not counter.get('identity'):raise ValueError('backend_cpu_tokenizer_inventory_required')
    for path,sha in counter['files'].items():artifact(path,release,manifest,sha)
    for key in ('source_root','tokenizer_dir'):
        p=Path(counter[key]).absolute()
        if p.resolve()!=p or not p.is_dir() or not p.is_relative_to(release):raise ValueError('relocated_packaged_cpu_frontend_required')
    python=spec['python']
    inventory=json.loads(artifact(python['inventory'],release,manifest,python['inventory_sha256']).read_text())
    runtime_environment(inventory,python['path'],('tokenizers','jedi','parso'),python['sha256'])
    runtime_environment(inventory,counter['python'],('jinja2','MarkupSafe','regex'))
    old=jsonc(L.ordinary(Path(source['opencode']['tokenizer_config']).expanduser()).read_text())['tokenizer']['families']
    families=frame['tokenizer']['families']
    if set(old)!=set(families) or any(old[n].get('models')!=families[n].get('models') for n in old):
        raise ValueError('frame_model_family_mapping_must_be_preserved')
    for f in families.values():artifact(f['path'],release,manifest,f['sha256'])


def validate_bindings(spec,account,release,manifest):
    bindings=json.loads(L.ordinary(spec['scope_bindings']).read_text())
    operators=json.loads(L.ordinary(spec['operator_bindings']).read_text())
    if not bindings or spec['sop_scope_directory'] not in bindings:raise ValueError('explicit_native_production_scopes_required')
    registry=json.loads(R.REGISTRATION.read_text());info=R.native_get(registry,'/api/info');owner=R.process(info['pid'])
    if registry['pid']!=owner['pid'] or info['build']['sha256']!=owner['exe_sha256'] or spec['native_db'] not in owner['db_fds']:
        raise ValueError('actual_managed_native_identity_required')
    probes=json.loads(L.ordinary(spec['native_binding_probes']).read_text())
    if probes.get('status')!='PASS' or probes.get('configuration_observations_only') is not True:
        raise ValueError('native_binding_probes_are_configuration_observations_only')
    for directory,b in bindings.items():
        path=Path(directory)
        if path.resolve()!=path or not path.is_dir() or b['scope']!=resolve(account,directory).as_dict() or not set(FIELDS)<=set(b['scope']):
            raise ValueError('actual_seven_field_scope_tuple_required')
        probe=probes['bindings'][directory]
        if any(probe[k]!=b[k] for k in ('owner_project_id','scope','git')):raise ValueError('native_scope_probe_binding_mismatch')
        if not re.fullmatch('ses_[A-Za-z0-9]+',probe['session_id']):raise ValueError('actual_native_probe_session_id_required')
        session=R.native_get(registry,'/api/session/'+probe['session_id'])
        project,observed_directory=native_session_binding(session)
        if project!=b['owner_project_id'] or observed_directory!=directory:raise ValueError('actual_native_probe_session_tuple_mismatch')
    if operators.get('version')!=1 or not operators.get('commands'):raise ValueError('fresh_native_validator_bindings_required')
    for command,entry in operators['commands'].items():
        if not re.fullmatch('[a-f0-9]{64}',command) or entry['directory'] not in bindings:raise ValueError('native_operator_scope_required')
        artifact(entry['validator_path'],release,manifest,entry['validator_sha256'])
    return bindings,operators,owner


def native_session_binding(value):
    if not isinstance(value,dict):raise ValueError('actual_native_session_shape_required')
    value=value.get('data',value)
    if not isinstance(value,dict):raise ValueError('actual_native_session_shape_required')
    value=value.get('info',value)
    if not isinstance(value,dict):raise ValueError('actual_native_session_shape_required')
    project=value.get('projectID');directory=value.get('directory')
    if 'location' in value:
        location=value['location']
        if not isinstance(location,dict) or not isinstance(location.get('directory'),str):raise ValueError('actual_native_session_location_required')
        if directory is not None and directory!=location['directory']:raise ValueError('ambiguous_native_session_directory')
        directory=location['directory']
    if not isinstance(project,str) or not project or not isinstance(directory,str) or not directory:
        raise ValueError('actual_native_session_project_directory_required')
    return project,directory


def source_stopped(spec):
    mode=spec['accounting'].get('mode','candidate_stop')
    if mode=='offline_union':return offline_union_source(spec)
    if mode!='candidate_stop':raise ValueError('explicit_accounting_source_mode_required')
    receipt=json.loads(L.ordinary(spec['accounting']['stopped_receipt']).read_text())
    if L.sha(spec['accounting']['stopped_receipt'])!=spec['accounting']['stopped_receipt_sha256'] or receipt.get('status')!='PASS_SOURCE_MEMORY_CANDIDATE_STOPPED':
        raise ValueError('explicit_source_shutdown_receipt_required')
    if len(receipt.get('containers',[]))<2 or not {'hindsight-pg','hindsight-api'}<={b.get('kind') for b in receipt['containers']}:
        raise ValueError('explicit_source_pg_api_shutdown_identities_required')
    for binding in receipt['containers']:
        d=L.inspect(binding['container_id'])
        if d['Id']!=binding['container_id'] or d['Image']!=binding['image_id'] or d['State']['Running']:
            raise ValueError('source_memory_container_must_remain_stopped')
    gate=receipt['gate_process']
    try:live=R.process(gate['pid'])
    except FileNotFoundError:live=None
    if live and live['start_ticks']==gate['start_ticks']:raise ValueError('source_memory_gate_must_remain_stopped')
    L.quiescent(spec['accounting']['jobs'])
    for name in ('jobs','global'):
        binding=receipt['accounting'][name]
        if binding['path']!=spec['accounting'][name] or binding['rows']!=sqlite_rows(binding['path']):
            raise ValueError('quiescent_source_accounting_receipt_changed')


def union_encoded(value):
    def pack(v):
        if isinstance(v,bytes):return {'sqlite_blob_hex':v.hex()}
        if isinstance(v,(list,tuple)):return [pack(x) for x in v]
        if isinstance(v,dict):return {k:pack(x) for k,x in v.items()}
        return v
    return json.dumps(pack(value),sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()


def union_inventory(root):
    root=Path(root).absolute()
    if root.resolve()!=root or not root.is_dir():raise ValueError('physical_offline_union_source_directory_required')
    result={}
    for p in sorted(root.iterdir()):
        p=L.ordinary(p);s=p.stat()
        result[p.name]={'sha256':L.sha(p),'bytes':s.st_size,'device':s.st_dev,'inode':s.st_ino,
            'mtime_ns':s.st_mtime_ns,'ctime_ns':s.st_ctime_ns,'mode':stat.S_IMODE(s.st_mode)}
    return result


def union_sql(path):
    """Read a complete private standalone DB, never an original WAL source."""
    path=L.ordinary(path);before=union_inventory(path.parent)
    if any(Path(str(path)+s).exists() for s in ('-wal','-shm','-journal')):
        raise ValueError('offline_union_standalone_database_without_sidecars_required')
    result={};fingerprints={}
    db=sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True)
    try:
        db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
        if db.execute('PRAGMA quick_check').fetchone()!=('ok',):raise ValueError('offline_union_SQL_integrity_required')
        schema=db.execute("SELECT type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        if any(row[0] not in ('table','index') for row in schema):raise ValueError('offline_union_trigger_or_view_rejected')
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall():
            if not re.fullmatch('[A-Za-z_][A-Za-z0-9_]*',name):raise ValueError('offline_union_SQL_identifier_required')
            quoted='"'+name+'"';columns=[r[1] for r in db.execute('PRAGMA table_info('+quoted+')')]
            if any(not re.fullmatch('[A-Za-z_][A-Za-z0-9_]*',c) for c in columns):raise ValueError('offline_union_SQL_column_required')
            rows=db.execute('SELECT * FROM '+quoted).fetchall()
            if len(rows)>50000:raise ValueError('offline_union_SQL_inventory_budget')
            rows.sort(key=union_encoded)
            result[name]={'columns':columns,'rows':rows,'count':len(rows),'sha256':hashlib.sha256(union_encoded(rows)).hexdigest()}
            digest=hashlib.sha256();order=','.join('"'+c+'"' for c in columns)
            for row in db.execute('SELECT * FROM '+quoted+' ORDER BY '+order):
                raw=json.dumps([{'blob_hex':v.hex()} if isinstance(v,bytes) else v for v in row],separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()
                digest.update(len(raw).to_bytes(8,'big'));digest.update(raw)
            fingerprints[name]={'rows':len(rows),'sha256':digest.hexdigest()}
    finally:db.rollback();db.close()
    if before!=union_inventory(path.parent):raise ValueError('offline_union_standalone_files_changed_during_read')
    return result,fingerprints


def union_unit_stopped(name):
    if not isinstance(name,str) or not re.fullmatch('(?:engmem-qual-|engineering-memory-)[A-Za-z0-9_.@-]+',name):
        raise ValueError('explicit_memory_source_unit_required')
    result=subprocess.run(['systemctl','--user','show',name,'--property=ActiveState','--property=SubState','--property=MainPID'],capture_output=True,text=True,timeout=8)
    if result.returncode or len(result.stdout)>4096:raise ValueError('offline_union_source_unit_observation_failed')
    value=dict(line.split('=',1) for line in result.stdout.splitlines() if '=' in line)
    if value.get('ActiveState') not in ('inactive','failed') or value.get('MainPID')!='0':
        raise ValueError('offline_union_source_unit_must_remain_stopped')


def union_process_stopped(binding):
    if type(binding.get('pid')) is not int or type(binding.get('start_ticks')) is not int:
        raise ValueError('offline_union_exact_stopped_process_identity_required')
    try:live=R.process(binding['pid'])
    except FileNotFoundError:return
    if live['start_ticks']==binding['start_ticks']:raise ValueError('offline_union_source_process_must_remain_stopped')


def offline_union_source(spec):
    """Admit an actual offline union as inherited accounting, not a candidate STOP."""
    account=spec['accounting'];binding=account['offline_union'];files={}
    def pinned(pin,name,role='OFFLINE_ACCOUNTING_CONTROL_EVIDENCE_NOT_RC7_RUNTIME'):
        if set(pin)!={'path','sha256'} or not re.fullmatch('[a-f0-9]{64}',pin.get('sha256','')):
            raise ValueError('explicit_offline_union_file_pin_required')
        p=L.ordinary(pin['path'])
        if L.sha(p)!=pin['sha256']:raise ValueError('offline_union_provenance_file_changed')
        if Path(name).name!=name or name in files:raise ValueError('unique_flat_offline_union_provenance_name_required')
        files[name]={'path':str(p),'sha256':pin['sha256'],'source_role':role}
        return p
    def document(pin,name):return json.loads(pinned(pin,name).read_text())
    receipt_path=pinned({'path':account['stopped_receipt'],'sha256':account['stopped_receipt_sha256']},'union-result.json')
    receipt=json.loads(receipt_path.read_text());workspace=receipt_path.parent
    if (receipt.get('status')!='PASS_OFFLINE_ACCOUNTING_UNION_SOURCE_FILES_AND_ALL_SQL_ROWS_SEALED'
            or receipt.get('models')!=0 or receipt.get('source_databases_edited') is not False
            or receipt.get('source_files_preserved') is not True
            or receipt.get('activation')!='NOT_PERFORMED; no live path replaced'):
        raise ValueError('actual_unactivated_offline_accounting_union_receipt_required')
    approval=document(binding['approval'],'root-union-approval.json');dry=document(binding['dry_plan'],'approved-dry-plan.json')
    operator=pinned(binding['operator'],'union-operator.py','OFFLINE_ACCOUNTING_OPERATOR_SOURCE_NOT_RC7_RUNTIME')
    if (receipt['approval_sha256']!=binding['approval']['sha256']
            or approval.get('schema')!='engineering-memory-offline-accounting-union-approval/1'
            or approval.get('action')!='OFFLINE_ACCOUNTING_UNION_ONLY' or approval.get('model_writers_stopped') is not True
            or approval['dry_plan_path']!=binding['dry_plan']['path'] or approval['dry_plan_sha256']!=binding['dry_plan']['sha256']
            or approval['operator_path']!=str(operator) or approval['operator_sha256']!=binding['operator']['sha256']
            or dry.get('schema')!='engineering-memory-offline-accounting-union-plan/1'
            or dry.get('status')!='DRY_PLAN_NO_SOURCE_WRITES_OR_MODELS' or dry.get('models')!=0
            or receipt['inputs']!=dry['inputs'] or receipt['totals']!=dry['totals']
            or receipt['totals']!=approval['expected_union_totals']):
        raise ValueError('offline_union_approval_dry_operator_chain_required')
    if approval.get('independent_review'):document(approval['independent_review'],'independent-union-review.json')
    actual_dry=pinned({'path':str(workspace/'dry-plan.json'),'sha256':binding['dry_plan']['sha256']},'executed-dry-plan.json')
    if json.loads(actual_dry.read_text())!=dry:raise ValueError('offline_union_executed_dry_plan_mismatch')
    stops=binding['stop_receipts']
    if len(stops)!=2 or {v.get('role') for v in stops}!={'candidate','production'}:
        raise ValueError('offline_union_two_distinct_STOP_scopes_required')
    expected={(p['path'],p['sha256']) for p in approval['stop_receipts']}
    if {(p['path'],p['sha256']) for p in stops}!=expected or len(expected)!=2:
        raise ValueError('offline_union_exact_Root_STOP_pins_required')
    proofs={p['role']:document({'path':p['path'],'sha256':p['sha256']},p['role']+'-stop.json') for p in stops}
    original_fingerprints={};names={'jobs':'jobs.db','global':'llm-gate-ledger.sqlite3'}
    for role in ('candidate','production'):
        original_fingerprints[role]={};inputs=receipt['inputs'][role]
        for name,given in inputs.items():
            if name not in names.values():raise ValueError('offline_union_exact_two_source_databases_required')
            source=L.ordinary(given['path']);inventory=union_inventory(source.parent)
            if inventory!=given['original_directory_inventory']:raise ValueError('offline_union_original_raw_source_changed')
            for raw_name,metadata in inventory.items():
                flat=role+'-source-'+raw_name
                if flat not in files:pinned({'path':str(source.parent/raw_name),'sha256':metadata['sha256']},flat,'ORIGINAL_ACCOUNTING_RAW_BYTES_NOT_RC7_RUNTIME')
            for raw_name,metadata in given['raw_component_files'].items():
                if raw_name not in inventory or metadata!=inventory[raw_name]:raise ValueError('offline_union_raw_component_binding_required')
                p=workspace/(role+'-sealed')/raw_name
                if p.stat().st_mode&0o777!=0o400:raise ValueError('offline_union_original_seal_mode_required')
                pinned({'path':str(p),'sha256':metadata['sha256']},role+'-sealed-'+raw_name,'SEALED_ORIGINAL_ACCOUNTING_RAW_BYTES_NOT_RC7_RUNTIME')
            saved=workspace/(role+'-sealed')/(name+'.sql-rows.json');record=document({'path':str(saved),'sha256':L.sha(L.ordinary(saved))},role+'-'+name+'-sql-rows.json')
            normal=L.ordinary(record['normalized_path'])
            if (normal!=workspace/(role+'-normalized')/name or L.sha(normal)!=given['normalized_standalone_sha256']
                    or record['path']!=given['path'] or record['raw_component_files']!=given['raw_component_files']):
                raise ValueError('offline_union_complete_normalized_source_binding_required')
            pinned({'path':str(normal),'sha256':given['normalized_standalone_sha256']},role+'-normalized-'+name,
                'PRIVATE_COMPLETE_SQL_DERIVATIVE_NOT_RC7_RUNTIME')
            tables,original_fingerprints[role][name]=union_sql(normal)
            if {t:{'count':v['count'],'sha256':v['sha256']} for t,v in tables.items()}!=given['table_rows']:
                raise ValueError('offline_union_all_origin_SQL_tables_changed')
            if {t:{'count':v['count'],'sha256':v['rows_sha256']} for t,v in record['tables'].items()}!=given['table_rows']:
                raise ValueError('offline_union_sealed_SQL_record_changed')
            for t,v in record['tables'].items():
                if (v['columns']!=tables[t]['columns'] or union_encoded(v['rows'])!=union_encoded(tables[t]['rows'])
                        or hashlib.sha256(union_encoded(v['rows'])).hexdigest()!=v['rows_sha256']):
                    raise ValueError('offline_union_full_SQL_origin_record_required')
    candidate=proofs['candidate'];production=proofs['production']
    candidate_root=Path(receipt['inputs']['candidate']['jobs.db']['path']).parents[1].parent
    production_root=Path(receipt['inputs']['production']['jobs.db']['path']).parent.parent
    if (candidate.get('schema')!='engineering-memory-candidate-generation-stop/1'
            or candidate.get('status')!='PASS_PREVIOUS_EPOCH_STOPPED_ALL_STATE_PRESERVED'
            or candidate['previous_epoch_out']!=str(candidate_root)
            or candidate['ledger_before']!=candidate['ledger_after'] or candidate['ledger_fingerprints_before']!=candidate['ledger_fingerprints_after']
            or candidate['ledger_after']['active_jobs'] or candidate['ledger_after']['unsettled_calls']
            or original_fingerprints['candidate']!=candidate['ledger_fingerprints_after']):
        raise ValueError('offline_union_candidate_STOP_scope_and_complete_SQL_required')
    if (production.get('schema')!='engineering-memory-exact-production-generation-stop/1'
            or production.get('status')!='PASS_EXACT_CURRENT_MEMORY_GENERATION_STOPPED_DATA_AND_ALL_ACCOUNTING_PRESERVED'
            or production['generation']!=production_root.name or production['before']['production_root']!=str(production_root)
            or not all(production.get(k) is True for k in ('all_jobs_and_global_quiescent_before_after','all_accounting_rows_and_charges_unchanged','all_owned_memory_processes_and_containers_stopped'))
            or any(production['accounting_after'][key]['path']!=receipt['inputs']['production'][name]['path']
                or production['accounting_after'][key]['tables']!=original_fingerprints['production'][name] for key,name in names.items())):
        raise ValueError('offline_union_production_STOP_scope_and_complete_SQL_required')
    union_process_stopped(candidate['native'])
    for unit in candidate['units_after']:union_unit_stopped(unit)
    for unit,entry in production['before']['process_units'].items():union_process_stopped(entry['process']);union_unit_stopped(unit)
    descriptors=[]
    for index,pin in enumerate(binding['candidate_container_descriptors']):
        d=document(pin,'candidate-container-'+str(index)+'.json');descriptors.append(d)
    if (len(descriptors)<2 or {d['container_id'] for d in descriptors}!=set(candidate['containers'])
            or not {'hindsight-api','hindsight-pg'}<={d.get('kind') for d in descriptors}):
        raise ValueError('offline_union_exact_candidate_container_descriptors_required')
    for index,entry in enumerate(production['before']['containers']):
        d=document({'path':entry['descriptor'],'sha256':entry['descriptor_sha256']},'production-container-'+str(index)+'.json')
        if d['container_id']!=entry['container_id'] or d['image_id']!=entry['image_id']:raise ValueError('offline_union_production_container_binding_required')
        descriptors.append(d)
    for d in descriptors:
        if d.get('schema')!='engineering-memory-owned-container/1':raise ValueError('offline_union_owned_container_descriptor_required')
        observed=L.inspect(d['container_id']);L.verify(observed,d)
        if observed['State']['Running']:raise ValueError('offline_union_source_container_must_remain_stopped')
    actual_tables={};sql={}
    for key,name in names.items():
        target=L.ordinary(account[key]);dest=receipt['destination'][name]
        if target!=workspace/'merged'/name or str(target)!=dest['path'] or L.sha(target)!=dest['sha256']:
            raise ValueError('offline_union_standalone_destination_bytes_required')
        sql[name],_=union_sql(target);actual_tables[name]={t:{'count':v['count'],'sha256':v['sha256']} for t,v in sql[name].items()}
        wanted={t:{'count':v['union'],'sha256':v['union_rows_sha256']} for t,v in dry['unions'][name].items()}
        if actual_tables[name]!=receipt['tables'][name] or actual_tables[name]!=wanted:raise ValueError('offline_union_all_destination_SQL_tables_required')
    jobs=sql['jobs.db'];glob=sql['llm-gate-ledger.sqlite3']['reservation'];calls=jobs['calls'];col=calls['columns'];callmap={r[col.index('reservation_id')]:r for r in calls['rows']}
    events=[json.loads(r[glob['columns'].index('event')]) for r in glob['rows']]
    if (any(r[jobs['jobs']['columns'].index('status')]=='ACTIVE' for r in jobs['jobs']['rows'])
            or any(r[col.index('status')]!='SETTLED' for r in calls['rows'])
            or any(r[glob['columns'].index('state')]!='completed' for r in glob['rows'])
            or len(events)!=len(callmap) or {e['job_reservation_id'] for e in events}!=set(callmap)
            or any(e['job_id']!=callmap[e['job_reservation_id']][col.index('job_id')] for e in events)):
        raise ValueError('offline_union_all_jobs_calls_and_global_reservations_quiescent_required')
    totals={'global_reservations':len(events),'logical_calls':len(callmap),'charged_tokens':sum(r[glob['columns'].index('charged')] for r in glob['rows'])}
    if totals!=receipt['totals']:raise ValueError('offline_union_complete_charged_totals_required')
    mapping=pinned({'path':str(workspace/'event-origin-storage-index-mapping.json'),'sha256':receipt['event_index_mapping_sha256']},'event-origin-storage-index-mapping.json')
    if len(json.loads(mapping.read_text()))!=sum(receipt['inputs'][role]['jobs.db']['table_rows']['job_events']['count'] for role in ('candidate','production')):
        raise ValueError('offline_union_all_origin_event_mapping_required')
    # Full provenance is inherited private evidence; these bytes are not a new
    # qualified runtime, a canonical memory corpus, or a source STOP assertion.
    return {'mode':'offline_union','receipt_sha256':account['stopped_receipt_sha256'],'totals':totals,'files':files}


def copy_union_provenance(source,root):
    target=root/'accounting/provenance';target.mkdir(mode=0o700)
    files={}
    for name,item in source['files'].items():
        path=L.ordinary(item['path']);before=path.stat()
        if L.sha(path)!=item['sha256']:raise ValueError('offline_union_provenance_changed_before_copy')
        with path.open('rb') as src,open(os.open(target/name,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as dst:
            shutil.copyfileobj(src,dst,1<<20);dst.flush();os.fsync(dst.fileno())
        after=path.stat()
        if (L.sha(path)!=item['sha256'] or L.sha(target/name)!=item['sha256']
                or any(getattr(before,k)!=getattr(after,k) for k in ('st_dev','st_ino','st_size','st_mtime_ns','st_ctime_ns'))):
            raise ValueError('offline_union_provenance_changed_during_copy')
        files[name]={'sha256':item['sha256'],'bytes':after.st_size,'source_role':item['source_role']}
    value={'schema':'engineering-memory-inherited-accounting-provenance/1','mode':'offline_union',
        'status':'INHERITED_ACCOUNTING_EVIDENCE_ONLY_NOT_RC7_RUNTIME_OR_MEMORY_CORPUS',
        'union_receipt_sha256':source['receipt_sha256'],'totals':source['totals'],'files':files}
    write(target/'PROVENANCE.json',value)
    return value


def production_budget(value):
    if type(value) is not int or not 1_000_000<=value<=2_000_000:raise ValueError('explicit_bounded_production_daily_policy_required')
    return value


def sop_policy(spec,operators):
    policy=spec['sop_validation_policy'];directory=spec['sop_scope_directory']
    if not (Path(directory)/'.git').is_dir() or policy.get('min_training_successes',0)<2 or policy.get('min_holdout_successes',0)<2:
        raise ValueError('fresh_git_scope_two_native_training_and_holdouts_required')
    recipes=policy.get('validator_recipes',{})
    if len(recipes)<2 or len({r['command_sha256'] for r in recipes.values()})<2:raise ValueError('disjoint_native_holdout_recipe_bindings_required')
    for recipe in recipes.values():
        entry=operators['commands'].get(recipe['command_sha256'])
        if not entry or entry['directory']!=directory or entry['validator_sha256']!=recipe['validator_sha256']:
            raise ValueError('operator_and_skill_validator_recipe_mismatch')
    return policy


def cloud_backend(spec,release,manifest):
    """Explicit hosted memory-model binding; absent means the local Qwen backend."""
    b=spec.get('model_backend')
    if b is None:return None
    if (b.get('kind')!='cloud-openai' or not re.fullmatch(r'https://[A-Za-z0-9.-]+(/[A-Za-z0-9._/-]*)?',b.get('endpoint') or '')
            or not re.fullmatch(r'[A-Za-z0-9._-]{1,80}',b.get('model') or '') or type(b.get('quiet_seconds')) is not int
            or not 0<=b['quiet_seconds']<=300):
        raise ValueError('explicit_cloud_memory_model_binding_required')
    tok=b.get('tokenizer') or {}
    path=artifact(tok.get('path',''),release,manifest,tok.get('sha256'))
    credential=L.ordinary(b.get('credential_source',''))
    if credential.stat().st_mode&0o077 or not credential.read_text().strip():raise ValueError('private_cloud_credential_source_required')
    return {**b,'tokenizer':{'path':str(path),'sha256':tok['sha256'],'identity':'cloud-body-estimate:'+tok['sha256']}}


def model_selection(spec,release,manifest,backend):
    """User-switchable memory models (OpenCode bottom-bar Memory item); absent means only model_backend.

    Choices are hosted OpenAI-compatible backends (private credential, packaged pinned tokenizer,
    explicit wire options per Thinking variant) or the local Qwen (its gateway's idle admission and
    the packaged native counter, no thinking). Routes name providers whose models OpenCode itself
    calls ("all", or "free"); a routed model OpenCode pins a tokenizer for is bounded with that
    packaged file. The default is model_backend itself.
    """
    m=spec.get('model_selection')
    if m is None:return None
    if not backend:raise ValueError('memory_model_selection_requires_hosted_backend')
    for key in ('controls','status'):
        if not Path(m.get(key) or '').is_absolute():raise ValueError('absolute_memory_selection_paths_required')
    choices={};credentials={}
    for index,(ref,c) in enumerate(sorted((m.get('choices') or {}).items())):
        kind=c.get('kind','direct')
        if (not re.fullmatch(r'[A-Za-z0-9._-]{1,80}/[A-Za-z0-9._-]{1,80}',ref) or kind not in ('direct','local')
                or not re.fullmatch(r'[A-Za-z0-9._-]{1,80}',c.get('model') or '')
                or not isinstance(c.get('variants'),dict) or not c['variants']
                or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,32}',v) or not isinstance(w,dict) for v,w in c['variants'].items())
                or c.get('default_variant') not in c['variants']):
            raise ValueError('explicit_memory_model_choice_required')
        if kind=='local':
            # Only the qualified no-thinking local path: the gate sends enable_thinking false itself.
            local=r'http://127\.0\.0\.1:[0-9]{2,5}'
            if (not re.fullmatch(local,c.get('backend') or '') or not re.fullmatch(local+r'/[A-Za-z0-9/_-]+',c.get('gateway_status') or '')
                    or not re.fullmatch(r'[A-Za-z0-9._-]{1,80}',c.get('gateway_model') or '') or c['variants']!={'none':{}}
                    or type(c.get('quiet_seconds')) is not int or not 0<=c['quiet_seconds']<=300):
                raise ValueError('explicit_local_memory_model_required')
            choices[ref]={'kind':'local','backend':c['backend'],'model':c['model'],'gateway_status':c['gateway_status'],
                'gateway_model':c['gateway_model'],'quiet_seconds':c['quiet_seconds'],'tokenizer':spec['backend_tokenizer'],
                'default_variant':'none','variants':{'none':{}}}
            continue
        if not re.fullmatch(r'https://[A-Za-z0-9.-]+(/[A-Za-z0-9._/-]*)?',c.get('endpoint') or ''):
            raise ValueError('explicit_memory_model_choice_required')
        tok=c.get('tokenizer') or {}
        path=artifact(tok.get('path',''),release,manifest,tok.get('sha256'))
        credential=L.ordinary(c.get('credential_source',''))
        if credential.stat().st_mode&0o077 or not credential.read_text().strip():raise ValueError('private_cloud_credential_source_required')
        credentials[ref]=str(credential)
        choices[ref]={'backend':c['endpoint'],'model':c['model'],'credential_file':'llm-backend-'+str(index)+'.credential',
            'tokenizer':{'path':str(path),'sha256':tok['sha256'],'identity':'cloud-body-estimate:'+tok['sha256']},
            'default_variant':c['default_variant'],'variants':c['variants']}
    if len({c['model'] for c in choices.values()})!=len(choices):raise ValueError('memory_model_ids_must_be_unique')
    if sum(c.get('kind')=='local' for c in choices.values())>1:raise ValueError('one_local_memory_model_at_most')
    default=choices.get(m.get('default'))
    if (default is None or default.get('kind')=='local' or default['backend']!=backend['endpoint'] or default['model']!=backend['model']
            or default['tokenizer']!=backend['tokenizer'] or credentials[m['default']]!=str(L.ordinary(backend['credential_source']))):
        raise ValueError('memory_model_default_must_be_model_backend')
    result={'controls':m['controls'],'status':m['status'],'default':m['default'],'choices':choices}
    routes=m.get('routes') or {}
    if routes:
        providers={ref.split('/')[0] for ref in choices}
        if any(not re.fullmatch(r'[A-Za-z0-9._-]{1,80}',p) or r!={'filter':r.get('filter')} or r.get('filter') not in ('all','free') or p in providers
               for p,r in routes.items()):
            raise ValueError('explicit_memory_model_routes_required')
        oc=m.get('opencode') or {}
        if Path(oc.get('registry') or '')!=R.REGISTRATION or not Path(oc.get('catalog_directory') or '').is_absolute():
            raise ValueError('managed_opencode_registration_required')
        families={}
        for f in spec['frame_tokenizer']['tokenizer']['families'].values():
            for ref in f.get('models',[]):
                if ref.split('/')[0] in routes:
                    families[ref]={'path':str(artifact(f['path'],release,manifest,f['sha256'])),'sha256':f['sha256'],'identity':'cloud-body-estimate:'+f['sha256']}
        result.update(routes={p:{'filter':r['filter']} for p,r in sorted(routes.items())},
                      opencode={'registry':str(R.REGISTRATION),'catalog_directory':oc['catalog_directory'],'catalog_seconds':30},
                      tokenizer_families=families)
    return result,credentials


def api_environment(spec,namespace,gateway):
    path=L.ordinary(spec['api_environment_file'])
    if L.sha(path)!=spec['api_environment_sha256']:raise ValueError('qualified_api_environment_changed')
    env={}
    for line in path.read_text().splitlines():
        if not line or line.startswith('#'):continue
        k,v=line.split('=',1)
        if '\r' in k+v or not re.fullmatch('[A-Z0-9_]+',k):raise ValueError('single_line_private_environment_required')
        env[k]=v
    for k,v in {'ENGMEM_REQUIRE_JOBS':'true','ENGMEM_JOB_LEDGER_ROOT':'/job-state','ENGMEM_JOB_LEDGER_PATH':'/job-state/jobs.db',
        'HINDSIGHT_API_LLM_MAX_RETRIES':'0','HINDSIGHT_API_LLM_MAX_CONCURRENT':'1','HINDSIGHT_API_ENABLE_AUTO_CONSOLIDATION':'false',
        'HINDSIGHT_API_EMBEDDINGS_ONNX_DEVICE':'cpu','CUDA_VISIBLE_DEVICES':'','HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1','DO_NOT_TRACK':'1'}.items():
        if env.get(k)!=v:raise ValueError('qualified_offline_singleflight_api_policy_required')
    env.update(HINDSIGHT_API_DATABASE_SCHEMA='public',HINDSIGHT_API_WORKER_ID=namespace,
        ENGMEM_JOB_GATE_URL='http://'+gateway+':'+str(spec['ports']['gate']),
        HINDSIGHT_API_LLM_BASE_URL='http://'+gateway+':'+str(spec['ports']['gate'])+'/v1')
    if spec.get('model_backend'):env['HINDSIGHT_API_LLM_MODEL']=spec['model_backend']['model']
    return env


def reflect_tokenizer_root(env,release,manifest):
    # Reflect budgets its context in the gate's own tokens; mount exactly the packaged files the env pins.
    if env.get('ENGMEM_REFLECT_TOKENIZER_DIR')!='/engmem/qwen-native':raise ValueError('qualified_reflect_tokenizer_mount_required')
    pins=json.loads(env.get('ENGMEM_REFLECT_TOKENIZER_SHA256') or '{}')
    if set(pins)!={'Strata/tools/strata_tokenizer.py','tokenizer/vocab.json','tokenizer/merges.txt','tokenizer/token_type.json'}:
        raise ValueError('qualified_reflect_tokenizer_pins_required')
    root=release/'tokenizers/qwen-native'
    for name,digest in pins.items():artifact(root/name,release,manifest,digest)
    return root


def review(spec):
    if spec.get('native_registration'):R.REGISTRATION=L.ordinary(spec['native_registration'])
    if spec.get('native_service_config'):R.SERVICE_CONFIG=L.ordinary(spec['native_service_config'])
    release,manifest=validate_release(spec);source=C.load(L.ordinary(spec['source_config']))
    gate_source=C.load(L.ordinary(spec['source_gate_config']))
    validate_counter(spec,release,manifest,source)
    bindings,operators,owner=validate_bindings(spec,source['account_id'],release,manifest)
    backend=cloud_backend(spec,release,manifest)
    g=copy.deepcopy(gate_source['llm_gate'])
    if any(g.get(k)!=v for k,v in {'require_jobs':True,'quiet_seconds':45,'hold_seconds':60,'max_tokens':3200,'max_prompt_tokens':12000,'request_timeout_seconds':90}.items()):
        raise ValueError('qualified_job_singleflight_policy_required')
    if backend:
        # Hosted memory model: no shared local model, gateway or process identity to bind.
        for k in ('gateway_status','gateway_model','expected_identity'):g.pop(k,None)
        g.update(backend_kind='cloud-openai',backend=backend['endpoint'],model=backend['model'],
                 credential_file='llm-backend.credential',quiet_seconds=backend['quiet_seconds'])
    else:
        qwen=spec['qwen_identity']
        if any(R.process(p['pid'])['start_ticks']!=p['start_ticks'] or R.process(p['pid'])['exe_sha256']!=p['exe_sha256'] for p in qwen['processes']):
            raise ValueError('qualified_qwen_gateway_identity_changed')
        if g['backend']!=qwen['backend'] or g['model']!=qwen['model'] or g['gateway_status']!=qwen['gateway_status']:
            raise ValueError('memory_only_qwen_backend_binding_required')
    namespace=spec['namespace']
    if not re.fullmatch(r'engmem-prod-[A-Za-z0-9_-]{8,90}',namespace):raise ValueError('fresh_production_namespace_required')
    daily=production_budget(spec.get('daily_token_budget',1000000));sop_policy(spec,operators)
    ports=spec['ports']
    if set(ports)!={'gate','bridge','hindsight_relay','tencent_relay'} or any(type(p) is not int or not 1024<=p<=65535 for p in ports.values()) or len(set(ports.values()))!=4:
        raise ValueError('explicit_distinct_unprivileged_memory_ports_required')
    root=Path(spec.get('production_root',PRODUCTION/namespace)).absolute()
    if root.resolve()!=root or not root.is_relative_to(PRODUCTION) or root==PRODUCTION or root.exists():raise ValueError('fresh_physical_production_root_required')
    network=ipaddress.ip_network(spec['network']['subnet'],strict=True);gateway=ipaddress.ip_address(spec['network']['gateway'])
    if network.version!=4 or not network.is_private or network.prefixlen!=24 or gateway not in network or int(gateway)!=int(network.network_address)+1:
        raise ValueError('fresh_internal_memory_subnet_required')
    image_ids=spec['images']
    if image_ids['pg']!=PINNED_PG or not re.fullmatch('sha256:[a-f0-9]{64}',spec['postgres_image_id']) or any(not re.fullmatch('sha256:[a-f0-9]{64}',image_ids[k]) for k in ('hindsight','tencent')):
        raise ValueError('qualified_pinned_images_required')
    for kind in ('pg','hindsight','tencent'):
        b=spec['image_bindings'][kind];data=json.loads(artifact(b['file'],release,manifest,b['sha256']).read_text())
        for key in b['key']:data=data[key]
        if data!=(spec['postgres_image_id'] if kind=='pg' else image_ids[kind]):raise ValueError('qualified_image_receipt_mismatch')
    embedding=Path(spec['embedding_root']).absolute()
    if embedding.resolve()!=embedding or not embedding.is_dir() or not embedding.is_relative_to(release):raise ValueError('packaged_cpu_embedding_root_required')
    for p in embedding.rglob('*'):
        if p.is_file():artifact(p,release,manifest)
        elif p.is_symlink() or not p.is_dir():raise ValueError('ordinary_cpu_embedding_artifacts_required')
    archive_binding=recovery_artifacts(spec,release,manifest)
    env=api_environment(spec,namespace,str(gateway))
    reflect_tokenizer=reflect_tokenizer_root(env,release,manifest)
    cfg=copy.deepcopy(source);cfg.pop('_path',None)
    cfg.pop('hindsight_relay',None)
    cfg.update(state_dir=str(root/'state'),secrets_dir=str(root/'secrets'),trusted_memory_epoch=str(root/'epoch.json'))
    cfg['capture']['directories']=list(bindings)
    cfg['retrieval'].update(auto_recall_directories=[],manual_recall=False)
    # Qualified whole-checkout policy; shadow still has all recall disabled.
    cfg['code'].update(enabled=True,max_files=6000)
    cfg['retrieval']['deep_code_deadline_seconds']=25
    cfg['delivery'].update(enabled=False,job_limits={'max_rounds':1,'max_calls':1,'max_prompt_tokens':40000,'max_completion_tokens':10000},job_deadline_seconds=3600)
    cfg['bridge'].update(host='127.0.0.1',port=spec['ports']['bridge'],token_file='bridge.token')
    cfg['opencode'].update(registry=str(R.REGISTRATION),db=spec['native_db'],acp_root=spec['native_acp_root'],tokenizer_config=str(root/'frame-tokenizer.json'))
    cfg['opencode']['owner_export']['acp'].update(executable=spec['artifacts']['bun'],helper=spec['artifacts']['owner-helper.js'],
        executable_sha256=spec['artifact_sha256']['bun'],helper_sha256=spec['artifact_sha256']['owner-helper.js'])
    # Owner roots remain the actual native owner CAS, never qualification CAS.
    cfg['opencode']['owner_export']['acp']['root']=spec['native_acp_root'];cfg['opencode']['owner_export']['output_root']=spec['native_output_root']
    cfg['hindsight'].update(url='http://127.0.0.1:'+str(spec['ports']['hindsight_relay']),token_file='hindsight.token',service_instance_id=namespace,
        privacy_epoch=2,postgres_container=namespace+'-pg',postgres_user='engmem_prod',postgres_database='engmem_prod')
    g.update(state_dir=str(root/'accounting'),listen_host=str(gateway),listen_port=spec['ports']['gate'],token_file='llm-gate.token',
        daily_token_budget=daily,max_requests=None,job_ledger_root=str(root/'accounting'),job_ledger_path=str(root/'accounting/jobs.db'),
        accounting_database_path=str(root/'accounting/llm-gate-ledger.sqlite3'),tokenizer=backend['tokenizer'] if backend else spec['backend_tokenizer'])
    selection=model_selection(spec,release,manifest,backend)
    if selection:g['selection']=selection[0]
    cfg['llm_gate']=g
    cfg['sop'].update(enabled=False,ledger_path=str(root/'state/sop.db'),generation=namespace,validation_policy=spec['sop_validation_policy'])
    scope=bindings[spec['sop_scope_directory']]['scope'];identity=spec['registry_identity']
    if set(identity)!={'team_id','agent_id','user_id'} or not all(identity.values()):raise ValueError('explicit_fresh_registry_identity_required')
    registry_cfg={'instance_id':namespace,'service_id':'default','trust_epoch_id':None,'scope':scope,'identity':identity}
    cfg['sop']['tencent'].update(url='http://127.0.0.1:'+str(spec['ports']['tencent_relay']),data_root=str(root/'tencent'),token_file='tencent.token',
        instance_id=namespace,service_id='default',bindings=[{'scope':scope,**identity}])
    gate_cfg=copy.deepcopy(cfg);gate_cfg['state_dir']=str(root/'accounting')
    full=copy.deepcopy(cfg);full['sop']['enabled']=True
    full['full_recovery']={'postgres_image':PINNED_PG,'postgres_image_sha256':spec['postgres_image_id'],
        'postgres_owner_labels':{'engmem.owner':namespace,'engmem.component':'hindsight-pg'},
        # Every private input the independent bundle recovery operator verifies,
        # including files provision/bind write after this review.
        'private_files':{name:str(root/name) for name in ['operator.json','bindings.json','gate-config.json','registry-config.json','registry-relay.json','lifecycle.json','pg.env','api.env',
                         'frame-tokenizer.json','hindsight-api.descriptor.json','hindsight-pg.descriptor.json','tencent-registry.descriptor.json',
                         'infrastructure-plan.json','provision-receipt.json']},
        'artifact_files':dict(spec['artifacts'])}
    full['full_recovery']['private_files']['memory-config.json']=str(root/'config.json')
    if spec.get('recovery_operator') is not None:
        operator_path=Path(spec['recovery_operator'])
        if not operator_path.is_absolute() or operator_path.is_symlink() or not operator_path.is_file():
            raise ValueError('recovery_operator_regular_absolute_file_required')
        full['full_recovery']['private_files']['recovery-operator.py']=str(operator_path)
    accounting_source=None
    if spec['accounting'].get('mode')=='offline_union':
        accounting_source=source_stopped(spec)
        for name in [*accounting_source['files'],'PROVENANCE.json']:
            full['full_recovery']['artifact_files']['accounting-provenance--'+name]=str(root/'accounting/provenance'/name)
    labels=['--label','engmem.owner='+namespace,'--label','engmem.release='+manifest['version']]
    common=['--pull=never','--restart=no','--security-opt','no-new-privileges:true']
    netname=namespace+'-internal';create_network=['network','create','--internal','--subnet',str(network),'--gateway',str(gateway),*labels,netname]
    def create(kind,image,offset,limits,mounts,extra=[]):
        return ['create','--name',namespace+'-'+kind,*labels,'--label','engmem.component='+{'pg':'hindsight-pg','api':'hindsight-api','registry':'tencent-registry'}[kind],
            '--network',netname,'--ip',str(network.network_address+offset),*common,*limits,*mounts,*extra,image]
    containers={
      'hindsight-pg':create('pg',image_ids['pg'],2,['--cpus','.5','--memory','384m','--memory-swap','384m','--pids-limit','128','--shm-size','64m'],
            ['--env-file',str(root/'pg.env'),'-v',str(root/'pg')+':/var/lib/postgresql/data']),
      'hindsight-api':create('api',image_ids['hindsight'],3,['--cap-drop','ALL','--cpus','2','--memory','1536m','--memory-swap','1536m','--pids-limit','256','--user',str(os.getuid())+':'+str(os.getgid()),'--read-only','--tmpfs','/tmp:rw,noexec,nosuid,size=128m'],
            ['--env-file',str(root/'api.env'),'-v',spec['embedding_root']+':/models:ro','-v',str(reflect_tokenizer)+':'+env['ENGMEM_REFLECT_TOKENIZER_DIR']+':ro','-v',str(root/'accounting')+':/job-state']),
      'tencent-registry':create('registry',image_ids['tencent'],4,['--cap-drop','ALL','--cpus','1','--memory','512m','--memory-swap','512m','--pids-limit','128','--user',str(os.getuid())+':'+str(os.getgid()),'--read-only','--tmpfs','/tmp:rw,noexec,nosuid,size=64m'],
            ['-v',spec['artifacts']['registry_server.ts']+':/scripts/registry_server.ts:ro','-v',spec['artifacts']['package.json']+':/scripts/package.json:ro','-v',str(root/'tencent')+':/registry',
             '-v',str(root/'registry-config.json')+':/run/registry-config.json:ro','-v',str(root/'secrets/tencent.token')+':/run/registry.token:ro'],
            # The image's healthcheck probes an unauthenticated /health on 8420; this
            # facade listens on 8421 and authenticates every path (403 without a
            # token). Liveness is any HTTP answer from the facade port.
            ['--workdir','/app','--entrypoint','node','--env','LOG_PATH=/registry/logs',
             '--health-cmd','curl -sS -o /dev/null -m 4 http://127.0.0.1:8421/health'])+['--import','tsx','/scripts/registry_server.ts']}
    containers['hindsight-pg']+=['postgres','-c','shared_buffers=64MB','-c','work_mem=4MB','-c','max_connections=30','-c','synchronous_commit=on']
    return {'schema':'engineering-memory-production-preparation/1','status':'REVIEW_ONLY_NO_PRODUCTION_STATE','namespace':namespace,'production_root':str(root),
        'release':str(release),'artifact_manifest_sha256':spec['artifact_manifest_sha256'],'release_archive_binding':archive_binding,
        'source_spec_sha256':L.digest(spec),'native_owner_observed':owner,
        'config':cfg,'gate_config':gate_cfg,'full_recovery_config':full,'bindings':bindings,'operator':operators,'registry_config':registry_cfg,
        'frame_tokenizer':spec['frame_tokenizer'],'api_environment_policy':{k:v for k,v in env.items() if k not in ['HINDSIGHT_API_DATABASE_URL','HINDSIGHT_API_TENANT_API_KEY','HINDSIGHT_API_LLM_API_KEY']},
        'network':{'name':netname,'gateway':str(gateway),'subnet':str(network),'create':create_network},'containers':containers,
        'images':image_ids,'postgres_image_id':spec['postgres_image_id'],'ports':spec['ports'],'model_calls':0,'production_t0_set':False,'qualification_corpus_imported':False,
        'accounting_source_provenance':accounting_source}


def materialize(spec,plan):
    root=Path(plan['production_root'])
    if root.exists() or root.resolve()!=root:raise ValueError('fresh_production_tree_required')
    source=source_stopped(spec)
    root.mkdir(mode=0o700,parents=True)
    for name in ['state','secrets','accounting','pg','tencent','tencent/resources','tencent/logs']: (root/name).mkdir(mode=0o700)
    write(root/'preparation-started.json',{'status':'STARTED','spec_sha256':L.digest(spec),'model_calls':0})
    snapshots=load_tool('production_fullsnapshot',REPO/'production/tools/full_snapshot.py');accounting={}
    for key,source,destination in [('jobs',spec['accounting']['jobs'],root/'accounting/jobs.db'),('global',spec['accounting']['global'],root/'accounting/llm-gate-ledger.sqlite3')]:
        before=sqlite_rows(source);snapshots.sqlite_snapshot(source,destination)
        if before!=sqlite_rows(source) or before!=sqlite_rows(destination):raise ValueError('accounting_rows_changed_during_copy')
        accounting[key]={'source':source,'destination':str(destination),'rows':before,'sha256':L.sha(destination)}
    if spec['accounting'].get('mode')=='offline_union':
        inherited=source_stopped(spec)
        if inherited!=plan.get('accounting_source_provenance'):raise ValueError('offline_union_provenance_changed_since_review')
        copy_union_provenance(inherited,root)
    source_stopped(spec)
    tokens={name:secrets.token_hex(32) for name in ['bridge','hindsight','llm-gate','tencent']}
    for name,token in tokens.items():write(root/'secrets'/(name+'.token'),token+'\n')
    if spec.get('model_backend'):
        write(root/'secrets/llm-backend.credential',L.ordinary(spec['model_backend']['credential_source']).read_text().strip()+'\n')
    for ref,choice in (plan['gate_config']['llm_gate'].get('selection') or {}).get('choices',{}).items():
        if 'credential_file' in choice:write(root/'secrets'/choice['credential_file'],L.ordinary(spec['model_selection']['choices'][ref]['credential_source']).read_text().strip()+'\n')
    write(root/'state/redaction.key',secrets.token_hex(32)+'\n')
    password=secrets.token_hex(32);env=api_environment(spec,plan['namespace'],plan['network']['gateway'])
    env.update(HINDSIGHT_API_DATABASE_URL='postgresql://engmem_prod:'+password+'@'+plan['namespace']+'-pg:5432/engmem_prod',
        HINDSIGHT_API_TENANT_API_KEY=tokens['hindsight'],HINDSIGHT_API_LLM_API_KEY=tokens['llm-gate'])
    write(root/'pg.env','POSTGRES_USER=engmem_prod\nPOSTGRES_DB=engmem_prod\nPOSTGRES_PASSWORD='+password+'\n')
    write(root/'api.env',''.join(k+'='+v+'\n' for k,v in env.items()))
    for name,key in [('config.json','config'),('gate-config.json','gate_config'),('full-recovery-config.json','full_recovery_config'),('bindings.json','bindings'),('operator.json','operator'),('frame-tokenizer.json','frame_tokenizer'),('registry-config.json','registry_config')]:write(root/name,plan[key])
    write(root/'infrastructure-plan.json',plan)
    write(root/'production-spec.json',spec)
    result={'status':'PASS_FRESH_PRIVATE_STATE_ACCOUNTING_PRESERVED_T0_ABSENT','production_root':str(root),'namespace':plan['namespace'],
        'accounting':accounting,'infrastructure_plan_sha256':L.sha(root/'infrastructure-plan.json'),'production_spec_sha256':L.sha(root/'production-spec.json'),
        'canonical_database_created':False,'sop_database_created':False,'epoch_present':False,'model_calls':0,'services_started':False}
    write(root/'preparation-result.json',result);return result


def provision(root):
    root=Path(root).absolute();plan=json.loads(L.ordinary(root/'infrastructure-plan.json').read_text())
    receipt=json.loads(L.ordinary(root/'preparation-result.json').read_text());spec=json.loads(L.ordinary(root/'production-spec.json').read_text())
    if receipt['status']!='PASS_FRESH_PRIVATE_STATE_ACCOUNTING_PRESERVED_T0_ABSENT' or L.sha(root/'infrastructure-plan.json')!=receipt['infrastructure_plan_sha256'] or L.sha(root/'production-spec.json')!=receipt['production_spec_sha256']:
        raise ValueError('pinned_complete_preparation_required')
    release,manifest=validate_release(spec);recovery_artifacts(spec,release,manifest);source_stopped(spec)
    for component in receipt['accounting'].values():
        if sqlite_rows(component['destination'])!=component['rows']:raise ValueError('preserved_accounting_rows_changed_before_provision')
    if root.resolve()!=root or plan['production_root']!=str(root) or (root/'epoch.json').exists():raise ValueError('fresh_pre_t0_provisioning_required')
    if L.docker(['ps','-aq','--filter','label=engmem.owner='+plan['namespace']]).strip():raise ValueError('production_generation_already_provisioned')
    if plan['network']['name'] in L.docker(['network','ls','--format','{{.Name}}']).splitlines():raise ValueError('production_network_already_exists')
    for kind,image in plan['images'].items():
        observed=json.loads(L.docker(['image','inspect',image]))[0]
        if kind!='pg' and observed['Id']!=image:raise ValueError('qualified_local_image_changed')
        if kind=='pg' and (image not in observed.get('RepoDigests',[]) or observed['Id']!=plan['postgres_image_id']):raise ValueError('qualified_local_postgres_digest_missing')
    L.docker(plan['network']['create']);created={}
    try:
        for kind,args in plan['containers'].items():
            cid=L.docker(args).strip();d=L.inspect(cid)
            expected_image=plan['images'][{'hindsight-pg':'pg','hindsight-api':'hindsight','tencent-registry':'tencent'}[kind]]
            expected_id=json.loads(L.docker(['image','inspect',expected_image]))[0]['Id']
            labels=d['Config']['Labels']
            if d['Id']!=cid or d['Image']!=expected_id or d['State']['Running'] or any(labels.get(k)!=v for k,v in {'engmem.owner':plan['namespace'],'engmem.component':kind,'engmem.release':json.loads((Path(plan['release'])/'MANIFEST.json').read_text())['version']}.items()):
                raise ValueError('fresh_owned_container_creation_mismatch')
            created[kind]={'container_id':cid,'image_id':d['Image'],'name':d['Name']}
    finally:write(root/'provision-receipt.json',{'schema':'engineering-memory-owned-provision/1','status':'PASS_CREATED_NOT_STARTED' if len(created)==3 else 'PARTIAL_CREATED_NOT_STARTED','containers':created,'model_calls':0,'no_removal':True})
    return {'status':'PASS_CREATED_NOT_STARTED','containers':created,'model_calls':0}


def finalize_epoch(root):
    root=Path(root).absolute();epoch=E.load(root/'epoch.json',mode='PRODUCTION');cfg=json.loads((root/'registry-config.json').read_text())
    plan=json.loads((root/'infrastructure-plan.json').read_text())
    if epoch['hindsight_namespace']!=plan['namespace'] or epoch['sop_generation']!=plan['namespace'] or cfg['trust_epoch_id'] is not None:
        raise ValueError('actual_fresh_production_epoch_required')
    if epoch['owner']['operator_binding_sha256']!=L.sha(root/'operator.json') or epoch['owner']['scope_bindings_sha256']!=L.sha(root/'bindings.json'):
        raise ValueError('actual_native_epoch_bindings_changed')
    provisioned=json.loads(L.ordinary(root/'provision-receipt.json').read_text())
    if provisioned['status']!='PASS_CREATED_NOT_STARTED':raise ValueError('exact_fresh_registry_provision_required')
    binding=provisioned['containers']['tencent-registry'];actual=L.inspect(binding['container_id'])
    if actual['Id']!=binding['container_id'] or actual['Image']!=binding['image_id'] or actual['State']['Running'] or actual['Config']['Labels'].get('engmem.owner')!=plan['namespace']:
        raise ValueError('fresh_registry_must_not_start_before_t0_binding')
    cfg['trust_epoch_id']=epoch['epoch_id']
    previous=root/'registry-config.pre-t0.json';os.link(root/'registry-config.json',previous)
    temporary=root/('registry-config.'+secrets.token_hex(8)+'.tmp');write(temporary,cfg);os.replace(temporary,root/'registry-config.json')
    return {'status':'ACTUAL_T0_BOUND_REGISTRY_NOT_STARTED','epoch_id':epoch['epoch_id'],'model_calls':0}


def replace_preserving(path,value,suffix):
    path=Path(path);L.ordinary(path);os.link(path,path.with_name(path.name+suffix))
    temp=path.with_name(path.name+'.'+secrets.token_hex(8)+'.tmp');write(temp,value);os.replace(temp,path)


def bind(root):
    """Bind created/stopped actual CIDs after actual T0; never start them."""
    root=Path(root).absolute();plan=json.loads(L.ordinary(root/'infrastructure-plan.json').read_text())
    spec=json.loads(L.ordinary(root/'production-spec.json').read_text());release,manifest=validate_release(spec);recovery_artifacts(spec,release,manifest)
    epoch=E.load(root/'epoch.json',mode='PRODUCTION');registry=json.loads(L.ordinary(root/'registry-config.json').read_text())
    if registry['trust_epoch_id']!=epoch['epoch_id'] or epoch['hindsight_namespace']!=plan['namespace'] or epoch['sop_generation']!=plan['namespace']:
        raise ValueError('actual_t0_registry_binding_required')
    receipt=json.loads(L.ordinary(root/'provision-receipt.json').read_text())
    if receipt['status']!='PASS_CREATED_NOT_STARTED' or set(receipt['containers'])!=L.KINDS:raise ValueError('complete_created_stopped_generation_required')
    descriptors={};relay_bindings={}
    for kind,binding in receipt['containers'].items():
        actual=L.inspect(binding['container_id'])
        if actual['Id']!=binding['container_id'] or actual['Image']!=binding['image_id'] or actual['State']['Running']:
            raise ValueError('exact_created_container_must_remain_stopped')
        inputs=[];trees=[]
        for mount in actual['Mounts']:
            if not mount['RW']:
                (inputs if Path(mount['Source']).is_file() else trees).append(mount['Source'])
        component={'kind':kind,'owner_labels':{'engmem.owner':plan['namespace'],'engmem.component':kind,
            'engmem.release':json.loads((Path(plan['release'])/'MANIFEST.json').read_text())['version']},
            'private_inputs':inputs,'immutable_trees':trees,'inspect_networks':True,'job_ledger_path':str(root/'accounting/jobs.db')}
        descriptor=L.descriptor(actual,component);L.verify(actual,descriptor)
        path=root/(kind+'.descriptor.json');write(path,descriptor);descriptors[kind]={'path':str(path),'sha256':L.sha(path)}
        if kind!='hindsight-pg':
            network=descriptor['networks'][plan['network']['name']]
            relay_bindings[kind]={'container_id':actual['Id'],'image_id':actual['Image'],'network':plan['network']['name'],
                'target_ip':network['ip_address'],'listen_host':'127.0.0.1','target_port':8888 if kind=='hindsight-api' else 8421,
                'listen_port':plan['ports']['hindsight_relay' if kind=='hindsight-api' else 'tencent_relay']}
    for name in ('config.json','gate-config.json','full-recovery-config.json'):
        cfg=json.loads(L.ordinary(root/name).read_text());cfg['hindsight_relay']=relay_bindings['hindsight-api']
        if name=='full-recovery-config.json':
            cfg['full_recovery']['postgres_image_sha256']=receipt['containers']['hindsight-pg']['image_id']
        replace_preserving(root/name,cfg,'.pre-container-binding')
    write(root/'registry-relay.json',{'identity':relay_bindings['tencent-registry'],'listen_port':plan['ports']['tencent_relay']})
    units={'release':plan['release'],'artifact_manifest_sha256':plan['artifact_manifest_sha256'],'python':spec['python']['path'],
        'python_sha256':spec['python']['sha256'],'counter_python':spec['backend_tokenizer']['python'],'config':str(root/'config.json'),'gate_config':str(root/'gate-config.json'),
        'full_recovery_config':str(root/'full-recovery-config.json'),'registry_relay_config':str(root/'registry-relay.json'),'descriptors':descriptors}
    write(root/'lifecycle.json',units)
    result={'status':'PASS_ACTUAL_CIDS_BOUND_STOPPED_UNITS_NOT_INSTALLED','epoch_id':epoch['epoch_id'],'descriptors':descriptors,
        'lifecycle_spec':str(root/'lifecycle.json'),'lifecycle_spec_sha256':L.sha(root/'lifecycle.json'),'model_calls':0,'services_started':False}
    write(root/'binding-result.json',result);return result


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--spec');p.add_argument('--output');p.add_argument('--materialize',action='store_true');p.add_argument('--provision');p.add_argument('--finalize-epoch');p.add_argument('--bind');p.add_argument('--execute',action='store_true');a=p.parse_args()
    try:
        os.umask(0o077)
        if sum(bool(x) for x in [a.provision,a.finalize_epoch,a.bind,a.materialize])>1:raise ValueError('one_preparation_phase_per_invocation_required')
        if a.provision or a.finalize_epoch or a.bind:
            if not a.execute:raise ValueError('explicit_execute_required')
            result=provision(a.provision) if a.provision else (finalize_epoch(a.finalize_epoch) if a.finalize_epoch else bind(a.bind))
        else:
            spec=json.loads(L.ordinary(a.spec).read_text());plan=review(spec)
            if a.materialize:
                if not a.execute:raise ValueError('explicit_execute_required')
                result=materialize(spec,plan)
            else:
                output=R.review_output(a.output,spec['release'])
                write(output,plan);result={'status':plan['status'],'review':str(output),'review_sha256':L.sha(output),'model_calls':0}
        print(json.dumps(result))
    except Exception as exc:print(json.dumps({'status':'FAIL_PRODUCTION_PREPARATION','error_type':type(exc).__name__}));raise SystemExit(1)
