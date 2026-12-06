"""A lean owner read (capture, delivery): no parsed or raw row is held, and every verdict stays what a plain read gives.
A long session held 2.8 GB at peak here and every restart read its whole history again (2026-11-05)."""
import copy
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from engmem import fold_checkpoint
from engmem.coordinator import Coordinator, memo_code
from engmem.fold_checkpoint import FoldCheckpoints
from engmem.privacy import Redactor
from engmem.sources.owner import SnapshotConsumer, SUMMARY
from engmem.sources.remote_owner import RemoteOwnerReader
from engmem.tests import test_remote_owner
from engmem.tests.test_incremental_export import IncrementalExport as Base

VERDICT = ('watermark', 'gaps', 'privacy_complete', 'scope_observation', 'trust_state', 'deleted', 'privacy_excluded', 'row_provenance')


class Lean(unittest.TestCase):
    setUp = Base.setUp
    fresh = Base.fresh
    kinds = Base.kinds

    def lean(self):
        reader = RemoteOwnerReader(self.remote.base, 'fixture', expected_identity=copy.deepcopy(self.owner), epoch=self.source.epoch)
        reader.lean_rows = True
        return reader

    def assertAgrees(self, lean, plain):
        self.assertEqual({k: lean.get(k) for k in VERDICT}, {k: plain.get(k) for k in VERDICT})

    def steps(self):
        return [
            lambda: None,
            lambda: self.source.append(row={**self.source.row('a new user message', mid='msg_new'), 'seq': 2}),
            lambda: self.source.append(row={**self.source.row('the tool result, revised', mid='msg_original')}),
            lambda: self.source.append(row={**self.source.row('assistant 😀', mid='msg_assistant', kind='assistant'), 'seq': 3}),
            lambda: self.source.append(row={**self.source.row('a new user message', mid='msg_new'), 'seq': 2}, op='delete'),
        ]

    def test_it_agrees_with_a_plain_read_at_every_revision(self):
        reader = self.lean()
        for step in self.steps():
            step()
            self.assertAgrees(reader.snapshot('ses_epoch', SUMMARY), self.fresh())

    def test_a_reader_that_starts_late_agrees_too(self):
        for step in self.steps():
            step()
        self.assertAgrees(self.lean().snapshot('ses_epoch', SUMMARY), self.fresh())

    def test_no_row_is_held(self):
        reader = self.lean()
        value = reader.snapshot('ses_epoch', SUMMARY)
        self.assertEqual(value['message_rows'], [])
        self.assertFalse([key for key in reader._bodies if key[0] == 'row'])
        self.assertFalse(reader._row_objects)
        fold = reader._cached_fold('ses_epoch')
        self.assertTrue(fold.replay)
        self.assertTrue(all(isinstance(item, str) for item in fold.replay.values()))
        self.assertFalse(fold.keep_rows)

    def test_an_unchanged_session_costs_one_request_and_no_row(self):
        reader = self.lean()
        reader.snapshot('ses_epoch', SUMMARY)
        mark = len(self.requests)
        again = reader.snapshot('ses_epoch', SUMMARY)
        self.assertEqual(self.kinds(mark), ['since'])
        self.assertAgrees(again, self.fresh())

    def test_a_changed_row_is_the_only_row_read(self):
        reader = self.lean()
        reader.snapshot('ses_epoch', SUMMARY)
        self.source.append(row={**self.source.row('another', mid='msg_new'), 'seq': 2})
        mark = len(self.requests)
        value = reader.snapshot('ses_epoch', SUMMARY)
        self.assertEqual(self.kinds(mark), ['since'])
        self.assertAgrees(value, self.fresh())

    def test_a_row_changed_outside_the_journal_is_a_gap_as_in_a_plain_read(self):
        self.source.db.execute("UPDATE session_message SET data=? WHERE id='msg_original'", (json.dumps({'text': 'edited behind the journal'}),))
        self.source.db.commit()
        reader = self.lean()
        value = reader.snapshot('ses_epoch', SUMMARY)
        self.assertIn('owner_projection_outside_journal', {gap['code'] for gap in value['gaps']})
        self.assertAgrees(value, self.fresh())

    def test_the_comparison_by_value_is_made_when_digests_disagree(self):
        # A table row with the same values in another key order: equal to the journal's row, though not to its bytes.
        row = self.source.db.execute("SELECT data FROM session_message WHERE id='msg_original'").fetchone()[0]
        parsed = json.loads(row)
        self.source.db.execute("UPDATE session_message SET data=? WHERE id='msg_original'",
                               (json.dumps(dict(reversed(list(parsed.items()))), ensure_ascii=False, separators=(',', ':')) if len(parsed) > 1 else row,))
        self.source.db.commit()
        reader = self.lean()
        value = reader.snapshot('ses_epoch', SUMMARY)
        self.assertAgrees(value, self.fresh())

    def test_every_read_hands_the_consumer_the_row_verdict(self):
        reader = self.lean()
        judged = []
        reader.row_judge = lambda element, depth: (judged.append(depth), (frozenset({'s3cret'}), False))[1]
        class Sink(SnapshotConsumer):
            def __init__(self):
                super().__init__({'ses_epoch': float('inf')})
                self.verdicts = []
            def row_verdict(self, sid, verdict):
                self.verdicts.append((sid, verdict))
        first = Sink()
        reader.snapshot('ses_epoch', first)
        self.assertTrue(first.verdicts)
        count = len(judged)
        second = Sink()
        reader.snapshot('ses_epoch', second)
        self.assertEqual(second.verdicts, first.verdicts)
        self.assertEqual(len(judged), count)

    def test_a_fold_cached_under_another_key_does_not_loop(self):
        # The owner reports the journal from the cached fold's cursor, the fold cannot be used under this head's key.
        reader = self.lean()
        first = reader.snapshot('ses_epoch', SUMMARY)
        key, state = reader._journal_cache['ses_epoch']
        reader._journal_cache['ses_epoch'] = (('ses_epoch', 'another observation', 'x', 'y'), state)
        mark = len(self.requests)
        again = reader.snapshot('ses_epoch', SUMMARY)
        self.assertLess(len(self.requests) - mark, 12)
        self.assertEqual(reader.transport_stats['fold_forgotten'], 1)
        self.assertAgrees(again, first)

    def test_a_row_whose_walk_asked_for_an_output_is_asked_again(self):
        receipt = {'version': 1, 'sha256': 'a' * 64, 'bytes': 3}
        row = {**self.source.row('t', mid='msg_output'), 'seq': 2}
        row['data'] = {**row['data'], 'truncated': True, 'outputPath': '/o', 'outputReceipt': receipt}
        self.source.append(row=row)
        reader = self.lean()
        first = reader.snapshot('ses_epoch', SUMMARY)
        self.assertIn('truncated_output_privacy_unresolved', {item['code'] for item in first['privacy_excluded']})
        # Now it can be recovered: the memo must not answer for it.
        memo = reader._row_memos[('ses_epoch', 'msg_output')]
        self.assertEqual(memo[6][0]['available'], False)
        with patch.object(reader, 'recover_full_output', return_value={'kind': 'native_full_output', 'sha256': 'a' * 64, 'bytes': 3, 'content_bytes': b'abc'}):
            reader.snapshot('ses_epoch', SUMMARY)
        self.assertEqual(reader._row_memos[('ses_epoch', 'msg_output')][6][0]['available'], True)


