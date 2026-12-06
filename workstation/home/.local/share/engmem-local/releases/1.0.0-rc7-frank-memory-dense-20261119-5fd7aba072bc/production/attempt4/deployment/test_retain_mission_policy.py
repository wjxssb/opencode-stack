import ast
import json
from pathlib import Path
import re
import unittest

BASE=Path(__file__).resolve().parent
ATTEMPT=BASE.parent
# Source tree keeps the templates here; a packaged artifact ships the same bytes under config/.
TEMPLATES=BASE/'templates' if (BASE/'templates').is_dir() else BASE.parents[2]/'config'
KEY='HINDSIGHT_API_RETAIN_MISSION'


def policy_env():
    # Same single-line parsing as prepare_production.api_environment.
    env={}
    for line in (TEMPLATES/'hindsight-api-policy.env').read_text().splitlines():
        if not line or line.startswith('#'):continue
        k,v=line.split('=',1);env[k]=v
    return env


def prepare_model_env():
    tree=ast.parse((ATTEMPT/'hindsight/prepare_model.py').read_text())
    for node in ast.walk(tree):
        if isinstance(node,ast.Dict) and any(isinstance(k,ast.Constant) and k.value==KEY for k in node.keys):
            return {k.value:v.value for k,v in zip(node.keys,node.values) if isinstance(k,ast.Constant) and isinstance(v,ast.Constant)}
    raise AssertionError('prepare_model_env_without_retain_mission')


class RetainMissionPolicyTests(unittest.TestCase):
    def test_every_hindsight_environment_declares_the_same_mission(self):
        compose=json.loads((TEMPLATES/'hindsight-compose.template.json').read_text())['services']['api']['environment']
        missions={policy_env().get(KEY),compose.get(KEY),prepare_model_env().get(KEY)}
        self.assertEqual(len(missions),1)
        self.assertTrue(next(iter(missions)))

    def test_mission_is_single_line_and_demands_exact_full_length_identifiers(self):
        mission=policy_env()[KEY]
        self.assertNotIn('\r',mission);self.assertNotIn('\n',mission)
        for phrase in ['character-for-character','full length','never shortened, truncated or paraphrased','hash','Cover the whole text']:
            self.assertIn(phrase,mission)
        # Redaction stays authoritative over verbatim retention.
        self.assertRegex(mission,re.escape('[REDACTED:...] stays redacted'))


if __name__=='__main__':
    unittest.main()
