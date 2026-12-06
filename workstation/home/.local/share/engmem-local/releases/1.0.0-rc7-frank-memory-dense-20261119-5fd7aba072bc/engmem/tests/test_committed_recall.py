"""Cold root-session recall requires the same exact committed probes as the existing source fence."""
import copy
import time
import unittest
from unittest.mock import Mock

from engmem.tests import test_recall_fence as fixtures


class CommittedRecall(unittest.TestCase):
    def setUp(self):
        fixtures.SourceFence.setUp(self)
        self.bridge.epoch['privacy_policy'] = 'engmem-privacy/2'
        self.bridge.cfg = {'account_id': 'component-account'}
        self.bridge.last_proof = {}
        self.bridge.store.session.return_value = {'directory': '/tmp'}
        self.bridge.store.get_many.return_value = {}
        self.bridge.store.tombstoned.return_value = set()
        for value in self.admissions.values():
            value['owner_revision'] = 'a' * 64
        self.body = {'session_id': 'ses_a', 'directory': '/tmp', 'query': 'Aurora migration receipts'}
        self.empty = {'status': 'empty', 'binding': {'session_id': 'ses_a', 'directory': '/tmp'},
                      'sources': [], 'relevant_history': []}
        self.frame = {**self.empty, 'status': 'available'}
        self.bridge.router = Mock()
        self.bridge.router.frame.return_value = (self.frame, {})
        self.bridge._proof = Mock(side_effect=AssertionError('must not read the complete owner snapshot'))

    def recall(self):
        return self.bridge._committed_recall(self.body, self.empty, time.monotonic()+1.4, lambda _: None)

    def test_two_fresh_exact_probes_avoid_cold_material_replay(self):
        self.assertEqual(self.recall()[0]['status'], 'available')
        self.assertEqual(self.owner._request.call_count, 2)
        self.assertTrue(all(c.args[0].endswith('/probe') for c in self.owner._request.call_args_list))
        self.bridge._proof.assert_not_called()

    def test_changed_journal_falls_back_to_the_full_reader(self):
        self.items['ses_a']['head'] = 'changed'
        self.assertIsNone(self.recall())
        self.bridge.router.frame.assert_not_called()

    def test_ancestors_privacy_epoch_and_admission_cannot_be_bypassed(self):
        self.states['ses_a']['ancestors'] = ['ses_parent']
        self.assertIsNone(self.recall())
        self.states['ses_a']['ancestors'] = []
        self.admissions['ses_a']['state'] = 'QUARANTINED'
        self.assertIsNone(self.recall())
        self.admissions['ses_a']['state'] = 'CURRENT'
        self.admissions['ses_a']['trust_epoch_id'] = 'other'
        self.assertIsNone(self.recall())

    def test_wrong_directory_or_account_is_refused(self):
        self.body['directory'] = '/elsewhere'
        self.assertIsNone(self.recall())
        self.body['directory'] = '/tmp'
        self.bridge.cfg['account_id'] = 'other'
        self.assertIsNone(self.recall())

    def test_fresh_filesystem_scope_and_no_later_tombstones_are_required(self):
        self.items['ses_a']['scope_current'] = False
        self.assertIsNone(self.recall())
        self.items['ses_a']['scope_current'] = True
        self.tombstone[0] = 200
        self.assertIsNone(self.recall())

    def test_owner_mutation_during_retrieval_withdraws_the_frame(self):
        def move(*args, **kwargs):
            self.items['ses_a']['head'] = 'changed'
            return self.frame, {}
        self.bridge.router.frame.side_effect = move
        value = self.recall()[0]
        self.assertEqual(value['status'], 'unavailable')
        self.assertEqual(value['sources'], [])

    def test_current_admission_change_during_retrieval_withdraws_the_frame(self):
        def move(*args, **kwargs):
            self.admissions['ses_a']['owner_revision'] = 'b' * 64
            return self.frame, {}
        self.bridge.router.frame.side_effect = move
        self.assertEqual(self.recall()[0]['status'], 'unavailable')

    def test_source_records_are_rechecked_after_the_final_probe(self):
        self.frame['sources'] = [{'id': 'ev_missing', 'session': 'ses_b', 'source_hash': 'c' * 64}]
        self.assertEqual(self.recall()[0]['reason'], 'source_changed_during_retrieval')

    def test_failed_final_owner_identity_check_withdraws_the_frame(self):
        self.owner._check.side_effect = [None, ValueError('owner changed')]
        self.assertEqual(self.recall()[0]['status'], 'unavailable')
