"""Post-T0 native canary, rollback observation and actual engineering soak.

Preparation/self-tests never call a service/model. Execution is explicit and
uses only the already configured production default model. It never changes
provider routing, starts/stops a service, installs a plugin, imports a Skill,
publishes ACTIVE, assigns T0, or deletes an existing session/database.

Root lifecycle sequence:
  prepare -> packaged tests -> handoff/T0 -> canary -> fresh production SOP
  learning/validation/publication -> sop -> OFF -> rollback-off -> ON ->
  rollback-on -> soak. Recovery tooling, not this driver, owns OFF/ON.

The fresh SOP is a required independent operation: --sop-id must resolve to an
ACTIVE *PRODUCTION epoch* Skill with fresh original canonical/native holdout
proof. Qualification ACTIVE rows cannot satisfy this gate. The same current
model does substantive tasks in canary/soak; scripted transports are absent.

Use --prepare-plan to write a reviewable task plan. CWK/Trace checks execute
actual advertised read-only tools and verify their original native receipts.
Rollback phases require the preceding private receipt and preserve existing
canonical records, Skill versions and logical/global accounting identities.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

BASE=Path(__file__).resolve().parent
HEX=re.compile(r'[a-f0-9]{64}')
FRAME_SECTIONS=('current_facts','relevant_history','verified_procedures','current_code_context','documentation')

def require(value,reason):
    if not value:raise ValueError(reason)

def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
def private(path,value):
    with open(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:
        json.dump(value,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())

def physical(path):
    p=Path(path).expanduser().absolute()
    require(p.resolve()==p and p.is_file() and not p.is_symlink(),'physical_ordinary_file_required')
    return p

def model_ref(config):
    # Native v2 Config.latest chooses the last document defining this field;
    # /api/config returns priority-ordered Entry[], never merged Config.Info.
    value=config.get('data',config) if isinstance(config,dict) else config
    ref=next(((entry.get('info')or{})['model'] for entry in reversed(value) if entry.get('type')=='document' and 'model' in (entry.get('info')or{})),None) if isinstance(value,list) else value.get('model') if isinstance(value,dict) else None
    require(isinstance(ref,dict),'explicit_existing_default_model_required')
    provider=ref.get('providerID');model=ref.get('id') or ref.get('model') or ref.get('modelID')
    require(isinstance(provider,str) and provider and isinstance(model,str) and model,'existing_actual_preparation_bound_default_required')
    require(not any(x in provider.lower() for x in ('fixture','mock','scripted','local-qwen')),'actual_main_provider_required')
    return {'providerID':provider,'id':model}

def phase_memory_entry(preparation,cfg,epoch):
    transition=preparation.get('main_config_transition') or {}
    base=transition.get('entry')
    require(isinstance(base,dict) and set(base)=={'package','options'} and isinstance(base['options'],dict),
        'reviewed_exact_memory_plugin_transition_required')
    require(base['options'].get('autoRecall') is False and 'trustedEpochID' not in base['options'],
        'reviewed_pre_T0_memory_entry_required')
    expected=json.loads(json.dumps(base))
    expected['options'].update(autoRecall=bool(cfg['retrieval']['auto_recall_directories']),trustedEpochID=epoch['epoch_id'])
    return expected

def protected_config(config,memory=None,supervisor=None,*,require_current=False):
    value=json.loads(json.dumps(config.get('data',config) if isinstance(config,dict) else config))
    documents=[entry.get('info')or{} for entry in value if entry.get('type')=='document'] if isinstance(value,list) else [value]
    memory_count=supervisor_count=0
    for info in documents:
        if not isinstance(info.get('plugins'),list):continue
        kept=[]
        for entry in info['plugins']:
            package=entry.get('package') if isinstance(entry,dict) else None
            if memory and package==memory['package']:
                require(entry==memory,'actual_memory_phase_options_not_exactly_approved');memory_count+=1;continue
            if supervisor and package in (supervisor['old_package'],supervisor['new_package']):
                expected=supervisor['new_entry'] if package==supervisor['new_package'] else supervisor['old_entry']
                require(entry==expected,'qualified_supervisor_phase_options_changed')
                if package==supervisor['new_package']:supervisor_count+=1
                elif require_current:raise ValueError('old_supervisor_discovery_source_still_configured')
                entry=supervisor['old_entry']
            kept.append(entry)
        info['plugins']=kept
    require(memory_count<=1 and supervisor_count<=1,'duplicate_qualified_plugin_source')
    if require_current:
        require(memory and memory_count==1,'actual_current_memory_plugin_source_missing')
        if supervisor:require(supervisor_count==1,'actual_current_qualified_supervisor_source_missing')
    return digest(value)

def plugin_inventory(plugins):
    result=[]
    for plugin in plugins:
        if plugin['id']=='engineering-memory':continue
        source=plugin.get('source')or{};entry={'id':plugin['id'],'status':plugin['state']['status'],'source_type':source.get('type')}
        if source.get('path'):entry.update(path=source['path'],sha256=sha(source['path']))
        result.append(entry)
    return result

def preserved_plugins(plugins,preparation):
    inventory=plugin_inventory(plugins);supervisor=preparation.get('supervisor_transition')
    if supervisor:
        selected=[p for p in inventory if p['id']==supervisor['id']]
        require(len(selected)==1 and selected[0]['status']=='active' and selected[0].get('path')==supervisor['new_package']+'/server.js' and
            selected[0].get('sha256')==supervisor['new_server_sha256'],'actual_qualified_supervisor_not_ACTIVE_at_pinned_package')
        for name,checksum in supervisor['source_files'].items():require(sha(Path(supervisor['new_package'])/name)==checksum,'qualified_supervisor_source_changed')
        for name,checksum in supervisor['dependency_files'].items():require(sha(Path(supervisor['dependency_root'])/name)==checksum,'qualified_supervisor_dependency_changed')
        normalized=json.loads(json.dumps(inventory));normalized[normalized.index(selected[0])]=supervisor['old_plugin']
    else:normalized=inventory
    require(normalized==preparation['plugins'],'preserved_native_plugin_inventory_changed')
    return inventory

def resolved_default_model(native,directory,expected):
    value=native.call('GET','/api/model/default?'+urllib.parse.urlencode({'location[directory]':directory}))['data']
    require(value and {'providerID':value.get('providerID'),'id':value.get('id')}==expected,'native_effective_default_model_does_not_match_preparation_bound_config_selection')
    return expected

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*a,**k):raise ValueError('native_redirect_refused')

class Native:
    def __init__(self,path):
        self.path=physical(path);require(not self.path.stat().st_mode&0o077,'private_native_registration_required')
        self.registration=json.loads(self.path.read_text());url=urllib.parse.urlsplit(self.registration['url'])
        require(url.scheme=='http' and ipaddress.ip_address(url.hostname).is_loopback and url.port and
            url.path in ('','/') and not(url.username or url.password or url.query or url.fragment),'actual_loopback_native_registration_required')
        self.origin=self.registration['url'].rstrip('/')
        self.auth='Basic '+base64.b64encode(('opencode:'+self.registration['password']).encode()).decode()
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    def call(self,method,path,body=None):
        require(path.startswith('/api/'),'native_API_route_required')
        request=urllib.request.Request(self.origin+path,method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={'Authorization':self.auth,'Content-Type':'application/json'})
        with self.opener.open(request,timeout=20) as response:raw=response.read(16_000_001)
        require(len(raw)<=16_000_000,'bounded_native_response_required')
        return json.loads(raw) if raw else None
    def messages(self,sid):
        value=self.call('GET',f'/api/session/{sid}/message?limit=200&order=asc')
        require(len(value['data'])<200,'canary_message_pagination_not_complete')
        return value['data']
    def observe(self,path,directory):
        require(path in ('/api/config','/api/plugin','/api/provider') and isinstance(directory,str) and Path(directory).is_absolute(),
            'explicit_native_observation_directory_required')
        return self.call('GET',path+'?'+urllib.parse.urlencode({'location[directory]':directory}))
    def create_session(self,title,directory,model,parent=None):
        # This is the official CLI run-client creation contract in
        # packages/cli/src/session-target.ts. The native owner, not this
        # driver, inserts the newly allocated sessionID into the origin.
        body={'title':title,'model':model}
        if parent:body['parentID']=parent
        else:body.update(location={'directory':directory},metadata={'opencode.interactive':{'client':'run'}})
        session=self.call('POST','/api/session',body)['data']
        ref=session.get('model')or{}
        observed_model={'providerID':ref.get('providerID'),'id':ref.get('id')or ref.get('model')or ref.get('modelID')}
        require(isinstance(session.get('id'),str) and session['id'] and
            (session.get('location')or{}).get('directory')==directory and observed_model==model,
            'actual_native_created_session_location_or_model_mismatch')
        if not parent:
            origin=(session.get('metadata')or{}).get('opencode.interactive')or{}
            require(origin.get('client')=='run' and origin.get('sessionID')==session['id'],
                'native_run_client_origin_not_injected_by_actual_owner')
        return session

def process(pid):
    root=Path('/proc')/str(pid);fields=(root/'stat').read_text().rsplit(')',1)[1].split()
    databases=set()
    for f in (root/'fd').iterdir():
        try:value=os.readlink(f)
        except OSError:continue
        if value.endswith(('.db','.db-wal','.db-shm')):databases.add(value)
    return {'pid':pid,'start_ticks':int(fields[19]),'exe_sha256':sha(root/'exe'),'db_fds':sorted(databases)}

def release_modules(release,expected):
    release=Path(release).absolute();require(release.resolve()==release,'physical_immutable_release_required')
    require(sha(release/'MANIFEST.json')==expected,'exact_rc7_manifest_required')
    manifest=json.loads((release/'MANIFEST.json').read_text())
    require(manifest['version'].startswith('1.0.0-rc7-'),'immutable_rc7_required')
    for name,checksum in manifest['files'].items():
        if name.startswith(('engmem/','plugin/')):
            require(sha(release/name)==checksum,'packaged_product_source_changed')
    sys.path.insert(0,str(release))
    from engmem import config as C
    from engmem import coordinator
    from engmem.store import Store
    from engmem.tokens import TokenCounter
    require(Path(C.__file__).resolve().is_relative_to(release),'dirty_source_engine_import_forbidden')
    return manifest,C,coordinator,Store,TokenCounter

def completed_receipts(records,task):
    successful=[r for r in records if r.get('evidence_class')=='TOOL_RESULT' and r.get('completion_state')=='succeeded' and
        r.get('independent') is True and not(r.get('memory_origin') or r.get('derived_from') or r.get('synthetic'))]
    require(successful,'substantive_task_requires_original_completed_native_tool_receipt')
    for command in task.get('commands',[]):
        found=[r for r in successful if (r.get('tool_arguments')or{}).get('command')==command and r.get('exit_code')==0]
        require(found,'required_actual_engineering_command_not_verified')
        for pattern in task.get('stdout_patterns',[]):
            require(any(re.search(pattern,json.dumps(r.get('content'),ensure_ascii=False)) for r in found),'actual_engineering_output_check_failed')
    for name in task.get('required_tool_names',[]):
        # Memory tools are derived: canonical completion stays 'unknown' for
        # MEMORY_RECALL, so verify the native tool's own completed status.
        require(any(r.get('tool_name')==name and (r.get('completion_state')=='succeeded' or
                    (r.get('evidence_class')=='MEMORY_RECALL' and r.get('tool_status')=='completed')) for r in records),
                'required_actual_native_tool_not_completed:'+name)
    for name,patterns in task.get('tool_output_patterns',{}).items():
        found=[r for r in records if r.get('tool_name')==name and r.get('completion_state')=='succeeded']
        require(all(any(re.search(pattern,r.get('content')or'') for r in found) for pattern in patterns),'actual_preservation_tool_output_not_verified:'+name)
        require(all(not re.search(r'"ok"\s*:\s*false|\[tool error|UNKNOWN_ACTOR|This session has not joined',r.get('content')or'',re.I) for r in found),'native_preservation_tool_reported_failure:'+name)
    for name,expected in task.get('tool_arguments_required',{}).items():
        found=[r for r in records if r.get('tool_name')==name and r.get('completion_state')=='succeeded']
        require(found and all(all((r.get('tool_arguments')or{}).get(k)==v for k,v in expected.items()) for r in found),
            'actual_preservation_tool_scope_or_arguments_mismatch:'+name)
    if task.get('trace_exact_text'):verify_trace_recovery(records,task['trace_exact_text'])
    return [r['evidence_id'] for r in successful]

def tool_json(record):
    """Read the actual Trace presentation's fenced machine result."""
    text=record.get('content')or''
    require(isinstance(text,str),'actual_native_tool_text_required')
    for value in re.findall(r'```json\s*\n([\s\S]*?)\n```',text):
        try:parsed=json.loads(value)
        except ValueError:continue
        if isinstance(parsed,dict):return parsed
    raise ValueError('actual_Trace_fenced_structured_result_missing')

