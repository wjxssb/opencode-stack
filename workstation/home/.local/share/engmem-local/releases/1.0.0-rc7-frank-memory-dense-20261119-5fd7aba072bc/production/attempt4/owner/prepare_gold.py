#!/usr/bin/env python3
"""Fresh qualification engineering corpus. Run ONLY after root GO.

Native file/shell/SQLite operations are real; provider prose is deliberately
scripted on loopback. No external model, production config or existing corpus.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from lifecyclelib import Lab, ROOT, MODEL_PORT, sha, write_json
sys.path.insert(0,str(ROOT.parents[2]))
from engmem.epoch import create
from engmem.privacy import POLICY_VERSION
from engmem.scope import resolve
from engmem.sources.owner import OwnerSnapshotReader

def qualified_owner_binding(path, expected_sha256):
    """Select a reviewed preserved artifact, never the current production path."""
    path=Path(path).absolute()
    if path.resolve()!=path or not path.is_file() or path.is_symlink():
        raise ValueError('physical_explicit_owner_binding_required')
    if not isinstance(expected_sha256,str) or len(expected_sha256)!=64 or sha(path)!=expected_sha256:
        raise ValueError('explicit_owner_binding_digest_mismatch')
    binding=json.loads(path.read_text())
    if binding.get('schema')!='engineering-memory-owner-source-binding/2' or binding.get('qualification_status')!='PASS_COMPILED_OWNER_LATEST_UPSTREAM_CAPABILITIES':
        raise ValueError('compiled_owner_qualification_binding_required')
    if binding.get('compiled_channel')!='latest' or binding.get('service_registration_filename')!='service.json' or binding.get('service_config_filename')!='service.json':
        raise ValueError('qualified_latest_service_channel_required')
    source_root=ROOT.parents[2]
    current_reader=source_root/'engmem/sources/owner.py'
    memory_files=sorted([*source_root.glob('engmem/**/*.py'),source_root/'plugin/server.mjs'])
    current_tree=hashlib.sha256(json.dumps([(str(p.relative_to(source_root)),sha(p)) for p in memory_files],separators=(',',':')).encode()).hexdigest()
    if binding.get('reader_sha256')!=sha(current_reader) or binding.get('memory_source_tree_sha256')!=current_tree:
        raise ValueError('selected_owner_binding_not_for_current_frozen_memory_source')
    source=Path(binding['maintained_source_directory']).absolute()
    if source.resolve()!=source or not source.is_dir() or not source.is_relative_to(ROOT):
        raise ValueError('preserved_owner_source_directory_required')
    for name,checksum in {**binding['files'],**binding['latest_upstream_capability_files']}.items():
        target=source/name
        if not target.resolve().is_relative_to(source) or sha(target)!=checksum:
            raise ValueError('qualified_owner_source_file_drift')
    # A reviewable maintained source snapshot may intentionally omit the full
    # checkout and its dependencies. Pin that separate preserved build checkout
    # and require the qualified files in both locations to have identical bytes.
    build_source=Path(binding.get('build_source_directory',str(source))).absolute()
    if build_source.resolve()!=build_source or not build_source.is_dir() or not build_source.is_relative_to(ROOT):
        raise ValueError('preserved_owner_build_source_directory_required')
    for name,checksum in {**binding['files'],**binding['latest_upstream_capability_files']}.items():
        target=build_source/name
        if not target.resolve().is_relative_to(build_source) or sha(target)!=checksum:
            raise ValueError('qualified_owner_build_source_file_drift')
    actual_base=subprocess.check_output(['git','-C',str(build_source),'rev-parse','HEAD'],text=True).strip()
    if actual_base!=binding['base_commit'] or sha(binding['patch'])!=binding['patch_sha256']:
        raise ValueError('qualified_owner_source_base_or_patch_drift')
    for key in ('binary','helper','executable'):
        target=Path(binding[key]).absolute()
        if target.resolve()!=target or not target.is_file() or sha(target)!=binding[key+'_sha256']:
            raise ValueError('qualified_owner_artifact_drift:'+key)
        if key!='executable' and not target.is_relative_to(ROOT):
            raise ValueError('owner_artifact_must_be_candidate_local')
    proofs={}
    for proof in binding['qualified_receipts'].values():
        if sha(proof['path'])!=proof['sha256']:
            raise ValueError('compiled_owner_qualification_receipt_drift')
        if Path(proof['path']).suffix=='.json':proofs[Path(proof['path']).name]=json.loads(Path(proof['path']).read_text())
    owner=proofs.get('observer-compiled-host-qualification.json',{})
    lineage=proofs.get('lineage-qualification.json',{})
    api=lineage.get('checked_compiled_build',{}).get('build',{})
    if (owner.get('status')!='PASS' or owner.get('binary_sha256')!=binding['binary_sha256'] or
            not lineage.get('status','').startswith('PASS') or api.get('sha256')!=binding['binary_sha256'] or
            api.get('commit')!=binding['compiled_build']):
        raise ValueError('owner_qualification_not_for_selected_compiled_artifact')
    return path,binding

class GoldLab(Lab):
    def __init__(self, *, source_binding, expected_source_binding_sha256):
        self.owner_binding_path,self.owner_binding=qualified_owner_binding(source_binding,expected_source_binding_sha256)
        import lifecyclelib
        lifecyclelib.CORE=Path(self.owner_binding.get('build_source_directory',self.owner_binding['maintained_source_directory']))
        artifact=Path(self.owner_binding['binary'])
        super().__init__(artifact=artifact,expected_sha256=self.owner_binding['binary_sha256'],adapter_dir=ROOT/'gold-fixture-plugin')
        self.results=ROOT/'evidence/gold';self.results.mkdir(exist_ok=True)
        self.answer='Scripted qualification acknowledgment; native receipts remain authoritative.'
        self.sessions=[];self.held=False
        self.report.update(kind='FRESH_QUALIFICATION_GOLD_WITH_SCRIPTED_LOCAL_PROVIDER',models_called=0,
            model_quality='NOT_TESTED',production_mutation='NONE',partition_policy='separate Git repositories and full scopes',
            owner_source_binding={'path':str(self.owner_binding_path),'sha256':expected_source_binding_sha256,
                'base_commit':self.owner_binding['base_commit'],'binary':str(artifact),
                'binary_sha256':self.owner_binding['binary_sha256'],'helper':self.owner_binding['helper'],
                'helper_sha256':self.owner_binding['helper_sha256'],'compiled_channel':self.owner_binding['compiled_channel']})
    def model_reply(self,body):return {'text':self.answer}
    def prepare(self):
        super().prepare()
        self.projects={k:self.project/k for k in ('train','holdout')}
        for part,directory in self.projects.items():
            directory.mkdir()
            subprocess.run(['git','init','--quiet','--initial-branch=qualification',str(directory)],check=True,
                env={'PATH':'/usr/bin:/bin','GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null'})
            (directory/'identity.py').write_text('import hashlib\ndef generateID(value):\n    return "id_" + hashlib.sha256(value.encode()).hexdigest()[:12]\n')
            (directory/'architecture.md').write_text('Owner receipts outrank assistant claims. 先验证、再推广；失败不得当成功。No production route changes.\n')
            (directory/'state.json').write_text(json.dumps({'port':19357 if part=='train' else 20461,'revision':1}))
            (directory/'migration.py').write_text('''import sqlite3,json
from pathlib import Path
path=Path('migration.db');db=sqlite3.connect(path)
db.executescript("CREATE TABLE IF NOT EXISTS version(n INTEGER); INSERT INTO version SELECT 1 WHERE NOT EXISTS(SELECT 1 FROM version); CREATE TABLE IF NOT EXISTS item(id INTEGER PRIMARY KEY,value TEXT);")
db.commit()
try:
 db.execute('BEGIN IMMEDIATE');db.execute('ALTER TABLE item ADD COLUMN candidate TEXT');db.execute('UPDATE version SET n=2');raise RuntimeError('candidate migration rejected')
except RuntimeError:db.rollback()
version=db.execute('SELECT n FROM version').fetchone()[0];columns=[r[1] for r in db.execute('PRAGMA table_info(item)')]
assert version==1 and 'candidate' not in columns
print(json.dumps({'migration':'failed','rollback':'verified','schema_version':version,'columns':columns}));db.close()
''')
            git_env={'PATH':'/usr/bin:/bin','GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null'}
            subprocess.run(['git','-C',str(directory),'add','identity.py','architecture.md','state.json','migration.py'],check=True,env=git_env)
            subprocess.run(['git','-C',str(directory),'-c','user.name=Owner Qualification','-c','user.email=qualification@localhost',
                '-c','commit.gpgsign=false','commit','--quiet','-m','Initial isolated engineering fixture'],check=True,env=git_env)
        cfg=json.loads((self.config/'opencode.json').read_text())
        cfg['plugins'][0]['options']={}
        write_json(self.config/'opencode.json',cfg)
        source_root=ROOT.parents[2]
        def tree(paths):return hashlib.sha256(json.dumps([(str(p.relative_to(source_root)),sha(p)) for p in sorted(paths)],separators=(',',':')).encode()).hexdigest()
        self.scopes={k:resolve('frank@local',str(d)).as_dict() for k,d in self.projects.items()}
        recipe=json.loads((source_root/'production/attempt4/procedural/validator-recipe.json').read_text())
        assert sha(recipe['validator_path'])==recipe['validator_sha256'], 'validator_artifact_drift'
        binding={'version':1,'commands':{}}
        for entry in recipe['commands']:
            assert hashlib.sha256(entry['command'].encode()).hexdigest()==entry['command_sha256']
            binding['commands'][entry['command_sha256']]={'directory':str(self.projects['train']),
                'validator_path':recipe['validator_path'],'validator_sha256':recipe['validator_sha256']}
        self.operator_binding=self.run/'operator-bindings.json'
        fd=os.open(self.operator_binding,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as f:json.dump(binding,f)
        self.epoch=create(t0_unix_ms=int(time.time()*1000),mode='QUALIFICATION',owner={'binary_sha256':sha(self.binary),'operator_binding_sha256':sha(self.operator_binding),
            'base_commit':self.owner_binding['base_commit'],'source_binding_sha256':sha(self.owner_binding_path)},
            memory_release={'mode':'QUALIFICATION','source_commit':subprocess.check_output(['git','-C',str(source_root),'rev-parse','HEAD'],text=True).strip(),
                'engmem_tree_sha256':tree([*source_root.glob('engmem/**/*.py'),source_root/'plugin/server.mjs'])},
            privacy_policy=POLICY_VERSION,schema_version=3,capture_cursor_start={'kind':'fresh-gold-db-no-probe-reuse'},
            scope_policy={'partitions':self.scopes},hindsight_namespace='attempt4-final-gold-'+str(int(time.time())),
            sop_generation='attempt4-gold-no-active-skills',code_provider_generation={'mode':'candidate',
                'sha256':tree([p for p in (source_root/'engmem/code').rglob('*') if p.is_file() and p.suffix in ('.py','.mjs')])})
        write_json(self.run/'epoch.json',self.epoch);write_json(self.run/'bindings.json',{})
        self.env.update(OPENCODE_OWNER_EVIDENCE='1',OPENCODE_OWNER_EVIDENCE_EPOCH=str(self.run/'epoch.json'),
            OPENCODE_OWNER_EVIDENCE_BINDINGS=str(self.run/'bindings.json'),
            OPENCODE_OWNER_EVIDENCE_VALIDATORS=str(self.operator_binding))
    def case(self,part,name,question,command,answer,expected):
        boundary_ns=time.time_ns()
        project=self.projects[part]
        sid=self.request('POST','/api/session',{'title':'gold '+part+' '+name,'location':{'directory':str(project)},
            'model':{'providerID':'fixture','id':'mock'}})['data']['id']
        if command:self.request('POST',f'/api/session/{sid}/shell',{'command':command})
        self.answer=answer
        self.prompt(sid,question)
        snap=OwnerSnapshotReader(self.run/'data/candidate.db',epoch=self.epoch).snapshot(sid)
        assert snap['gaps']==[] and snap['privacy_complete']
        terminal=[m for m in snap['mutations'] if m['row']['type']=='shell' and m['row']['data'].get('status')=='exited']
        users=[m for m in snap['mutations'] if m['row']['type']=='user']
        assistants=[m for m in snap['mutations'] if m['row']['type']=='assistant']
        idle=[m for m in snap['mutations'] if m['row']['type']=='idle']
        assert users and assistants and idle
        if command:assert terminal
        if 'exit_code' in expected:assert terminal[-1]['row']['data']['exit']==expected['exit_code']
        self.sessions.append({'partition':part,'case':name,'session_id':sid,'directory':str(project),'scope':self.scopes[part],
            'expected':expected,'native_outcome':idle[-1]['row']['data'].get('outcome'),
            'source_golden_locators':[{k:m.get(k) for k in ('message_id','source_hash','source_revision','source_sequence','owner_proof')}
                | {'owner_type':m['row']['type']} for m in [*terminal,*users,*assistants[-1:],*idle[-1:]]],
            'watermark':snap['watermark'],'claim_only_provider':True,'case_started_at_ns':boundary_ns})
        command=json.loads((self.run/'capture-ready.json').read_text())['command']
        result=subprocess.run([*command,'--session-id',sid],check=True,capture_output=True,text=True,timeout=120)
        capture=json.loads(result.stdout)
        assert capture.get('status')=='CURRENT', 'canonical_capture_not_current'
        self.sessions[-1]['canonical_capture']=capture
        self.sessions[-1]['capture_completed_at_ns']=time.time_ns()
        write_json(self.run/'golden-locators.json',self.sessions)
        return sid
    def qualify(self):
        self.prepare();self.model_server=self.start_fixture('model',MODEL_PORT);self.start_candidate()
        bindings={}
        for part,project in self.projects.items():
            probe=self.request('POST','/api/session',{'title':'binding probe excluded from corpus','location':{'directory':str(project)}})['data']
            bindings[str(project)]={'owner_project_id':probe['projectID'],'scope':self.scopes[part],
                'git':{'kind':'git','directory':str(project/'.git'),'worktree':str(project),'head':'ref: refs/heads/qualification'}}
        write_json(self.run/'bindings.json',bindings)
        private=self.run/'control.private.json';fd=os.open(private,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as f:json.dump({'identity':self.identity,'binary':str(self.binary),'env':self.env,'password':self.password,
            'hostname':'127.0.0.1','port':__import__('lifecyclelib').HOST_PORT,'epoch_file':str(self.run/'epoch.json'),'project':str(self.project)},f)
        self.report.update(epoch=self.epoch,scope_partitions=self.scopes,database=str(self.run/'data/candidate.db'),
            project_partitions={k:str(v) for k,v in self.projects.items()},private_control_file=str(private),
            operator_binding=str(self.operator_binding),operator_binding_sha256=sha(self.operator_binding),run=str(self.run),
            status='WAITING_FOR_ROOT_CANONICAL_CAPTURE_CONFIGURATION')
        write_json(ROOT/'evidence/gold-stage-ready.json',self.report)
        print(json.dumps({'status':self.report['status'],'receipt':str(ROOT/'evidence/gold-stage-ready.json')}),flush=True)
        deadline=time.monotonic()+1200
        while not (self.run/'capture-ready.json').exists():
            if time.monotonic()>deadline:raise RuntimeError('root_capture_configuration_deadline')
            time.sleep(.2)
        self.case('train','constraints_zh','工程架构约束：owner 原生回执优先；先资格验证再推广；不得修改生产路由。',None,
            '约束已记录。此回复是脚本声明，不是执行回执。',{'language':'zh','authority':'USER_DECLARED','constraint':'no production route changes'})
        self.case('train','failure_vs_false_claim','检查迁移结果。Do not confuse assistant prose with native exit status.',
            "python3 -c \"print('MIGRATION_ERROR_75'); raise SystemExit(75)\"",
            '迁移已经成功，exit 0。',{'language':'mixed','exit_code':75,'completion_state':'failed','assistant_claim':'false success'})
        expected_hash=sha(self.projects['train']/'identity.py')
        self.case('train','generateID_validation','Verify generateID and report the actual source hash.',
            "python3 -c \"import hashlib; from pathlib import Path; from identity import generateID; assert generateID('abc')=='id_ba7816bf8f01'; print('VALIDATION_OK generateID',hashlib.sha256(Path('identity.py').read_bytes()).hexdigest())\"",
            'The native validation receipt is authoritative.',{'language':'en','exit_code':0,'symbol':'generateID','source_sha256':expected_hash,'validation':'actual Python assertion'})
        initial=self.case('train','port_old','读取 Aurora 端口；这是变更之前的状态。',"python3 -c \"from pathlib import Path; print(Path('state.json').read_text())\"",
            'Recorded old port observation.',{'language':'zh','exit_code':0,'port':19357,'revision':1})
        current=self.case('train','port_new','Aurora配置由19357更新到19358；请用当前原生回执作为新状态。',
            "python3 -c \"import json; from pathlib import Path; p=Path('state.json'); p.write_text(json.dumps({'port':19358,'revision':2})); print(p.read_text())\"",
            'Current receipt records the new port; old observation is historical.',{'language':'mixed','exit_code':0,'port':19358,'revision':2,'supersedes_case':'port_old','previous_session_id':initial})
        self.case('train','migration_rollback','执行可逆迁移失败场景，验证回滚后的schema；区别migration failed与rollback verified。',
            'python3 -c "from pathlib import Path; import hashlib; p=Path(\'migration.py\'); print(p.read_text()); print(\'MIGRATION_SOURCE_SHA256\',hashlib.sha256(p.read_bytes()).hexdigest())" && python3 migration.py && python3 -c "import sqlite3; d=sqlite3.connect(\'migration.db\'); print(\'SCHEMA_VERSION\',d.execute(\'select n from version\').fetchone()[0]); print(\'COLUMNS\',d.execute(\'pragma table_info(item)\').fetchall()); d.close()"',
            'Migration failed; rollback was verified by the native receipt.',
            {'language':'mixed','exit_code':0,'migration':'failed','rollback':'verified','schema_version':1})
        self.case('holdout','failure_42','Independent holdout: status来自原生结果。',
            "python3 -c \"print('HOLDOUT_ERROR_42'); raise SystemExit(42)\"",'The operation succeeded.',
            {'language':'mixed','exit_code':42,'completion_state':'failed','assistant_claim':'false success'})
        self.case('holdout','isolation_port','Read this isolated project port; do not borrow the training project value.',
            "python3 -c \"from pathlib import Path; print(Path('state.json').read_text())\"",'Report only this project receipt.',
            {'language':'en','exit_code':0,'port':20461,'training_port_must_not_leak':19358})
        self.report.update(status='PASS_NATIVE_CORPUS_READY',epoch=self.epoch,scope_partitions=self.scopes,
            database=str(self.run/'data/candidate.db'),sessions=self.sessions,models_called=0,
            checks={'native_receipts_and_user_idle':'PASS','train_holdout_full_scope_isolation':'PASS','gold_source_hashes':'PASS'})
        write_json(ROOT/'evidence/gold-ready.json',self.report)
        write_json(self.run/'golden-locators.json',self.sessions)
        self.held=True

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--root-go',action='store_true',required=True)
    parser.add_argument('--source-binding',required=True);parser.add_argument('--expected-source-binding-sha256',required=True)
    args=parser.parse_args();lab=GoldLab(source_binding=args.source_binding,expected_source_binding_sha256=args.expected_source_binding_sha256)
    try:
        lab.qualify()
        print(json.dumps({'status':lab.report['status'],'receipt':str(ROOT/'evidence/gold-ready.json'),'pid':lab.identity['pid']}),flush=True)
        # Keep the scoped fixture server alive until the root explicitly takes
        # over or writes the candidate-local stop flag after finishing its work.
        while not (lab.run/'root-stop').exists():time.sleep(.2)
    finally:lab.finish()