class Chain(unittest.TestCase):
    def test_the_digest_is_sha256_and_its_state_can_be_taken_up_again(self):
        from engmem.sources.remote_owner import _Chain, _LIBCRYPTO
        self.assertIsNotNone(_LIBCRYPTO)
        whole = b'x' * 1000 + 'é😀'.encode() * 500
        for cut in (0, 1, 55, 56, 64, 65, 999, len(whole)):
            first = _Chain()
            first.update(whole[:cut])
            second = _Chain(first.state())
            second.update(whole[cut:])
            self.assertEqual(second.hexdigest(), hashlib.sha256(whole).hexdigest(), cut)


class Restart(unittest.TestCase):
    """A new process: same store and checkpoints, a new reader and coordinator, as after a kill."""
    setUp = test_remote_owner.RemoteOwnerEpochTests.setUp
    coordinator = test_remote_owner.RemoteOwnerEpochTests.coordinator
    admit_episode = test_remote_owner.RemoteOwnerEpochTests.admit_episode
    assert_withdrawn = test_remote_owner.RemoteOwnerEpochTests.assert_withdrawn

    def started(self):
        """Coordinator with its reader's checkpoints, in the directory a restart finds again."""
        coordinator = self.coordinator()
        attached = fold_checkpoint.attach_dir(self.remote, self.source.root / 'checkpoints')
        self.assertIsNotNone(attached)
        return coordinator

    def restarted(self, first):
        cfg, store = first.cfg, first.store
        reader = RemoteOwnerReader(self.remote.base, 'fixture', expected_identity=copy.deepcopy(self.owner), epoch=cfg['trusted_memory_epoch'])
        fold_checkpoint.attach_dir(reader, self.source.root / 'checkpoints')
        self.remote = reader
        return Coordinator(cfg, store, reader, Redactor(b'r' * 32))

    def afters(self, since):
        return [max((v.get('revision', 0) for v in (r.get('journal_after') or {}).values()), default=0) for r in self.requests[since:] if 'journal_after' in r]

    def test_a_restart_reads_nothing_of_an_unchanged_session(self):
        with patch.object(fold_checkpoint, 'CHECKPOINT_MIN_ENTRIES', 0), patch('engmem.scope.resolve', side_effect=AssertionError('local scope used')):
            first = self.started()
            self.admit_episode(first)
            self.assertEqual(first.sync('ses_epoch', str(self.source.root))['state'], 'CURRENT')
            second = self.restarted(first)
            mark = len(self.requests)
            result = second.sync('ses_epoch', str(self.source.root), allow_periodic=False)
            self.assertEqual(result['path'], 'unchanged')
            self.assertEqual(result['state'], 'CURRENT')
            self.assertFalse([r for r in self.requests[mark:] if 'v2' in r and 'slice' in r['v2']])

    def test_a_restart_reads_no_row_of_an_unchanged_session_and_only_new_rows_of_one_that_grew(self):
        with patch.object(fold_checkpoint, 'CHECKPOINT_MIN_ENTRIES', 0), patch.object(fold_checkpoint, 'CHECKPOINT_EVERY_S', 0), patch('engmem.scope.resolve', side_effect=AssertionError('local scope used')):
            first = self.started()
            self.admit_episode(first)
            self.assertEqual(first.sync('ses_epoch', str(self.source.root))['state'], 'CURRENT')
            first.reader.checkpoints.save('ses_epoch', first.reader._journal_cache['ses_epoch'][0], first.reader._journal_cache['ses_epoch'][1], background=False)
            before = first.store.stream('owner:ses_epoch')[0]
            second = self.restarted(first)
            bodies = lambda: [r for r in second.reader.transport_stats.items()]
            result = second.sync('ses_epoch', str(self.source.root), allow_periodic=True)
            self.assertEqual(result['state'], 'CURRENT')
            self.assertEqual(second.reader.transport_stats.get('projection_hashed_rows', 0), 0)
            self.assertEqual(second.reader.transport_stats.get('rows_needed', 0), 0)
            self.assertEqual(second.store.stream('owner:ses_epoch')[0]['projection_sha256'], before['projection_sha256'])
            third = self.restarted(second)
            self.source.append(row={**self.source.row('A new one', mid='msg_grew'), 'seq': 9})
            result = third.sync('ses_epoch', str(self.source.root))
            self.assertEqual((result['state'], result['inserted']), ('CURRENT', 1))
            self.assertEqual(third.reader.transport_stats.get('projection_hashed_rows', 0), 1)
            self.assertEqual(third.store.stream('owner:ses_epoch')[0]['projection_sha256'], self.fresh_digest())

    def fresh_digest(self):
        reader = RemoteOwnerReader(self.remote.base, 'fixture', expected_identity=copy.deepcopy(self.owner), epoch=self.remote.epoch)
        return reader.snapshot('ses_epoch', SUMMARY)['watermark']['projection_sha256']

    def test_a_restart_continues_from_the_kept_fold_and_memo(self):
        with patch.object(fold_checkpoint, 'CHECKPOINT_MIN_ENTRIES', 0), patch.object(fold_checkpoint, 'CHECKPOINT_EVERY_S', 0), patch('engmem.scope.resolve', side_effect=AssertionError('local scope used')):
            first = self.started()
            self.admit_episode(first)
            self.source.append(row={**self.source.row('Later statement', mid='msg_later'), 'seq': 5})
            self.assertEqual(first.sync('ses_epoch', str(self.source.root))['state'], 'CURRENT')
            self.assertIn('ses_epoch', first._fold_memo)
            first.reader.checkpoints.save('ses_epoch', first.reader._journal_cache['ses_epoch'][0], first.reader._journal_cache['ses_epoch'][1], background=False)
            head = first._fold_memo['ses_epoch']['revision']
            second = self.restarted(first)
            self.source.append(row={**self.source.row('After the restart', mid='msg_after'), 'seq': 6})
            mark = len(self.requests)
            result = second.sync('ses_epoch', str(self.source.root))
            self.assertEqual(result['state'], 'CURRENT')
            self.assertEqual(result['inserted'], 1)
            self.assertEqual(second.reader.checkpoints.stats['memos_restored'], 1)
            self.assertTrue(self.afters(mark))
            self.assertEqual(min(self.afters(mark)), head)

    def test_what_a_kept_memo_learned_stays_learned(self):
        # /private anywhere in the journal stays decisive for the session after a restart: the flag comes back with the memo.
        with patch.object(fold_checkpoint, 'CHECKPOINT_MIN_ENTRIES', 0), patch.object(fold_checkpoint, 'CHECKPOINT_EVERY_S', 0), patch('engmem.scope.resolve', side_effect=AssertionError('local scope used')):
            first = self.started()
            self.admit_episode(first)
            bundle = {'ses_epoch': {**first._fold_memo['ses_epoch'], 'private': True}}
            first.reader.checkpoints._memo_written.clear()
            first.reader.checkpoints.save_memo('ses_epoch', bundle, memo_code())
            first.reader.checkpoints.save('ses_epoch', first.reader._journal_cache['ses_epoch'][0], first.reader._journal_cache['ses_epoch'][1], background=False)
            second = self.restarted(first)
            self.source.append(row={**self.source.row('Another', mid='msg_more'), 'seq': 7})
            self.assertEqual(second.sync('ses_epoch', str(self.source.root))['state'], 'QUARANTINED')
            self.assert_withdrawn(second, 'private_conversation_lineage')

    def test_a_private_session_leaves_nothing_kept_on_disk(self):
        with patch.object(fold_checkpoint, 'CHECKPOINT_MIN_ENTRIES', 0), patch.object(fold_checkpoint, 'CHECKPOINT_EVERY_S', 0), patch('engmem.scope.resolve', side_effect=AssertionError('local scope used')):
            first = self.started()
            self.admit_episode(first)
            self.source.append(row=self.source.row('/private changed owner policy', mid='msg_user'))
            self.assertEqual(first.sync('ses_epoch', str(self.source.root))['state'], 'QUARANTINED')
            path = first.reader.checkpoints._path('ses_epoch')
            self.assertFalse(path.exists())
            self.assertFalse(path.with_suffix('.memo').exists())


