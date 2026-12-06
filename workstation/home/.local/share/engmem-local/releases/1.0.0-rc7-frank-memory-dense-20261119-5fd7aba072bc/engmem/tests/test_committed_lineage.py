"""Committed probe admission binds the complete captured ancestor set, without a material replay."""
import unittest

from engmem.tests import test_recall_fence as fixtures
from engmem.coordinator import _probe_digest, _probe_row


class CommittedLineage(unittest.TestCase):
    setUp = fixtures.SourceFence.setUp
    fence = fixtures.SourceFence.fence

    def bind(self):
        self.states['ses_a']['ancestors'] = ['ses_b', 'ses_c']
        self.states['ses_a']['owner_probe'] = _probe_digest([_probe_row(self.items[s]) for s in ('ses_a', 'ses_b', 'ses_c')])

    def test_unchanged_full_lineage_passes_in_one_fresh_batch(self):
        self.bind()
        self.assertEqual(self.fence(['ses_a']), {'ses_a'})
        self.assertEqual(self.owner._request.call_args.args[1]['session_ids'], ['ses_a', 'ses_b', 'ses_c'])

    def test_a_child_only_commit_does_not_prove_its_ancestors(self):
        self.states['ses_a']['ancestors'] = ['ses_b']
        self.assertEqual(self.fence(['ses_a']), set())

    def test_parent_change_is_detected_with_unchanged_child(self):
        self.bind()
        self.items['ses_b']['head'] = 'revision-two'
        self.assertEqual(self.fence(['ses_a']), set())

    def test_deleted_parent_is_detected_with_unchanged_child(self):
        self.bind()
        self.items['ses_b']['session'] = None
        self.assertEqual(self.fence(['ses_a']), set())

    def test_parent_privacy_or_filesystem_scope_revocation_is_detected(self):
        self.bind()
        self.items['ses_c']['scope_current'] = False
        self.assertEqual(self.fence(['ses_a']), set())

    def test_reparented_child_is_detected(self):
        self.bind()
        self.items['ses_a']['session']['parent_id'] = 'ses_different'
        self.assertEqual(self.fence(['ses_a']), set())

    def test_missing_or_duplicate_parent_response_is_refused(self):
        self.bind()
        self.owner._request.side_effect = lambda *a: ({'schema': 'opencode-owner-probe/v1', 'owner': {},
            'sessions': [self.items['ses_a'], self.items['ses_b'], self.items['ses_b']]}, 1)
        self.assertEqual(self.fence(['ses_a']), set())

    def test_cycles_or_missing_lineage_metadata_are_refused(self):
        self.bind()
        self.states['ses_a']['ancestors'] = ['ses_a']
        self.assertEqual(self.fence(['ses_a']), set())
        self.states['ses_a']['ancestors'] = None
        self.assertEqual(self.fence(['ses_a']), set())
