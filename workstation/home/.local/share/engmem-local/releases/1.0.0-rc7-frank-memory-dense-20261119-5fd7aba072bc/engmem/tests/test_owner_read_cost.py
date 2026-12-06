"""Warm owner reads cost the changed rows, not the session (recall-cost repair 2026-10-24).

Through the production remote reader against the HTTP owner fixture: unchanged message rows keep their parsed object
across reads (remote_owner.cached_row), the privacy-material walk of such a row is replayed from its remembered result
exactly, the turn-start privacy judge memoizes a cached row by its reader identity instead of serializing it, and the
bridge's verified-snapshot cache hands back the retained object without copying it.
"""
import base64
import copy
import json
import sys
import unittest
from unittest.mock import patch

from engmem import bridge, coordinator, turn_start
from engmem.privacy import Redactor
from engmem.sources import owner as O
from engmem.sources import remote_owner as R
from engmem.sources.owner import SUMMARY
from engmem.sources.remote_owner import RemoteOwnerReader
from engmem.tests import test_remote_owner
from engmem.tests.test_snapshot_lineage_cache import Owner as LineageOwner
from engmem.turn_start import Privacy

ROW_KEYS = set(R.RemoteOwnerReader._ROW_META) | {'data'}


class RowObjectReuse(unittest.TestCase):
    def setUp(self):
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)
        self.incremental_export = True
        self.probe_endpoint = True
        self.source.session()
        self.source.append(row=self.source.row('first 中文', mid='msg_a'))
        self.source.append(row=self.source.row('second', mid='msg_b'))

    def read(self, reader=None):
        return (reader or self.remote).snapshot('ses_epoch', SUMMARY)

    def rows(self, snapshot):
        return {row['id']: row for row in snapshot['message_rows']}

    def fresh_reader(self):
        return RemoteOwnerReader(self.remote.base, 'fixture', expected_identity=copy.deepcopy(self.owner), epoch=self.source.epoch)

    def test_unchanged_rows_keep_their_parsed_object_across_reads(self):
        first, second = self.rows(self.read()), self.rows(self.read())
        for mid in ('msg_a', 'msg_b'):
            self.assertIs(first[mid], second[mid])
        self.assertEqual(second['msg_a']['data']['text'], 'first 中文')
        self.assertEqual(set(second['msg_a']), ROW_KEYS)

    def test_a_changed_row_is_a_new_object_while_the_others_keep_theirs(self):
        first = self.rows(self.read())
        self.source.append(row=self.source.row('first changed', mid='msg_a'))
        second = self.rows(self.read())
        self.assertIsNot(first['msg_a'], second['msg_a'])
        self.assertEqual(second['msg_a']['data']['text'], 'first changed')
        self.assertIs(first['msg_b'], second['msg_b'])
        # the replaced object is no longer identified by the reader
        self.assertIsNone(self.remote.row_identity(first['msg_a']))
        self.assertIsNotNone(self.remote.row_identity(second['msg_a']))

    def test_row_identity_names_only_the_retained_object(self):
        row = self.rows(self.read())['msg_a']
        ident = self.remote.row_identity(row)
        self.assertEqual(ident[:2], ['ses_epoch', 'msg_a'] if isinstance(ident, list) else ('ses_epoch', 'msg_a'))
        self.assertEqual(len(ident[2]), 64)
        self.assertEqual(ident[3], [row[k] for k in R.RemoteOwnerReader._ROW_META])
        self.assertIsNone(self.remote.row_identity(dict(row)))  # an equal copy is another object
        self.assertIsNone(self.remote.row_identity({'id': 'msg_a'}))
        self.assertIsNone(self.remote.row_identity('msg_a'))

    def test_cache_is_bounded_by_bytes_and_count_and_skips_a_session_that_would_fill_it(self):
        self.remote.row_object_cache_bytes = 8  # rows_fit: the session's rows alone exceed the budget
        snapshot = self.read()
        self.assertTrue(all(self.remote.row_identity(row) is None for row in snapshot['message_rows']))
        self.assertEqual(len(self.remote._row_objects), 0)
        self.remote.row_object_cache_bytes = R.ROW_OBJECT_CACHE_BYTES
        self.remote.row_object_cache_items = 1
        snapshot = self.read()
        self.assertEqual(sum(self.remote.row_identity(row) is not None for row in snapshot['message_rows']), 1)
        self.assertEqual(len(self.remote._row_objects), 1)
        self.assertEqual(set(self.remote._row_index.values()), set(self.remote._row_objects))
        self.assertEqual(self.remote._row_object_bytes, sum(entry[3] for entry in self.remote._row_objects.values()))
        self.remote._clear_bodies()
        self.assertEqual((len(self.remote._row_objects), len(self.remote._row_index), self.remote._row_object_bytes), (0, 0, 0))

    def test_privacy_material_of_unchanged_rows_is_replayed_exactly_and_stateful_rows_are_walked_again(self):
        text = {'type': 'file', 'mime': 'text/plain', 'uri': 'data:text/plain;base64,' + base64.b64encode(b'plain').decode()}
        self.source.append(row=self.source.row('with parts', mid='msg_parts', content=[text, {**text, 'mime': 'image/png'}]))
        self.source.append(row=self.source.row('cut output', mid='msg_output', truncated=True, outputPath='/x',
                                               outputReceipt={'version': 1, 'sha256': 'a' * 64, 'bytes': 5}))
        first = self.read()
        with patch.object(O, '_privacy_material', wraps=O._privacy_material) as walked:
            second = self.read()
        walked_rows = {call.args[0]['id'] for call in walked.call_args_list
                       if isinstance(call.args[0], dict) and set(call.args[0]) == ROW_KEYS}
        self.assertEqual(walked_rows, {'msg_output'}, 'only the row whose verdict depends on the reader\'s full outputs')
        self.assertEqual(first['privacy_excluded'], second['privacy_excluded'])
        # the fold records a row's exclusions when its journal entry is folded, finish() again from the row itself
        self.assertEqual([e['code'] for e in second['privacy_excluded']],
                         ['file_part_privacy_bytes_unresolved', 'truncated_output_privacy_unresolved'] * 2)
        recovered = lambda snapshot: [item for item in snapshot['privacy_inputs'] if isinstance(item, dict) and item.get('privacy_admission_required')]
        self.assertEqual([r['text'] for r in recovered(second)], ['plain'])
        self.assertEqual(recovered(first), recovered(second))
        # a reader without any memo produces the same material, in the same order
        fresh = self.read(self.fresh_reader())
        self.assertEqual(fresh['privacy_excluded'], second['privacy_excluded'])
        self.assertEqual(recovered(fresh), recovered(second))
        self.assertEqual(fresh['privacy_complete'], second['privacy_complete'])

    def test_judge_inputs_keys_cached_rows_by_identity_and_agrees_with_the_byte_keyed_verdict(self):
        self.source.append(row=self.source.row('/private kept out', mid='msg_private'))
        snapshot = self.read()
        judge = Privacy(Redactor(b'k' * 32))
        plain = [judge(element, depth) for element, depth in coordinator._privacy_elements(snapshot['privacy_inputs'])]
        with patch.object(coordinator, 'privacy_of', wraps=coordinator.privacy_of) as judged:
            keyed = Privacy(Redactor(b'k' * 32))  # binds the patched judge
            with patch.object(turn_start.json, 'dumps', wraps=json.dumps) as dumped:
                verdicts = list(turn_start.judge_inputs(self.remote, keyed, 'ses_epoch', snapshot['privacy_inputs']))
                serialized_rows = [call.args[0] for call in dumped.call_args_list
                                   if isinstance(call.args[0], list) and len(call.args[0]) == 2 and isinstance(call.args[0][1], dict)
                                   and set(call.args[0][1]) == ROW_KEYS]
            self.assertEqual(verdicts, plain)
            self.assertTrue(any(verdicts))
            self.assertEqual(serialized_rows, [], 'cached rows are keyed by their reader identity, never serialized')
            first = judged.call_count
            self.assertGreater(first, 0)
            self.assertEqual(list(turn_start.judge_inputs(self.remote, keyed, 'ses_epoch', snapshot['privacy_inputs'])), plain)
            self.assertEqual(judged.call_count, first, 'the second pass is served from the keyed memo')
        self.source.append(row=self.source.row('now public', mid='msg_private'))
        changed = self.read()
        self.assertFalse(any(turn_start.judge_inputs(self.remote, keyed, 'ses_epoch', changed['privacy_inputs'])))


