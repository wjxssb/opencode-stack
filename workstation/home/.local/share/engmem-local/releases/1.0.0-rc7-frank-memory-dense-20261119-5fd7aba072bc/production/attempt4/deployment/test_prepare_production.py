import copy
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

BASE=Path(__file__).resolve().parent;sys.path.insert(0,str(BASE))
import prepare_production as P


class ProductionPreparationContracts(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.release=self.root/'release';self.release.mkdir()
        self.git=self.root/'fresh-sop';self.git.mkdir();(self.git/'.git').mkdir()
        self.manifest={'version':'1.0.0-rc7-fixture','source_commit':'a'*40,'files':{},'executables':['bun','opencode']};artifacts={};artifact_sha={}
        for name in ('bun','owner-helper.js','opencode','registry_server.ts','package.json','restore_runtime.py','restore_postgres_bundle.py'):
            p=self.release/('production/tools/'+name if name=='restore_runtime.py' else name);p.parent.mkdir(parents=True,exist_ok=True)
            if name=='restore_runtime.py':shutil.copyfile(P.REPO/'production/tools/restore_runtime.py',p)
            else:p.write_text('qualified fixture '+name)
            artifacts[name]=str(p);artifact_sha[name]=P.L.sha(p);self.manifest['files'][str(p.relative_to(self.release))]=artifact_sha[name]
        release_tool=self.release/'production/tools/release.py';shutil.copyfile(P.REPO/'production/tools/release.py',release_tool)
        self.manifest['files']['production/tools/release.py']=P.L.sha(release_tool)
        embedding=self.release/'model';embedding.mkdir();(embedding/'weights.bin').write_bytes(b'CPU fixture');self.manifest['files']['model/weights.bin']=P.L.sha(embedding/'weights.bin')
        reflect_pins={}
        for name in ('Strata/tools/strata_tokenizer.py','tokenizer/vocab.json','tokenizer/merges.txt','tokenizer/token_type.json'):
            p=self.release/'tokenizers/qwen-native'/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('gate tokenizer fixture '+name)
            reflect_pins[name]=self.manifest['files']['tokenizers/qwen-native/'+name]=P.L.sha(p)
        self.images={'pg':P.PINNED_PG,'hindsight':'sha256:'+'a'*64,'tencent':'sha256:'+'b'*64};image_bindings={}
        for kind,image in self.images.items():
            p=self.release/(kind+'.json');p.write_text(json.dumps({'image':image.split('@')[-1]}));self.manifest['files'][p.name]=P.L.sha(p)
            image_bindings[kind]={'file':str(p),'sha256':P.L.sha(p),'key':['image']}
        (self.release/'empty').mkdir()
        self.manifest['directories']=sorted(str(p.relative_to(self.release)) for p in self.release.rglob('*') if p.is_dir())
        (self.release/'MANIFEST.json').write_text(json.dumps(self.manifest,indent=2)+'\n')
        self.archive=self.root/'complete-rc7.tar';self.write_archive(self.archive)
        artifacts['release-archive']=str(self.archive);artifact_sha['release-archive']=P.L.sha(self.archive)
        artifact_tests=self.root/'artifact-tests.json';artifact_tests.write_text(json.dumps({'status':'PASS','tested_from_artifact':True,
            'artifact_manifest_sha256':P.L.sha(self.release/'MANIFEST.json')}))
        env=self.root/'api.env';env.write_text('\n'.join(k+'='+v for k,v in {
            'ENGMEM_REQUIRE_JOBS':'true','ENGMEM_JOB_LEDGER_ROOT':'/job-state','ENGMEM_JOB_LEDGER_PATH':'/job-state/jobs.db',
            'HINDSIGHT_API_LLM_MAX_RETRIES':'0','HINDSIGHT_API_LLM_MAX_CONCURRENT':'1','HINDSIGHT_API_ENABLE_AUTO_CONSOLIDATION':'false',
            'HINDSIGHT_API_EMBEDDINGS_ONNX_DEVICE':'cpu','CUDA_VISIBLE_DEVICES':'','HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1','DO_NOT_TRACK':'1',
            'ENGMEM_REFLECT_TOKENIZER_DIR':'/engmem/qwen-native','ENGMEM_REFLECT_TOKENIZER_SHA256':json.dumps(reflect_pins,separators=(',',':')),
            'HINDSIGHT_API_DATABASE_URL':'fixture-private-dsn','HINDSIGHT_API_TENANT_API_KEY':'fixture-secret','HINDSIGHT_API_LLM_API_KEY':'fixture-gate-secret'}.items()))
        self.source=copy.deepcopy(P.C.DEFAULTS);self.source['opencode']['owner_export']={'acp':{},'output_root':'/old/output'}
        self.source['sop']['tencent']={};self.source['hindsight_relay']={'container_id':'old-qualification'}
        self.gate=copy.deepcopy(self.source);self.gate['llm_gate'].update(require_jobs=True,quiet_seconds=45,hold_seconds=60,max_prompt_tokens=12000,request_timeout_seconds=90)
        for name in ('jobs','global'):
            p=self.root/(name+'.db')
            with sqlite3.connect(p) as db:
                db.execute('CREATE TABLE charged(id INTEGER, tokens INTEGER, proof BLOB)');db.execute('INSERT INTO charged VALUES(1,760893,?)',(b'original-accounting',))
        self.bindings={str(self.git):{'scope':{'account_id':'frank@local'},'owner_project_id':'actual-native-project','git':{'kind':'git'}}}
        self.operators={'version':1,'commands':{'c'*64:{'directory':str(self.git),'validator_sha256':'d'*64},'e'*64:{'directory':str(self.git),'validator_sha256':'f'*64}}}
        self.spec={'release':str(self.release),'artifact_manifest_sha256':P.L.sha(self.release/'MANIFEST.json'),'artifact_tests':str(artifact_tests),
            'source_config':str(env),'source_gate_config':str(env),'backend_tokenizer':{'identity':'CPU'},'frame_tokenizer':{'tokenizer':{'families':{}}},
            'python':{'path':sys.executable,'sha256':'fixture'},'scope_bindings':'fixture','operator_bindings':'fixture','native_binding_probes':'fixture',
            'native_db':'/actual-native.db','native_acp_root':'/actual/acp','native_output_root':'/actual/output',
            'qwen_identity':{'processes':[{'pid':123,'start_ticks':456,'exe_sha256':'actual'}],**{k:self.gate['llm_gate'][k] for k in ('backend','model','gateway_status')}},
            'namespace':'engmem-prod-unit-fixture','production_root':str(self.root/'production/new'),
            'network':{'subnet':'172.30.81.0/24','gateway':'172.30.81.1'},'images':self.images,'postgres_image_id':P.PINNED_PG.split('@')[1],'image_bindings':image_bindings,
            'embedding_root':str(embedding),'artifacts':artifacts,'artifact_sha256':artifact_sha,'api_environment_file':str(env),'api_environment_sha256':P.L.sha(env),
            'sop_scope_directory':str(self.git),'registry_identity':{'team_id':'fresh-team','agent_id':'fresh-agent','user_id':'frank'},
            'sop_validation_policy':{'min_training_successes':2,'min_holdout_successes':2,'validator_recipes':{'alpha':{'command_sha256':'c'*64,'validator_sha256':'d'*64},'beta':{'command_sha256':'e'*64,'validator_sha256':'f'*64}}},
            'ports':{'gate':18892,'bridge':18891,'hindsight_relay':18890,'tencent_relay':18893},
            'accounting':{'jobs':str(self.root/'jobs.db'),'global':str(self.root/'global.db')}}

    def tearDown(self):self.tmp.cleanup()

    def write_archive(self,path,*,omit=(),payloads=None,manifest_raw=None,manifest_name='MANIFEST.json',extra=()):
        payloads=payloads or {}
        with tarfile.open(path,'w') as handle:
            for name in [*self.manifest['directories'],*self.manifest['files'],'MANIFEST.json']:
                if name in omit:continue
                raw=(manifest_raw if manifest_raw is not None else (self.release/name).read_bytes()) if name=='MANIFEST.json' else payloads.get(name)
                if raw is None:handle.add(self.release/name,arcname=name,recursive=False)
                else:
                    member=tarfile.TarInfo(manifest_name if name=='MANIFEST.json' else name);member.size=len(raw)
                    handle.addfile(member,io.BytesIO(raw))
            for member,raw in extra:handle.addfile(member,io.BytesIO(raw) if raw is not None else None)

    def archive_binding(self,path=None):
        path=path or self.archive
        return P.release_archive(path,self.release,self.manifest,P.L.sha(path),self.spec['artifact_manifest_sha256'])

    def review(self):
        with patch.object(P,'PRODUCTION',self.root/'production'),patch.object(P,'validate_release',return_value=(self.release,self.manifest)),\
             patch.object(P,'validate_counter'),patch.object(P,'validate_bindings',return_value=(self.bindings,self.operators,{'pid':123})),\
             patch.object(P.C,'load',side_effect=[copy.deepcopy(self.source),copy.deepcopy(self.gate)]),\
             patch.object(P.R,'process',return_value={'start_ticks':456,'exe_sha256':'actual'}),patch.object(P.L,'docker') as docker:
            result=P.review(self.spec);docker.assert_not_called();return result

    def test_rendered_gate_uses_preserved_global_database_and_prod_daily_policy(self):
        self.spec['daily_token_budget']=2_000_000;plan=self.review();cfg=plan['config'];gate=plan['gate_config']
        self.assertEqual(gate['state_dir'],str(Path(plan['production_root'])/'accounting'))
        self.assertEqual(gate['llm_gate']['accounting_database_path'],gate['state_dir']+'/llm-gate-ledger.sqlite3')
        self.assertEqual(gate['llm_gate']['daily_token_budget'],2_000_000);self.assertIsNone(gate['llm_gate']['max_requests'])
        self.assertEqual(cfg['llm_gate']['hold_seconds'],60);self.assertEqual(cfg['delivery']['job_limits']['max_completion_tokens'],10000)
        self.assertFalse(cfg['delivery']['enabled']);self.assertFalse(cfg['retrieval']['manual_recall']);self.assertFalse(cfg['sop']['enabled'])
        self.assertEqual(cfg['code'],{**self.source['code'],'enabled':True,'max_files':6000})
        self.assertEqual(cfg['retrieval']['deep_code_deadline_seconds'],25)
        self.assertNotIn('hindsight_relay',cfg);self.assertIsNone(plan['registry_config']['trust_epoch_id'])
        self.assertEqual(cfg['sop']['tencent']['bindings'][0]['team_id'],'fresh-team')
        self.assertNotIn('fixture-secret',json.dumps(plan));self.assertNotIn('fixture-private-dsn',json.dumps(plan))
        self.assertNotIn('--cap-drop',plan['containers']['hindsight-pg']);self.assertIn('--cap-drop',plan['containers']['hindsight-api'])
        self.assertIn(str(self.release/'tokenizers/qwen-native')+':/engmem/qwen-native:ro',plan['containers']['hindsight-api'])
        self.assertFalse(Path(plan['production_root']).exists())

    def test_full_recovery_seals_every_operator_verified_private_input(self):
        operator=self.root/'recovery-operator.py';operator.write_text('# operator\n')
        self.spec['recovery_operator']=str(operator);plan=self.review();root=Path(plan['production_root'])
        files=plan['full_recovery_config']['full_recovery']['private_files']
        required={'operator.json','bindings.json','gate-config.json','registry-config.json','registry-relay.json','lifecycle.json','pg.env','api.env',
                  'memory-config.json','frame-tokenizer.json','hindsight-api.descriptor.json','hindsight-pg.descriptor.json',
                  'tencent-registry.descriptor.json','infrastructure-plan.json','provision-receipt.json','recovery-operator.py'}
        self.assertEqual(set(files),required);self.assertEqual(files['recovery-operator.py'],str(operator))
        self.assertEqual(files['provision-receipt.json'],str(root/'provision-receipt.json'))
        self.spec['recovery_operator']='relative/operator.py'
        with self.assertRaisesRegex(ValueError,'recovery_operator_regular_absolute_file_required'):self.review()

    def test_registry_healthcheck_probes_facade_port_liveness(self):
        registry=self.review()['containers']['tencent-registry']
        command=registry[registry.index('--health-cmd')+1]
        self.assertIn('http://127.0.0.1:8421/health',command);self.assertNotIn(' -f',command)

    def test_budget_and_missing_or_mismatched_disjoint_native_holdouts_reject(self):
        for value in (None,True,999999,2000001,'2000000'):
            with self.subTest(value=value),self.assertRaises(ValueError):P.production_budget(value)
        changed=copy.deepcopy(self.spec);changed['sop_validation_policy']['validator_recipes']['beta']['validator_sha256']='0'*64
        with self.assertRaisesRegex(ValueError,'mismatch'):P.sop_policy(changed,self.operators)
        changed['sop_validation_policy']['min_holdout_successes']=1
        with self.assertRaisesRegex(ValueError,'two_native'):P.sop_policy(changed,self.operators)

    def test_materialization_preserves_all_accounting_rows_without_qualification_corpus(self):
        plan=self.review();before={k:P.sqlite_rows(self.spec['accounting'][k]) for k in ('jobs','global')}
        with patch.object(P,'source_stopped') as stopped,patch.object(P.L,'docker') as docker:
            result=P.materialize(self.spec,plan);self.assertEqual(stopped.call_count,2);docker.assert_not_called()
        root=Path(plan['production_root']);self.assertEqual(result['status'],'PASS_FRESH_PRIVATE_STATE_ACCOUNTING_PRESERVED_T0_ABSENT')
        for key,value in result['accounting'].items():self.assertEqual(P.sqlite_rows(value['destination']),before[key])
        self.assertFalse((root/'state/store.db').exists());self.assertFalse((root/'state/sop.db').exists());self.assertFalse((root/'epoch.json').exists())
        self.assertEqual(json.loads((root/'registry-config.json').read_text())['trust_epoch_id'],None)
        with sqlite3.connect(root/'accounting/llm-gate-ledger.sqlite3') as db:self.assertEqual(db.execute('SELECT tokens,proof FROM charged').fetchone(),(760893,b'original-accounting'))
        for p in (root/'secrets').iterdir():self.assertEqual(p.stat().st_mode&0o777,0o600)
        with self.assertRaisesRegex(ValueError,'fresh'):P.materialize(self.spec,plan)

    def test_wrong_packaged_image_receipt_rejects_before_any_container_operation(self):
        self.spec['images']['hindsight']='sha256:'+'9'*64
        with self.assertRaisesRegex(ValueError,'image_receipt'):self.review()

    def test_actual_v2_native_session_location_and_project_are_preserved_exactly(self):
        value={'id':'ses_native','projectID':'native-project','location':{'directory':'/physical/project','workspaceID':None},'title':'native'}
        self.assertEqual(P.native_session_binding(value),('native-project','/physical/project'))
        self.assertEqual(P.native_session_binding({'data':{'info':value}}),('native-project','/physical/project'))
        for changed in ({**value,'location':None},{**value,'location':{}},{**value,'directory':'/other/project'},
                        {**value,'projectID':None},{**value,'location':{'directory':7}}):
            with self.subTest(value=changed),self.assertRaises(ValueError):P.native_session_binding(changed)

    def test_nightly_bundle_requires_copied_independent_restore_bootstraps(self):
        plan=self.review()
        for name in ('restore_runtime.py','restore_postgres_bundle.py'):
            self.assertEqual(plan['full_recovery_config']['full_recovery']['artifact_files'][name],self.spec['artifacts'][name])
        for name in ('restore_runtime.py','restore_postgres_bundle.py'):
            saved=self.spec['artifacts'].pop(name)
            with self.subTest(name=name),self.assertRaisesRegex(ValueError,'complete_actual_recovery'):self.review()
            self.spec['artifacts'][name]=saved

    def test_packaged_review_receipt_is_external_to_immutable_release_and_preserves_existing_bytes(self):
        private=self.root/'private';private.mkdir(mode=0o700)
        output=P.R.review_output(private/'review.json',self.release)
        P.write(output,{'status':'REVIEW_ONLY'})
        self.assertEqual(output.stat().st_mode&0o777,0o600)
        original=output.read_bytes()
        with self.assertRaises(FileExistsError):P.write(output,{'overwrite':True})
        self.assertEqual(output.read_bytes(),original)
        with self.assertRaisesRegex(ValueError,'immutable_release'):P.R.review_output(self.release/'new.json',self.release)
        alias=self.root/'alias';alias.symlink_to(private,target_is_directory=True)
        with self.assertRaisesRegex(ValueError,'physical'):P.R.review_output(alias/'new.json',self.release)

    def test_complete_external_rc7_archive_passes_actual_release_and_packaged_bootstrap_inspection(self):
        for p in self.release.rglob('*'):p.chmod(0o555 if p.is_dir() or str(p.relative_to(self.release)) in self.manifest['executables'] else 0o444)
        self.release.chmod(0o555)
        release,manifest=P.validate_release(self.spec)
        result=P.release_archive(self.archive,release,manifest,P.L.sha(self.archive),self.spec['artifact_manifest_sha256'])
        self.assertEqual(result['kind'],'RC7_ARCHIVED_BYTES_ONLY_QUALIFICATION_NOT_REEXECUTED')
        self.assertEqual(result['source_commit'],'a'*40)
        self.assertEqual(result['executables'],['bun','opencode'])
        self.assertEqual(result['directories'],len(self.manifest['directories']))
        plan=self.review()
        self.assertEqual(plan['full_recovery_config']['full_recovery']['artifact_files']['release-archive'],str(self.archive))
        self.assertEqual(plan['release_archive_binding'],result)

    def test_qualification_and_other_self_consistent_owner_manifest_archives_are_not_rc7_authority(self):
        payload=b'qualification-owner';qualification={'schema':'engineering-memory-qualification-runtime/1','source_gates_pass':False,
            'status':'QUALIFICATION_RECOVERY_ONLY_NOT_RC7_RELEASE',
            'files':{'owner/opencode':{'sha256':hashlib.sha256(payload).hexdigest(),'bytes':len(payload),'executable':True}}}
        candidate=self.root/'qualification.tar'
        with tarfile.open(candidate,'w') as handle:
            for name,raw in [('QUALIFICATION_RUNTIME_MANIFEST.json',json.dumps(qualification).encode()),('owner/opencode',payload)]:
                member=tarfile.TarInfo(name);member.size=len(raw);handle.addfile(member,io.BytesIO(raw))
        with self.assertRaisesRegex(ValueError,'exact_selected_rc7'):self.archive_binding(candidate)
        for key,value in [('version','1.0.0-rc7-other'),('source_commit','b'*40),('executables',[]),('directories',[*self.manifest['directories'],'invented-empty'])]:
            changed=copy.deepcopy(self.manifest);changed[key]=value;self.write_archive(candidate,manifest_raw=json.dumps(changed).encode())
            with self.subTest(key=key),self.assertRaises(ValueError):self.archive_binding(candidate)
        wrong_owner=b'other-compiled-owner';changed=copy.deepcopy(self.manifest);changed['files']['opencode']=hashlib.sha256(wrong_owner).hexdigest()
        self.write_archive(candidate,manifest_raw=json.dumps(changed).encode(),payloads={'opencode':wrong_owner})
        with self.assertRaisesRegex(ValueError,'exact_selected_rc7'):self.archive_binding(candidate)
        self.write_archive(candidate,manifest_raw=json.dumps(self.manifest,separators=(',',':')).encode())
        with self.assertRaisesRegex(ValueError,'exact_selected_rc7'):self.archive_binding(candidate)

    def test_missing_extra_corrupt_and_linked_archive_members_fail_before_production_preparation(self):
        candidate=self.root/'invalid.tar'
        for missing in ('opencode','empty','production/tools'):
            self.write_archive(candidate,omit={missing})
            with self.subTest(missing=missing),self.assertRaises(ValueError):self.archive_binding(candidate)
        self.write_archive(candidate,payloads={'opencode':b'corrupt actual owner'})
        with self.assertRaises(ValueError):self.archive_binding(candidate)
        for kind in (tarfile.REGTYPE,tarfile.DIRTYPE,tarfile.SYMTYPE,tarfile.LNKTYPE,tarfile.FIFOTYPE):
            member=tarfile.TarInfo('unexpected');member.type=kind
            if kind in (tarfile.SYMTYPE,tarfile.LNKTYPE):member.linkname='opencode'
            if kind==tarfile.REGTYPE:member.size=1
            self.write_archive(candidate,extra=[(member,b'x' if kind==tarfile.REGTYPE else None)])
            with self.subTest(kind=kind),self.assertRaises(ValueError):self.archive_binding(candidate)

    def test_archive_role_only_is_external_and_exact_pinned_physical_bytes_are_required(self):
        with self.assertRaisesRegex(ValueError,'sha256_mismatch'):
            P.release_archive(self.archive,self.release,self.manifest,'0'*64,self.spec['artifact_manifest_sha256'])
        internal=self.release/'recursive.tar';shutil.copyfile(self.archive,internal)
        with self.assertRaisesRegex(ValueError,'external_to_release'):self.archive_binding(internal)
        alias=self.root/'archive-alias';alias.symlink_to(self.archive)
        with self.assertRaisesRegex(ValueError,'physical'):self.archive_binding(alias)
        original=self.spec['artifacts']['bun'];external=self.root/'external-bun';shutil.copyfile(original,external)
        self.spec['artifacts']['bun']=str(external)
        with self.assertRaises(ValueError):self.review()

    def test_archive_replacement_with_identical_bytes_during_real_inspection_is_rejected(self):
        bootstrap=P.load_tool('fixture_actual_bootstrap',self.release/'production/tools/restore_runtime.py')
        inspect=bootstrap.inspect_archive
        def raced(path):
            result=inspect(path);replacement=self.root/'replacement.tar';shutil.copyfile(path,replacement);replacement.replace(path);return result
        with patch.object(bootstrap,'inspect_archive',side_effect=raced),patch.object(P,'load_tool',return_value=bootstrap):
            with self.assertRaisesRegex(ValueError,'changed_during_inspection'):self.archive_binding()


class CloudBackendBinding(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.release=self.root/'release';(self.release/'tokenizers/frame').mkdir(parents=True)
        tok=self.release/'tokenizers/frame/glm.json';tok.write_text('{}')
        self.manifest={'files':{'tokenizers/frame/glm.json':hashlib.sha256(b'{}').hexdigest()}}
        self.key=self.root/'key';self.key.write_text('provider-key\n');self.key.chmod(0o600)
        self.spec={'model_backend':{'kind':'cloud-openai','endpoint':'https://api.z.ai/api/coding/paas/v4','model':'glm-5.3-flash',
            'quiet_seconds':5,'credential_source':str(self.key),'tokenizer':{'path':str(tok),'sha256':self.manifest['files']['tokenizers/frame/glm.json']}}}
    def tearDown(self):self.tmp.cleanup()
    def test_valid_binding_pins_packaged_tokenizer(self):
        b=P.cloud_backend(self.spec,self.release,self.manifest)
        self.assertEqual((b['model'],b['tokenizer']['sha256']),('glm-5.3-flash',self.manifest['files']['tokenizers/frame/glm.json']))
        self.assertIsNone(P.cloud_backend({},self.release,self.manifest))
    def test_plain_http_unpinned_tokenizer_or_public_credential_rejected(self):
        for change in ({'endpoint':'http://api.z.ai/v4'},{'tokenizer':{'path':self.spec['model_backend']['tokenizer']['path'],'sha256':'0'*64}}):
            spec={'model_backend':{**self.spec['model_backend'],**change}}
            with self.assertRaises(ValueError):P.cloud_backend(spec,self.release,self.manifest)
        self.key.chmod(0o644)
        with self.assertRaisesRegex(ValueError,'private_cloud_credential'):P.cloud_backend(self.spec,self.release,self.manifest)

    def selection_spec(self):
        tok=self.release/'tokenizers/frame/ds.json';tok.write_text('{"ds":1}')
        self.manifest['files']['tokenizers/frame/ds.json']=hashlib.sha256(b'{"ds":1}').hexdigest()
        other=self.root/'ds-key';other.write_text('ds-key\n');other.chmod(0o600)
        glm=self.spec['model_backend']
        effort=lambda thinking:{level:{'thinking':thinking,'reasoning_effort':level} for level in ('low','high')}
        return {**self.spec,'model_selection':{'controls':'/home/u/.config/opencode/memory/controls.json',
            'status':'/home/u/.local/state/engineering-memory/model-selection.json','default':'zai-coding-plan/glm-5.3-flash',
            'choices':{'zai-coding-plan/glm-5.3-flash':{'endpoint':glm['endpoint'],'model':glm['model'],'credential_source':glm['credential_source'],
                'tokenizer':glm['tokenizer'],'default_variant':'low','variants':effort({'type':'enabled','clear_thinking':True})},
                'deepseek/deepseek-flash':{'endpoint':'https://api.deepseek.com/v1','model':'deepseek-flash','credential_source':str(other),
                'tokenizer':{'path':str(tok),'sha256':self.manifest['files']['tokenizers/frame/ds.json']},'default_variant':'high',
                'variants':effort({'type':'enabled'})}}}}

    def test_model_selection_renders_every_choice_with_packaged_tokenizer_and_private_credential(self):
        spec=self.selection_spec();backend=P.cloud_backend(spec,self.release,self.manifest)
        selection,credentials=P.model_selection(spec,self.release,self.manifest,backend)
        self.assertEqual(selection['default'],'zai-coding-plan/glm-5.3-flash')
        self.assertEqual(selection['choices']['zai-coding-plan/glm-5.3-flash']['tokenizer'],backend['tokenizer'])
        ds=selection['choices']['deepseek/deepseek-flash']
        self.assertEqual((ds['backend'],ds['model'],ds['default_variant']),('https://api.deepseek.com/v1','deepseek-flash','high'))
        self.assertEqual(len({c['credential_file'] for c in selection['choices'].values()}),2)
        self.assertEqual(credentials['deepseek/deepseek-flash'],str(self.root/'ds-key'))
        self.assertIsNone(P.model_selection(self.spec,self.release,self.manifest,backend))

    def routed_spec(self):
        spec=self.selection_spec()
        spec['backend_tokenizer']={'python':'/venv/bin/python','files':{'a':'b'},'identity':'native'}
        spec['frame_tokenizer']={'tokenizer':{'families':{'glm-5.3':{'path':spec['model_backend']['tokenizer']['path'],
            'sha256':spec['model_backend']['tokenizer']['sha256'],'models':['zai-coding-plan/glm-5.3-flash','opencode-go/glm-5.3']}}}}
        spec['model_selection']['choices']['local-qwen-auto/flash']={'kind':'local','backend':'http://127.0.0.1:18083','model':'qwen3.8-flash-next',
            'gateway_status':'http://127.0.0.1:18080/switch/status','gateway_model':'qwen38-flash-next','quiet_seconds':45,
            'default_variant':'none','variants':{'none':{}}}
        spec['model_selection']['routes']={'opencode':{'filter':'free'},'opencode-go':{'filter':'all'}}
        spec['model_selection']['opencode']={'registry':str(P.R.REGISTRATION),'catalog_directory':'/home/u/.config/opencode'}
        return spec

    def test_model_selection_renders_local_choice_and_opencode_routes(self):
        spec=self.routed_spec();backend=P.cloud_backend(spec,self.release,self.manifest)
        selection,credentials=P.model_selection(spec,self.release,self.manifest,backend)
        local=selection['choices']['local-qwen-auto/flash']
        self.assertEqual((local['kind'],local['tokenizer'],local['variants']),('local',spec['backend_tokenizer'],{'none':{}}))
        self.assertNotIn('credential_file',local);self.assertNotIn('local-qwen-auto/flash',credentials)
        self.assertEqual(selection['routes'],{'opencode':{'filter':'free'},'opencode-go':{'filter':'all'}})
        self.assertEqual(selection['opencode']['registry'],str(P.R.REGISTRATION))
        # A routed model OpenCode pins a tokenizer for is bounded with that packaged file; others are not listed.
        self.assertEqual(set(selection['tokenizer_families']),{'opencode-go/glm-5.3'})

    def test_model_selection_rejects_unqualified_local_or_route_shapes(self):
        backend=P.cloud_backend(self.spec,self.release,self.manifest)
        def changed(edit):
            spec=json.loads(json.dumps(self.routed_spec()));edit(spec['model_selection']);return spec
        cases=[lambda m:m['choices']['local-qwen-auto/flash'].update(backend='http://10.0.0.5:18083'),
               lambda m:m['choices']['local-qwen-auto/flash'].update(variants={'none':{},'high':{}}),
               lambda m:m['routes'].update(deepseek={'filter':'all'}),
               lambda m:m['routes'].update(opencode={'filter':'paid'}),
               lambda m:m['opencode'].update(registry='/tmp/other.json'),
               lambda m:m.update(default='local-qwen-auto/flash')]
        for edit in cases:
            with self.assertRaises(ValueError):P.model_selection(changed(edit),self.release,self.manifest,backend)

    def test_model_selection_rejects_unpinned_public_or_inconsistent_choices(self):
        backend=P.cloud_backend(self.spec,self.release,self.manifest)
        def changed(edit):
            spec=json.loads(json.dumps(self.selection_spec()));edit(spec['model_selection']);return spec
        cases=[lambda m:m['choices']['deepseek/deepseek-flash']['tokenizer'].update(sha256='0'*64),
               lambda m:m['choices']['deepseek/deepseek-flash'].update(endpoint='http://api.deepseek.com/v1'),
               lambda m:m['choices']['deepseek/deepseek-flash'].update(default_variant='max'),
               lambda m:m['choices']['deepseek/deepseek-flash'].update(model='glm-5.3-flash'),
               lambda m:m.update(default='deepseek/deepseek-flash'),
               lambda m:m.update(controls='relative/controls.json')]
        for edit in cases:
            with self.assertRaises(ValueError):P.model_selection(changed(edit),self.release,self.manifest,backend)
        spec=self.selection_spec();(self.root/'ds-key').chmod(0o644)
        with self.assertRaisesRegex(ValueError,'private_cloud_credential'):
            P.model_selection(spec,self.release,self.manifest,backend)
        with self.assertRaisesRegex(ValueError,'hosted'):P.model_selection(self.selection_spec(),self.release,self.manifest,None)


class OfflineUnionSourceContracts(unittest.TestCase):
    """Real temporary SQLite rows; runtime STOP observers are explicit fixtures."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.work=self.root/'private/union';self.work.mkdir(parents=True)
        self.orig={'candidate':self.root/'candidate/infrastructure/accounting','production':self.root/'old-production/accounting'}
        self.names={'jobs':'jobs.db','global':'llm-gate-ledger.sqlite3'};self.inputs={};self.fingerprints={}
        for role,root in self.orig.items():
            root.mkdir(parents=True);self.create_db(root/'jobs.db','jobs.db',role);self.create_db(root/'llm-gate-ledger.sqlite3','llm-gate-ledger.sqlite3',role)
            (self.work/(role+'-sealed')).mkdir();(self.work/(role+'-normalized')).mkdir();inventory=P.union_inventory(root)
            self.inputs[role]={};self.fingerprints[role]={}
            for name in self.names.values():
                source=root/name;normal=self.work/(role+'-normalized')/name;raw=self.work/(role+'-sealed')/name
                shutil.copyfile(source,normal);shutil.copyfile(source,raw);normal.chmod(0o400);raw.chmod(0o400)
                tables,self.fingerprints[role][name]=P.union_sql(normal)
                table_hashes={t:{'count':v['count'],'sha256':v['sha256']} for t,v in tables.items()}
                self.inputs[role][name]={'path':str(source),'file_sha256':P.L.sha(source),'raw_component_files':{name:inventory[name]},
                    'original_directory_inventory':inventory,'normalized_standalone_sha256':P.L.sha(normal),'table_rows':table_hashes}
                record={'path':str(source),'normalized_path':str(normal),'raw_component_files':{name:inventory[name]},
                    'tables':{t:{'columns':v['columns'],'rows':v['rows'],'count':v['count'],'rows_sha256':v['sha256']} for t,v in tables.items()}}
                self.save(self.work/(role+'-sealed')/(name+'.sql-rows.json'),record)
        (self.work/'merged').mkdir();self.destination={};self.tables={};self.unions={}
        for name in self.names.values():
            merged=self.work/'merged'/name;self.create_db(merged,name,'union');tables,_=P.union_sql(merged)
            self.destination[name]={'path':str(merged),'sha256':P.L.sha(merged)}
            self.tables[name]={t:{'count':v['count'],'sha256':v['sha256']} for t,v in tables.items()}
            self.unions[name]={t:{'union':v['count'],'union_rows_sha256':v['sha256']} for t,v in tables.items()}
        self.totals={'global_reservations':4,'logical_calls':4,'charged_tokens':100}
        self.descriptors=[];prod_entries=[]
        for role in ('candidate','production'):
            for index,kind in enumerate(('hindsight-api','hindsight-pg')):
                desc={'schema':'engineering-memory-owned-container/1','container_id':(str(index+1) if role=='candidate' else str(index+3))*64,
                    'image_id':'sha256:'+('a' if index==0 else 'b')*64,'kind':kind}
                pin=self.save(self.root/(role+'-container-'+str(index)+'.json'),desc)
                if role=='candidate':self.descriptors.append(pin)
                else:prod_entries.append({'descriptor':pin['path'],'descriptor_sha256':pin['sha256'],**{k:desc[k] for k in ('container_id','image_id')}})
        ledger={'active_jobs':0,'unsettled_calls':0}
        candidate={'schema':'engineering-memory-candidate-generation-stop/1','status':'PASS_PREVIOUS_EPOCH_STOPPED_ALL_STATE_PRESERVED',
            'previous_epoch_out':str(self.root/'candidate'),'ledger_before':ledger,'ledger_after':ledger,
            'ledger_fingerprints_before':self.fingerprints['candidate'],'ledger_fingerprints_after':self.fingerprints['candidate'],
            'native':{'pid':900001,'start_ticks':1},'units_after':{'engmem-qual-fixture-gate':{}},'containers':['1'*64,'2'*64]}
        production={'schema':'engineering-memory-exact-production-generation-stop/1',
            'status':'PASS_EXACT_CURRENT_MEMORY_GENERATION_STOPPED_DATA_AND_ALL_ACCOUNTING_PRESERVED','generation':'old-production',
            'before':{'production_root':str(self.root/'old-production'),'process_units':{'engineering-memory-llm-gate.service':{'process':{'pid':900002,'start_ticks':2}}},'containers':prod_entries},
            'all_jobs_and_global_quiescent_before_after':True,'all_accounting_rows_and_charges_unchanged':True,'all_owned_memory_processes_and_containers_stopped':True,
            'accounting_after':{key:{'path':str(self.orig['production']/name),'tables':self.fingerprints['production'][name]} for key,name in self.names.items()}}
        stops=[{**self.save(self.root/(role+'-stop.json'),value),'role':role} for role,value in [('candidate',candidate),('production',production)]]
        dry={'schema':'engineering-memory-offline-accounting-union-plan/1','status':'DRY_PLAN_NO_SOURCE_WRITES_OR_MODELS','models':0,
            'inputs':self.inputs,'unions':self.unions,'totals':self.totals}
        dry_pin=self.save(self.work/'dry-plan.json',dry);operator=self.root/'operator.py';operator.write_text('# fixture accounting operator; never executed\n');operator_pin={'path':str(operator),'sha256':P.L.sha(operator)}
        approval={'schema':'engineering-memory-offline-accounting-union-approval/1','action':'OFFLINE_ACCOUNTING_UNION_ONLY','model_writers_stopped':True,
            'dry_plan_path':dry_pin['path'],'dry_plan_sha256':dry_pin['sha256'],'operator_path':operator_pin['path'],'operator_sha256':operator_pin['sha256'],
            'stop_receipts':[{k:p[k] for k in ('path','sha256')} for p in stops],'expected_union_totals':self.totals}
        approval_pin=self.save(self.root/'approval.json',approval)
        mapping=self.save(self.work/'event-origin-storage-index-mapping.json',[{'fixture_origin_event':index} for index in range(6)])
        receipt={'status':'PASS_OFFLINE_ACCOUNTING_UNION_SOURCE_FILES_AND_ALL_SQL_ROWS_SEALED','models':0,'source_databases_edited':False,'source_files_preserved':True,
            'activation':'NOT_PERFORMED; no live path replaced','approval_sha256':approval_pin['sha256'],'inputs':self.inputs,'tables':self.tables,'totals':self.totals,
            'destination':self.destination,'event_index_mapping_sha256':mapping['sha256']}
        receipt_pin=self.save(self.work/'result.json',receipt)
        self.spec={'accounting':{'mode':'offline_union','jobs':self.destination['jobs.db']['path'],'global':self.destination['llm-gate-ledger.sqlite3']['path'],
            'stopped_receipt':receipt_pin['path'],'stopped_receipt_sha256':receipt_pin['sha256'],
            'offline_union':{'approval':approval_pin,'dry_plan':dry_pin,'operator':operator_pin,'stop_receipts':stops,'candidate_container_descriptors':self.descriptors}}}
        self.source_before={role:P.union_inventory(root) for role,root in self.orig.items()}
    def tearDown(self):self.tmp.cleanup()
    def save(self,path,value):
        path.write_text(json.dumps(value,ensure_ascii=False)+'\n');return {'path':str(path),'sha256':P.L.sha(path)}
    def create_db(self,path,name,role):
        keys=['shared1','shared2',role] if role!='union' else ['shared1','shared2','candidate','production']
        with sqlite3.connect(path) as db:
            if name=='jobs.db':
                db.executescript('CREATE TABLE jobs(job_id TEXT PRIMARY KEY,status TEXT);CREATE TABLE rounds(round_id TEXT PRIMARY KEY,job_id TEXT);'
                    'CREATE TABLE calls(reservation_id TEXT PRIMARY KEY,job_id TEXT,round_id TEXT,status TEXT);'
                    'CREATE TABLE job_events(sequence INTEGER PRIMARY KEY AUTOINCREMENT,job_id TEXT,event TEXT);')
                for key in keys:
                    db.execute('INSERT INTO jobs VALUES (?,?)',(key,'COMPLETED'));db.execute('INSERT INTO rounds VALUES (?,?)',('round-'+key,key))
                    db.execute('INSERT INTO calls VALUES (?,?,?,?)',('call-'+key,key,'round-'+key,'SETTLED'));db.execute('INSERT INTO job_events(job_id,event) VALUES (?,?)',(key,'SETTLED'))
            else:
                db.executescript('CREATE TABLE reservation(id TEXT PRIMARY KEY,state TEXT,charged INTEGER,event TEXT);CREATE TABLE legacy(day TEXT PRIMARY KEY,tokens INTEGER);CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);')
                db.execute('INSERT INTO metadata VALUES (?,?)',('legacy_imported','true'))
                for key in keys:
                    db.execute('INSERT INTO reservation VALUES (?,?,?,?)',('global-'+key,'completed',{'shared1':10,'shared2':20,'candidate':30,'production':40}[key],json.dumps({'job_id':key,'job_reservation_id':'call-'+key})))
    def accepted(self,*,process=None,inspect=None):
        with patch.object(P.R,'process',side_effect=process or FileNotFoundError),patch.object(P,'union_unit_stopped'),\
                patch.object(P.L,'inspect',side_effect=inspect or (lambda cid:{'Id':cid,'State':{'Running':False}})),patch.object(P.L,'verify'):
            return P.source_stopped(self.spec)
    def repin_result(self,value):
        pin=self.save(Path(self.spec['accounting']['stopped_receipt']),value);self.spec['accounting']['stopped_receipt_sha256']=pin['sha256']
    def test_typed_actual_union_admits_all_rows_with_original_SQLite_never_opened(self):
        connect=sqlite3.connect;roots=list(self.orig.values())
        def guarded(path,*args,**kwargs):
            if any(str(path).startswith(root.as_uri()) or str(path).startswith(str(root)) for root in roots):raise AssertionError('original SQLite access forbidden')
            return connect(path,*args,**kwargs)
        with patch.object(P.sqlite3,'connect',side_effect=guarded):result=self.accepted()
        self.assertEqual(result['totals'],self.totals);self.assertEqual(result['mode'],'offline_union')
        self.assertEqual(self.source_before,{role:P.union_inventory(root) for role,root in self.orig.items()})
        self.assertTrue(all('NOT_RC7_RUNTIME' in f['source_role'] for f in result['files'].values()))
    def test_untyped_union_and_fake_STOP_cannot_bypass_explicit_source_mode(self):
        self.spec['accounting'].pop('mode')
        with self.assertRaisesRegex(ValueError,'explicit_source_shutdown'):self.accepted()
        self.spec['accounting']['mode']='offline_union';r=json.loads(Path(self.spec['accounting']['stopped_receipt']).read_text());r['status']='PASS_SOURCE_MEMORY_CANDIDATE_STOPPED';self.repin_result(r)
        with self.assertRaisesRegex(ValueError,'actual_unactivated_offline'):self.accepted()
    def test_missing_operator_qualification_pin_rejects(self):
        self.spec['accounting']['offline_union'].pop('operator')
        with self.assertRaises((KeyError,ValueError)):self.accepted()
    def test_restarted_original_writer_or_container_rejects(self):
        with self.assertRaisesRegex(ValueError,'source_process_must_remain_stopped'):self.accepted(process=lambda pid:{'start_ticks':1 if pid==900001 else 2})
        with self.assertRaisesRegex(ValueError,'source_container_must_remain_stopped'):self.accepted(inspect=lambda cid:{'State':{'Running':True}})
    def test_any_original_file_or_merged_byte_drift_rejects(self):
        path=self.orig['candidate']/'jobs.db';path.write_bytes(path.read_bytes()+b'changed')
        with self.assertRaisesRegex(ValueError,'original_raw_source_changed'):self.accepted()
    def test_all_SQL_tables_checked_even_when_attacker_recomputes_file_SHA(self):
        path=Path(self.spec['accounting']['global'])
        with sqlite3.connect(path) as db:db.execute('INSERT INTO metadata VALUES (?,?)',('unexpected','drift'))
        r=json.loads(Path(self.spec['accounting']['stopped_receipt']).read_text());r['destination']['llm-gate-ledger.sqlite3']['sha256']=P.L.sha(path);self.repin_result(r)
        with self.assertRaisesRegex(ValueError,'all_destination_SQL_tables_required'):self.accepted()
    def test_changed_sealed_origin_SQL_values_reject_even_with_old_summary_hash(self):
        p=self.work/'candidate-sealed/jobs.db.sql-rows.json';r=json.loads(p.read_text());r['tables']['jobs']['rows'][0][1]='FAILED';self.save(p,r)
        with self.assertRaisesRegex(ValueError,'full_SQL_origin_record_required'):self.accepted()
    def test_sidecar_destination_and_source_alias_reject(self):
        Path(self.spec['accounting']['jobs']+'-wal').write_bytes(b'pending')
        with self.assertRaisesRegex(ValueError,'standalone_database_without_sidecars'):self.accepted()
    def test_provenance_copy_preserves_every_flat_file_and_marks_private_inherited_role(self):
        source=self.accepted();production=self.root/'new-production';(production/'accounting').mkdir(parents=True)
        result=P.copy_union_provenance(source,production);self.assertEqual(result['totals'],self.totals)
        for name,item in source['files'].items():self.assertEqual(P.L.sha(production/'accounting/provenance'/name),item['sha256'])
        self.assertEqual(self.source_before,{role:P.union_inventory(root) for role,root in self.orig.items()})
        with self.assertRaises(FileExistsError):P.copy_union_provenance(source,production)
    def test_unit_inventory_cannot_hide_restarted_or_unknown_source(self):
        from subprocess import CompletedProcess
        with patch.object(P.subprocess,'run',return_value=CompletedProcess([],0,'ActiveState=active\nSubState=running\nMainPID=99\n','')):
            with self.assertRaisesRegex(ValueError,'unit_must_remain_stopped'):P.union_unit_stopped('engineering-memory-llm-gate.service')
        with self.assertRaisesRegex(ValueError,'explicit_memory_source_unit'):P.union_unit_stopped('qwen.service')


if __name__=='__main__':unittest.main()