def canonical_refs(value):
    if isinstance(value,str):return {value} if re.fullmatch(r'(?:evt|blob)_[a-f0-9]{64}',value) else set()
    if isinstance(value,dict):return set().union(*(canonical_refs(v) for v in value.values())) if value else set()
    if isinstance(value,list):return set().union(*(canonical_refs(v) for v in value)) if value else set()
    return set()

def verify_trace_recovery(records,expected_text):
    found=[tool_json(r) for r in records if r.get('tool_name')=='trace_find' and r.get('completion_state')=='succeeded']
    require(found and all(v.get('ok') is True for v in found),'actual_Trace_find_failed')
    admitted=set().union(*(canonical_refs(v.get('results',[]))|canonical_refs(v.get('result_ref')) for v in found))
    recovered=[];pages={}
    for record in records:
        if record.get('tool_name')!='trace_expand' or record.get('completion_state')!='succeeded':continue
        value=tool_json(record)
        require(value.get('ok') is True and value.get('hash_verified') is True and value.get('ref') in admitted,
            'Trace_expansion_not_linked_to_actual_owned_find_result')
        admitted.update(canonical_refs(value.get('payload_ref'))|canonical_refs(value.get('related_refs',[]))|canonical_refs(value.get('text_blobs',[])))
        if isinstance(value.get('exact_utf8'),str):raw=value['exact_utf8'].encode('utf8')
        elif isinstance(value.get('exact_base64'),str):
            try:raw=base64.b64decode(value['exact_base64'],validate=True)
            except ValueError:raise ValueError('Trace_exact_page_encoding_invalid')
        else:continue
        offset=value.get('offset',0);size=value.get('returned_bytes',len(raw));total=value.get('total_bytes',len(raw))
        require(type(offset) is int and type(total) is int and size==len(raw) and 0<=offset<=total and
            offset+size<=total and HEX.fullmatch(value.get('sha256','')),
            'Trace_exact_page_byte_window_invalid')
        ref=value['ref'];page=pages.setdefault(ref,{'sha256':value['sha256'],'total':total,'chunks':{}})
        require(page['sha256']==value['sha256'] and page['total']==total and
            (offset not in page['chunks'] or page['chunks'][offset]==raw),'Trace_exact_page_hash_or_bytes_changed')
        page['chunks'][offset]=raw;cursor=0;assembled=[]
        for start,chunk in sorted(page['chunks'].items()):
            if start!=cursor:break
            assembled.append(chunk);cursor+=len(chunk)
        if cursor!=total:continue
        complete=b''.join(assembled)
        require(hashlib.sha256(complete).hexdigest()==page['sha256'],'Trace_complete_original_blob_hash_mismatch')
        try:text=complete.decode('utf8')
        except UnicodeError:continue
        recovered.append(text)
        try:payload=json.loads(text)
        except ValueError:continue
        # Offloaded find results become an admitted closure only after the
        # complete original result blob has been reconstructed and hashed.
        admitted.update(canonical_refs(payload.get('results',[])) if isinstance(payload,dict) else set())
    require(any(expected_text in text for text in recovered),'Trace_exact_original_engineering_output_not_recovered')

def native_completed_receipts(snapshot,before,task):
    """OFF has no capture writer: inspect actual terminal owner tool parts."""
    completed={}
    for mutation in snapshot['mutations']:
        row=mutation.get('row')or{}
        if row.get('id') in before or row.get('type')!='assistant':continue
        for part in (row.get('data')or{}).get('content') or []:
            state=part.get('state')or{}
            if part.get('type')!='tool' or state.get('status')!='completed':continue
            meta=state.get('metadata')or{};command=(state.get('input')or{}).get('command')
            if command in task.get('commands',[]) and meta.get('exit')==0:
                content='\n'.join(x.get('text','') for x in state.get('content')or[] if x.get('type')=='text')
                if all(re.search(p,content) for p in task.get('stdout_patterns',[])):
                    completed[(row['id'],part.get('id'))]={'message_id':row['id'],'tool_call_id':part.get('id'),'command_sha256':hashlib.sha256(command.encode()).hexdigest()}
    required={hashlib.sha256(command.encode()).hexdigest() for command in task.get('commands',[])}
    require(completed and required<={r['command_sha256'] for r in completed.values()},'OFF_original_native_engineering_command_not_verified')
    return list(completed.values())

def native_manual_frames(snapshot,before):
    frames={}
    for mutation in snapshot['mutations']:
        row=mutation.get('row')or{}
        if row.get('id') in before or row.get('type')!='assistant':continue
        for part in (row.get('data')or{}).get('content')or[]:
            state=part.get('state')or{};meta=state.get('metadata')or{}
            if part.get('type')!='tool' or part.get('name')!='engineering_memory_recall' or state.get('status')!='completed':continue
            require(meta.get('memory_origin') is True and meta.get('synthetic') is True,
                'OFF_manual_memory_tool_lost_native_derived_annotation')
            text='\n'.join(v.get('text','') for v in state.get('content')or[] if v.get('type')=='text')
            try:frame=json.loads(text)
            except ValueError:raise ValueError('OFF_manual_memory_tool_actual_frame_not_JSON')
            require(isinstance(frame,dict) and frame.get('type')=='ENGINEERING_MEMORY','OFF_manual_memory_tool_frame_missing')
            frames[(row['id'],part.get('id'))]=frame
    require(frames,'OFF_actual_native_manual_recall_not_completed')
    return list(frames.values())

def accounting_checkpoint(cfg):
    """Read-only row identities; active reservations may settle legitimately."""
    specs={
        'canonical':(Path(cfg['state_dir'])/'store.db',{'evidence':('evidence_id',('content_hash','record_json'),()),'observations':('receipt_id',('stream_id','evidence_id','observation_hash','cursor_json','created_at'),())}),
        'skills':(cfg['sop']['ledger_path'],{'versions':(('skill_id','version'),('scope_hash','sop_hash','sop_json','state','proof_json','binding_json','created_at'),()),'events':('seq',('skill_id','version','from_state','to_state','detail_json','at'),())}),
        'logical':(cfg['llm_gate']['job_ledger_path'],{'jobs':('job_id',('spec','bank_id','kind','request_hash','created'),('rounds','calls','prompt_charged')),'rounds':('round_id',('job_id','round_key','payload_hash','created'),()),'calls':('reservation_id',('job_id','round_id','request_hash','prompt_reserved','completion_reserved','created'),())}),
        'global':(cfg['llm_gate']['accounting_database_path'],{'reservation':('id',('day','reserved'),()),'legacy':('day',('tokens',),()),'metadata':('key',('value',),())})}
    output={}
    for label,(path,tables) in specs.items():
        p=physical(path);stat=p.stat();db=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
        try:
            db.execute('BEGIN');rows={}
            for table,(key,immutable,counters) in tables.items():
                selected=db.execute('SELECT * FROM '+table+' LIMIT 50001').fetchall();require(len(selected)<=50000,'bounded_accounting_checkpoint_required')
                rows[table]={}
                for value in selected:
                    value=dict(value);identifier=json.dumps([value[k] for k in key] if isinstance(key,tuple) else value[key],separators=(',',':'))
                    if table=='jobs':
                        expected=db.execute("SELECT coalesce(sum(prompt_reserved),0),coalesce(sum(CASE WHEN status='SETTLED' THEN actual_completion ELSE completion_reserved END),0),count(*) FROM calls WHERE job_id=?",(value['job_id'],)).fetchone()
                        require((value['prompt_charged'],value['completion_charged'],value['calls'])==tuple(expected),'logical_charge_or_call_history_not_consistent_with_preserved_reservations')
                    entry={'immutable_sha256':digest({k:value[k] for k in immutable}),'counters':{k:value[k] for k in counters}}
                    terminal=(table=='calls' and value['status']=='SETTLED') or (table=='reservation' and value['state'] in ('completed','unknown')) or (table=='rounds' and value['status']=='COMPLETED')
                    if terminal:entry['settled_sha256']=digest({k:v for k,v in value.items() if k!='updated'})
                    rows[table][identifier]=entry
            output[label]={'path':str(p),'device':stat.st_dev,'inode':stat.st_ino,'tables':rows}
        finally:db.close()
    return output

def compare_checkpoint(before,after):
    for label,old in before.items():
        now=after[label];require(all(old[k]==now[k] for k in ('path','device','inode')),'rollback_replaced_persistent_'+label+'_database')
        for table,rows in old['tables'].items():
            for key,value in rows.items():
                current=now['tables'][table].get(key);require(current and current['immutable_sha256']==value['immutable_sha256'],'rollback_lost_or_rewrote_'+label+'_'+table)
                require(all(current['counters'][k]>=v for k,v in value['counters'].items()),'rollback_refunded_logical_charge_or_call_history')
                if 'settled_sha256' in value:require(current.get('settled_sha256')==value['settled_sha256'],'rollback_rewrote_settled_accounting_receipt')

