"""Credential-free release templates and actual CPU dependency inventory.

This prepares reviewable files only; placeholders cannot activate production.
"""
import argparse,hashlib,json,os,stat,subprocess,sys,time,uuid
from pathlib import Path
ROOT=Path(__file__).resolve().parents[3];sys.path.insert(0,str(ROOT))
from engmem import config as C

def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def encoded(value):return (json.dumps(value,ensure_ascii=False,indent=2)+'\n').encode()

def write_private(path,data):
    with open(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as stream:
        stream.write(data);stream.flush();os.fsync(stream.fileno())

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--replace-existing',action='store_true',help='Preserve previous candidate templates and replace them with an exact SHA receipt.')
    args=parser.parse_args()
    os.umask(0o077)
    out=ROOT/'production/attempt4/artifacts/private/templates';out.mkdir(mode=0o700,parents=True,exist_ok=True)
    ready_path=ROOT/'production/attempt4/owner/evidence/gold-ready.json'
    ready=json.loads(ready_path.read_text());config_path=Path(ready['run'])/'private/memory/config.json'
    gate_path=ROOT/'production/attempt4/model/private/gate-config.json'
    compose_path=ROOT/'production/attempt4/hindsight/model/compose.json'
    inputs={str(p):sha(p) for p in (config_path,gate_path,compose_path)}
    cfg=C.load(config_path);live_gate=json.loads(gate_path.read_text())['llm_gate']
    # These are the current approved qualification limits. Copy their actual
    # values into the inactive template; do not change or reset a live ledger.
    if live_gate.get('max_requests')!=200 or live_gate.get('daily_token_budget')!=1_000_000:
        raise ValueError('current_reviewed_aggregate_policy_required')
    counter_python=live_gate['tokenizer']['python'];prepared={}
    def write(name,value):prepared[name]=encoded(value)
    cfg.pop('_path',None)
    cfg.update(trusted_memory_epoch='{{STATE}}/epoch.json',state_dir='{{STATE}}',secrets_dir='{{SECRETS}}')
    cfg['opencode']={
        'registry':'{{OPENCODE_REGISTRY}}','db':'{{OPENCODE_DB}}','acp_root':'{{OPENCODE_ACP_ROOT}}',
        'tokenizer_config':'{{PRIVATE_FRAME_TOKENIZER_CONFIG}}','owner_export':{
            'output_root':'{{OPENCODE_TOOL_OUTPUT_ROOT}}','acp':{
                'root':'{{OPENCODE_ACP_ROOT}}','executable':'{{RELEASE}}/owner/bin/bun',
                'helper':'{{RELEASE}}/owner/owner-helper.js','executable_sha256':'{{BUN_SHA256}}',
                'helper_sha256':'{{OWNER_HELPER_SHA256}}'}}}
    cfg['hindsight'].update(url='http://127.0.0.1:18890',token_file='hindsight.token',
        service_instance_id='{{PRODUCTION_EPOCH_NAMESPACE}}',postgres_container='engmem-hindsight-pg',
        postgres_user='engmem',postgres_database='engmem')
    cfg['capture']['directories']=[]
    cfg['llm_gate'].update(listen_host='{{INTERNAL_BRIDGE_HOST}}',listen_port=18892,
        token_file='llm-gate.token',job_ledger_path='{{JOBS}}/jobs.db',job_ledger_root='{{JOBS}}',
        accounting_database_path='{{STATE}}/llm-gate-ledger.sqlite3',
        expected_identity={'pid':'{{LIVE_QWEN_PID}}','start_ticks':'{{LIVE_QWEN_START_TICKS}}'},
        tokenizer='{{QUALIFIED_RELOCATED_NATIVE_COUNTER}}')
    for key in ('max_requests','daily_token_budget','max_tokens','max_prompt_tokens'):
        cfg['llm_gate'][key]=live_gate[key]
    cfg['bridge'].update(host='127.0.0.1',port=18891,token_file='bridge.token')
    cfg['retrieval'].update(auto_recall_directories=[],manual_recall=False,manual_sop_frame_tokens=10000)
    cfg['delivery']['enabled']=False;cfg['code']['enabled']=False
    cfg['sop']={'enabled':False,'ledger_path':'{{STATE}}/sop.db',
        'validation_policy':'{{QUALIFIED_NATIVE_VALIDATOR_POLICY}}','tencent':{
            'url':'{{REGISTRY_RELAY_URL}}','instance_id':'{{NEW_PRODUCTION_REGISTRY_GENERATION}}',
            'service_id':'{{NEW_PRODUCTION_SERVICE_ID}}','token_file':'registry.token',
            'data_root':'{{REGISTRY_DATA}}','bindings':[]}}
    cfg['full_recovery']={'postgres_image_sha256':'sha256:cd4ccfdaf62cbfeb5c6ee19ef0dd663406d4ed740c320b324d016a90e85385b3',
        'postgres_image':'pgvector/pgvector@sha256:cd4ccfdaf62cbfeb5c6ee19ef0dd663406d4ed740c320b324d016a90e85385b3',
        'postgres_owner_labels':{'engmem.generation':'{{PRODUCTION_EPOCH_ID}}','engmem.release':'{{RC7_MANIFEST_SHA256}}'},
        'private_files':'{{EXACT_PRIVATE_DEPLOYMENT_FILES}}','artifact_files':{
            'bun':'{{RELEASE}}/owner/bin/bun','owner-helper.js':'{{RELEASE}}/owner/owner-helper.js',
            'opencode':'{{RELEASE}}/owner/bin/opencode','release-manifest.json':'{{RELEASE}}/MANIFEST.json',
            'release-files.tar':'{{EXACT_RC7_RECOVERY_ARCHIVE}}'}}
    write('memory.template.json',{'kind':'CREDENTIAL_FREE_TEMPLATE_NOT_ACTIVE','mode':'SHADOW_ONLY_UNTIL_CANARY','configuration':cfg})
    compose=json.loads(compose_path.read_text())
    compose['name']='engmem-production';compose['networks']['isolated']['name']='engmem-production'
    compose['networks']['isolated']['ipam']['config']=[{'subnet':'{{QUALIFIED_INTERNAL_SUBNET}}','gateway':'{{QUALIFIED_INTERNAL_GATEWAY}}'}]
    for name,service in compose['services'].items():
        service['container_name']='engmem-hindsight-'+('pg' if name=='db' else 'api')
        service['restart']='unless-stopped';service['labels']={'engmem.generation':'{{PRODUCTION_EPOCH_ID}}','engmem.release':'{{RC7_MANIFEST_SHA256}}'}
        service['env_file']=['{{PRIVATE_DB_ENV}}' if name=='db' else '{{PRIVATE_API_ENV}}']
        service['volumes']=['{{PG_DATA}}:/var/lib/postgresql/data'] if name=='db' else [
            '{{RELEASE}}/models/multilingual-e5-small:/models:ro','{{RELEASE}}/tokenizers/qwen-native:/engmem/qwen-native:ro','{{JOBS}}:/job-state']
        if name=='db':service['healthcheck']['test']=['CMD-SHELL','pg_isready -U engmem -d engmem']
        if name=='api':
            service['ports']=['127.0.0.1:18890:8888'];env=service['environment']
            env['HINDSIGHT_API_DATABASE_SCHEMA']='engmem';env['ENGMEM_JOB_GATE_URL']='http://{{QUALIFIED_INTERNAL_GATEWAY}}:18892'
            env['HINDSIGHT_API_LLM_BASE_URL']='http://{{QUALIFIED_INTERNAL_GATEWAY}}:18892/v1';env['HINDSIGHT_API_WORKER_ID']='engmem-production-worker'
    write('hindsight-compose.template.json',compose)
    write('registry.template.json',{'image':'sha256:b59a4a680f859d6a8f6d469ba8014b03a4489e137c0d15afc0d97210123e6b30',
        'kind':'CREDENTIAL_FREE_TEMPLATE_NOT_ACTIVE','container_name':'{{PRODUCTION_REGISTRY_GENERATION}}',
        'network':'{{QUALIFIED_INTERNAL_REGISTRY_NETWORK}}','instance_id':'{{PRODUCTION_REGISTRY_GENERATION}}',
        'service_id':'{{PRODUCTION_SERVICE_ID}}','trust_epoch_id':'{{PRODUCTION_EPOCH_ID}}',
        'identity':'{{EXPLICIT_SCOPE_BOUND_IDENTITY}}','scope':'{{QUALIFIED_FULL_SCOPE}}',
        'entrypoint':'node','command':['--import','tsx','/scripts/registry_server.ts'],'workdir':'/app',
        'user':'{{PRIVATE_STATE_OWNER_UID}}:{{PRIVATE_STATE_OWNER_GID}}','read_only':True,
        'cap_drop':['ALL'],'security_opt':['no-new-privileges:true'],'cpus':1,'mem_limit':'512m','pids_limit':128,
        'tmpfs':['/tmp:rw,nosuid,nodev,size=64m'],'published_ports':[],
        'labels':{'owner':'engineering-memory-production','engmem.generation':'{{PRODUCTION_EPOCH_ID}}',
                  'engmem.release':'{{RC7_MANIFEST_SHA256}}'},
        'private_config':{'instance_id':'{{PRODUCTION_REGISTRY_GENERATION}}','service_id':'{{PRODUCTION_SERVICE_ID}}',
            'trust_epoch_id':'{{PRODUCTION_EPOCH_ID}}','identity':'{{EXPLICIT_SCOPE_BOUND_IDENTITY}}','scope':'{{QUALIFIED_FULL_SCOPE}}'},
        'relay':{'script':'{{RELEASE}}/production/tools/registry_relay.py','config':'{{PRIVATE_REGISTRY_RELAY_CONFIG}}',
            'configuration':{'listen_port':'{{REGISTRY_RELAY_LOOPBACK_PORT}}','identity':{
                'container_id':'{{ACTUAL_REGISTRY_CONTAINER_ID}}',
                'image_id':'sha256:b59a4a680f859d6a8f6d469ba8014b03a4489e137c0d15afc0d97210123e6b30',
                'network':'{{QUALIFIED_INTERNAL_REGISTRY_NETWORK}}','target_ip':'{{ACTUAL_REGISTRY_CONTAINER_IP}}'}},
            'identity_must_match_actual_running_container':True},
        'mounts':['{{RELEASE}}/production/attempt4/procedural/registry_server.ts:/scripts/registry_server.ts:ro',
            '{{RELEASE}}/production/attempt4/procedural/package.json:/scripts/package.json:ro',
            '{{REGISTRY_DATA}}:/registry:rw','{{PRIVATE_REGISTRY_CONFIG}}:/run/registry-config.json:ro',
            '{{PRIVATE_REGISTRY_TOKEN}}:/run/registry.token:ro'],'execution_authority':False})
    script='''import hashlib,importlib.metadata,json,os,pathlib,sys
packages={}
for name in ["tokenizers","jedi","parso","jinja2","MarkupSafe","regex","jsonschema","referencing","attrs","rpds-py","jsonschema-specifications","typing_extensions"]:
 try:
  d=importlib.metadata.distribution(name);files={}
  for rel in d.files or []:
   p=pathlib.Path(d.locate_file(rel))
   if p.is_file() and not p.is_symlink() and p.suffix!=".pyc":files[str(rel)]=hashlib.sha256(p.read_bytes()).hexdigest()
  packages[name]={"version":d.version,"files_sha256":hashlib.sha256(json.dumps(files,sort_keys=True).encode()).hexdigest(),"file_count":len(files),"files":files,"requires":d.requires or []}
 except importlib.metadata.PackageNotFoundError:packages[name]={"status":"NOT_INSTALLED"}
print(json.dumps({"executable":sys.executable,"real_executable":os.path.realpath(sys.executable),"executable_sha256":hashlib.sha256(pathlib.Path(sys.executable).read_bytes()).hexdigest(),"version":sys.version,"packages":packages}))'''
    interpreters=['/home/frank/.local/share/engineering-memory/venv/bin/python',counter_python]
    write('python-runtime-inventory.json',{'kind':'ACTUAL_CPU_RUNTIME_DEPENDENCY_IDENTITY','model_calls':0,
        'runtimes':[json.loads(subprocess.check_output([exe,'-B','-c',script],text=True)) for exe in dict.fromkeys(interpreters)]})
    if any(sha(Path(p))!=digest for p,digest in inputs.items()):raise ValueError('candidate_configuration_changed_during_template_read')
    old={}
    for name in prepared:
        path=out/name
        if path.exists() or path.is_symlink():
            if not args.replace_existing:raise FileExistsError('explicit_candidate_template_replacement_required')
            if not stat.S_ISREG(path.lstat().st_mode):raise ValueError('ordinary_existing_template_required')
            old[name]=path.read_bytes()
    # Preserve the exact reviewed previous files before any atomic replacement.
    revision=out.parent/'template-revisions'/(time.strftime('%Y%m%d-%H%M%S',time.gmtime())+'-'+uuid.uuid4().hex[:8])
    revision.mkdir(mode=0o700,parents=True);(revision/'previous').mkdir(mode=0o700);(revision/'next').mkdir(mode=0o700)
    for name,data in old.items():write_private(revision/'previous'/name,data)
    for name,data in prepared.items():write_private(revision/'next'/name,data)
    replacement={'schema':'engineering-memory-template-replacement/1','status':'PREPARED',
        'existing_file_replacement_requested':args.replace_existing,'credential_values_included':False,
        'production_active':False,'source_configurations_unchanged':inputs,
        'policy':{'manual_sop_frame_tokens':10000,'max_requests':200,'daily_token_budget':1_000_000},
        'files':[{'path':str(out/name),'previous_sha256':hashlib.sha256(old[name]).hexdigest() if name in old else None,
                  'next_sha256':hashlib.sha256(data).hexdigest()} for name,data in prepared.items()]}
    write_private(revision/'prepared-receipt.json',encoded(replacement))
    for name in prepared:
        path=out/name
        if name in old and path.read_bytes()!=old[name]:raise ValueError('existing_template_changed_before_replacement')
        if name not in old and path.exists():raise ValueError('new_template_target_appeared')
        os.replace(revision/'next'/name,path)
    if any(sha(Path(p))!=digest for p,digest in inputs.items()):raise ValueError('candidate_configuration_changed_during_template_write')
    replacement['status']='REPLACED_CANDIDATE_TEMPLATES';write_private(revision/'replacement-receipt.json',encoded(replacement))
    print(json.dumps({'templates':str(out),'files':len(prepared),'replacement_receipt':str(revision/'replacement-receipt.json'),
                      'credential_values_included':False,'production_active':False}))

if __name__=='__main__':main()
