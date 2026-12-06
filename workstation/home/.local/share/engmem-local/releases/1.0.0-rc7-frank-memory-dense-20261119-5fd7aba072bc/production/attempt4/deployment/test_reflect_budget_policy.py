import ast
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

BASE=Path(__file__).resolve().parent
ATTEMPT=BASE.parent
# Source tree keeps the templates here; a packaged artifact ships the same bytes under config/.
TEMPLATES=BASE/'templates' if (BASE/'templates').is_dir() else BASE.parents[2]/'config'
sys.path.insert(0,str(BASE))
SPEC=importlib.util.spec_from_file_location('reflect_budget_production',BASE/'prepare_production.py')
P=importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(P)
KEYS=('ENGMEM_REFLECT_TOKENIZER_DIR','ENGMEM_REFLECT_TOKENIZER_SHA256','ENGMEM_REFLECT_METADATA_KEYS','HINDSIGHT_API_REFLECT_MAX_CONTEXT_TOKENS')
MOUNT='{{RELEASE}}/tokenizers/qwen-native:/engmem/qwen-native:ro'


def policy_env():
    return dict(l.split('=',1) for l in (TEMPLATES/'hindsight-api-policy.env').read_text().splitlines() if l and not l.startswith('#'))


def prepare_model_env():
    tree=ast.parse((ATTEMPT/'hindsight/prepare_model.py').read_text())
    for node in ast.walk(tree):
        if isinstance(node,ast.Dict) and any(isinstance(k,ast.Constant) and k.value==KEYS[0] for k in node.keys):
            return {k.value:v.value for k,v in zip(node.keys,node.values) if isinstance(k,ast.Constant) and isinstance(v,ast.Constant)}
    raise AssertionError('prepare_model_without_reflect_policy')


class ReflectBudgetPolicyTests(unittest.TestCase):
    def test_every_hindsight_environment_declares_the_same_reflect_policy(self):
        compose=json.loads((TEMPLATES/'hindsight-compose.template.json').read_text())['services']['api']
        sources=[policy_env(),compose['environment'],prepare_model_env()]
        for key in KEYS:
            self.assertEqual(len({s.get(key) for s in sources}),1,key)
            self.assertTrue(sources[0][key],key)
        self.assertIn(MOUNT,compose['volumes'])
        self.assertIn("'"+MOUNT+"'",(BASE/'prepare_templates.py').read_text())
        self.assertIn("':/engmem/qwen-native:ro'",(ATTEMPT/'hindsight/prepare_model.py').read_text())

    def test_budget_is_the_derived_gate_bound(self):
        receipt=json.loads((ATTEMPT/'hindsight/reflect-context-budget.json').read_text())
        env=policy_env()
        self.assertEqual(int(env['HINDSIGHT_API_REFLECT_MAX_CONTEXT_TOKENS']),receipt['reflect_max_context_tokens'])
        self.assertEqual(receipt['reflect_max_context_tokens']+receipt['extra_tokens'],receipt['gate_max_prompt_tokens'])
        self.assertEqual(receipt['max_iterations'],int(env['HINDSIGHT_API_REFLECT_MAX_ITERATIONS']))
        self.assertEqual(receipt['script_sha256'],hashlib.sha256((ATTEMPT/'hindsight/derive_reflect_context_budget.py').read_bytes()).hexdigest())
        pins=json.loads(env['ENGMEM_REFLECT_TOKENIZER_SHA256'])
        files={name.split('qwen-native/',1)[1]:digest for name,digest in receipt['tokenizer_files'].items()}
        self.assertEqual({k:files[k] for k in pins},pins)

    def test_production_mounts_only_the_pinned_packaged_tokenizer(self):
        with tempfile.TemporaryDirectory() as tmp:
            release=Path(tmp).resolve();manifest={'files':{}};pins={}
            for name in ('Strata/tools/strata_tokenizer.py','tokenizer/vocab.json','tokenizer/merges.txt','tokenizer/token_type.json'):
                p=release/'tokenizers/qwen-native'/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(name)
                pins[name]=manifest['files']['tokenizers/qwen-native/'+name]=P.L.sha(p)
            env={'ENGMEM_REFLECT_TOKENIZER_DIR':'/engmem/qwen-native','ENGMEM_REFLECT_TOKENIZER_SHA256':json.dumps(pins)}
            self.assertEqual(P.reflect_tokenizer_root(env,release,manifest),release/'tokenizers/qwen-native')
            with self.assertRaisesRegex(ValueError,'mount_required'):
                P.reflect_tokenizer_root({**env,'ENGMEM_REFLECT_TOKENIZER_DIR':'/elsewhere'},release,manifest)
            with self.assertRaisesRegex(ValueError,'pins_required'):
                P.reflect_tokenizer_root({**env,'ENGMEM_REFLECT_TOKENIZER_SHA256':'{}'},release,manifest)
            wrong=dict(pins);wrong['tokenizer/vocab.json']='0'*64
            with self.assertRaisesRegex(ValueError,'artifact_binding'):
                P.reflect_tokenizer_root({**env,'ENGMEM_REFLECT_TOKENIZER_SHA256':json.dumps(wrong)},release,manifest)


if __name__=='__main__':
    unittest.main()