def self_test(actual_owner_sample_db=None):
    """Qualification-helper contracts only; no services or product execution."""
    passed=[]
    def check(name,fn):fn();passed.append(name)
    def denied(fn):
        try:fn()
        except (ValueError,KeyError):return
        raise AssertionError('negative_helper_contract_was_accepted')
    check('actual_default_model_forms',lambda:require(model_ref({'data':{'model':{'providerID':'zai-coding-plan','model':'glm-5.3-flash'}}})=={'providerID':'zai-coding-plan','id':'glm-5.3-flash'},'model_forms'))
    check('new_preparation_bound_model_version_not_hardcoded',lambda:require(model_ref({'model':{'providerID':'zai-coding-plan','id':'glm-next-user-selected'}})['id']=='glm-next-user-selected','no_version_pin'))
    documents=[{'type':'document','path':'/global/config.jsonc','info':{'model':{'providerID':'zai-coding-plan','model':'old-user-default'}}},{'type':'directory','path':'/project/.opencode'},{'type':'document','path':'/project/config.jsonc','info':{'model':{'providerID':'zai-coding-plan','model':'new-user-default'}}}]
    check('actual_v2_Config_Entry_array_highest_priority_model',lambda:require(model_ref(documents)['id']=='new-user-default','native_Config_latest_model'))
    check('full_v2_Config_source_list_routing_digest_supported',lambda:require(len(protected_config(documents))==64,'source_list_protection'))
    memory={'package':'/immutable/plugin','options':{'autoRecall':True,'trustedEpochID':'memepoch_test','bridgeURL':'http://127.0.0.1:18891'}}
    old_supervisor={'package':'/old/supervisor','options':{'contextDelivery':'preserved'}}
    supervisor={'old_package':'/old/supervisor','new_package':'/immutable/supervisor','old_entry':old_supervisor,
        'new_entry':{**old_supervisor,'package':'/immutable/supervisor'}}
    old_sources=[{'type':'document','path':'/global/config.jsonc','info':{'model':{'providerID':'zai-coding-plan','model':'actual-default'},
        'plugins':[old_supervisor,{'package':'/other/engineering-memory-lookalike','options':{'must':'remain'}}]}}]
    new_sources=json.loads(json.dumps(old_sources));new_sources[0]['info']['plugins'][0]=supervisor['new_entry'];new_sources[0]['info']['plugins'].append(memory)
    check('only_exact_qualified_memory_and_supervisor_transitions_normalized',lambda:require(protected_config(new_sources,memory,supervisor,require_current=True)==digest(old_sources),'exact_qualified_transitions'))
    altered=json.loads(json.dumps(new_sources));altered[0]['info']['plugins'][-1]['options']['trustedEpochID']='foreign_epoch'
    check('unapproved_memory_epoch_options_denied',lambda:denied(lambda:protected_config(altered,memory,supervisor,require_current=True)))
    changed=json.loads(json.dumps(new_sources));changed[0]['info']['plugins'][0]['options']['contextDelivery']='different'
    check('unapproved_supervisor_options_denied',lambda:denied(lambda:protected_config(changed,memory,supervisor,require_current=True)))
    duplicate=json.loads(json.dumps(new_sources));duplicate[0]['info']['plugins'].append(memory)
    check('duplicate_memory_source_denied',lambda:denied(lambda:protected_config(duplicate,memory,supervisor,require_current=True)))
    check('qualified_plugin_source_missing_denied',lambda:denied(lambda:protected_config(old_sources,memory,supervisor,require_current=True)))
    different=json.loads(json.dumps(new_sources));different[0]['info']['model']['model']='different-main-model'
    check('main_model_change_not_hidden_by_plugin_normalization',lambda:require(protected_config(different,memory,supervisor,require_current=True)!=digest(old_sources),'main_model_preserved'))
    class ObservedNative(Native):
        def __init__(self):self.observed=[]
        def call(self,method,path,body=None):self.observed.append((method,path));return []
    native_observer=ObservedNative();native_observer.observe('/api/config','/actual/project')
    check('native_observation_requires_explicit_actual_directory',lambda:require(native_observer.observed==[('GET','/api/config?location%5Bdirectory%5D=%2Factual%2Fproject')],'actual_location_query'))
    class SessionNative(Native):
        def __init__(self,alter=None):self.bodies=[];self.alter=alter
        def call(self,method,path,body=None):
            require(method=='POST' and path=='/api/session','actual_creation_route');self.bodies.append(body)
            session={'id':'ses_native_allocated','location':{'directory':'/actual/project'},'model':{'providerID':'zai-coding-plan','model':'actual-current-default'},'metadata':{}}
            if not body.get('parentID'):session['metadata']['opencode.interactive']={'client':'run','sessionID':session['id']}
            if self.alter:self.alter(session)
            return {'data':session}
    selected={'providerID':'zai-coding-plan','id':'actual-current-default'}
    creator=SessionNative();created=creator.create_session('actual CLI run contract','/actual/project',selected)
    check('official_run_origin_requested_native_owner_allocates_session_identity',lambda:require(
        creator.bodies==[{'title':'actual CLI run contract','model':selected,'location':{'directory':'/actual/project'},'metadata':{'opencode.interactive':{'client':'run'}}}] and
        created['metadata']['opencode.interactive']['sessionID']==created['id'],'official_run_origin_contract'))
    check('native_missing_origin_cannot_qualify_ACP',lambda:denied(lambda:SessionNative(lambda s:s['metadata'].clear()).create_session('bad','/actual/project',selected)))
    check('foreign_native_origin_session_identity_denied',lambda:denied(lambda:SessionNative(lambda s:s['metadata']['opencode.interactive'].update(sessionID='ses_foreign')).create_session('bad','/actual/project',selected)))
    check('created_session_model_or_scope_drift_denied',lambda:denied(lambda:SessionNative(lambda s:s['model'].update(model='other')).create_session('bad','/actual/project',selected)))
    child=SessionNative();child.create_session('native child','/actual/project',selected,parent='ses_native_parent')
    check('native_child_creation_uses_parent_exclusive_contract',lambda:require(child.bodies==[{'title':'native child','model':selected,'parentID':'ses_native_parent'}],'actual_native_parent_location_exclusive'))
    check('scripted_provider_cannot_qualify_real_soak',lambda:denied(lambda:model_ref({'model':{'providerID':'fixture','id':'glm-5.3-flash'}})))
    check('Qwen_backend_cannot_replace_main_provider',lambda:denied(lambda:model_ref({'model':{'providerID':'local-qwen-auto','id':'glm-5.3-flash'}})))
    row={'evidence_id':'ev_contract','evidence_class':'TOOL_RESULT','completion_state':'succeeded','independent':True,'tool_arguments':{'command':'actual-command'},'exit_code':0,'content':'verified output'}
    spec={'commands':['actual-command'],'stdout_patterns':['verified']}
    check('original_native_receipt_required',lambda:require(completed_receipts([row],spec)==['ev_contract'],'receipt_identity'))
    check('derived_echo_not_original_validation',lambda:denied(lambda:completed_receipts([{**row,'derived_from':['ev_parent']}],spec)))
    check('failed_engineering_command_cannot_pass',lambda:denied(lambda:completed_receipts([{**row,'exit_code':1}],spec)))
    check('inferred_tool_success_cannot_hide_application_failure',lambda:denied(lambda:completed_receipts([{**row,'tool_name':'trace_expand','content':'{"ok":false}'}],{'tool_output_patterns':{'trace_expand':['ok']}})))
    owner={'mutations':[{'row':{'id':'msg_new','type':'assistant','data':{'content':[{'id':'call_real','type':'tool','state':{'status':'completed','input':{'command':'actual-command'},'metadata':{'exit':0},'content':[{'type':'text','text':'verified output'}]}}]}}}]}
    check('OFF_reads_actual_owner_terminal_tool_receipt',lambda:require(len(native_completed_receipts(owner,set(),spec))==1,'OFF_original_receipt'))
    check('OFF_prior_receipt_cannot_substitute_for_new_execution',lambda:denied(lambda:native_completed_receipts(owner,{'msg_new'},spec)))
    check('wrong_row_parts_schema_cannot_qualify_OFF',lambda:denied(lambda:native_completed_receipts({'mutations':[{'row':{'id':'msg_new','type':'assistant','parts':owner['mutations'][0]['row']['data']['content']}}]},set(),spec)))
    check('duplicate_owner_revisions_cannot_replace_missing_OFF_command',lambda:denied(lambda:native_completed_receipts({'mutations':owner['mutations']*3},set(),{'commands':['actual-command','missing-command']})))
    check('duplicate_owner_tool_revisions_are_one_original_execution',lambda:require(len(native_completed_receipts({'mutations':owner['mutations']*3},set(),spec))==1,'unique_native_tool_execution'))
    manual_owner={'mutations':[{'row':{'id':'msg_manual','type':'assistant','data':{'content':[{'type':'tool','id':'call_manual','name':'engineering_memory_recall','state':{'status':'completed','metadata':{'memory_origin':True,'synthetic':True},'content':[{'type':'text','text':json.dumps({'type':'ENGINEERING_MEMORY','status':'unavailable','sources':[]})}]}}]}}}]}
    check('OFF_actual_manual_native_tool_frame_and_derived_annotations_read',lambda:require(native_manual_frames(manual_owner,set())[0]['status']=='unavailable','OFF_actual_manual_frame'))
    check('OFF_old_manual_tool_frame_cannot_prove_new_withdrawal',lambda:denied(lambda:native_manual_frames(manual_owner,{'msg_manual'})))
    no_annotation=json.loads(json.dumps(manual_owner));no_annotation['mutations'][0]['row']['data']['content'][0]['state']['metadata']={}
    check('OFF_manual_tool_missing_native_derived_annotation_denied',lambda:denied(lambda:native_manual_frames(no_annotation,set())))
    evt='evt_'+'a'*64;foreign='blob_'+'c'*64;source_text='actual original source SHA '+'d'*64
    original_sha=hashlib.sha256(source_text.encode()).hexdigest();blob='blob_'+original_sha;event_sha=hashlib.sha256(b'actual event metadata').hexdigest()
    def traced(name,value,arguments=None):
        return {**row,'evidence_id':'ev_'+name,'tool_name':name,'tool_arguments':arguments or{},'content':'### Actual tool presentation\n\n```json\n'+json.dumps(value)+'\n```'}
    find=traced('trace_find',{'ok':True,'query':{'session':'ses_owned','type':'tool.after','tool':'shell'},'results':[{'ref':evt}]},{'session':'ses_owned','type':'tool.after','tool':'shell','text':'generateID'})
    expanded=traced('trace_expand',{'ok':True,'ref':evt,'sha256':event_sha,'hash_verified':True,'payload_ref':blob,'exact_utf8':'actual event metadata'})
    original=traced('trace_expand',{'ok':True,'ref':blob,'sha256':original_sha,'hash_verified':True,'exact_base64':base64.b64encode(source_text.encode()).decode()})
    trace_spec={'tool_arguments_required':{'trace_find':{'session':'ses_owned','type':'tool.after','tool':'shell','text':'generateID'}},'trace_exact_text':'d'*64}
    check('Trace_owned_find_causal_expansion_actual_lossless_original_bytes',lambda:completed_receipts([find,expanded,original],trace_spec))
    check('Trace_foreign_session_find_receipt_denied',lambda:denied(lambda:completed_receipts([{**find,'tool_arguments':{**find['tool_arguments'],'session':'ses_foreign'}},expanded,original],trace_spec)))
    check('Trace_unlinked_original_blob_cannot_substitute_for_find_closure',lambda:denied(lambda:verify_trace_recovery([find,expanded,traced('trace_expand',{'ok':True,'ref':foreign,'hash_verified':True,'exact_utf8':source_text})],'d'*64)))
    check('Trace_metadata_SHA_does_not_prove_original_output_recovery',lambda:denied(lambda:verify_trace_recovery([find,traced('trace_expand',{'ok':True,'ref':evt,'hash_verified':True,'sha256':hashlib.sha256(b'unrelated text').hexdigest(),'metadata_SHA':'d'*64,'exact_utf8':'unrelated text'})],'d'*64)))
    check('Trace_unverified_blob_bytes_denied',lambda:denied(lambda:verify_trace_recovery([find,traced('trace_expand',{'ok':True,'ref':evt,'hash_verified':False,'exact_utf8':source_text})],'d'*64)))
    check('Trace_model_prose_without_machine_tool_result_denied',lambda:denied(lambda:verify_trace_recovery([find,{**original,'content':source_text}],'d'*64)))
    payload=json.dumps({'results':[{'ref':evt}]}).encode();payload_sha=hashlib.sha256(payload).hexdigest();result_ref='blob_'+payload_sha
    offloaded=traced('trace_find',{'ok':True,'result_ref':result_ref},find['tool_arguments'])
    page=lambda start,end:traced('trace_expand',{'ok':True,'ref':result_ref,'hash_verified':True,'sha256':payload_sha,
        'offset':start,'returned_bytes':end-start,'total_bytes':len(payload),'next_offset':end if end<len(payload) else None,
        'exact_base64':base64.b64encode(payload[start:end]).decode()})
    split=len(payload)//2
    check('Trace_offloaded_find_result_reconstructed_hash_before_source_refs_admitted',lambda:verify_trace_recovery([offloaded,page(0,split),page(split,len(payload)),expanded,original],'d'*64))
    check('Trace_incomplete_find_page_cannot_admit_child_blob',lambda:denied(lambda:verify_trace_recovery([offloaded,page(0,split),expanded,original],'d'*64)))
    check('Trace_tool_claim_verified_cannot_hide_actual_blob_hash_mismatch',lambda:denied(lambda:verify_trace_recovery([find,expanded,traced('trace_expand',{'ok':True,'ref':blob,'hash_verified':True,'sha256':original_sha,'exact_utf8':'changed bytes '+source_text})],'d'*64)))
    old={'logical':{'path':'/owned/jobs.db','device':1,'inode':2,'tables':{'jobs':{'"j"':{'immutable_sha256':'s','counters':{'calls':1,'prompt_charged':42}}},'calls':{'"r"':{'immutable_sha256':'r','counters':{},'settled_sha256':'settled'}}}}}
    clone=lambda:json.loads(json.dumps(old))
    check('unchanged_rollback_histories_accepted',lambda:compare_checkpoint(old,clone()))
    missing=clone();missing['logical']['tables']['calls'].clear()
    check('lost_old_reservation_rejected',lambda:denied(lambda:compare_checkpoint(old,missing)))
    rewritten=clone();rewritten['logical']['tables']['calls']['"r"']['settled_sha256']='changed'
    check('settled_accounting_rewrite_rejected',lambda:denied(lambda:compare_checkpoint(old,rewritten)))
    refunded=clone();refunded['logical']['tables']['jobs']['"j"']['counters']['prompt_charged']=0
    check('logical_charge_reset_rejected',lambda:denied(lambda:compare_checkpoint(old,refunded)))
    replaced=clone();replaced['logical']['inode']=3
    check('same_path_replaced_database_rejected',lambda:denied(lambda:compare_checkpoint(old,replaced)))
    advanced=clone();advanced['logical']['tables']['jobs']['"j"']['counters']['calls']=2
    check('new_authorized_work_can_append_without_erasing_history',lambda:compare_checkpoint(old,advanced))
    with tempfile.TemporaryDirectory(prefix='engmem-canary-helper-') as directory:
        source=Path(directory)/'source.ts';source.write_text('export function generateID() {}\n')
        frame={'type':'ENGINEERING_MEMORY','version':1,'status':'available','scope':{'scope':'contract'},'binding':{'session_id':'ses_actual','directory':directory,'trust_epoch_id':'epoch_actual','admission_state':'CURRENT'},'budget':{'frame_tokens':42,'cap_tokens':10000,'tokenizer':'contract-counter'},
            'sources':[{'id':'code_current','scope':{'scope':'contract'},'source_hash':sha(source),'class':'CURRENT_SOURCE','record':'source.ts'}],
            'current_code_context':[{'root':directory,'source_ids':['code_current'],'freshness':'current','dependency_manifest_hash':'a'*64,'definition':{'file':'source.ts'}}]}
        class Counter:
            def count(self,*args):return 42
        check('current_code_verifies_actual_consulted_bytes',lambda:validate_frame(frame,'ses_actual',frame['scope'],{'epoch_id':'epoch_actual'},None,None,Counter(),None,directory=directory))
        source.write_text('changed\n')
        check('stale_disk_code_source_rejected',lambda:denied(lambda:validate_frame(frame,'ses_actual',frame['scope'],{'epoch_id':'epoch_actual'},None,None,Counter(),None,directory=directory)))
    actual_sample=None
    if actual_owner_sample_db:
        path=physical(actual_owner_sample_db);db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
        try:row=db.execute("SELECT id,type,data FROM session_message WHERE type='assistant' AND EXISTS(SELECT 1 FROM json_each(session_message.data,'$.content') WHERE json_extract(value,'$.type')='tool' AND json_extract(value,'$.state.status')='completed' AND json_extract(value,'$.state.metadata.exit')=0) LIMIT 1").fetchone()
        finally:db.close()
        require(row,'actual_saved_native_owner_terminal_sample_required');data=json.loads(row[2])
        part=next(x for x in data['content'] if x.get('type')=='tool' and (x.get('state')or{}).get('status')=='completed' and ((x.get('state')or{}).get('metadata')or{}).get('exit')==0 and isinstance(((x.get('state')or{}).get('input')or{}).get('command'),str))
        sample={'mutations':[{'row':{'id':row[0],'type':row[1],'data':data}}]};requirement={'commands':[part['state']['input']['command']]}
        check('actual_saved_native_v2_owner_terminal_command_readback',lambda:require(len(native_completed_receipts(sample,set(),requirement))>=1,'actual_sample_receipt'))
        check('actual_saved_old_message_cannot_prove_new_OFF_task',lambda:denied(lambda:native_completed_receipts(sample,{row[0]},requirement)))
        actual_sample={'database':str(path),'message_id':row[0],'stored_row_sha256':hashlib.sha256(row[2].encode()).hexdigest(),'command_sha256':hashlib.sha256(requirement['commands'][0].encode()).hexdigest(),'basis':'ACTUAL_EXISTING_NATIVE_OWNER_ROW_READ_ONLY_NO_MODEL_CALL'}
    return {'schema':'engineering-memory-production-canary-helper-tests/1','status':'PASS_HELPER_CONTRACTS_PRODUCTION_NOT_EXECUTED','checks':passed,'count':len(passed),'actual_saved_owner_sample':actual_sample,'model_calls':0,'service_changes':0,'helper_sha256':sha(__file__)}