class KeyedPrivacyJudge(unittest.TestCase):
    def test_a_key_names_the_memo_entry_and_depth_is_part_of_it(self):
        row = {'id': 'm', 'session_id': 's', 'type': 'user', 'seq': 1, 'time_created': 1, 'time_updated': 1, 'data': {'text': '/private note'}}
        key = ['s', 'm', 'a' * 64, ['m', 's', 'user', 1, 1, 1]]
        with patch.object(coordinator, 'privacy_of', wraps=coordinator.privacy_of) as judged:
            judge = Privacy(Redactor(b'k' * 32))  # binds the patched judge
            self.assertTrue(judge(row, 2, key=key))
            self.assertTrue(judge(row, 2, key=key))
            self.assertEqual(judged.call_count, 1)
            self.assertTrue(judge(row, 3, key=key))
            self.assertEqual(judged.call_count, 2, 'another depth is another verdict')
        self.assertTrue(judge(row, 2))  # the byte-keyed path agrees
        other = {**row, 'data': {'text': 'hello'}}
        self.assertFalse(judge(other, 2, key=['s', 'm', 'b' * 64, ['m', 's', 'user', 1, 1, 1]]))
        self.assertFalse(judge(other, 2, key=object()), 'an unserializable key falls back to the bytes')

    def test_a_recovered_item_is_keyed_by_its_content_digest(self):
        import hashlib
        text = 'recovered body ' * 2000
        raw = text.encode()
        item = {'kind': 'native_admitted_file_part', 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw), 'mime': 'text/plain',
                'text': text, 'name': 'a.txt', 'independent_evidence': False, 'privacy_admission_required': True}
        key = turn_start._recovered_key(item)
        self.assertEqual(key[0], 'recovered')
        self.assertNotIn('text', key[1])
        self.assertEqual(key[1]['sha256'], item['sha256'])
        self.assertIsNone(turn_start._recovered_key({**item, 'sha256': 'short'}))
        self.assertIsNone(turn_start._recovered_key({'text': text}))
        with patch.object(coordinator, 'privacy_of', wraps=coordinator.privacy_of) as judged:
            judge = Privacy(Redactor(b'k' * 32))
            with patch.object(turn_start.json, 'dumps', wraps=json.dumps) as dumped:
                verdicts = list(turn_start.judge_inputs(object(), judge, 'ses', [item, dict(item)]))
                self.assertFalse(any(text in str(call.args[0]) for call in dumped.call_args_list), 'the text is never serialized')
            self.assertEqual(verdicts, [False, False])
            self.assertEqual(judged.call_count, 1, 'an equal copy is served from the keyed memo')
        private = {**item, 'text': '/private ' + text, 'sha256': hashlib.sha256(('/private ' + text).encode()).hexdigest()}
        self.assertEqual(list(turn_start.judge_inputs(object(), Privacy(Redactor(b'k' * 32)), 'ses', [private])), [True])

    def test_judge_inputs_without_an_identifying_owner_keeps_the_byte_keyed_path(self):
        judge = Privacy(Redactor(b'k' * 32))
        inputs = [{'text': 'plain'}, [{'text': '/private deep'}]]
        self.assertEqual(list(turn_start.judge_inputs(object(), judge, 'ses', inputs)), [False, True])

        class Failing:
            def row_identity(self, row, sid=None):
                raise RuntimeError('reader gone')
        self.assertEqual(list(turn_start.judge_inputs(Failing(), judge, 'ses', inputs)), [False, True])


