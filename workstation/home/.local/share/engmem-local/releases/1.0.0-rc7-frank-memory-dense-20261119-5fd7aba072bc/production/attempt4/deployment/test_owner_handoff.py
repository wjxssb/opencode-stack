import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import sys
import shutil

BASE=Path(__file__).resolve().parent
sys.path.insert(0,str(BASE))
import prepare_owner_handoff as PREPARE


class ManagedHandoffGuards(unittest.TestCase):
    def test_complete_ordinary_pty_native_http_and_pinned_sdk_guards(self):
        result=subprocess.run(['node','--test',str(BASE/'supervisor-qualification/owner-ordinary-pty.test.mjs')],capture_output=True,text=True,timeout=45)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def node(self,source,*arguments):
        result=subprocess.run(['node','--input-type=module','-e',source,*map(str,arguments)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=5)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_pid_reuse_and_registration_generation_not_accepted(self):
        self.node("""import assert from 'node:assert/strict';
import {sameProcess,registrationMatches} from './production/attempt4/deployment/owner_handoff.mjs';
const a={pid:12,start_ticks:345,exe_sha256:'a'};
assert(sameProcess(a,{...a}));assert(!sameProcess(a,{...a,start_ticks:346}));assert(!sameProcess(a,{...a,exe_sha256:'b'}));
const r={id:'x',pid:12,url:'http://127.0.0.1:1',version:'2'};
assert(registrationMatches(r,{...r}));assert(!registrationMatches(r,{...r,id:'new'}));
""")

    def test_actual_active_session_record_shape_cannot_be_mistaken_for_empty_array(self):
        self.node("""import assert from 'node:assert/strict';import {activeCount} from './production/attempt4/deployment/owner_handoff.mjs';
assert.equal(activeCount({}),0);assert.equal(activeCount([]),0);assert.equal(activeCount({ses_busy:{status:'running'}}),1);assert.equal(activeCount(['ses_busy']),1);
assert.throws(()=>activeCount(null));assert.throws(()=>activeCount('unknown'));
""")

    def test_sdk_shutdown_fallback_other_origins_and_mutating_info_denied(self):
        self.node("""import assert from 'node:assert/strict';
import {guardSdkRequest} from './production/attempt4/deployment/owner_handoff.mjs';
const origin='http://127.0.0.1:49374';
guardSdkRequest(origin,origin+'/api/info',{method:'GET'});
guardSdkRequest(origin,origin+'/api/experimental/persistent-pty/handoff',{method:'POST'});
assert.throws(()=>guardSdkRequest(origin,origin+'/api/experimental/persistent-pty/shutdown',{method:'POST'}));
assert.throws(()=>guardSdkRequest(origin,origin+'/api/info',{method:'POST'}));
assert.throws(()=>guardSdkRequest(origin,'http://127.0.0.1:18083/api/info',{method:'GET'}));
""")

    def test_complete_sdk_inventory_rejects_extra_file_symlink_and_byte_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);dist=root/'dist';dist.mkdir();(dist/'service.js').write_text('export const x=1;');(root/'package.json').write_text('{"type":"module"}')
            self.node("""import assert from 'node:assert/strict';import fs from 'node:fs';import path from 'node:path';
import {verifySdk,sha} from './production/attempt4/deployment/owner_handoff.mjs';
const root=process.argv[1],file=root+'/service.js',pkg=path.dirname(root)+'/package.json';
const pin={root,files:{'service.js':sha(fs.readFileSync(file))},package_json:pkg,package_json_sha256:sha(fs.readFileSync(pkg))};
verifySdk(pin);fs.writeFileSync(root+'/unexpected.js','x');assert.throws(()=>verifySdk(pin));fs.unlinkSync(root+'/unexpected.js');
fs.symlinkSync(file,root+'/alias.js');assert.throws(()=>verifySdk(pin));fs.unlinkSync(root+'/alias.js');
fs.writeFileSync(file,'tampered');assert.throws(()=>verifySdk(pin));
""",dist)

    def test_immutable_rc7_modes_and_artifact_test_binding_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.node("""import assert from 'node:assert/strict';import fs from 'node:fs';
import {verifyRelease,sha} from './production/attempt4/deployment/owner_handoff.mjs';
const root=process.argv[1];fs.mkdirSync(root+'/release');fs.writeFileSync(root+'/release/owner','qualified');
const h=sha(fs.readFileSync(root+'/release/owner'));
fs.writeFileSync(root+'/release/MANIFEST.json',JSON.stringify({version:'1.0.0-rc7-test',files:{owner:h},directories:[],executables:['owner']}));
const m=sha(fs.readFileSync(root+'/release/MANIFEST.json'));fs.writeFileSync(root+'/tests.json',JSON.stringify({status:'PASS',tested_from_artifact:true,artifact_manifest_sha256:m}));
fs.chmodSync(root+'/release/owner',0o555);fs.chmodSync(root+'/release/MANIFEST.json',0o444);fs.chmodSync(root+'/release',0o555);
const plan={release:root+'/release',artifact_manifest_sha256:m,artifact_tests:root+'/tests.json',artifact_tests_sha256:sha(fs.readFileSync(root+'/tests.json')),candidate_packaged_binary:root+'/release/owner',installed_binary:root+'/release/owner',candidate_sha256:h};
verifyRelease(plan);fs.chmodSync(root+'/release/owner',0o755);assert.throws(()=>verifyRelease(plan));fs.chmodSync(root+'/release/owner',0o555);
fs.writeFileSync(root+'/tests.json',JSON.stringify({status:'PASS',tested_from_artifact:false,artifact_manifest_sha256:m}));plan.artifact_tests_sha256=sha(fs.readFileSync(root+'/tests.json'));assert.throws(()=>verifyRelease(plan));
fs.chmodSync(root+'/release',0o755);
""",tmp)

    def test_stale_plan_rejects_before_any_native_api_or_sdk_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'plan.json';p.write_text(json.dumps({'schema':'engineering-memory-owner-handoff-plan/1','created_unix':0,'expires_after_seconds':120}));p.chmod(0o600)
            self.node("""import assert from 'node:assert/strict';import fs from 'node:fs';
import {run,sha} from './production/attempt4/deployment/owner_handoff.mjs';
globalThis.fetch=()=>{throw Error('must_not_call_network');};const p=process.argv[1];
await assert.rejects(run(p,sha(fs.readFileSync(p)),p+'.receipt',false),/fresh_plan_required/);assert(!fs.existsSync(p+'.receipt'));
""",p)

    def test_runtime_switch_is_atomic_generation_fenced_and_preserves_old_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.node("""import assert from 'node:assert/strict';import fs from 'node:fs';
import {atomicRuntimeSwitch} from './production/attempt4/deployment/owner_handoff.mjs';
const root=process.argv[1];fs.mkdirSync(root+'/old');fs.mkdirSync(root+'/new');fs.writeFileSync(root+'/old/receipt','retained');fs.symlinkSync(root+'/old',root+'/current');
const spec={link:root+'/current',old_target:root+'/old',new_target:root+'/new'};
atomicRuntimeSwitch(spec);assert.equal(fs.realpathSync(root+'/current'),root+'/new');assert.equal(fs.readFileSync(root+'/old/receipt','utf8'),'retained');
assert.throws(()=>atomicRuntimeSwitch(spec));assert.equal(fs.realpathSync(root+'/current'),root+'/new');
""",tmp)

    def test_only_pinned_disabled_memory_entry_can_change_main_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);old=root/'old.jsonc';new=root/'new.jsonc'
            original={'providers':{'remote':{'model':'glm'}},'permissions':[{'effect':'allow'}],
                      'plugins':[{'package':'trace','options':{'captureWriter':True}}],'model':{'providerID':'remote','model':'glm'}}
            entry={'package':'/qualified/plugin','options':{'autoRecall':False,'bridgeURL':'http://127.0.0.1:18891'}}
            old.write_text('// preserved config\n'+json.dumps(original));new.write_text(json.dumps({**original,'plugins':original['plugins']+[entry]}))
            self.assertEqual(PREPARE.memory_config_transition(old,new,entry['package']),entry)
            for field,value in [('providers',{'other':{}}),('permissions',[]),('model',{'providerID':'qwen','model':'local'})]:
                altered={**original,field:value,'plugins':original['plugins']+[entry]};new.write_text(json.dumps(altered))
                with self.assertRaisesRegex(ValueError,'only_qualified'):PREPARE.memory_config_transition(old,new,entry['package'])
            for change in ({'autoRecall':True},{'autoRecall':False,'trustedEpochID':'invented'}):
                new.write_text(json.dumps({**original,'plugins':original['plugins']+[{**entry,'options':change}]}))
                with self.assertRaisesRegex(ValueError,'pre_t0'):PREPARE.memory_config_transition(old,new,entry['package'])
            with self.assertRaisesRegex(ValueError,'duplicate'):PREPARE.jsonc('{"model":1,"model":2}')
            self.assertEqual(PREPARE.jsonc('{"url":"http://server/*literal*/",/*comment*/"n":1,}'),{'url':'http://server/*literal*/','n':1})
            self.assertEqual(PREPARE.jsonc('{"n":1, /* trailing comment */\n}'),{'n':1})

    def test_source_normalization_preserves_every_other_plugin_option_and_routing_field(self):
        self.node("""import assert from 'node:assert/strict';import {normalizedRouting} from './production/attempt4/deployment/owner_handoff.mjs';
const memory={package:'/qualified/plugin',options:{autoRecall:false}};
const source=[{type:'document',path:'/config',info:{providers:{glm:{}},permissions:['allow'],plugins:[{package:'trace',options:{writer:true}}]}}];
const added=structuredClone(source);added[0].info.plugins.push(structuredClone(memory));
assert.deepEqual(normalizedRouting(added,memory),{sources:source,found:1});
added[0].info.plugins.at(-1).options.autoRecall=true;assert.throws(()=>normalizedRouting(added,memory));
added[0].info.plugins.at(-1).options.autoRecall=false;added[0].info.plugins.push(memory);assert.throws(()=>normalizedRouting(added,memory));
assert.throws(()=>normalizedRouting({data:source},memory));
""")

    def test_supervisor_exception_changes_only_exact_package_with_all_options_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);old=root/'old.json';new=root/'new.json'
            original={'providers':{'glm':{}},'plugins':[{'package':'/old/supervisor','options':{'contextDelivery':'runtime-context-v1'}},{'package':'trace'}]}
            memory={'package':'/qualified/memory','options':{'autoRecall':False}}
            replacement={**original['plugins'][0],'package':'/qualified/supervisor'}
            old.write_text(json.dumps(original));new.write_text(json.dumps({**original,'plugins':[replacement,original['plugins'][1],memory]}))
            exception={'old_package':'/old/supervisor','new_package':'/qualified/supervisor'}
            PREPARE.memory_config_transition(old,new,memory['package'],exception)
            self.assertEqual(exception['old_entry'],original['plugins'][0]);self.assertEqual(exception['new_entry'],replacement)
            sources=[{'type':'document','path':'/config','info':{**original,'plugins':[replacement,original['plugins'][1],memory]}}]
            expected=[{'type':'document','path':'/config','info':original}]
            self.assertEqual(PREPARE.normalized_routing(sources,memory,exception),expected)
            replacement['options']={'contextDelivery':'changed'}
            new.write_text(json.dumps({**original,'plugins':[replacement,original['plugins'][1],memory]}))
            with self.assertRaisesRegex(ValueError,'supervisor_package'):PREPARE.memory_config_transition(old,new,memory['package'],exception)
        self.node("""import assert from 'node:assert/strict';import {normalizedRouting} from './production/attempt4/deployment/owner_handoff.mjs';
const old={package:'/old/supervisor',options:{contextDelivery:'native'}},next={...old,package:'/new/supervisor'};
const exception={old_package:old.package,new_package:next.package,old_entry:old,new_entry:next};
const source=[{type:'document',info:{plugins:[next,{package:'trace'}],model:{providerID:'glm',model:'flash'}}}];
const normalized=normalizedRouting(source,null,exception);assert.equal(normalized.supervisor_found,1);assert.deepEqual(normalized.sources[0].info.plugins[0],old);
source[0].info.plugins[0]={...next,options:{contextDelivery:'changed'}};assert.throws(()=>normalizedRouting(source,null,exception));
""")

    def test_supervisor_source_allowlist_and_copied_dependency_tree_cannot_expand(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);old=root/'old';release=root/'release';new=release/'supervisor'
            for p in (old,new):(p/'src').mkdir(parents=True);(p/'node_modules/pkg').mkdir(parents=True);(p/'node_modules/.bin').mkdir()
            for name,value in {'server.js':'same server','package.json':'same package','src/native-shell-supervisor.js':'same native execution'}.items():
                (old/name).write_text(value);(new/name).write_text(value)
            (old/'src/host-contract.js').write_text('old discovery');(new/'src/host-contract.js').write_text('qualified discovery');(new/'src/host-discovery.js').write_text('qualified helper')
            for p in (old,new):(p/'node_modules/pkg/tool.js').write_text('unchanged dependency')
            (old/'node_modules/.bin/tool').symlink_to('../pkg/tool.js');(new/'node_modules/.bin/tool').write_text('unchanged dependency')
            source=PREPARE.source_inventory(new);deps=PREPARE.dependency_inventory(new/'node_modules')
            metadata={'source_files':source,'dependency_files':deps,'source_inventory_sha256':PREPARE.digest(source),'dependency_inventory_sha256':PREPARE.digest(deps)}
            (new/'release-manifest.json').write_text(json.dumps(metadata))
            manifest={'files':{str(p.relative_to(release)):PREPARE.R.sha(p) for p in release.rglob('*') if p.is_file()}}
            ready={'non_memory_plugins':[{'id':'opencode-supervisor-task-003b','path':str(old/'server.js'),'status':'failed','source_type':'local','sha256':PREPARE.R.sha(old/'server.js')}]}
            result=PREPARE.supervisor_transition(ready,new,release,manifest)
            self.assertEqual(result['source_files'],source);self.assertEqual(result['dependency_files'],deps)
            (new/'src/native-shell-supervisor.js').write_text('changed executor')
            with self.assertRaisesRegex(ValueError,'only_qualified'):PREPARE.supervisor_transition(ready,new,release,manifest)
            (new/'src/native-shell-supervisor.js').write_text('same native execution');(new/'node_modules/pkg/tool.js').write_text('changed dependency')
            with self.assertRaisesRegex(ValueError,'unchanged_supervisor_dependencies'):PREPARE.supervisor_transition(ready,new,release,manifest)
            (new/'node_modules/pkg/tool.js').write_text('unchanged dependency');(new/'src/extra.js').write_text('new authority')
            with self.assertRaisesRegex(ValueError,'only_qualified'):PREPARE.supervisor_transition(ready,new,release,manifest)

    def test_actual_supervisor_receipt_binds_exact_compiled_owner_channel_source_and_dependencies(self):
        # Actual v2 receipt shape, intentionally fictional identities. The real
        # compiled qualification is a separately packaged root-owned receipt.
        checks=['only_qualified_supervisor_loaded_ACTIVE','managed_latest_service_json_exact_PID_config_auth',
                'candidate_DB_global_plugin_and_provider_isolation','real_native_supervised_background_start_own_endpoint_PID_discovery',
                'actual_waiter_timeout_does_not_terminate_command','actual_second_wait_terminal_exit0_and_incremental_output',
                'native_tool_receipts_completed','production_main_exact_identity_and_registration_preserved']
        value={'status':'PASS_ACTUAL_ISOLATED_COMPILED_SUPERVISOR_LIFECYCLE','checks':dict.fromkeys(checks,'PASS'),
               'models_called':0,'production_mutations':False,'candidate_stopped':True,'compiled_channel':'latest',
               'registration_path':'/isolated/opencode/service.json','source_inventory_sha256':'s'*64,'dependency_inventory_sha256':'d'*64,
               'supervisor_manifest_sha256':'m'*64,'supervisor_package':'/isolated/supervisor','copied_binary':{'sha256':'a'*64},
               'actual_loaded_supervisor':{'id':'opencode-supervisor-task-003b','status':'active','path':'/isolated/supervisor/server.js','sha256':'b'*64},
               'candidate_identities':[{'pid':123,'exe_sha256':'a'*64,'api':{'pid':123,'build':{'sha256':'a'*64}}}]}
        with tempfile.TemporaryDirectory() as tmp:
            release=Path(tmp);receipt=release/'qualified.json';receipt.write_text(json.dumps(value))
            manifest={'files':{'qualified.json':PREPARE.R.sha(receipt)}}
            supervisor={'id':value['actual_loaded_supervisor']['id'],'source_manifest_sha256':value['supervisor_manifest_sha256'],
                        'source_inventory_sha256':value['source_inventory_sha256'],'dependency_inventory_sha256':value['dependency_inventory_sha256'],
                        'new_server_sha256':value['actual_loaded_supervisor']['sha256']}
            ready={'owner_candidate_sha256':value['copied_binary']['sha256']}
            PREPARE.qualified_supervisor(receipt,supervisor,ready,release,manifest)
            self.assertEqual(supervisor['qualification_receipt_sha256'],PREPARE.R.sha(receipt))
            for field,change in [('compiled_channel','local'),('source_inventory_sha256','different'),('dependency_inventory_sha256','different'),('models_called',1),('candidate_stopped',False)]:
                altered={**value,field:change};receipt.write_text(json.dumps(altered));manifest['files']['qualified.json']=PREPARE.R.sha(receipt)
                with self.subTest(field=field),self.assertRaises(ValueError):PREPARE.qualified_supervisor(receipt,supervisor,ready,release,manifest)
            receipt.write_text(json.dumps(value));manifest['files']['qualified.json']=PREPARE.R.sha(receipt)
            with self.assertRaisesRegex(ValueError,'compiled_owner'):PREPARE.qualified_supervisor(receipt,supervisor,{'owner_candidate_sha256':'stale-native'},release,manifest)


if __name__=='__main__':unittest.main()
