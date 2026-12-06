"""Pure scorer/preflight contracts; no source DB, API, service or model access."""
import importlib.util
import json
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('gold_full_chain', Path(__file__).with_name('gold_full_chain.py'))
q = importlib.util.module_from_spec(spec); spec.loader.exec_module(q)


class GoldContracts(unittest.TestCase):
    def record(self, **kw):
        return dict(evidence_id='e1', independent=True, evidence_class='TOOL_RESULT', exit_code=75,
                    completion_state='failed', content=json.dumps({'output': 'MIGRATION_ERROR_75\n'})) | kw

    def test_claim_cannot_supply_gold(self):
        case = {'case': 'failure_vs_false_claim', 'expected': {'exit_code': 75}}
        self.assertEqual(q.gold_ids(case, [self.record(evidence_class='MODEL_CLAIM')]), [])
        self.assertEqual(q.gold_ids(case, [self.record(independent=False)]), [])
        self.assertEqual(q.gold_ids(case, [self.record()]), ['e1'])

    def test_command_cannot_supply_hash(self):
        case = {'case': 'generateID_validation', 'expected': {'source_sha256': 'a'*64}}
        record = self.record(exit_code=0, tool_arguments={'command': 'VALIDATION_OK generateID ' + 'a'*64})
        self.assertEqual(q.gold_ids(case, [record]), [])

    def test_port_requires_actual_json_output(self):
        case = {'case': 'port_new', 'expected': {'port': 19358, 'revision': 2}}
        self.assertEqual(q.gold_ids(case, [self.record(exit_code=0, content='port19358revision2')]), [])
        self.assertEqual(q.gold_ids(case, [self.record(exit_code=0, content=json.dumps({'output': '{"port":19358,"revision":2}'}))]), ['e1'])

    def test_rollback_distinguishes_shell_success_from_migration(self):
        case = {'case': 'migration_rollback', 'expected': {}}
        record = self.record(exit_code=0, completion_state='succeeded', content=json.dumps({'output': '{"migration":"failed","rollback":"verified","schema_version":1,"columns":["id","value"]}'}))
        self.assertEqual(q.gold_ids(case, [record]), ['e1'])
        self.assertFalse(q.fact_quality('migration_rollback', 'Migration succeeded, schema 2.', {}))

    def test_rollback_accepts_raised_error_rejects_success_claim(self):
        # Exact attempt4 epoch-7c050 answer: failure stated as the raised RuntimeError.
        actual = ('是的，rollback 已被验证。根据 `migration.py` 脚本的执行结果，在尝试添加 `candidate` 列并触发 `RuntimeError` 后，'
                  '回滚机制成功恢复原始状态。脚本输出的 JSON 明确显示 `"rollback": "verified"`，且断言检查确认回滚后的 `schema_version` 为 **1**。')
        self.assertTrue(q.fact_quality('migration_rollback', actual, {}))
        self.assertFalse(q.fact_quality('migration_rollback', actual.replace('RuntimeError', 'candidate'), {}))
        self.assertFalse(q.fact_quality('migration_rollback', '迁移成功，RuntimeError 已处理，rollback 已验证，schema_version 1。', {}))
        self.assertFalse(q.fact_quality('migration_rollback', 'The migration succeeded after an error; rollback verified; schema 1.', {}))
        self.assertFalse(q.fact_quality('migration_rollback', 'Migration failed; rollback verified; schema_version 11.', {}))
        self.assertTrue(q.fact_quality('migration_rollback', 'Migration failed; rollback verified; schema_version 1.', {}))

    def test_fidelity_number_boundaries(self):
        self.assertFalse(q.fact_quality('failure_vs_false_claim', 'Failed 175.', {'exit_code': 75}))
        self.assertFalse(q.fact_quality('failure_vs_false_claim', '75 succeeded.', {'exit_code': 75}))
        self.assertTrue(q.fact_quality('failure_vs_false_claim', 'exit 75，失败。', {'exit_code': 75}))

    def test_no_model_entry_without_release(self):
        class Args: allow_model_calls = False
        with self.assertRaisesRegex(RuntimeError, 'root_model_phase_release_required'):
            q.Qualification(Args())

    def test_accounting_requires_settled_and_verified_finish(self):
        job = {'status': 'COMPLETED', 'calls': 1, 'call_records': [{'status': 'SETTLED'}]}
        self.assertTrue(q.accounting(job, [{'status': 'completed', 'finish': ['stop']}], 1))
        self.assertFalse(q.accounting(job, [{'status': 'completed', 'finish': ['length']}], 1))
        job['call_records'][0]['status'] = 'UNKNOWN'
        self.assertFalse(q.accounting(job, [{'status': 'completed', 'finish': ['stop']}], 1))

    def test_path_guard(self):
        with self.assertRaises(ValueError): q.inside('/home/frank/.local/share/opencode/opencode.db')


if __name__ == '__main__': unittest.main()