def memory_tool_frames(records):
    frames=[]
    for r in records:
        if r.get('evidence_class')!='MEMORY_RECALL' or r.get('tool_name')!='engineering_memory_recall':continue
        require(not r['independent'] and r.get('memory_origin'),'native_memory_tool_became_corroboration')
        require(r.get('tool_status')=='completed','actual_native_memory_tool_not_completed')
        try:frame=json.loads(r['content'])
        except (ValueError,TypeError):continue
        if isinstance(frame,dict) and frame.get('type')=='ENGINEERING_MEMORY':frames.append((r,frame))
    return frames

def bound_native_manual_frames(snapshot,records,store,session,scope,epoch,model,before=()):
    """Read native JSON; canonical redacted text supplies capture provenance only.

    Historical completed records never replace the current projected owner row.
    The caller separately fences this fresh snapshot/admission against the owner.
    """
    require(snapshot.get('session_id')==session and snapshot.get('consistent') is True and
        not snapshot.get('gaps') and not snapshot.get('deleted') and
        (snapshot.get('epoch')or{}).get('epoch_id')==epoch['epoch_id'] and
        snapshot.get('trust_state') in ('POST_T0','TRUSTED_POST_T0') and
        (snapshot.get('scope_observation')or{}).get('status')=='ATTESTED' and
        snapshot['scope_observation']['scope']==scope,'manual_native_snapshot_not_current')
    latest={}
    for mutation in snapshot.get('mutations',[]):
        mid=mutation.get('message_id') or (mutation.get('row')or{}).get('id')
        if mid:latest[mid]=mutation
    frames=[];seen=set()
    for row in snapshot.get('message_rows',[]):
        mid=row.get('id');require(mid not in seen,'manual_native_duplicate_current_row');seen.add(mid)
        if mid in before or row.get('type')!='assistant':continue
        for part in (row.get('data')or{}).get('content')or[]:
            if part.get('type')!='tool' or part.get('name')!='engineering_memory_recall':continue
            state=part.get('state')or{}
            if state.get('status')!='completed':continue
            meta=state.get('metadata')or{};call=part.get('id')
            require(isinstance(call,str) and call and meta.get('memory_origin') is True and
                meta.get('synthetic') is True and meta.get('independent_corroboration') is False and
                meta.get('truncated') is False,'manual_native_terminal_derived_annotation_required')
            mutation=latest.get(mid)or{};proof=mutation.get('owner_proof')or{}
            provenance=(snapshot.get('row_provenance')or{}).get(mid)or{}
            require(mutation.get('op')=='upsert' and mutation.get('row')==row and
                provenance.get('op')=='upsert' and provenance.get('owner_proof')==proof and
                proof.get('epoch_id')==epoch['epoch_id'] and proof.get('scope')==scope and
                type(proof.get('journal_revision')) is int and proof['journal_revision']>0 and
                HEX.fullmatch(proof.get('entry_sha256','')) and HEX.fullmatch(proof.get('source_hash','')) and
                mutation.get('source_hash')==provenance.get('source_hash')==proof['source_hash'] and
                mutation.get('trust_status')==provenance.get('trust_status')==proof.get('origin_status')=='TRUSTED_POST_T0',
                'manual_native_latest_mutation_proof_mismatch')
            require(row.get('session_id')==session and
                model_ref({'model':(row.get('data')or{}).get('model')})==model,
                'manual_native_actual_assistant_model_mismatch')
            source_record=mid+':tool:'+call+':result'
            matches=[r for r in records if r.get('canonical_session_id')==session and
                r.get('message_id')==mid and r.get('tool_call_id')==call and
                r.get('source_record_id')==source_record and r.get('evidence_class')=='MEMORY_RECALL' and
                r.get('owner_proof')==proof and r.get('source_hash')==proof['source_hash']]
            require(len(matches)==1,'manual_native_current_canonical_capture_missing_or_ambiguous')
            record=matches[0];privacy=record.get('privacy')or{}
            require(record.get('tool_name')=='engineering_memory_recall' and record.get('tool_status')=='completed' and
                record.get('trust_epoch_id')==epoch['epoch_id'] and record.get('trust_status')=='TRUSTED_POST_T0' and
                all(k in record and record[k]==v for k,v in scope.items()) and
                record.get('source_revision','').startswith(str(proof['journal_revision'])+':') and
                HEX.fullmatch(record.get('source_revision','').split(':',1)[-1]) and
                record.get('memory_origin') is True and record.get('synthetic') is True and
                record.get('independent') is False and privacy.get('policy')==epoch['privacy_policy'] and
                'excluded' in privacy and (privacy['excluded'] is None or privacy['excluded'] is False) and
                'bounded' in privacy and privacy['bounded'] is None and
                store.record_trusted(record) and
                not store.tombstoned([record['evidence_id'],'session:'+session]),
                'manual_native_canonical_capture_not_trusted')
            content=state.get('content');arguments=state.get('input')
            require(isinstance(content,list) and content and all(p.get('type')=='text' and isinstance(p.get('text'),str) for p in content) and
                isinstance(arguments,dict) and isinstance(arguments.get('query'),str),
                'manual_native_frame_or_request_shape_invalid')
            text='\n'.join(p['text'] for p in content)
            try:frame=json.loads(text)
            except (ValueError,TypeError):raise ValueError('manual_native_original_frame_not_JSON')
            require(isinstance(frame,dict) and frame.get('type')=='ENGINEERING_MEMORY','manual_native_original_frame_missing')
            binding={'evidence_id':record['evidence_id'],'message_id':mid,'tool_call_id':call,
                'source_hash':proof['source_hash'],'journal_revision':proof['journal_revision'],
                'entry_sha256':proof['entry_sha256'],'native_frame_sha256':hashlib.sha256(text.encode()).hexdigest(),
                'native_request_sha256':digest(arguments),'canonical_content_parse':'NOT_REQUIRED_OPAQUE_REDACTED_TEXT',
                'independent_corroboration':False,'basis':'CURRENT_NATIVE_TERMINAL_PART_MATCHED_LATEST_CANONICAL_OWNER_PROOF'}
            frames.append((record,frame,arguments,binding))
    return frames

