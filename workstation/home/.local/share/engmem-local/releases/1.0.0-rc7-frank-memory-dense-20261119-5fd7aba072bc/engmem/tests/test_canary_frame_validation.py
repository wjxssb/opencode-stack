"""Canary contracts using synthetic native rows and the real pinned CPU counter.

No owner, provider, model or production API is invoked by these tests.
"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from engmem import config as C
from engmem.scope import resolve
from engmem.tokens import TokenCounter


PATH = Path(__file__).resolve().parents[2] / 'production/attempt4/deployment/production_canary.py'
SPEC = importlib.util.spec_from_file_location('canary_frame_contract', PATH)
canary = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(canary)


def encoded(frame):
    return json.dumps(frame, ensure_ascii=False, separators=(',', ':'))


class CodeWithdrawal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.directory = self.tmp.name
        cfg = C.load(Path(self.directory) / 'absent-config.json')
        self.counter = TokenCounter(cfg['opencode']['tokenizer_config'])
        self.scope = resolve('component-account', self.directory, git=False).as_dict()
        self.epoch = {'epoch_id': 'component-epoch', 'privacy_policy': 'engmem-privacy/2'}
        self.frame = {'type': 'ENGINEERING_MEMORY', 'version': 1, 'status': 'unavailable',
            'scope': self.scope, 'binding': {'session_id': 'ses_component', 'directory': self.directory,
                'trust_epoch_id': self.epoch['epoch_id'], 'privacy_policy': self.epoch['privacy_policy'],
                'admission_state': 'CURRENT', 'owner_revision': 'b' * 64},
            **{k: [] for k in ('current_facts', 'relevant_history', 'verified_procedures',
                               'current_code_context', 'documentation')},
            'sources': [], 'warnings': ['code_unavailable:deadline'],
            'budget': {'tokenizer': self.counter.default_family, 'cap_tokens': 1800,
                       'used_tokens': 0, 'frame_tokens': 0}}
        for _ in range(8):
            count = self.counter.count(encoded(self.frame), self.counter.default_family)
            if count == self.frame['budget']['frame_tokens']: break
            self.frame['budget']['frame_tokens'] = count
        self.assertEqual(count, self.counter.count(encoded(self.frame), self.counter.default_family))

    def validate(self, frame=None):
        return canary.validate_code_withdrawal(frame or self.frame, 'ses_component', self.directory,
                                               self.scope, self.epoch, self.counter)

    def test_exact_cpu_count_empty_binding_is_fail_open_without_code_truth(self):
        proof = self.validate()
        self.assertEqual(proof['status'], 'BOUNDED_FAIL_OPEN_CODE_DEADLINE')
        self.assertEqual(proof['code_truth'], 'NOT_PROVEN')
        self.assertEqual(proof['source_ids'], [])
        self.assertEqual(proof['native_current_code_items'], 0)

    def test_empty_budget_withdrawal_has_distinct_reason_and_no_code_truth(self):
        frame=copy.deepcopy(self.frame);frame['status']='empty';frame['warnings']=['code_unavailable:budget']
        frame['budget']['dropped_items']=1
        for _ in range(8):
            count=self.counter.count(encoded(frame),self.counter.default_family)
            if count==frame['budget']['frame_tokens']:break
            frame['budget']['frame_tokens']=count
        proof=self.validate(frame)
        self.assertEqual(proof['status'],'BOUNDED_FAIL_OPEN_CODE_BUDGET')
        self.assertEqual(proof['reason'],'budget');self.assertEqual(proof['code_truth'],'NOT_PROVEN')
        frame['budget']['dropped_items']=0
        with self.assertRaisesRegex(ValueError,'actual_code_budget_drop_required'):self.validate(frame)

    def test_positive_fact_frame_does_not_substitute_for_current_code(self):
        frame=copy.deepcopy(self.frame);frame['warnings']=['code_unavailable:budget'];frame['budget']['dropped_items']=1
        assessment=canary.assess_automatic_code(frame,{'native_current_code_items':0})
        self.assertEqual(assessment,{'status':'AUTO_FAIL_OPEN','code_truth':'NOT_PROVEN','reason':'budget'})
        self.assertEqual(canary.assess_automatic_code(frame,{'native_current_code_items':1})['code_truth'],'CURRENT_SOURCE')
        frame['warnings']=[]
        with self.assertRaisesRegex(ValueError,'withdrawal_warning_required'):
            canary.assess_automatic_code(frame,{'native_current_code_items':0})

    def test_each_bound_requester_dimension_must_match(self):
        for field, wrong in (('session_id', 'foreign'), ('directory', '/foreign'),
                             ('trust_epoch_id', 'foreign'), ('privacy_policy', 'foreign'),
                             ('admission_state', 'LAGGING'), ('owner_revision', 'invalid')):
            frame = copy.deepcopy(self.frame); frame['binding'][field] = wrong
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'binding_mismatch'):
                self.validate(frame)
        frame = copy.deepcopy(self.frame); frame['scope']['branch'] = 'foreign'
        with self.assertRaisesRegex(ValueError, 'withdrawal_frame_required'): self.validate(frame)

    def test_every_section_and_source_must_be_empty(self):
        for section in ('current_facts', 'relevant_history', 'verified_procedures',
                        'current_code_context', 'documentation', 'sources'):
            frame = copy.deepcopy(self.frame); frame[section] = [{'id': 'forbidden'}]
            with self.subTest(section=section), self.assertRaisesRegex(ValueError, 'no_memory_items_or_sources'):
                self.validate(frame)

    def test_warning_and_whole_frame_numeric_accounting_cannot_be_forged(self):
        for wrong in ([], 'code_unavailable:deadline'):
            frame = copy.deepcopy(self.frame); frame['warnings'] = wrong
            with self.assertRaisesRegex(ValueError, 'withdrawal_warning_required'): self.validate(frame)
        for field, wrong in (('frame_tokens', 1), ('frame_tokens', True),
                             ('used_tokens', 1), ('used_tokens', False), ('cap_tokens', 1), ('cap_tokens', True)):
            frame = copy.deepcopy(self.frame); frame['budget'][field] = wrong
            with self.subTest(field=field, wrong=wrong), self.assertRaisesRegex(ValueError, 'token_budget_not_verified'):
                self.validate(frame)


class NativeFrameLineage(unittest.TestCase):
    """Synthetic rows exercise binding; they are never actual owner evidence."""
    def setUp(self):
        self.frame = {'type': 'ENGINEERING_MEMORY', 'status': 'unavailable', 'sources': []}
        self.anchor = 'message:user-component'; self.entry = 'frame-component'
        self.ref = {'anchor': self.anchor, 'entry_id': self.entry,
                    'frame_sha256': hashlib.sha256(encoded(self.frame).encode()).hexdigest(), 'source_ids': []}
        self.snapshot = {'frames': {'runtime': [(self.anchor, {}, [(self.entry, self.frame)])]}}
        self.mutations = [{'row': {'id': 'user-component', 'type': 'user'}},
                          {'row': {'id': 'assistant-component', 'type': 'assistant'},
                           'memory_source_ids': [], 'runtime_frame_refs': [self.ref]}]

    def test_empty_withdrawal_still_requires_assistant_owner_frame_binding(self):
        self.assertEqual(canary.runtime_frames(self.snapshot, self.mutations), [self.frame])
        for field, value in (('runtime_frame_refs', []), ('runtime_frame_refs', [{}])):
            mutations = copy.deepcopy(self.mutations); mutations[1][field] = value
            with self.assertRaisesRegex(ValueError, 'not_bound_to_assistant_owner_lineage'):
                canary.runtime_frames(self.snapshot, mutations)

    def test_anchor_entry_and_exact_frame_bytes_are_all_bound(self):
        for field in ('anchor', 'entry_id', 'frame_sha256'):
            mutations = copy.deepcopy(self.mutations); mutations[1]['runtime_frame_refs'][0][field] = 'foreign'
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'not_bound_to_assistant_owner_lineage'):
                canary.runtime_frames(self.snapshot, mutations)
        changed = copy.deepcopy(self.snapshot); changed['frames']['runtime'][0][2][0][1]['status'] = 'available'
        with self.assertRaisesRegex(ValueError, 'not_bound_to_assistant_owner_lineage'):
            canary.runtime_frames(changed, self.mutations)

    def test_incomplete_memory_tool_cannot_satisfy_manual_recall(self):
        record = {'evidence_class': 'MEMORY_RECALL', 'tool_name': 'engineering_memory_recall',
                  'independent': False, 'memory_origin': True, 'completion_state': 'unknown',
                  'tool_status': 'completed', 'content': encoded(self.frame)}
        self.assertEqual(canary.memory_tool_frames([record]), [(record, self.frame)])
        for status in ('running', 'error', None):
            candidate = {**record, 'tool_status': status}
            with self.assertRaisesRegex(ValueError, 'not_completed'): canary.memory_tool_frames([candidate])
        for field, value in (('independent', True), ('memory_origin', False)):
            candidate = {**record, field: value}
            with self.assertRaisesRegex(ValueError, 'became_corroboration'): canary.memory_tool_frames([candidate])


if __name__ == '__main__':
    unittest.main()
