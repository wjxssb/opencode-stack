"""Read-only, short-lived plan for the pinned managed native owner handoff.

The plan is private and contains identities/hashes, never environment values,
passwords or terminal tickets. Binary/config installation is a separate gate.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import time
from urllib.parse import urlsplit
import readiness as R


def jsonc(text):
    # Strip comments and trailing commas only outside JSON strings. Duplicate
    # object keys are rejected so a reviewed field cannot hide another value.
    out=[];i=0;quoted=False;escaped=False
    while i<len(text):
        c=text[i]
        if quoted:
            out.append(c)
            if escaped:escaped=False
            elif c=='\\':escaped=True
            elif c=='"':quoted=False
            i+=1;continue
        if c=='"':quoted=True;out.append(c);i+=1;continue
        if text[i:i+2]=='//':
            end=text.find('\n',i);i=len(text) if end<0 else end;continue
        if text[i:i+2]=='/*':
            end=text.find('*/',i+2)
            if end<0:raise ValueError('unterminated_jsonc_comment')
            out.extend('\n' for ch in text[i:end+2] if ch=='\n');i=end+2;continue
        if c==',':
            j=i+1
            while j<len(text):
                if text[j].isspace():j+=1;continue
                if text[j:j+2]=='//':
                    end=text.find('\n',j);j=len(text) if end<0 else end;continue
                if text[j:j+2]=='/*':
                    end=text.find('*/',j+2)
                    if end<0:raise ValueError('unterminated_jsonc_comment')
                    j=end+2;continue
                break
            if j<len(text) and text[j] in ']}':i+=1;continue
        out.append(c);i+=1
    def pairs(items):
        result={}
        for k,v in items:
            if k in result:raise ValueError('duplicate_config_key')
            result[k]=v
        return result
    return json.loads(''.join(out),object_pairs_hook=pairs)


def memory_config_transition(original,proposed,package,supervisor=None):
    old=jsonc(Path(original).read_text());new=jsonc(Path(proposed).read_text())
    old_plugins=old.get('plugins',[]);new_plugins=new.get('plugins',[])
    entries=[p for p in new_plugins if isinstance(p,dict) and p.get('package')==package]
    if len(entries)!=1 or any(isinstance(p,dict) and p.get('package')==package for p in old_plugins):
        raise ValueError('single_fresh_memory_plugin_addition_required')
    entry=entries[0]
    if set(entry)!={'package','options'} or not isinstance(entry['options'],dict) or entry['options'].get('autoRecall') is not False or 'trustedEpochID' in entry['options']:
        raise ValueError('pre_t0_memory_plugin_disabled_required')
    stripped={**new,'plugins':[p for p in new_plugins if p is not entry]}
    if supervisor:
        positions=[i for i,p in enumerate(stripped['plugins']) if p.get('package')==supervisor['new_package']]
        originals=[p for p in old_plugins if p.get('package')==supervisor['old_package']]
        if len(positions)!=1 or len(originals)!=1 or {**stripped['plugins'][positions[0]],'package':supervisor['old_package']}!=originals[0]:
            raise ValueError('only_qualified_supervisor_package_path_transition_allowed')
        supervisor['old_entry']=originals[0];supervisor['new_entry']={**originals[0],'package':supervisor['new_package']}
        stripped['plugins'][positions[0]]=originals[0]
    if stripped!=old:raise ValueError('only_qualified_memory_plugin_addition_allowed')
    return entry


def source_inventory(root):
    root=Path(root).resolve(strict=True);files={}
    for p in root.rglob('*'):
        n=p.relative_to(root)
        if n.parts[0]=='node_modules' or str(n)=='release-manifest.json':continue
        if p.is_symlink() or not (p.is_file() or p.is_dir()):raise ValueError('ordinary_supervisor_source_required')
        if p.is_file():files[str(n)]=R.sha(p)
    return files


def dependency_inventory(root,allow_internal_links=False):
    root=Path(root).resolve(strict=True);files={}
    for p in root.rglob('*'):
        if p.is_symlink() and not (allow_internal_links and p.resolve(strict=True).is_relative_to(root) and p.is_file()):
            raise ValueError('ordinary_qualified_supervisor_dependencies_required')
        if p.is_file():files[str(p.relative_to(root))]=R.sha(p)
        elif not p.is_dir():raise ValueError('ordinary_qualified_supervisor_dependencies_required')
    return files


def supervisor_transition(ready,package,release,manifest):
    old=[p for p in ready['non_memory_plugins'] if p['id']=='opencode-supervisor-task-003b']
    if len(old)!=1:raise ValueError('single_actual_supervisor_plugin_required')
    old_root=Path(old[0]['path']).parent;new_root=Path(package).absolute()
    if new_root.resolve()!=new_root or not new_root.is_relative_to(release):raise ValueError('packaged_physical_supervisor_required')
    before=source_inventory(old_root);after=source_inventory(new_root)
    if set(after)!=set(before)|{'src/host-discovery.js'} or any(before[n]!=after[n] for n in before if n!='src/host-contract.js') or before['src/host-contract.js']==after['src/host-contract.js']:
        raise ValueError('only_qualified_supervisor_discovery_source_change_allowed')
    for n,h in after.items():
        if manifest['files'].get(str((new_root/n).relative_to(release)))!=h:raise ValueError('packaged_supervisor_source_sha_required')
    old_deps=(old_root/'node_modules').resolve(strict=True);new_deps=new_root/'node_modules'
    if new_deps.resolve()!=new_deps:raise ValueError('ordinary_packaged_supervisor_dependencies_required')
    deps=dependency_inventory(new_deps)
    if deps!=dependency_inventory(old_deps,allow_internal_links=True):raise ValueError('unchanged_supervisor_dependencies_required')
    for n,h in deps.items():
        if manifest['files'].get(str((new_deps/n).relative_to(release)))!=h:raise ValueError('packaged_supervisor_dependency_sha_required')
    source_manifest=ordinary(new_root/'release-manifest.json')
    if R.sha(source_manifest)!=manifest['files'].get(str(source_manifest.relative_to(release))):raise ValueError('qualified_supervisor_source_manifest_required')
    declared=json.loads(source_manifest.read_text())
    if declared.get('source_files')!=after or declared.get('dependency_files')!=deps or declared.get('source_inventory_sha256')!=digest(after) or declared.get('dependency_inventory_sha256')!=digest(deps):
        raise ValueError('qualified_supervisor_source_manifest_mismatch')
    return {'id':old[0]['id'],'old_package':str(old_root),'new_package':str(new_root),
            'old_plugin':old[0],'new_server_sha256':after['server.js'],'source_files':after,'source_inventory_sha256':digest(after),
            'dependency_root':str(new_deps),'dependency_files':deps,'dependency_inventory_sha256':digest(deps),
            'source_manifest_path':str(source_manifest),'source_manifest_sha256':R.sha(source_manifest)}


def qualified_supervisor(receipt,supervisor,ready,release,manifest):
    p=ordinary(receipt)
    if not p.is_relative_to(release) or R.sha(p)!=manifest['files'].get(str(p.relative_to(release))):
        raise ValueError('packaged_actual_supervisor_qualification_required')
    q=json.loads(p.read_text());loaded=q.get('actual_loaded_supervisor',{})
    required={'only_qualified_supervisor_loaded_ACTIVE','managed_latest_service_json_exact_PID_config_auth',
              'candidate_DB_global_plugin_and_provider_isolation','real_native_supervised_background_start_own_endpoint_PID_discovery',
              'actual_waiter_timeout_does_not_terminate_command','actual_second_wait_terminal_exit0_and_incremental_output',
              'native_tool_receipts_completed','production_main_exact_identity_and_registration_preserved'}
    if q.get('status')!='PASS_ACTUAL_ISOLATED_COMPILED_SUPERVISOR_LIFECYCLE' or q.get('models_called')!=0 or q.get('production_mutations') is not False or not q.get('candidate_stopped') or any(v!='PASS' for v in q.get('checks',{}).values()) or not q.get('checks'):
        raise ValueError('actual_isolated_supervisor_lifecycle_pass_required')
    if not required<=set(q['checks']):raise ValueError('all_actual_supervisor_lifecycle_checks_required')
    if q.get('compiled_channel')!='latest' or Path(q.get('registration_path','')).name!=R.REGISTRATION.name or q.get('source_inventory_sha256')!=supervisor['source_inventory_sha256'] or q.get('dependency_inventory_sha256')!=supervisor['dependency_inventory_sha256'] or q.get('supervisor_manifest_sha256')!=supervisor['source_manifest_sha256']:
        raise ValueError('exact_supervisor_source_dependency_channel_qualification_required')
    if loaded.get('id')!=supervisor['id'] or loaded.get('status')!='active' or loaded.get('sha256')!=supervisor['new_server_sha256'] or loaded.get('path')!=str(Path(q['supervisor_package'])/'server.js') or q.get('copied_binary',{}).get('sha256')!=ready['owner_candidate_sha256']:
        raise ValueError('exact_actual_compiled_owner_supervisor_qualification_required')
    identities=q.get('candidate_identities',[])
    if not identities or any(i['exe_sha256']!=ready['owner_candidate_sha256'] or i['api']['build']['sha256']!=i['exe_sha256'] or i['api']['pid']!=i['pid'] for i in identities):
        raise ValueError('actual_supervisor_api_process_identity_required')
    supervisor['qualification_receipt']=str(p);supervisor['qualification_receipt_sha256']=R.sha(p)


def normalized_routing(sources,memory=None,supervisor=None):
    if not isinstance(sources,list):raise ValueError('native_config_sources_list_required')
    result=json.loads(json.dumps(sources));found=0
    for source in result:
        info=source.get('info',{})
        if memory and 'plugins' in info:
            plugins=[]
            for entry in info['plugins']:
                if isinstance(entry,dict) and entry.get('package')==memory['package']:
                    if entry!=memory:raise ValueError('qualified_memory_plugin_options_changed')
                    found+=1
                else:
                    if supervisor and isinstance(entry,dict) and entry.get('package') in (supervisor['old_package'],supervisor['new_package']):
                        expected=supervisor['new_entry'] if entry['package']==supervisor['new_package'] else supervisor['old_entry']
                        if entry!=expected:raise ValueError('qualified_supervisor_config_options_changed')
                        entry=supervisor['old_entry']
                    plugins.append(entry)
            info['plugins']=plugins
    if found>1:raise ValueError('duplicate_memory_plugin_source')
    return result


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def ordinary(p):
    p=Path(p).absolute()
    if p.resolve()!=p or not stat.S_ISREG(p.lstat().st_mode):raise ValueError('ordinary_control_input_required')
    return p


def sdk_inventory(root):
    root=Path(root).resolve(strict=True)
    files={}
    for p in sorted(root.rglob('*')):
        if p.is_symlink() or not (p.is_file() or p.is_dir()):raise ValueError('sdk_ordinary_tree_required')
        if p.is_file():files[str(p.relative_to(root))]=R.sha(p)
    if 'promise/service.js' not in files or 'pty-handoff.js' not in files:raise ValueError('managed_sdk_required')
    return {'root':str(root),'files':files,'package_json':str(ordinary(root.parent/'package.json')),
            'package_json_sha256':R.sha(root.parent/'package.json')}


def env_digest(pid):
    raw=(Path('/proc')/str(pid)/'environ').read_bytes()
    values={}
    for item in raw.split(b'\0'):
        if b'=' in item:
            k,v=item.split(b'=',1);values[k.decode()]=v.decode()
    return digest(values)


def prepare(args):
    if getattr(args,'registration',None):R.REGISTRATION=ordinary(args.registration)
    if getattr(args,'service_config',None):R.SERVICE_CONFIG=ordinary(args.service_config)
    ready=R.observe(args.release,args.expected_manifest_sha256,args.artifact_tests,getattr(args,'owner_binding',None))
    planned_supervisor=bool(getattr(args,'supervisor_package',None))
    if ready['status']!='READY_FOR_BOUNDED_OWNER_CUTOVER' and not (planned_supervisor and all(v for k,v in ready['gates'].items() if k!='existing_local_plugins_healthy') and all(p['status']=='active' for p in ready['non_memory_plugins'] if p['id']!='opencode-supervisor-task-003b')):
        raise ValueError('fresh_rc7_readiness_required')
    registration=json.loads(R.REGISTRATION.read_text())
    service_configuration=json.loads(R.SERVICE_CONFIG.read_text())
    if service_configuration.get('password')!=registration.get('password') or not registration.get('password'):
        raise ValueError('actual_managed_service_password_binding_required')
    endpoint=urlsplit(registration['url'])
    if endpoint.hostname not in ('127.0.0.1','localhost','::1') or not endpoint.port or endpoint.scheme!='http' or endpoint.username or endpoint.path not in ('','/'):
        raise ValueError('actual_loopback_managed_service_endpoint_required')
    release=ordinary(Path(args.release)/'MANIFEST.json').parent
    manifest=json.loads((release/'MANIFEST.json').read_text())
    supervisor=supervisor_transition(ready,args.supervisor_package,release,manifest) if planned_supervisor else None
    if supervisor:qualified_supervisor(args.supervisor_qualification,supervisor,ready,release,manifest)
    transition=None
    if getattr(args,'proposed_main_config',None):
        proposed=ordinary(args.proposed_main_config);package=str((release/'plugin').resolve(strict=True))
        for p in (Path(package)/'package.json',Path(package)/'server.mjs'):
            if R.sha(ordinary(p))!=manifest['files'].get(str(p.relative_to(release))):raise ValueError('packaged_memory_plugin_required')
        entry=memory_config_transition(R.CONFIG,proposed,package,supervisor)
        transition={'path':str(R.CONFIG),'old_sha256':R.sha(R.CONFIG),'new_sha256':R.sha(proposed),
                    'proposal':str(proposed),'entry':entry,'server_sha256':R.sha(Path(package)/'server.mjs')}
    elif supervisor:raise ValueError('reviewed_supervisor_and_memory_config_proposal_required')
    candidate=[n for n,h in manifest['files'].items() if h==ready['owner_candidate_sha256']]
    if len(candidate)!=1:raise ValueError('single_packaged_owner_required')
    paths={k:ordinary(v) for k,v in [('operator',args.operator),('bindings',args.scope_bindings)]}
    epoch=Path(args.epoch).absolute()
    if epoch.exists() or epoch.parent.resolve()!=epoch.parent:raise ValueError('absent_physical_epoch_required')
    protected={str(ordinary(Path(p).resolve())):R.sha(p) for p in (R.CONFIG,R.SERVICE_CONFIG,R.HOME/'.local/bin/opencode')}
    if transition:protected.pop(str(R.CONFIG));protected[str(proposed)]=R.sha(proposed)
    for plugin in ready['non_memory_plugins']:
        if plugin.get('path'):protected[str(ordinary(Path(plugin['path']).resolve()))]=plugin['sha256']
    owner=ready['native_owner'];native_db=str(ordinary(args.native_db))
    argv=(Path('/proc')/str(owner['pid'])/'cmdline').read_bytes().split(b'\0')
    if b'serve' not in argv or b'--service' not in argv:raise ValueError('actual_managed_service_argv_required')
    argv_sha256=hashlib.sha256(b'\0'.join(argv)).hexdigest()
    if native_db not in owner['db_fds']:raise ValueError('actual_native_db_fd_required')
    env={'OPENCODE_OWNER_EVIDENCE':'1','OPENCODE_OWNER_EVIDENCE_EPOCH':str(epoch),
         'OPENCODE_OWNER_EVIDENCE_BINDINGS':str(paths['bindings']),
         'OPENCODE_OWNER_EVIDENCE_VALIDATORS':str(paths['operator'])}
    sdk=sdk_inventory(R.RUNTIME/'plugins/supervisor/node_modules/@opencode/client/dist')
    sdk_pin=ordinary(Path(__file__).with_name('sdk-pin.json'))
    pinned=json.loads(sdk_pin.read_text())
    if any(pinned[k]!=sdk[k] for k in ('files','package_json_sha256')) or R.sha(sdk_pin) not in manifest['files'].values():
        raise ValueError('qualified_packaged_sdk_pin_required')
    active_runtime=R.RUNTIME.resolve();selected_runtime=Path(args.runtime).absolute() if args.runtime else active_runtime
    if selected_runtime.resolve()!=selected_runtime or not selected_runtime.is_dir():raise ValueError('physical_selected_runtime_required')
    wrapper=ordinary(selected_runtime/'bin/opencode')
    if R.sha(wrapper)!=R.sha(active_runtime/'bin/opencode'):raise ValueError('preserved_managed_wrapper_required')
    switch=None
    if selected_runtime!=active_runtime:
        core=json.loads((selected_runtime/'source-binding.json').read_text())['core']
        if core['binary_sha256']!=ready['owner_candidate_sha256'] or core['source_commit']!=ready['current_source_commit']:
            raise ValueError('staged_runtime_owner_source_binding_required')
        if core.get('service_registration_filename')!=R.REGISTRATION.name or core.get('service_config_filename')!=R.SERVICE_CONFIG.name:
            raise ValueError('qualified_compiled_channel_registry_binding_required')
        protected[str(wrapper)]=R.sha(wrapper)
        protected[str(ordinary(selected_runtime/'source-binding.json'))]=R.sha(selected_runtime/'source-binding.json')
        switch={'link':str(R.RUNTIME),'old_target':str(active_runtime),'new_target':str(selected_runtime)}
    receipt={'schema':'engineering-memory-owner-handoff-plan/1','created_unix':time.time(),'expires_after_seconds':120,
        'registration_path':str(R.REGISTRATION),'registration_generation':{k:registration.get(k) for k in ['id','version','url','pid']},
        'old_owner':owner,'old_environment_sha256':env_digest(owner['pid']),
        'candidate_sha256':ready['owner_candidate_sha256'],'installed_binary':str(selected_runtime/'libexec/opencode'),
        'candidate_packaged_binary':str(release/candidate[0]),'command':[str(wrapper),'serve','--service','--hostname',endpoint.hostname,'--port',str(endpoint.port)],
        'old_argv_sha256':argv_sha256,'actual_endpoint':{'hostname':endpoint.hostname,'port':endpoint.port},
        'service_config_path':str(R.SERVICE_CONFIG),
        'native_db':native_db,'protected_files':protected,'observer_environment':env,
        'protected_links':{str(R.RUNTIME):str(active_runtime)},'runtime_switch':switch,
        'launcher_link':{'path':str(R.HOME/'.local/bin/opencode'),'target':os.readlink(R.HOME/'.local/bin/opencode')},
        'observer_input_sha256':{str(p):R.sha(p) for p in paths.values()},
        'release':str(release),'artifact_manifest_sha256':args.expected_manifest_sha256,
        'artifact_tests':str(ordinary(args.artifact_tests)),'artifact_tests_sha256':R.sha(args.artifact_tests),
        'sdk':sdk,'sdk_pin_sha256':R.sha(sdk_pin),'preserved_processes':[R.process(pid) for pid in args.preserve_pid],
        'plugins':ready['non_memory_plugins'],
        'main_config_transition':transition,'supervisor_transition':supervisor,
        'observation_directory':str(R.HOME),'routing_directory':str(R.HOME),
        'routing_sha256':digest(normalized_routing(R.native_get(registration,'/api/config'+R.LOCATION),transition['entry'] if transition else None,supervisor)),
        'provider_ids_sha256':digest(sorted(p['id'] for p in R.native_get(registration,'/api/provider'+R.LOCATION)['data'])),
        'model_calls':0,'production_t0_set':False,'service_stopped':False}
    return receipt


if __name__=='__main__':
    p=argparse.ArgumentParser()
    for name in ['release','expected-manifest-sha256','artifact-tests','native-db','epoch','operator','scope-bindings','output']:p.add_argument('--'+name,required=True)
    p.add_argument('--preserve-pid',type=int,action='append',default=[])
    p.add_argument('--runtime',help='optional separately staged qualified runtime; current switches only during guarded execute')
    p.add_argument('--registration',help='explicit actual private managed native registration')
    p.add_argument('--service-config',help='matching actual managed service configuration')
    p.add_argument('--proposed-main-config',help='reviewed JSONC differing only by the packaged disabled memory plugin addition')
    p.add_argument('--supervisor-package',help='ordinary packaged Supervisor source/dependency tree; only qualified discovery source changes allowed')
    p.add_argument('--supervisor-qualification',help='packaged actual latest-owner Supervisor lifecycle PASS receipt')
    p.add_argument('--owner-binding',help='exact packaged source binding for the newly qualified latest observer')
    a=p.parse_args()
    try:
        os.umask(0o077);result=prepare(a);out=Path(a.output).absolute()
        if out.parent.resolve()!=out.parent:raise ValueError('physical_plan_parent_required')
        with open(os.open(out,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:json.dump(result,f,indent=2);f.flush();os.fsync(f.fileno())
        print(json.dumps({'status':'PREPARED_ONLY','plan':str(out),'plan_sha256':R.sha(out),'model_calls':0}))
    except Exception as exc:print(json.dumps({'status':'FAIL_PREPARATION','error_type':type(exc).__name__}));raise SystemExit(1)