class Memo(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = FoldCheckpoints(self.dir.name + '/x', binding={'a': 1})

    def test_it_round_trips_and_is_sealed(self):
        memo = {'ses_a': {'revision': 3, 'secrets': frozenset({'s'})}}
        self.assertTrue(self.store.save_memo('ses_a', memo, 'code'))
        self.assertEqual(self.store.load_memo('ses_a', 'code'), memo)
        path = next(p for p in os.listdir(self.dir.name + '/x') if p.endswith('.memo'))
        self.assertEqual(os.stat(self.dir.name + '/x/' + path).st_mode & 0o077, 0)
        raw = bytearray(open(self.dir.name + '/x/' + path, 'rb').read())
        raw[-1] ^= 1
        open(self.dir.name + '/x/' + path, 'wb').write(raw)
        self.assertIsNone(self.store.load_memo('ses_a', 'code'))
        self.assertFalse([p for p in os.listdir(self.dir.name + '/x') if p.endswith('.memo')])

    def test_other_code_or_another_binding_is_refused(self):
        self.store.save_memo('ses_a', {'x': 1}, 'code')
        self.assertIsNone(self.store.load_memo('ses_a', 'other'))
        self.store._memo_written.clear()
        self.store.save_memo('ses_a', {'x': 1}, 'code')
        other = FoldCheckpoints(self.dir.name + '/x', binding={'a': 2})
        self.assertIsNone(other.load_memo('ses_a', 'code'))

    def test_a_write_is_at_most_one_per_minute_a_session(self):
        self.assertTrue(self.store.save_memo('ses_a', {'x': 1}, 'code'))
        self.assertFalse(self.store.save_memo('ses_a', {'x': 2}, 'code'))
        self.assertTrue(self.store.save_memo('ses_b', {'x': 2}, 'code'))

    def test_discarding_a_session_removes_its_memo(self):
        self.store.save_memo('ses_a', {'x': 1}, 'code')
        self.store.discard('ses_a')
        self.assertIsNone(self.store.load_memo('ses_a', 'code'))


if __name__ == '__main__':
    unittest.main()
