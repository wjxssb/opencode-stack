"""Restart paths (2026-10-21): a large session with no verified fold answers automatic recall at once while its read
runs in the background (and is restored from a checkpoint when one exists); the background read also fills the
turn-start privacy memo; capture stops within its current owner request, never by SIGKILL, and a cancelled read
withdraws nothing."""
import threading
import time
import unittest
import unittest.mock

from engmem import bridge as B
from engmem.coordinator import OWNER_UNREACHABLE, OwnerUnreachable
from engmem.sources.owner import OwnerExportError
from engmem.tests import test_recall_lock_priority as lock
from engmem.tests import test_remote_owner


class WarmingColdLargeSessions(unittest.TestCase):
    def setUp(self):
        from engmem.tests.test_recall_fence import BridgeRecallFence
        self.fx = BridgeRecallFence(); self.fx.setUp()
        self.bridge = self.fx.bridge
        self.gate = threading.Event()
        self.bridge.owner = B.SessionAffineOwner(lock.Reader(0, {}), lambda: lock.Reader(0, {}))
        self.bridge.owner.__dict__['is_heavy'] = lambda sid: sid != 'ses_small'
        self.bridge._scope = lambda directory, sid: (self.gate.wait(5), self.fx.scope)[1]
        self.addCleanup(self.gate.set)
        self.addCleanup(lambda: setattr(B._recall_deadline, 'at', None))

    def test_a_cold_large_session_is_warmed_in_the_background_and_answered_at_once(self):
        self.assertTrue(self.bridge._warming_cold('ses_big', '/w'))
        self.assertEqual(self.bridge.__dict__.get('_warming'), 'ses_big')
        self.assertTrue(self.bridge._warming_cold('ses_big', '/w'))  # still warming: still answered at once

    def test_small_warm_refused_or_checkpointed_sessions_take_the_normal_path(self):
        self.assertFalse(self.bridge._warming_cold('ses_small', '/w'))
        self.bridge.owner.__dict__['warm'] = lambda sid: sid == 'ses_warm'
        self.assertFalse(self.bridge._warming_cold('ses_warm', '/w'))
        self.bridge.owner.__dict__['failed_scope'] = lambda sid: 'remote_owner_scope_unavailable'
        self.assertFalse(self.bridge._warming_cold('ses_gap', '/w'))  # its warm read is refused: no silent "warming" forever
        self.bridge.owner.__dict__['failed_scope'] = lambda sid: None
        store = type('C', (), {'_path': lambda self, sid: type('P', (), {'exists': lambda self: True})()})()
        self.bridge.owner.reader_for('ses_kept').checkpoints = store
        self.assertFalse(self.bridge._warming_cold('ses_kept', '/w'))  # restorable: the recall itself restores it

    def test_the_background_read_also_fills_the_turn_start_privacy_memo(self):
        self.bridge.epoch = {'epoch_id': 'fixture'}
        self.bridge.owner.__dict__['snapshot'] = lambda sid, consumer=None: {'privacy_inputs': [{'text': 'public line'}]}
        self.gate.set()
        self.bridge._warm_later('ses_big', '/w')
        for _ in range(300):
            if not self.bridge.__dict__.get('_warming'):
                break
            time.sleep(.01)
        self.assertEqual(len(self.bridge._turn_privacy_judge()._memo), 1)


class CaptureStops(unittest.TestCase):
    def setUp(self):
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)

    coordinator = test_remote_owner.RemoteOwnerEpochTests.coordinator
    admit_episode = test_remote_owner.RemoteOwnerEpochTests.admit_episode

    def capture(self, coordinator):
        from engmem.tests.test_incremental_export import CaptureUnfinishedReads
        return CaptureUnfinishedReads.capture(self, coordinator)

    def test_a_stop_request_ends_the_cycle_at_the_next_session_and_withdraws_nothing(self):
        coordinator = self.coordinator(); self.admit_episode(coordinator)
        capture = self.capture(coordinator)
        capture.stop_event = threading.Event(); capture.stop_event.set()
        with unittest.mock.patch.object(coordinator, 'sync', side_effect=AssertionError('synced while stopping')):
            result = capture._owner_cycle()
        self.assertEqual(result['errors'], [])
        self.assertEqual(capture.stats['skipped_for_stop'], 1)
        self.assertEqual(coordinator.store.admission('ses_epoch')['state'], 'CURRENT')

    def test_a_cancelled_owner_read_is_unfinished_not_a_gap(self):
        coordinator = self.coordinator(); self.admit_episode(coordinator)
        self.assertIn('remote_owner_cancelled', OWNER_UNREACHABLE)
        self.remote.cancel = threading.Event(); self.remote.cancel.set()
        with self.assertRaisesRegex(OwnerExportError, 'remote_owner_cancelled'):
            self.remote._request('/api/experimental/owner/identity')
        capture = self.capture(coordinator)
        capture._owner_cycle()
        self.assertEqual(coordinator.store.admission('ses_epoch')['state'], 'CURRENT')
        self.assertEqual(coordinator.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0], 0)

    def test_a_read_in_progress_stops_at_its_next_response_chunk(self):
        coordinator = self.coordinator(); self.admit_episode(coordinator)
        self.remote.cancel = threading.Event()
        real = self.remote._opener.open
        def slow_open(request, timeout=None):
            response = real(request, timeout=timeout)
            self.remote.cancel.set()  # SIGTERM arrives while the response is being read
            return response
        self.remote._opener.open = slow_open
        with self.assertRaisesRegex(OwnerExportError, 'remote_owner_cancelled'):
            self.remote._request('/api/experimental/owner/identity')


if __name__ == '__main__':
    unittest.main()
