"""Verified folds kept across restarts (fold_checkpoint): a restored fold is only where the next read starts; every
mismatch -- journal, sha, deletion, corruption, binding, fold fields -- reads the session from its first entry."""
import copy
import threading
import time
import os
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path

from engmem import fold_checkpoint as F
from engmem.sources.owner import SUMMARY, _Fold, OwnerExportError
from engmem.sources import owner as owner_module
from engmem.sources.remote_owner import RemoteOwnerReader
from engmem.tests import test_incremental_export as incremental
from engmem.tests import test_remote_owner


class FoldCheckpoints(unittest.TestCase):
    def setUp(self):
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)
        self.incremental_export = True
        self.probe_endpoint = True
        self.page_entries = 10_000
        self.delta_handler = None
        self.source.session()
        for n in range(6):
            self.source.append(row=self.source.row(f'message {n}', mid=f'msg_{n}'))
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(self.dir, ignore_errors=True))
        self.min_entries, F.CHECKPOINT_MIN_ENTRIES = F.CHECKPOINT_MIN_ENTRIES, 1
        self.addCleanup(lambda: setattr(F, 'CHECKPOINT_MIN_ENTRIES', self.min_entries))

    fresh = incremental.IncrementalExport.fresh
    kinds = incremental.IncrementalExport.kinds
    assertSame = incremental.IncrementalExport.assertSame

    def reader(self, binding=None):
        reader = RemoteOwnerReader(self.remote.base, 'fixture', expected_identity=copy.deepcopy(self.owner), epoch=self.source.epoch)
        reader.checkpoints = F.FoldCheckpoints(self.dir / 'bridge', binding=binding or {'code': 'test', 'owner': reader.owner_id})
        reader.checkpoints.save_original = reader.checkpoints.save
        reader.checkpoints.save = lambda sid, key, state: reader.checkpoints.save_original(sid, key, state, background=False)
        return reader

    def first_entry_read(self, since):
        return any(not ((r.get('journal_after') or {}).get('ses_epoch') or {}).get('revision') for r in self.requests[since:]
                   if not (r.get('v2') or {}).get('rows_after') and not (r.get('v2') or {}).get('slice'))

    def test_unchanged_checkpoint_restores_without_reading_the_journal_again(self):
        first = self.reader(); value = first.snapshot('ses_epoch', SUMMARY)
        self.assertEqual(first.checkpoints.stats['written'], 1)
        mark = len(self.requests)
        second = self.reader(); again = second.snapshot('ses_epoch', SUMMARY)
        self.assertEqual(second.checkpoints.stats['restored'], 1)
        self.assertFalse(self.first_entry_read(mark))
        self.assertSame(again, value)
        self.assertEqual(again['gaps'], [])

    def test_an_idle_session_is_forgotten_and_its_next_read_says_the_same_without_the_journal_again(self):
        reader = self.reader(); value = reader.snapshot('ses_epoch', SUMMARY)
        self.assertIn('ses_epoch', reader._journal_cache)
        reader.forget_idle(900)
        self.assertIn('ses_epoch', reader._journal_cache)
        reader._fold_used['ses_epoch'] -= 901
        reader.forget_idle(900)
        self.assertEqual(reader._journal_cache, {})
        self.assertEqual(reader._fold_used, {})
        self.assertFalse(reader._bodies)
        mark = len(self.requests)
        again = reader.snapshot('ses_epoch', SUMMARY)
        self.assertGreaterEqual(reader.checkpoints.stats['restored'], 1)
        self.assertFalse(self.first_entry_read(mark))
        self.assertSame(again, value)
        self.assertEqual(again['gaps'], [])

    def test_for_capture_a_fold_read_again_unmoved_stays_idle(self):
        reader = self.reader(); reader.read_is_use = False
        reader.snapshot('ses_epoch', SUMMARY)
        reader._fold_used['ses_epoch'] -= 901
        reader.snapshot('ses_epoch', SUMMARY)
        self.assertLess(reader._fold_used['ses_epoch'], time.monotonic() - 900)
        reader.forget_idle(900)
        self.assertEqual(reader._journal_cache, {})
        reader.snapshot('ses_epoch', SUMMARY)
        reader.forget_idle(900)
        self.assertEqual(reader._journal_cache, {})

    def test_a_session_that_leaves_takes_its_bodies_and_leaves_the_others(self):
        reader = self.reader(); reader.snapshot('ses_epoch', SUMMARY)
        reader._journal_cache['ses_other'] = (('ses_other',), SimpleNamespace(size=lambda: 1, restored=False))
        reader._fold_used['ses_other'] = time.monotonic() - 901
        reader._bodies[('row', 'ses_other', 'r')] = ('sha', 1, b'x', 5, None)
        reader._bodies[('row', 'ses_epoch', 'mine')] = ('sha', 1, b'x', 5, None)
        reader._body_bytes += 10
        before = reader._body_bytes
        reader.forget_idle(900)
        self.assertNotIn(('row', 'ses_other', 'r'), reader._bodies)
        self.assertIn(('row', 'ses_epoch', 'mine'), reader._bodies)
        self.assertEqual(reader._body_bytes, before - 5)

    def test_forgetting_works_under_a_recall_s_lock(self):
        from engmem.bridge import _RecallOwnerLock
        reader = self.reader(); reader._remote_lock = _RecallOwnerLock(reader._remote_lock)
        reader.snapshot('ses_epoch', SUMMARY)
        reader._fold_used['ses_epoch'] -= 901
        reader.forget_idle(900)
        self.assertEqual(reader._journal_cache, {})

    def test_a_read_in_progress_keeps_the_bodies(self):
        reader = self.reader(); reader.snapshot('ses_epoch', SUMMARY)
        reader._fold_used['ses_epoch'] -= 901
        reader._bodies['marker'] = ('sha', 1, b'x', 1, None)
        held = threading.Event(); done = threading.Event()
        def read():
            with reader._remote_lock:
                held.set(); done.wait(5)
        thread = threading.Thread(target=read); thread.start(); held.wait(5)
        reader.forget_idle(900)
        self.assertIn('marker', reader._bodies)
        done.set(); thread.join()
        reader.forget_idle(900)
        self.assertNotIn('marker', reader._bodies)

    def test_generation_movement_preserves_checkpoint_and_next_read_uses_cursor(self):
        self.reader().snapshot('ses_epoch', SUMMARY)
        reader = self.reader(); mark = len(self.requests)
        original = reader._material_v2
        with patch.object(reader, '_material_v2', side_effect=OwnerExportError('remote_owner_export_moved')):
            with self.assertRaisesRegex(OwnerExportError, 'remote_owner_export_moved'):
                reader.snapshot('ses_epoch', SUMMARY)
        self.assertEqual(reader.checkpoints.stats['deleted'], 0)
        self.assertIsNone(reader.transport_stats.get('checkpoint_refused_by_owner'))
        reader._material_v2 = original
        self.assertEqual(reader.snapshot('ses_epoch', SUMMARY)['gaps'], [])
        self.assertFalse(self.first_entry_read(mark))

    def test_legacy_conflict_cold_retry_does_not_delete_valid_checkpoint(self):
        self.reader().snapshot('ses_epoch', SUMMARY)
        reader = self.reader(); original = reader._material_v2; calls = []
        def once(*args):
            calls.append(True)
            if len(calls) == 1:
                raise OwnerExportError('remote_owner_http_409')
            return original(*args)
        mark = len(self.requests)
        with patch.object(reader, '_material_v2', side_effect=once):
            self.assertEqual(reader.snapshot('ses_epoch', SUMMARY)['gaps'], [])
        self.assertTrue(self.first_entry_read(mark))
        self.assertEqual(reader.checkpoints.stats['deleted'], 0)
        self.assertEqual(reader.transport_stats.get('checkpoint_legacy_conflict_retry'), 1)

    def test_failed_legacy_retry_leaves_sealed_checkpoint_available(self):
        self.reader().snapshot('ses_epoch', SUMMARY)
        reader = self.reader()
        with patch.object(reader, '_material_v2', side_effect=OwnerExportError('remote_owner_http_409')):
            with self.assertRaisesRegex(OwnerExportError, 'remote_owner_http_409'):
                reader.snapshot('ses_epoch', SUMMARY)
        self.assertEqual(reader.checkpoints.stats['deleted'], 0)
        fresh_reader = self.reader(); mark = len(self.requests)
        self.assertEqual(fresh_reader.snapshot('ses_epoch', SUMMARY)['gaps'], [])
        self.assertFalse(self.first_entry_read(mark))

    def test_disk_checkpoint_survives_ram_refusal_without_evicting_other_folds(self):
        # A tiny RAM budget exercises the real MAC-sealed checkpoint path
        # without allocating a 32+ MiB test object or weakening final checks.
        with patch.object(owner_module, 'JOURNAL_CACHE_BYTES', 1):
            first = self.reader()
            other = SimpleNamespace(size=lambda: 1, restored=False)
            first._journal_cache['other'] = (('other',), other)
            value = first.snapshot('ses_epoch', SUMMARY)
            self.assertEqual(first.checkpoints.stats['written'], 1)
            self.assertNotIn('ses_epoch', first._journal_cache)
            self.assertIs(first._journal_cache['other'][1], other)
            mark = len(self.requests)
            second = self.reader()
            again = second.snapshot('ses_epoch', SUMMARY)
            self.assertGreaterEqual(second.checkpoints.stats['restored'], 1)
            self.assertFalse(self.first_entry_read(mark))
            self.assertEqual(second._journal_cache, {})
            self.assertSame(again, value)
            self.assertEqual(again['gaps'], [])

    def test_uncached_large_restore_still_restarts_at_t0_when_owner_refuses_cursor(self):
        with patch.object(owner_module, 'JOURNAL_CACHE_BYTES', 1):
            self.reader().snapshot('ses_epoch', SUMMARY)
            head = self.source.heads['ses_epoch']['revision']
            key = f"owner-evidence/v2/{self.source.epoch['epoch_id']}/ses_epoch/entry/{head:016}"
            raw = self.source.db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()[0]
            self.source.db.execute('UPDATE kv SET value=? WHERE key=?', (raw.replace('"sha256":"', '"sha256":"0', 1), key))
            self.source.db.commit()
            reader = self.reader(); mark = len(self.requests)
            try:
                result = reader.snapshot('ses_epoch', SUMMARY)
            except Exception as error:
                result = error
            self.assertTrue(self.first_entry_read(mark))
            self.assertEqual(reader.transport_stats.get('checkpoint_refused_by_owner'), 1)
            self.assertEqual(reader.checkpoints.stats['deleted'], 1)
            self.assertTrue(isinstance(result, Exception) or result['gaps'])

    def test_a_journal_that_moved_on_continues_from_the_restored_fold(self):
        self.reader().snapshot('ses_epoch', SUMMARY)
        self.source.append(row=self.source.row('after the restart', mid='msg_after'))
        mark = len(self.requests)
        value = self.reader().snapshot('ses_epoch', SUMMARY)
        self.assertFalse(self.first_entry_read(mark))
        self.assertSame(value, self.fresh())

    def test_a_journal_that_is_not_the_one_verified_is_read_from_its_first_entry(self):
        self.reader().snapshot('ses_epoch', SUMMARY)
        # the checkpoint's last entry is rewritten (another chain at the same revision)
        db = self.source.db
        head = self.source.heads['ses_epoch']['revision']
        key = f"owner-evidence/v2/{self.source.epoch['epoch_id']}/ses_epoch/entry/{head:016}"
        raw = db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()[0]
        db.execute('UPDATE kv SET value=? WHERE key=?', (raw.replace('"sha256":"', '"sha256":"0', 1), key)); db.commit()
        reader = self.reader()
        mark = len(self.requests)
        try:
            value = reader.snapshot('ses_epoch', SUMMARY)
        except Exception as error:
            value = error
        self.assertTrue(self.first_entry_read(mark))
        self.assertEqual(reader.transport_stats.get('checkpoint_refused_by_owner'), 1)
        self.assertEqual(reader.checkpoints.stats['deleted'], 1)
        # read from its first entry, the tampered chain is refused as before (never a silent admission)
        self.assertTrue(isinstance(value, Exception) or value['gaps'])

    def test_a_deleted_session_is_verified_as_deleted_after_a_restore(self):
        self.reader().snapshot('ses_epoch', SUMMARY)
        self.source.append(row=self.source.row('message 0', mid='msg_0'), op='delete', event='session.deleted')
        db = self.source.db
        db.execute("DELETE FROM session_v2 WHERE id='ses_epoch'"); db.execute("DELETE FROM event_sequence WHERE aggregate_id='ses_epoch'"); db.commit()
        self.assertSame(self.reader().snapshot('ses_epoch', SUMMARY), self.fresh())

    def test_a_corrupted_or_foreign_checkpoint_is_refused_and_deleted(self):
        self.reader().snapshot('ses_epoch', SUMMARY)
        path = next((self.dir / 'bridge').glob('*.fold'))
        raw = bytearray(path.read_bytes()); raw[-10] ^= 0xFF; path.write_bytes(bytes(raw)); os.chmod(path, 0o600)
        reader = self.reader(); mark = len(self.requests)
        self.assertSame(reader.snapshot('ses_epoch', SUMMARY), self.fresh())
        self.assertEqual(reader.checkpoints.stats['refused'], 1)
        self.assertTrue(self.first_entry_read(mark))
        # written again from the fresh read, then refused under another code/owner binding
        other = self.reader(binding={'code': 'another release'}); mark = len(self.requests)
        self.assertSame(other.snapshot('ses_epoch', SUMMARY), self.fresh())
        self.assertEqual(other.checkpoints.stats['restored'], 0)
        self.assertTrue(self.first_entry_read(mark))

    def test_a_fold_saved_by_other_code_is_never_restored(self):
        state = _Fold('TRUSTED_POST_T0', None)
        fields = dict(state.__dict__); fields.pop('acp_packed')
        with self.assertRaises(ValueError):
            _Fold.restore(fields)
        with self.assertRaises(ValueError):
            _Fold.restore({**state.__dict__, 'unknown_field': 1})

    def test_short_journals_are_not_kept(self):
        F.CHECKPOINT_MIN_ENTRIES = 500
        reader = self.reader(); reader.snapshot('ses_epoch', SUMMARY)
        self.assertEqual(reader.checkpoints.stats['written'], 0)

    def test_directory_and_key_are_private(self):
        reader = self.reader()
        self.assertEqual(os.stat(self.dir / 'bridge').st_mode & 0o077, 0)
        self.assertEqual(os.stat(self.dir / 'bridge' / 'key').st_mode & 0o077, 0)
        os.chmod(self.dir / 'bridge', 0o755)
        with self.assertRaises(ValueError):
            F.FoldCheckpoints(self.dir / 'bridge', binding={})


if __name__ == '__main__':
    unittest.main()