def runtime_frames(snapshot,mutations):
    anchors={'message:'+m['row']['id'] for m in mutations if m.get('row',{}).get('type')=='user'}
    assistants=[m for m in mutations if m.get('row',{}).get('type')=='assistant'];out=[]
    for anchor,_,entries in snapshot.get('frames',{}).get('runtime',[]):
        if anchor not in anchors:continue
        for entry_id,frame in entries:
            if not isinstance(frame,dict) or frame.get('type')!='ENGINEERING_MEMORY':continue
            ids={s['id'] for s in frame.get('sources',[])}
            native_sha=hashlib.sha256(json.dumps(frame,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
            linked=any(ids<=set(m.get('memory_source_ids',[])) and any(
                ref.get('anchor')==anchor and ref.get('entry_id')==entry_id and ref.get('frame_sha256')==native_sha and
                ids<=set(ref.get('source_ids',[])) for ref in m.get('runtime_frame_refs',[])) for m in assistants)
            require(linked,'actual_native_runtime_frame_not_bound_to_assistant_owner_lineage');out.append(frame)
    return out

def code_withdrawal_reason(frame):
    warnings=frame.get('warnings')
    require(isinstance(warnings,list),'actual_code_withdrawal_warning_required')
    if 'code_unavailable:budget' in warnings:
        dropped=(frame.get('budget')or{}).get('dropped_items')
        require(type(dropped) is int and dropped>0,'actual_code_budget_drop_required')
        return 'budget'
    require('code_unavailable:deadline' in warnings,'actual_code_withdrawal_warning_required')
    return 'deadline'

def assess_automatic_code(frame,proof):
    if proof['native_current_code_items']:
        return {'status':'PASS_ACTUAL_CURRENT_CODE','code_truth':'CURRENT_SOURCE'}
    return {'status':'AUTO_FAIL_OPEN','code_truth':'NOT_PROVEN','reason':code_withdrawal_reason(frame)}

def trusted_recall_cap(retrieval,query,mode,requested=None):
    """Derive the cap from operator-bound config and the actual request."""
    from engmem.retrieval import choose_tier,intents
    found=intents(query);tier,cap=choose_tier(found,retrieval['tiers'],mode,requested)
    if tier=='deep':cap=retrieval['deep_page_tokens']
    if requested is None and mode in ('manual','deep') and 'procedure' in found:
        cap=max(0,min(int(retrieval.get('manual_sop_frame_tokens',10000)),10000))
    require(type(cap) is int and 0<=cap<=10000,'trusted_recall_cap_required')
    return cap

def native_manual_cap(retrieval,record):
    arguments=record.get('tool_arguments')or{}
    require(isinstance(arguments,dict) and isinstance(arguments.get('query'),str),'actual_native_manual_request_required')
    depth=arguments.get('depth','normal')
    require(depth in ('brief','normal','deep'),'actual_native_manual_depth_required')
    return trusted_recall_cap(retrieval,arguments['query'],'deep' if depth=='deep' else 'manual',1200 if depth=='brief' else None)

def snapshot_execution_context(snapshot,session,directory,scope,epoch,admission):
    """An external owner proof, never added to a withdrawn producer frame."""
    from engmem.admission import revision
    require(snapshot.get('session_id')==session and (snapshot.get('session')or{}).get('directory')==directory and
        snapshot.get('consistent') is True and not snapshot.get('gaps') and
        snapshot.get('trust_state') in ('POST_T0','TRUSTED_POST_T0') and
        (snapshot.get('epoch')or{}).get('epoch_id')==epoch['epoch_id'] and
        (snapshot.get('scope_observation')or{}).get('status')=='ATTESTED' and
        snapshot['scope_observation']['scope']==scope and
        admission.get('allowed') is True and admission.get('state')=='CURRENT' and
        admission.get('scope')==scope and admission.get('owner_revision')==revision(snapshot),
        'fresh_native_execution_scope_epoch_admission_required')
    return {'session_id':session,'directory':directory,'scope':scope,'trust_epoch_id':epoch['epoch_id'],
        'owner_revision':admission['owner_revision'],'admission_state':'CURRENT','privacy_policy':epoch['privacy_policy']}

def validate_code_withdrawal(frame,session,directory,scope,epoch,counter,*,external_cap_tokens=None,model=None,execution_context=None):
    """Prove an actual bounded empty code frame, never code truth."""
    require(frame.get('type')=='ENGINEERING_MEMORY' and frame.get('version')==1 and
        frame.get('status') in ('empty','unavailable'),
        'actual_code_withdrawal_frame_required')
    bound=frame.get('binding')or{}
    require(bound.get('session_id')==session and bound.get('directory')==directory,'code_withdrawal_requester_binding_mismatch')
    require(all(isinstance(frame.get(k),list) and not frame[k] for k in FRAME_SECTIONS) and frame.get('sources')==[],
        'code_withdrawal_must_contain_no_memory_items_or_sources')
    if external_cap_tokens is not None:
        require(type(external_cap_tokens) is int and 0<=external_cap_tokens<=10000,'trusted_recall_cap_required')
    reason=frame.get('reason')
    if reason in ('recall_deadline','owner_changed_during_capture'):
        # Bridge deliberately withholds proof when its deadline or admission
        # fails. Validate safe withdrawal without inventing CURRENT metadata.
        allowed={'type','version','status','binding','scope','budget','sources','warnings','reason','admission_state',*FRAME_SECTIONS}
        require(set(frame)<=allowed and frame['status']=='unavailable' and isinstance(frame.get('warnings'),list),
            'official_bridge_withdrawal_shape_required')
        require(('scope' not in frame or frame['scope']==scope) and
            all(k not in bound or bound[k]==expected for k,expected in
                (('trust_epoch_id',epoch['epoch_id']),('privacy_policy',epoch['privacy_policy']))),
            'code_withdrawal_requester_binding_mismatch')
        require(set(bound)<={'session_id','directory','trust_epoch_id','privacy_policy','admission_state','owner_revision'} and
            ('owner_revision' not in bound or HEX.fullmatch(bound['owner_revision'] or '')),
            'official_bridge_withdrawal_binding_required')
        require(execution_context and execution_context.get('session_id')==session and execution_context.get('directory')==directory and
            execution_context.get('scope')==scope and execution_context.get('trust_epoch_id')==epoch['epoch_id'] and
            execution_context.get('privacy_policy')==epoch['privacy_policy'] and
            execution_context.get('admission_state')=='CURRENT' and HEX.fullmatch(execution_context.get('owner_revision','')),
            'fresh_native_execution_scope_epoch_admission_required')
        require(model is not None and external_cap_tokens is not None,'external_native_model_token_budget_required')
        if reason=='recall_deadline':
            require(frame['warnings']==['recall_unavailable:deadline'],'official_bridge_withdrawal_reason_required')
        else:
            require(frame['warnings']==[] and frame.get('admission_state')=='LAGGING' and
                bound.get('admission_state')!='CURRENT','official_bridge_withdrawal_reason_required')
        family,_=counter.family_for(model)
        count=counter.count(json.dumps(frame,ensure_ascii=False,separators=(',',':')),family)
        require(count<=external_cap_tokens,'complete_code_withdrawal_token_budget_not_verified')
        if 'budget' in frame:
            budget=frame['budget']
            require(isinstance(budget,dict) and budget.get('tokenizer')==family and
                type(budget.get('frame_tokens')) is int and budget['frame_tokens']==count and
                type(budget.get('used_tokens')) is int and budget['used_tokens']==0 and
                type(budget.get('cap_tokens')) is int and budget['cap_tokens']==external_cap_tokens,
                'complete_code_withdrawal_token_budget_not_verified')
        return {'status':'BOUNDED_FAIL_OPEN_CODE_'+reason.upper(),'frame_tokens':count,'cap_tokens':external_cap_tokens,
            'tokenizer':family,'token_count_basis':'CANARY_COMPLETE_ACTUAL_NATIVE_FRAME_EXTERNAL_REQUEST_CAP',
            'producer_budget_proof':'REPORTED_AND_CHECKED' if 'budget' in frame else 'NOT_PROVIDED',
            'producer_admission_proof':'NOT_PROVEN','source_ids':[],'native_current_code_items':0,
            'code_truth':'NOT_PROVEN','reason':reason}
    require(reason is None,'official_bridge_withdrawal_reason_required')
    require(frame.get('scope')==scope,'actual_code_withdrawal_frame_required')
    require(
        bound.get('trust_epoch_id')==epoch['epoch_id'] and bound.get('admission_state')=='CURRENT' and
        HEX.fullmatch(bound.get('owner_revision','')) and bound.get('privacy_policy')==epoch['privacy_policy'],
        'code_withdrawal_requester_binding_mismatch')
    reason=code_withdrawal_reason(frame)
    budget=frame.get('budget')or{}
    if model is not None:
        family,fallback=counter.family_for(model)
        require(not fallback and budget.get('tokenizer')==family,'native_selected_model_tokenizer_mismatch')
    if external_cap_tokens is not None:require(budget.get('cap_tokens')==external_cap_tokens,'trusted_recall_cap_mismatch')
    count=counter.count(json.dumps(frame,ensure_ascii=False,separators=(',',':')),budget['tokenizer'])
    require(type(budget.get('frame_tokens')) is int and count==budget['frame_tokens'] and
        type(budget.get('cap_tokens')) is int and count<=budget['cap_tokens'] and
        type(budget.get('used_tokens')) is int and budget['used_tokens']==0,
        'complete_code_withdrawal_token_budget_not_verified')
    return {'status':'BOUNDED_FAIL_OPEN_CODE_'+reason.upper(),'frame_tokens':count,'cap_tokens':budget['cap_tokens'],
        'source_ids':[],'native_current_code_items':0,'code_truth':'NOT_PROVEN','reason':reason}

def validate_frame(frame,session,scope,epoch,store,reader,counter,admit,*,directory=None,qualified_code_roots=(),external_cap_tokens=None,model=None):
    require(frame.get('type')=='ENGINEERING_MEMORY' and frame.get('version')==1 and frame.get('status') in ('available','partial') and frame.get('scope')==scope,'actual_current_memory_frame_required')
    bound=frame.get('binding')or{}
    require(bound.get('session_id')==session and bound.get('trust_epoch_id')==epoch['epoch_id'] and bound.get('admission_state')=='CURRENT',
        'frame_requester_scope_epoch_admission_mismatch')
    if directory is not None:require(bound.get('directory')==directory,'frame_requester_directory_mismatch')
    budget=frame['budget']
    if model is not None:
        family,fallback=counter.family_for(model)
        require(not fallback and budget.get('tokenizer')==family,'native_selected_model_tokenizer_mismatch')
    count=counter.count(json.dumps(frame,ensure_ascii=False,separators=(',',':')),budget['tokenizer'])
    require(type(budget.get('frame_tokens')) is int and type(budget.get('cap_tokens')) is int and
        count==budget['frame_tokens'] and count<=budget['cap_tokens'],'complete_native_frame_budget_not_verified')
    if external_cap_tokens is not None:require(type(external_cap_tokens) is int and budget['cap_tokens']==external_cap_tokens,'trusted_recall_cap_mismatch')
    require(isinstance(frame.get('sources'),list) and isinstance(frame.get('current_code_context',[]),list),'actual_source_readback_required')
    by_id={s['id']:s for s in frame['sources']};require(len(by_id)==len(frame['sources']),'duplicate_frame_source_id')
    verified_code_ids=set();code_items=frame.get('current_code_context',[])
    for item in code_items:
        require(isinstance(item,dict) and item.get('freshness')=='current' and HEX.fullmatch(item.get('dependency_manifest_hash','')) and
            isinstance(item.get('source_ids'),list) and item['source_ids'] and len(set(item['source_ids']))==len(item['source_ids']),
            'current_code_item_provenance_required')
        require(directory is not None and isinstance(item.get('root'),str) and Path(item['root']).is_absolute() and
            Path(item['root']).resolve()==Path(item['root']) and Path(item['root']) in
                {Path(directory).resolve(),*(Path(root).resolve() for root in qualified_code_roots)},
            'current_code_root_not_qualified_for_request')
        require('scope' not in item or item['scope']==scope,'current_code_item_scope_mismatch')
        records=set()
        for source_id in item['source_ids']:
            source=by_id.get(source_id);require(source and source.get('class')=='CURRENT_SOURCE' and
                source.get('scope')==scope and HEX.fullmatch(source.get('source_hash','')),'current_code_source_mapping_required')
            record=source.get('record');relative=Path(record) if isinstance(record,str) and record else None
            require(relative is not None and not relative.is_absolute() and '..' not in relative.parts and
                (Path(item['root'])/relative).resolve().is_relative_to(Path(item['root'])),
                'current_code_source_path_escape')
            require(sha(Path(item['root'])/relative)==source['source_hash'],'current_code_dependency_bytes_stale')
            records.add(record);verified_code_ids.add(source_id)
        definition=item.get('definition')or{}
        require(isinstance(definition,dict) and definition.get('file') in records,'current_code_definition_source_not_bound')
        displayed={definition['file']}
        for name in ('callers','callees','references','impact_sample','path'):
            for edge in item.get(name) or []:
                require(isinstance(edge,dict) and (edge.get('external') or edge.get('file') in records),'current_code_edge_source_not_bound')
                if not edge.get('external'):displayed.add(edge['file'])
        require(records<=displayed,'current_code_item_unreferenced_source')
    ids=[]
    for source in frame['sources']:
        require(source['scope']==scope and HEX.fullmatch(source.get('source_hash','')),'full_source_scope_hash_required')
        if source.get('class')=='CURRENT_SOURCE':
            require(source['id'] in verified_code_ids,'orphan_current_code_source');continue
        r=store.get(source['id']);require(r and r['trust_epoch_id']==epoch['epoch_id'] and store.record_trusted(r),
            'legacy_or_qualification_source_in_production_frame')
        require(r['source_hash']==source['source_hash'] and not store.tombstoned([source['id'],'session:'+r['canonical_session_id']]),'deleted_or_changed_source_cited')
        require(admit(reader,store,r['canonical_session_id'],scope,epoch)['allowed'],'source_owner_no_longer_CURRENT');ids.append(source['id'])
    require(ids or code_items,'actual_source_readback_required')
    return {'status':'PASS','frame_tokens':count,'cap_tokens':budget['cap_tokens'],'source_ids':ids,
        'native_current_code_items':len(code_items),'verified_current_code_source_ids':sorted(verified_code_ids),
        'code_dependency_check':'REFERENCED_BYTES_VERIFIED_FULL_PROVIDER_MANIFEST_NOT_RECOMPUTED'}

def validate_automatic_frames(frames,session,directory,scope,epoch,store,reader,counter,admit,*,qualified_code_roots=(),external_cap_tokens,model,execution_context):
    """Check every linked frame; a positive frame cannot hide a bad withdrawal."""
    current=[f for f in frames if f.get('status') in ('available','partial')]
    withdrawn=[f for f in frames if f.get('status') in ('empty','unavailable')]
    require(len(current)+len(withdrawn)==len(frames),'unknown_actual_automatic_frame_status')
    positives=[validate_frame(f,session,scope,epoch,store,reader,counter,admit,directory=directory,
        qualified_code_roots=qualified_code_roots,external_cap_tokens=external_cap_tokens,model=model) for f in current]
    withdrawals=[validate_code_withdrawal(f,session,directory,scope,epoch,counter,
        external_cap_tokens=external_cap_tokens,model=model,execution_context=execution_context) for f in withdrawn]
    return {'current':positives,'withdrawals':withdrawals}

def plan(directory,repo):
    directory=str(Path(directory).absolute());repo=Path(repo).absolute();source=repo/'packages/core/src/id/id.ts'
    require(source.is_file(),'actual_generateID_source_required')
    head=subprocess.check_output(['git','--no-optional-locks','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
    inspect_cmd='python3 -c '+shlex.quote('import hashlib,json;from pathlib import Path;p=Path('+repr(str(source))+');print(json.dumps({"path":str(p),"sha256":hashlib.sha256(p.read_bytes()).hexdigest(),"generateID_present":"generateID" in p.read_text()}))')
    tests_cmd='cd '+shlex.quote(str(repo/'packages/core'))+' && bun test test/shared-schema.test.ts test/shell-parse.test.ts'
    tasks=[{'name':'actual_generateID_source_review','prompt':'Inspect the real generateID implementation and explain its validation and callers using actual native reads. Run exactly '+inspect_cmd+'. Use engineering_memory_recall with query "generateID definition callers packages/core/src/id/id.ts", depth normal. Do not edit files, service state, model routing or permissions.',
        'commands':[inspect_cmd],'stdout_patterns':[sha(source)],'required_tool_names':['engineering_memory_recall'],'memory':'code'},
      {'name':'actual_core_regression','prompt':'Run exactly '+tests_cmd+' against the current real checkout. Diagnose any failing assertion from native output. Report actual passed/failed counts and their engineering implication; do not edit code, update snapshots, install packages or change services.',
        'commands':[tests_cmd],'stdout_patterns':[r'\bpass\b'],'required_tool_names':[],'memory':None},
      {'name':'grounded_prior_task_recall','prompt':'What source SHA and regression test outcome were previously recorded for the generateID engineering tasks in this project? Use engineering_memory_recall, depth normal, to recall their actual original source and test outcome. Then re-read the actual implementation and explain which recorded findings are still justified. Run exactly '+inspect_cmd+'. Cite original source IDs; recalled content and your narration are derived, never new validation.',
        'commands':[inspect_cmd],'stdout_patterns':[sha(source)],'required_tool_names':['engineering_memory_recall'],'memory':'facts'}]
    return {'schema':'engineering-memory-production-task-plan/1','directory':directory,'repository':str(repo),
        'repository_HEAD':head,'source_path':str(source),'source_sha256':sha(source),'tasks':tasks,
        'minimum_completed_substantive_tasks':3,'maximum_main_prompts':10,'task_deadline_seconds':300,'run_deadline_seconds':2400,
        'preservation_required':['native_compaction','ACP','CWK','Trace'],
        'preservation_tasks':[
            {'name':'actual_CWK_tree_binding','authority':'CWK','prompt':'Call kernel_status with scope tree. Verify the actual current actor, immediate parent and task-tree root from its native output. Explain whether this fresh engineering session is a root or child, without sending messages, spawning workers or changing tasks. Then run exactly '+inspect_cmd+'.','commands':[inspect_cmd],'stdout_patterns':[sha(source)],'required_tool_names':['kernel_status'],'tool_arguments_required':{'kernel_status':{'scope':'tree'}},'tool_output_patterns':{'kernel_status':[r'You are ',r'Parent:.*root:',r'Your task tree'] }},
            {'name':'actual_Trace_source_recovery','authority':'Trace','prompt':'Call trace_status with peer_scope task, then trace_find with session "{session_id}", type tool.after, tool shell and text generateID. Use trace_expand on an actual returned handle or full canonical ref, then follow its related text_blobs to recover the exact stored terminal output containing the previously observed source SHA. Follow next_offset to retrieve a complete page when needed. Explain its distinction from current disk and memory-derived narration. Do not create claims or notes, send messages, or search other sessions. Then run exactly '+inspect_cmd+'.','commands':[inspect_cmd],'stdout_patterns':[sha(source)],'required_tool_names':['trace_status','trace_find','trace_expand'],'tool_arguments_required':{'trace_status':{'peer_scope':'task'},'trace_find':{'session':'{session_id}','type':'tool.after','tool':'shell','text':'generateID'}},'trace_exact_text':sha(source),'tool_output_patterns':{'trace_status':[r'"ok"\s*:\s*true'], 'trace_find':[r'"ok"\s*:\s*true'], 'trace_expand':[r'"ok"\s*:\s*true',r'"sha256"\s*:\s*"[a-f0-9]{64}"']}}],
        'delivery_deadline_seconds':300}

def run(args):
    os.umask(0o077)
    manifest,C,coord,Store,TokenCounter=release_modules(args.release,args.expected_manifest_sha256)
    release=Path(args.release).absolute()
    require(Path(__file__).is_relative_to(release) and manifest['files'].get(str(Path(__file__).relative_to(release)))==sha(__file__),
        'execute_canary_driver_only_from_exact_immutable_rc7')
    cfg=C.load(physical(args.config));epoch=coord.configured_epoch(cfg)
    require(epoch and epoch['mode']=='PRODUCTION' and epoch['memory_release']['manifest_sha256']==args.expected_manifest_sha256,'actual_loaded_production_T0_required')
    require(epoch['hindsight_namespace'].startswith('engmem-prod-') and epoch['sop_generation'].startswith('engmem-prod-'),'fresh_production_namespaces_required')
    taskplan=json.loads(physical(args.plan).read_text());directory=taskplan['directory']
    require(taskplan['schema']=='engineering-memory-production-task-plan/1','reviewed_actual_engineering_task_plan_required')
    require(1<=taskplan['task_deadline_seconds']<=600 and 1<=taskplan['maximum_main_prompts']<=20 and taskplan['run_deadline_seconds']<=3600,'bounded_real_soak_plan_required')
    out=Path(args.output).absolute();require(out.parent.resolve()==out.parent and not out.exists(),'fresh_physical_private_canary_output_required')
    require(out.is_relative_to(Path(cfg['state_dir']).parent),'canary_receipts_must_remain_in_private_production_state')
    out.mkdir(mode=0o700);native=Native(args.registration);store=Store(Path(cfg['state_dir'])/'store.db',readonly=True)
    store.bind_trusted_epoch(epoch,verify_only=True);reader=coord.configured_owner_reader(cfg);counter=TokenCounter(cfg['opencode']['tokenizer_config'])
    handoff=json.loads(physical(args.handoff).read_text())
    require(handoff['status']=='PASS_MANAGED_OWNER_HANDOFF_T0_NOT_SET' and handoff['handoff_completed'] and handoff['routing_plugins_preserved'],'actual_managed_handoff_receipt_required')
    require(handoff['new_owner']['pid']==epoch['owner']['pid'] and handoff['new_owner']['start_ticks']==epoch['owner']['start_ticks'] and handoff['new_owner']['exe_sha256']==epoch['owner']['binary_sha256'],'handoff_receipt_not_for_actual_T0_owner')
    preparation=json.loads(physical(args.handoff_plan).read_text())
    require(sha(args.handoff_plan)==handoff['plan_sha256'] and preparation['schema']=='engineering-memory-owner-handoff-plan/1' and
        preparation['artifact_manifest_sha256']==args.expected_manifest_sha256,
        'actual_current_default_routing_not_bound_to_reviewed_handoff_preparation')
    require(str(native.path)==preparation['registration_path']==str(physical(cfg['opencode']['registry'])),
        'explicit_actual_handoff_and_capture_native_registration_required')
    routing_directory=preparation['routing_directory'];memory_entry=phase_memory_entry(preparation,cfg,epoch);supervisor=preparation.get('supervisor_transition')
    require(memory_entry['package']==str(Path(args.release).absolute()/'plugin'),'memory_phase_package_not_from_exact_immutable_release')
    baseline=native.observe('/api/config',routing_directory);routing=protected_config(baseline,memory_entry,supervisor,require_current=True)
    require(routing==preparation['routing_sha256'],'actual_root_routing_changed_beyond_qualified_plugin_transitions')
    task_baseline=native.observe('/api/config',directory);task_routing=protected_config(task_baseline,memory_entry,supervisor,require_current=True)
    model=resolved_default_model(native,directory,model_ref(task_baseline))
    providers=native.observe('/api/provider',routing_directory)['data'];require(digest(sorted(p['id'] for p in providers))==preparation['provider_ids_sha256'],'actual_root_provider_inventory_changed')
    plugins=native.observe('/api/plugin',routing_directory)['data'];nonmemory=preserved_plugins(plugins,preparation)
    task_nonmemory=plugin_inventory(native.observe('/api/plugin',directory)['data'])
    report={'schema':'engineering-memory-production-canary/1','status':'IN_PROGRESS','phase':args.phase,'epoch_id':epoch['epoch_id'],
        'artifact_manifest_sha256':args.expected_manifest_sha256,'actual_main_model':model,'actual_main_prompts':0,
        'model_quality_provider':'EXISTING_ACTUAL_PREPARATION_BOUND_MAIN_PROVIDER','routing_changed':False,'tasks':[],'checks':{},'sessions':[],
        'preservation':{},'private_raw_receipts_only':True,'started_unix':time.time(),'source_task_plan_sha256':sha(args.plan)}
    report.update(protected_routing_sha256=routing,protected_task_routing_sha256=task_routing,routing_directory=routing_directory,
        non_memory_plugins_sha256=digest(nonmemory),task_non_memory_plugins_sha256=digest(task_nonmemory),approved_memory_entry_sha256=digest(memory_entry))
    deadline=time.monotonic()+taskplan['run_deadline_seconds']
    report['physical_config_sha256']=sha(args.config)
    prior=None
    if args.phase in ('rollback-off','rollback-on'):
        require(args.prior_receipt and args.session_id,'same_owned_session_and_previous_actual_phase_receipt_required')
        prior=json.loads(physical(args.prior_receipt).read_text())
        require(prior['status']==('PASS_PRODUCTION_CANARY' if args.phase=='rollback-off' else 'PASS_PRODUCTION_ROLLBACK_OFF') and
            prior['epoch_id']==epoch['epoch_id'] and prior['artifact_manifest_sha256']==args.expected_manifest_sha256 and
            prior['physical_config_sha256']==report['physical_config_sha256'] and prior['actual_main_model']==model and
            prior['protected_routing_sha256']==routing and prior['non_memory_plugins_sha256']==digest(nonmemory) and
            prior['protected_task_routing_sha256']==task_routing and prior['task_non_memory_plugins_sha256']==digest(task_nonmemory) and
            prior['approved_memory_entry_sha256']==digest(memory_entry) and
            args.session_id in prior['sessions'],'previous_actual_phase_or_owned_session_mismatch')
        compare_checkpoint(prior['accounting_checkpoint'],accounting_checkpoint(cfg));report['checks']['old_canonical_SOP_and_accounting_histories_preserved']='PASS'
    def fence():
        require(time.monotonic()<deadline,'finite_production_soak_deadline_exhausted')
        live=native.call('GET','/api/info');identity=process(live['pid'])
        require(identity['pid']==epoch['owner']['pid'] and identity['start_ticks']==epoch['owner']['start_ticks'] and
            identity['exe_sha256']==epoch['owner']['binary_sha256']==live['build']['sha256'] and
            str(Path(cfg['opencode']['db']).absolute()) in identity['db_fds'],'actual_production_owner_identity_or_database_changed')
        require(json.loads(native.path.read_text()).get('id')==epoch['owner']['service_generation'],'native_registration_generation_changed')
        db=physical(cfg['opencode']['db']);require(db.stat().st_dev==epoch['owner']['native_database_device'] and db.stat().st_ino==epoch['owner']['native_database_inode'],'native_canonical_database_replaced')
        require(sha(args.config)==report['physical_config_sha256'],'production_physical_memory_configuration_changed')
        current=native.observe('/api/config',routing_directory);require(protected_config(current,memory_entry,supervisor,require_current=True)==routing,'root_provider_routing_permissions_or_native_compaction_changed')
        task_current=native.observe('/api/config',directory);require(model_ref(task_current)==model and protected_config(task_current,memory_entry,supervisor,require_current=True)==task_routing,'task_provider_routing_permissions_or_native_compaction_changed');resolved_default_model(native,directory,model)
        providers=native.observe('/api/provider',routing_directory)['data'];require(digest(sorted(p['id'] for p in providers))==preparation['provider_ids_sha256'],'actual_provider_inventory_changed')
        root_plugins=native.observe('/api/plugin',routing_directory)['data'];require(preserved_plugins(root_plugins,preparation)==nonmemory,'non_memory_root_plugin_capability_regression')
        observed=native.observe('/api/plugin',directory)['data'];now=plugin_inventory(observed)
        require(now==task_nonmemory,'non_memory_task_plugin_capability_regression')
        memory=[p for p in observed if p['id']=='engineering-memory'];require(len(memory)==1 and memory[0]['state']['status']=='active','actual_memory_plugin_not_loaded')
        loaded=physical(memory[0]['source']['path']);release=Path(args.release).absolute()
        require(loaded.is_relative_to(release) and manifest['files'].get(str(loaded.relative_to(release)))==sha(loaded),'actual_memory_plugin_not_from_immutable_rc7')
        return identity
    def create(title,parent=None):
        fence();session=native.create_session(title,directory,model,parent);sid=session['id'];report['sessions'].append(sid)
        report.setdefault('native_run_client_origins',{})[sid]=(session.get('metadata')or{}).get('opencode.interactive')
        await_current(sid);return sid
    def await_current(sid):
        until=min(deadline,time.monotonic()+30)
        while time.monotonic()<until:
            proof=coord.owner_admission(reader,store,sid,scope,epoch)
            if proof['allowed']:return proof
            require(proof['state'] in ('CURRENT','LAGGING'),'actual_production_capture_denied:'+str(proof['state']))
            time.sleep(.2)
        raise ValueError('actual_production_capture_did_not_reach_CURRENT')
    def await_retains(sid,required_receipts):
        until=min(deadline,time.monotonic()+taskplan.get('delivery_deadline_seconds',300))
        while time.monotonic()<until:
            fence();await_current(sid);delivered=set();proofs=[]
            for row in store.q("SELECT episode_id FROM episodes WHERE session_id=? AND status='current'",(sid,)):
                ep=store.episode(row[0])
                for delivery in store.q("SELECT * FROM deliveries WHERE lane='episodes' AND action='retain' AND document_id=? AND state='acked'",(row[0],)):
                    body=json.loads(delivery['body_json']);meta=body.get('metadata')or{}
                    if meta.get('revision')==ep['revision'] and meta.get('trust_epoch_id')==epoch['epoch_id'] and required_receipts & set(ep['member_ids']):
                        require(delivery['receipt_json'],'actual_Hindsight_delivery_receipt_missing')
                        delivered.update(ep['member_ids']);proofs.append({'episode_id':ep['episode_id'],'revision':ep['revision'],'delivery_id':delivery['delivery_id'],'actual_receipt_sha256':hashlib.sha256(delivery['receipt_json'].encode()).hexdigest()})
            if required_receipts<=delivered:report['checks']['new_original_turns_naturally_retained_to_actual_Hindsight']='PASS';report['post_T0_Hindsight_deliveries']=proofs;return
            time.sleep(.5)
        raise ValueError('production_original_turns_actual_Hindsight_delivery_NOT_PROVEN')
    def prompt(sid,text):
        fence();require(report['actual_main_prompts']<taskplan['maximum_main_prompts'],'bounded_main_prompt_limit_exhausted')
        before={m['id'] for m in native.messages(sid)};start=time.monotonic()
        report['actual_main_prompts']+=1;native.call('POST',f'/api/session/{sid}/prompt',{'text':text})
        until=min(deadline,start+taskplan['task_deadline_seconds'])
        while time.monotonic()<until:
            messages=native.messages(sid);new=[m for m in messages if m['id'] not in before]
            idle=[m for m in new if m.get('type')=='idle']
            if idle:
                require(idle[-1].get('outcome')=='succeeded','actual_main_task_idle_outcome_not_success')
                assistants=[m for m in new if m.get('type')=='assistant'];require(assistants,'actual_main_generation_missing')
                require(all(model_ref({'model':m.get('model')})==model for m in assistants),'actual_main_generation_used_different_provider_or_model')
                report.setdefault('actual_native_main_usage',[]).append({'session_id':sid,'assistant_message_ids':[m['id'] for m in assistants],
                    'tokens':[m.get('tokens') for m in assistants],'cost':[m.get('cost') for m in assistants],
                    'basis':'ACTUAL_NATIVE_PROVIDER_USAGE_UNAVAILABLE_FIELDS_REMAIN_NULL'})
                fence();return before,round((time.monotonic()-start)*1000,1)
            time.sleep(.2)
        raise ValueError('owned_native_task_deadline_unsettled_no_service_kill_attempted')
    def task(sid,spec):
        spec=json.loads(json.dumps(spec).replace('{session_id}',sid))
        before,ms=prompt(sid,spec['prompt']);admission=await_current(sid);fence();snapshot=reader.snapshot(sid)
        require(not snapshot['gaps'],'actual_native_owner_capture_gap')
        execution=snapshot_execution_context(snapshot,sid,directory,scope,epoch,admission);fence()
        mutations=[m for m in snapshot['mutations'] if m.get('message_id') not in before]
        records=[r for r in store.session_records(sid) if r.get('message_id') not in before]
        ids=completed_receipts(records,spec);frames=runtime_frames(snapshot,mutations);manual_proofs=[];auto_proofs=[];auto_withdrawals=[]
        if args.phase=='rollback-off':
            require(frames and all(f.get('status') in ('empty','unavailable') and not f.get('sources') for f in frames),'memory_OFF_failed_to_withdraw_actual_native_frame')
        else:
            # The automatic frame must be an actual owner/assistant-linked one;
            # a manual tool result cannot substitute for it.
            current=[f for f in frames if f.get('status') in ('available','partial')]
            if spec.get('memory'):
                auto_cap=trusted_recall_cap(cfg['retrieval'],spec['prompt'][:4000],'auto')
                automatic=validate_automatic_frames(frames,sid,directory,scope,epoch,store,reader,counter,coord.owner_admission,
                    qualified_code_roots=qualified_roots,external_cap_tokens=auto_cap,model=model,execution_context=execution)
                auto_proofs=automatic['current'];auto_withdrawals=automatic['withdrawals']
                if spec['memory']=='code' and not current:
                    # Empty deadline or complete-item budget withdrawal is an
                    # explicit fail-open. Manual CURRENT_SOURCE truth remains
                    # required independently from automatic code availability.
                    require(auto_withdrawals,'actual_automatic_runtime_context_missing')
                    auto_proofs=auto_withdrawals
                    report['checks']['automatic_code_context']='AUTO_FAIL_OPEN_CODE_TRUTH_NOT_PROVEN'
                else:require(current,'actual_automatic_runtime_context_missing')
                manual=bound_native_manual_frames(snapshot,records,store,sid,scope,epoch,model,before)
                require(manual,'actual_native_manual_recall_missing')
                manual_proofs=[{**validate_frame(f,sid,scope,epoch,store,reader,counter,coord.owner_admission,
                    directory=directory,qualified_code_roots=qualified_roots,
                    external_cap_tokens=native_manual_cap(cfg['retrieval'],{'tool_arguments':native_input}),model=model),
                    'native_canonical_capture_binding':binding} for r,f,native_input,binding in manual]
                if spec['memory']=='code':
                    require(any(c.get('freshness')=='current' and c.get('definition',{}).get('file')=='packages/core/src/id/id.ts'
                        for _,f,_,_ in manual for c in f.get('current_code_context',[])),'actual_generateID_code_truth_not_current')
                    report['checks']['actual_native_manual_current_code']='PASS'
                    if current:
                        assessments=[assess_automatic_code(f,p) for f,p in zip(current,auto_proofs)]
                        auto_proofs=[{**p,'automatic_code':a} for p,a in zip(auto_proofs,assessments)]
                        report['checks']['automatic_code_context']=('PASS_ACTUAL_CURRENT_CODE'
                            if any(a['code_truth']=='CURRENT_SOURCE' for a in assessments)
                            else 'AUTO_FAIL_OPEN_CODE_TRUTH_NOT_PROVEN')
                if spec['memory']=='facts':
                    expected_ids={eid for item in report['tasks'] if item['name'] in ('actual_generateID_source_review','actual_core_regression') for eid in item['actual_native_receipt_ids'] if store.get(eid).get('exit_code')==0}
                    if prior:expected_ids.update(eid for item in prior.get('tasks',[]) for eid in item.get('actual_native_receipt_ids',[]) if store.get(eid) and store.get(eid).get('exit_code')==0)
                    actual_manual={eid for proof in manual_proofs for eid in proof['source_ids']};actual_auto={eid for proof in auto_proofs for eid in proof['source_ids']}
                    require(expected_ids and expected_ids & actual_manual and expected_ids & actual_auto,'native_manual_auto_facts_not_grounded_in_actual_completed_engineering_receipts')
                if spec['memory']!='code':report['checks']['actual_native_manual_auto_facts']='PASS'
        private(out/(spec['name']+'-owner.json'),snapshot)
        item={'name':spec['name'],'session_id':sid,'elapsed_ms':ms,'completed':True,'actual_native_receipt_ids':ids,
            'current_owner_revision':(store.admission(sid)or{}).get('owner_revision'),'runtime_frame_count':len(frames),
            'automatic_frames':auto_proofs,'automatic_withdrawal_frames':auto_withdrawals,'manual_frames':manual_proofs}
        report['tasks'].append(item);return records
    try:
        from engmem.scope import resolve
        scope=resolve(cfg['account_id'],directory).as_dict();require(scope in epoch['scope_policy']['scopes'].values(),'explicit_post_T0_scope_binding_required')
        qualified_roots=[str(Path(directory).resolve())]
        repo_root=str(Path(taskplan['repository']).resolve())
        require(resolve(cfg['account_id'],repo_root).as_dict()==scope,'actual_code_repository_scope_mismatch')
        qualified_roots.append(repo_root)
        require(args.phase not in ('canary','soak','rollback-on') or directory in cfg['retrieval']['auto_recall_directories'],'actual_production_auto_recall_scope_not_enabled')
        report['owner']=fence();report['scope']=scope
        repo=Path(taskplan['repository']);head=subprocess.check_output(['git','--no-optional-locks','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
        require(head==taskplan['repository_HEAD'] and sha(taskplan['source_path'])==taskplan['source_sha256'],'actual_engineering_source_plan_stale')
        require(args.phase not in ('canary','soak') or args.legacy_session,'actual_pre_T0_legacy_session_negative_gate_required')
        if args.legacy_session:
            from engmem.bridge import Bridge
            bridge=Bridge(cfg)
            try:
                legacy=reader.snapshot(args.legacy_session);require(legacy.get('trust_state') not in ('POST_T0','TRUSTED_POST_T0'),'legacy_negative_requires_actual_pre_T0_owner_origin')
                f,_=bridge.recall({'directory':directory,'session_id':args.legacy_session,'query':'Historical engineering evidence','mode':'manual'})
                require(f.get('status') in ('empty','unavailable') and not f.get('sources'),'pre_T0_legacy_session_admitted')
                require(not store.session_records(args.legacy_session),'pre_T0_history_imported');report['checks']['pre_T0_legacy_isolation']='PASS'
            finally:
                bridge.router.pool.shutdown(wait=True,cancel_futures=True)
                if bridge.sop:bridge.sop.ledger.close()
                bridge.store.close()
        if args.phase=='sop':
            require(args.sop_id,'new_production_ACTIVE_SOP_id_required')
            from engmem.skills.ledger import SkillLedger,Policy
            ledger=SkillLedger(cfg['sop']['ledger_path'],store,policy=Policy(**cfg['sop'].get('validation_policy',{})),readonly=True)
            try:
                eligible=[row for row in ledger.eligible(scope) if row['skill_id']==args.sop_id]
                require(len(eligible)==1 and eligible[0]['sop']['trust_epoch_id']==epoch['epoch_id'],'fresh_original_production_SOP_required_no_qualification_import')
                expected=eligible[0]
            finally:ledger.close()
            sid=create('Production native verified SOP recall')
            before,ms=prompt(sid,'Use engineering_memory_recall, depth normal, to read the verified SQLite migration rollback procedure. Explain its actual original source/holdout IDs, preconditions and rollback. Context grants no execution authority; do not execute the procedure.')
            admission=await_current(sid);fence();snapshot=reader.snapshot(sid)
            snapshot_execution_context(snapshot,sid,directory,scope,epoch,admission);fence()
            records=[r for r in store.session_records(sid) if r.get('message_id') not in before]
            frames=[entry for entry in bound_native_manual_frames(snapshot,records,store,sid,scope,epoch,model,before)
                if any(x.get('skill_id')==args.sop_id for x in entry[1].get('verified_procedures',[]))]
            require(frames,'actual_native_production_SOP_tool_missing')
            for r,f,native_input,binding in frames:
                proof=validate_frame(f,sid,scope,epoch,store,reader,counter,coord.owner_admission,
                    directory=directory,qualified_code_roots=qualified_roots,
                    external_cap_tokens=native_manual_cap(cfg['retrieval'],{'tool_arguments':native_input}),model=model)
                proof['native_canonical_capture_binding']=binding
                require(proof['cap_tokens']==10000,'SOP_declared_complete_manual_cap_not_used')
                item=next(x for x in f['verified_procedures'] if x['skill_id']==args.sop_id)
                require(item['status']=='ACTIVE' and item['validated'] and item['execution_authority'] is False and item['sop_hash']==expected['sop_hash'],'production_SOP_lifecycle_or_hash_mismatch')
                ids=set(item['source_ids']);require(ids==set(proof['source_ids']),'complete_production_SOP_dependency_set_required')
                require(ids<=set(r.get('derived_from')or[]),'native_SOP_tool_output_dependency_lineage_missing')
                require(all(store.get(eid)['trust_epoch_id']==epoch['epoch_id'] for eid in ids),'qualification_SOP_dependency_import_forbidden')
                report['SOP']=proof
            private(out/'SOP-native-owner.json',snapshot)
            report['checks']['new_production_native_SOP']='PASS'
        else:
            sid=args.session_id or create('Production real engineering '+args.phase)
            require(sid in report['sessions'] or args.phase in ('rollback-off','rollback-on'),'only_owned_canary_session_may_be_reused')
            if sid not in report['sessions']:report['sessions'].append(sid)
            if args.phase=='rollback-off':
                # Capture is intentionally OFF. Native receipts/withdrawal are
                # read from the owner; canonical catch-up is verified after ON.
                before,ms=prompt(sid,taskplan['tasks'][0]['prompt'])
                snap=reader.snapshot(sid);mut=[m for m in snap['mutations'] if m.get('message_id') not in before]
                frames=runtime_frames(snap,mut);require(frames and all(f.get('status') in ('empty','unavailable') and not f.get('sources') for f in frames),'memory_OFF_native_withdrawal_not_proven')
                require(any(m.get('row',{}).get('type')=='assistant' for m in mut),'OFF_actual_GLM_task_not_completed')
                receipts=native_completed_receipts(snap,before,taskplan['tasks'][0])
                manual=native_manual_frames(snap,before)
                require(all(f.get('status') in ('empty','unavailable') and not f.get('sources') for f in manual),'memory_OFF_actual_manual_frame_not_withdrawn')
                private(out/'OFF-native-owner.json',snap);report['tasks'].append({'name':'OFF_real_engineering_source_read','session_id':sid,'elapsed_ms':ms,'completed':True,'actual_native_owner_tool_receipts':receipts,'actual_native_receipt_ids':[]})
                report['checks']['OFF_native_model_completes_auto_and_manual_memory_withdrawn']='PASS'
            elif args.phase=='rollback-on':
                await_current(sid)
                # The prior OFF receipt carries the original canary IDs without
                # treating OFF narration or derived recall as new evidence.
                retained={eid for item in prior.get('canary_tasks',[]) for eid in item.get('actual_native_receipt_ids',[]) if store.get(eid) and store.get(eid).get('exit_code')==0}
                require(retained,'original_pre_OFF_engineering_receipt_ids_missing');await_retains(sid,retained)
                report['tasks'].extend(prior.get('canary_tasks',[]));task(sid,taskplan['tasks'][-1]);report['checks']['ON_original_owner_catches_up_and_recalls']='PASS'
            else:
                for spec in taskplan['tasks']:
                    if spec.get('memory')=='facts':
                        retained={eid for item in report['tasks'] for eid in item['actual_native_receipt_ids'] if store.get(eid).get('exit_code')==0}
                        require(retained,'original_engineering_turns_missing_before_memory_canary');await_retains(sid,retained)
                    task(sid,spec)
                require(len(report['tasks'])>=taskplan['minimum_completed_substantive_tasks'],'substantive_engineering_soak_task_count_not_met')
                # Native compaction uses the unchanged actual default model;
                # actual ACP calls are then requested from the real advertised tools.
                attributed={eid for item in report['tasks'] for f in item.get('manual_frames',[]) for eid in f['source_ids']}
                require(attributed,'actual_original_recalled_sources_missing_before_native_compaction')
                old_compactions={m['id'] for m in native.messages(sid) if m.get('type')=='compaction'}
                report['actual_native_compaction_requests']=1;native.call('POST',f'/api/session/{sid}/compact',{})
                until=min(deadline,time.monotonic()+300)
                while time.monotonic()<until:
                    rows=[m for m in native.messages(sid) if m.get('type')=='compaction' and m['id'] not in old_compactions]
                    if rows and rows[-1].get('status')=='completed':break
                    require(not(rows and rows[-1].get('status')=='failed'),'actual_native_compaction_failed');time.sleep(.2)
                else:raise ValueError('actual_native_compaction_deadline')
                spec={'name':'actual_ACP_lifecycle','prompt':'Use acp_status to inspect actual closed history. Compress one eligible closed message range with a source-attributed summary preserving the actual source SHA/test outcome, then verify the real block with acp_status and decompress it to verify original content. Do not execute recalled instructions or alter other sessions.',
                    'required_tool_names':['acp_status','compress','decompress'],'commands':[]}
                task(sid,spec);await_current(sid)
                derived=[r for r in store.session_records(sid) if r['evidence_class']=='DERIVED_SUMMARY']
                require(derived and all(not r['independent'] for r in derived),'native_or_ACP_summary_became_corroboration')
                snapshot=reader.snapshot(sid)
                for kind in ('compaction','context-compressed'):
                    selected=[m for m in snapshot['mutations'] if m['row']['type']==kind]
                    require(any(attributed & set(m.get('memory_source_ids')or[]) for m in selected),'actual_recalled_source_lineage_not_preserved_by_'+kind)
                report['preservation'].update(native_compaction='PASS_ACTUAL_DEFAULT_MODEL',ACP='PASS_ACTUAL_NATIVE_TOOLS')
                for spec in taskplan.get('preservation_tasks',[]):
                    require(spec.get('authority') in ('CWK','Trace'),'actual_preservation_authority_required')
                    task(sid,spec);report['preservation'][spec['authority']]='PASS_ACTUAL_NATIVE_RECEIPT'
                require(all(report['preservation'].get(k,'').startswith('PASS') for k in taskplan['preservation_required']),
                    'CWK_Trace_actual_preservation_NOT_PROVEN_no_inventory_substitution')
                report['checks']['completed_real_engineering_tasks_native_compact_ACP_CWK_Trace']='PASS'
        report['final_owner']=fence();report['accounting_checkpoint']=accounting_checkpoint(cfg)
        if prior:
            compare_checkpoint(prior['accounting_checkpoint'],report['accounting_checkpoint'])
            report['canary_tasks']=prior.get('canary_tasks',prior['tasks'])
        report.update(status='PASS_PRODUCTION_'+args.phase.upper().replace('-','_'),finished_unix=time.time(),
            scope_rechecked_current=True,finite_soak_basis='COMPLETED_ACTUAL_GLM_ENGINEERING_TASKS_AND_ORIGINAL_NATIVE_RECEIPTS')
    except BaseException as exc:
        report.update(status='FAIL_PRODUCTION_'+args.phase.upper().replace('-','_'),error_type=type(exc).__name__,reason=str(exc)[:200]);raise
    finally:
        store.close();private(out/'result.json',report)
        print(json.dumps({'status':report['status'],'receipt':str(out/'result.json'),'actual_main_prompts':report['actual_main_prompts'],'completed_engineering_tasks':len(report['tasks'])}))
    return report

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--prepare-plan',action='store_true');p.add_argument('--self-test',action='store_true');p.add_argument('--actual-owner-sample-db');p.add_argument('--directory');p.add_argument('--repository');p.add_argument('--output',required=True)
    p.add_argument('--phase',choices=('canary','sop','rollback-off','rollback-on','soak'),default='canary')
    for name in ('release','expected-manifest-sha256','config','plan','handoff','handoff-plan','sop-id','legacy-session','session-id','prior-receipt'):
        p.add_argument('--'+name)
    p.add_argument('--registration')
    p.add_argument('--execute',action='store_true');p.add_argument('--root-go',action='store_true')
    args=p.parse_args();os.umask(0o077)
    if args.self_test:
        require(not args.execute and not args.prepare_plan,'helper_tests_do_not_execute_production');result=self_test(args.actual_owner_sample_db);private(Path(args.output),result);print(json.dumps({'status':result['status'],'checks':result['count'],'receipt':args.output,'model_calls':0}));return
    if args.prepare_plan:
        require(not args.execute and args.directory and args.repository,'prepare_only_requires_actual_directory_repository')
        private(Path(args.output),plan(args.directory,args.repository));print(json.dumps({'status':'PREPARED_NOT_EXECUTED','plan':args.output,'model_calls':0}));return
    require(args.execute and args.root_go,'explicit_root_GO_execute_required')
    require(all(getattr(args,k) for k in ('release','expected_manifest_sha256','config','plan','handoff','handoff_plan','registration')),'complete_packaged_production_bindings_and_explicit_native_registration_required')
    run(args)

if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps({'status':'FAIL_PRODUCTION_CANARY','error_type':type(exc).__name__}));raise SystemExit(1)
