"""Packaged CPU counters retain their own independently pinned environments."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE=Path(__file__).resolve().parent
sys.path.insert(0,str(BASE))
import prepare_production as P


class CounterEnvironmentContracts(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.release=self.root/'rc7';self.release.mkdir()
        self.manifest={'files':{}}
        def packaged(relative,raw):
            path=self.release/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
            self.manifest['files'][relative]=P.L.sha(path);return path
        self.frontend=packaged('tokenizers/qwen-native/Strata/serve/frontend.py',b'qualified CPU frontend')
        self.tokenizer=packaged('tokenizers/qwen-native/tokenizer/vocab.json',b'qualified tokenizer bytes')
        frame=packaged('tokenizers/frame/actual.json',b'qualified offline frame tokenizer')
        self.memory,self.memory_runtime=self.environment('memory',('tokenizers','jedi','parso'))
        self.counter,self.counter_runtime=self.environment('counter',('jinja2','MarkupSafe','regex'))
        self.inventory={'kind':'ACTUAL_CPU_RUNTIME_DEPENDENCY_IDENTITY','runtimes':[self.memory_runtime,self.counter_runtime]}
        self.inventory_path=packaged('dependencies/python-runtime-inventory.json',json.dumps(self.inventory).encode())
        self.source_config=self.root/'actual-opencode.jsonc'
        self.source_config.write_text('''{
          // Actual native configuration contains comments and trailing commas.
          "note": "https://example.test/ // this stays a quoted string",
          "tokenizer": { "families": {
            "actual": { "path": "/old/native.json", "sha256": "old",
              "models": ["zai-coding-plan/glm-5.3-flash"], },
          }, },
        }''')
        self.source={'opencode':{'tokenizer_config':str(self.source_config)}}
        self.spec={'backend_tokenizer':{'identity':'qualified-counter','python':str(self.counter),
            'source_root':str(self.frontend.parents[1]),'tokenizer_dir':str(self.tokenizer.parent),
            'files':{str(self.frontend):P.L.sha(self.frontend),str(self.tokenizer):P.L.sha(self.tokenizer)}},
            'frame_tokenizer':{'tokenizer':{'families':{'actual':{'path':str(frame),'sha256':P.L.sha(frame),
                'models':['zai-coding-plan/glm-5.3-flash']}}}},
            'python':{'path':str(self.memory),'sha256':P.L.sha(self.memory),
                'inventory':str(self.inventory_path),'inventory_sha256':P.L.sha(self.inventory_path)}}

    def environment(self,name,packages):
        root=self.root/name;site=root/'lib/python3.12/site-packages';site.mkdir(parents=True)
        python=root/'bin/python';python.parent.mkdir();python.symlink_to(Path(sys.executable).resolve())
        control=root/'pyvenv.cfg';control.write_text('qualified '+name+' environment\n')
        declarations={}
        for package in packages:
            relative=package.lower()+'/__init__.py';file=site/relative;file.parent.mkdir();file.write_text('qualified '+package+'\n')
            files={relative:P.L.sha(file)}
            declarations[package]={'version':'fixture-1','location':str(site),'files':files,'file_count':len(files),
                'files_sha256':hashlib.sha256(json.dumps(files,sort_keys=True).encode()).hexdigest()}
        return python,{'executable':str(python),'real_executable':str(python.resolve()),'executable_sha256':P.L.sha(python),
            'site_package_roots':[str(site)],'venv_files':{str(control):P.L.sha(control)},'packages':declarations}

    def validate(self):P.validate_counter(self.spec,self.release,self.manifest,self.source)

    def test_real_commented_config_accepts_distinct_venvs_without_importing_dependencies_or_spawning(self):
        self.assertNotEqual(self.memory,self.counter)
        self.assertEqual(P.L.sha(self.memory),P.L.sha(self.counter))
        with patch.object(P.subprocess,'run') as run,patch.object(P.subprocess,'check_output') as output:
            self.validate();run.assert_not_called();output.assert_not_called()

    def test_each_environment_changed_dependency_is_independently_rejected(self):
        for runtime in (self.memory_runtime,self.counter_runtime):
            package=next(iter(runtime['packages'].values()));relative=next(iter(package['files']))
            file=Path(package['location'])/relative;old=file.read_bytes();file.write_bytes(old+b'changed')
            with self.subTest(executable=runtime['executable']),self.assertRaisesRegex(ValueError,'dependency_changed'):self.validate()
            file.write_bytes(old)

    def test_identical_binary_cannot_substitute_the_memory_environment_for_native_counter(self):
        self.spec['backend_tokenizer']['python']=str(self.memory)
        with self.assertRaisesRegex(ValueError,'required_dependencies_missing'):self.validate()

    def test_missing_duplicate_venv_roots_and_changed_environment_controls_fail_closed(self):
        for mutation in ('missing-roots','missing-control','duplicate-executable','foreign-root'):
            inventory=copy.deepcopy(self.inventory)
            if mutation=='missing-roots':inventory['runtimes'][0].pop('site_package_roots')
            elif mutation=='missing-control':inventory['runtimes'][0]['venv_files']={}
            elif mutation=='duplicate-executable':inventory['runtimes'].append(copy.deepcopy(inventory['runtimes'][0]))
            else:inventory['runtimes'][0]['site_package_roots']=self.counter_runtime['site_package_roots']
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):
                P.runtime_environment(inventory,self.memory,('tokenizers','jedi','parso'),P.L.sha(self.memory))
        control=next(iter(self.counter_runtime['venv_files']));Path(control).write_text('different environment\n')
        with self.assertRaisesRegex(ValueError,'environment_control_changed'):self.validate()

    def test_unexpected_python_startup_control_cannot_bypass_the_declared_environment(self):
        startup=Path(self.memory_runtime['site_package_roots'][0])/'unexpected.pth';startup.write_text('import unqualified_module\n')
        with self.assertRaisesRegex(ValueError,'control_inventory_changed'):self.validate()

    def test_dependency_traversal_or_inventory_omission_is_not_a_complete_runtime(self):
        for mutation in ('traversal','empty-required-package','bad-count','bad-digest'):
            inventory=copy.deepcopy(self.inventory);package=inventory['runtimes'][0]['packages']['tokenizers']
            if mutation=='traversal':
                package['files']={'../outside.py':'a'*64}
                package['files_sha256']=hashlib.sha256(json.dumps(package['files'],sort_keys=True).encode()).hexdigest()
            elif mutation=='empty-required-package':package['files']={}
            elif mutation=='bad-count':package['file_count']+=1
            else:package['files_sha256']='0'*64
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):
                P.runtime_environment(inventory,self.memory,('tokenizers','jedi','parso'),P.L.sha(self.memory))

    def test_main_jsonc_duplicate_keys_and_changed_model_family_binding_are_rejected(self):
        original=self.source_config.read_text();self.source_config.write_text('{"tokenizer":{},"tokenizer":{}}')
        with self.assertRaisesRegex(ValueError,'duplicate_config_key'):self.validate()
        self.source_config.write_text(original)
        self.spec['frame_tokenizer']['tokenizer']['families']['actual']['models']=['local-qwen-auto/flash']
        with self.assertRaisesRegex(ValueError,'family_mapping'):self.validate()


if __name__=='__main__':unittest.main()