class RetainedSnapshotWithoutCopies(unittest.TestCase):
    def test_a_hit_returns_the_retained_object_and_restores_reader_state_by_reference(self):
        owner = LineageOwner()
        owner._pages = {'page': 1}
        wrapped = bridge.reuse_verified_snapshots(owner)
        wrapped.snapshot('ses_child', SUMMARY)
        retained = wrapped.snapshot('ses_child', SUMMARY)
        state = owner._pages
        owner._pages = {'page': 2}
        reads = owner.full_reads
        hit = wrapped.snapshot('ses_child', SUMMARY)
        self.assertEqual(owner.full_reads, reads)
        self.assertIs(hit, retained)
        self.assertIs(owner._pages, state)

    def test_estimate_counts_a_cached_row_once_by_its_measured_size(self):
        cached = {'cached': True, 'payload': {'inner': 'y' * 100}}
        other = {'zz': 'q' * 10}
        result = {'rows': [cached, other]}

        class Sizer:
            def row_object_bytes(self, row):
                return 1000 if row is cached else None
        self.assertEqual(bridge._snapshot_estimate(Sizer(), result), bridge._snapshot_bytes(result) - bridge._snapshot_bytes(cached) + 1000)
        self.assertEqual(bridge._snapshot_estimate(object(), result), bridge._snapshot_bytes(result))
        self.assertEqual(O.object_bytes(result), bridge._snapshot_bytes(result))
