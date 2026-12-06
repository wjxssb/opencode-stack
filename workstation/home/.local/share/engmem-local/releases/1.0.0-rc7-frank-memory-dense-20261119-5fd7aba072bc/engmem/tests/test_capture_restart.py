"""After a restart capture continues from what each session's last CURRENT commit recorded: an unchanged session is
planned and synced as it was before the restart, without an owner snapshot, and every fence still holds.

2026-11-08 (frank bank, remote owner): after each restart every one of 833 CURRENT sessions was urgent and each sync
re-read its scope as a full owner snapshot (8-35 MB) before finding nothing changed: a 7.4 min first cycle."""
import copy
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from engmem.capture import Capture
from engmem.coordinator import Coordinator
from engmem.privacy import Redactor
from engmem.sources.remote_owner import RemoteOwnerReader
from engmem.tests import test_capture_scheduling as scheduling
from engmem.tests import test_remote_owner


class RestartedCoordinator(unittest.TestCase):
    """Real authenticated HTTP owner with point probes; a new reader and coordinator on the same store, as after a kill."""
    coordinator = test_remote_owner.RemoteOwnerEpochTests.coordinator
    admit_episode = test_remote_owner.RemoteOwnerEpochTests.admit_episode
    assert_withdrawn = test_remote_owner.RemoteOwnerEpochTests.assert_withdrawn

    def setUp(self):
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)
        self.incremental_export = True
        self.probe_endpoint = True
        self.directory = str(self.source.root)

    def restarted(self, first, **settings):
        cfg = copy.deepcopy(first.cfg)
        cfg.update(settings)
        self.remote = RemoteOwnerReader(self.remote.base, 'fixture', expected_identity=copy.deepcopy(self.owner),
                                        epoch=cfg['trusted_memory_epoch'])
        return Coordinator(cfg, first.store, self.remote, Redactor(b'r' * 32))

    def plan(self, coordinator):
        return coordinator.capture_schedule('ses_epoch', self.directory)

    def test_an_unchanged_session_is_planned_and_synced_without_an_owner_snapshot(self):
        first = self.coordinator(); self.admit_episode(first)
        second = self.restarted(first); self.requests.clear()
        with patch('engmem.scope.resolve', side_effect=AssertionError('local scope used')), \
                patch.object(self.remote, 'scope_for', side_effect=AssertionError('full scope snapshot')):
            plan = self.plan(second)
            result = second.sync('ses_epoch', self.directory)
        self.assertEqual(plan['priority'], 'unchanged')
        self.assertIsNotNone(plan['scope_seen_at'])
        self.assertEqual((result['state'], result['path']), ('CURRENT', 'unchanged'))
        self.assertEqual(self.requests, [])  # scope from the owner's fresh probe, as for a commit made by this process
        self.assertEqual(second._scope_probe_reused, 1)

    def test_a_change_while_capture_was_down_is_urgent_and_replayed(self):
        first = self.coordinator(); self.admit_episode(first)
        self.assertEqual(self.plan(self.restarted(first))['priority'], 'unchanged')
        self.source.append(row={**self.source.row('written while capture was down', mid='msg_later'), 'seq': 3})
        second = self.restarted(first)
        self.assertEqual(self.plan(second)['priority'], 'urgent')
        result = second.sync('ses_epoch', self.directory)
        self.assertEqual((result['state'], result['path'], result['inserted']), ('CURRENT', 'replayed', 1))

    def test_a_scope_lost_while_capture_was_down_withdraws_on_the_sessions_turn(self):
        first = self.coordinator(); self.admit_episode(first)
        second = self.restarted(first); self.scope_current = False; self.requests.clear()
        with patch.object(self.remote, 'scope_for', side_effect=AssertionError('planning observed scope')):
            self.assertEqual(self.plan(second)['priority'], 'unchanged')
        self.assertEqual(second.sync('ses_epoch', self.directory)['state'], 'GAP')
        self.assertEqual(self.requests, [], 'the fresh negative attestation decides without transferring history')
        self.assert_withdrawn(second, 'owner_scope_unavailable')

    def test_the_periodic_replay_is_due_from_the_commit_not_from_the_restart(self):
        first = self.coordinator(); self.admit_episode(first)
        age = first.cfg['capture']['full_resync_seconds'] + 30
        with first.store.tx() as db:
            db.execute('UPDATE admission SET updated_at=updated_at-? WHERE session_id=?', (age, 'ses_epoch'))
        second = self.restarted(first); self.requests.clear()
        plan = self.plan(second)
        self.assertEqual(plan['priority'], 'periodic')
        self.assertAlmostEqual(time.monotonic() - plan['last_replay_at'], age, delta=5)
        self.assertAlmostEqual(time.monotonic() - plan['scope_seen_at'], age, delta=5)
        self.assertEqual(second.sync('ses_epoch', self.directory, allow_periodic=False)['path'], 'periodic_deferred')
        self.assertEqual(self.requests, [])
        self.assertEqual(second.sync('ses_epoch', self.directory, allow_periodic=True)['path'], 'replayed')
        self.assertTrue(self.requests)  # the replay reads the journal, as it did before the restart
        self.assertEqual(self.plan(second)['priority'], 'unchanged')

    def test_a_session_is_probed_with_the_ancestors_its_commit_recorded(self):
        first = self.coordinator()
        self.source.session('ses_parent'); self.source.append(sid='ses_parent', row=self.source.row('public parent', sid='ses_parent'))
        self.source.session('ses_epoch', parent='ses_parent')
        self.source.append(row=self.source.row('public child', mid='msg_user'))
        idle = self.source.row('', mid='msg_idle', kind='idle', outcome='success'); idle['seq'] = 2
        self.source.append(row=idle)
        # The first commit learns ancestry; the next binds its complete probe.
        for _ in range(2):self.assertTrue(first.sync('ses_epoch', self.directory)['allowed'])
        _, state = first.store.stream('owner:ses_epoch')
        self.assertEqual(state['ancestors'], ['ses_parent'])
        second = self.restarted(first)
        second.prefetch_probes(['ses_epoch'])
        self.assertEqual(second._cycle_probes['ses_epoch'], state['owner_probe'])
        self.assertEqual(self.plan(second)['priority'], 'unchanged')
        second._cycle_probes = None; self.requests.clear()
        self.assertEqual(second.sync('ses_epoch', self.directory)['path'], 'unchanged')
        self.assertEqual(self.requests, [])
        # A change of the parent alone is seen through the restored ancestry.
        self.source.append(sid='ses_parent', row=self.source.row('/private parent changed', sid='ses_parent'))
        self.assertEqual(self.plan(self.restarted(first))['priority'], 'urgent')

    def test_only_this_epochs_current_commit_for_this_account_is_restored(self):
        first = self.coordinator(); self.admit_episode(first)
        self.assertEqual(self.plan(self.restarted(first))['priority'], 'unchanged')
        other = self.restarted(first, account_id='another-account')
        self.assertEqual(self.plan(other)['priority'], 'urgent')
        self.assertNotIn('ses_epoch', other._admitted)
        # Another session's deletion changes nothing here; one of this session does.
        with first.store.tx() as db:first.store.add_tombstone(db, 'session:ses_other', None, 'owner_session_deleted')
        self.assertEqual(self.plan(self.restarted(first))['priority'], 'unchanged')
        with first.store.tx() as db:first.store.add_tombstone(db, 'session:ses_epoch', None, 'owner_session_deleted')
        self.assertEqual(self.plan(self.restarted(first))['priority'], 'urgent')
        row = first.store.admission('ses_epoch')
        with first.store.tx() as db:
            first.store.set_admission(db, 'ses_epoch', row['scope'], row['owner_revision'], 2, 'LAGGING', 'test',
                                      trust_epoch_id=first.epoch['epoch_id'])
        lagging = self.restarted(first)
        self.assertEqual(self.plan(lagging)['priority'], 'urgent')
        self.assertNotIn('ses_epoch', lagging._admitted)


class RestartedCycle(unittest.TestCase):
    """capture's own cycle after a restart: a new Capture and coordinator on the same store and owner."""
    setUp = scheduling.CaptureScheduling.setUp
    add_session = scheduling.CaptureScheduling.add_session
    add_mutation = scheduling.CaptureScheduling.add_mutation
    remote = scheduling.CaptureScheduling.remote

    def restarted(self):
        with patch('engmem.coordinator.configured_owner_reader', return_value=self.reader):
            self.cap = Capture(self.cfg, self.store, scheduling.API(self.reader, str(self.root)), Redactor(b'r' * 32))

    def test_the_first_cycle_after_a_restart_observes_one_scope_instead_of_every_session(self):
        self.remote(budget=0); self.restarted()
        result = self.cap.cycle()
        self.assertEqual(result['scheduled']['urgent'], 0)
        self.assertEqual(len(self.scoped), 1)  # its rotation turn; before, every session's scope (remote: an owner snapshot)
        self.assertEqual(self.reader.snapshots, [])
        self.assertEqual(self.cap.stats['capture_paths']['unchanged'], 1)
        self.assertEqual({self.store.admission('ses_old_' + str(n))['state'] for n in range(5)}, {'CURRENT'})

    def test_the_rotation_after_a_restart_starts_with_the_scope_observed_longest_ago(self):
        self.remote(budget=0); self.cfg['capture']['full_resync_seconds'] = 3600
        with self.store.tx() as db:
            db.execute("UPDATE admission SET updated_at=updated_at-600 WHERE session_id='ses_old_1'")
        self.restarted()
        self.assertEqual(self.cap.cycle()['scheduled']['urgent'], 0)
        self.assertEqual(self.scoped, ['ses_old_1'])

    def test_a_session_that_changed_while_capture_was_down_is_the_only_urgent_one(self):
        self.remote(budget=0)
        self.add_mutation('ses_old_3', 'user', {'text': 'written while capture was down'})
        self.restarted()
        self.assertEqual(self.cap.cycle()['scheduled']['urgent'], 1)
        self.assertTrue(any(r['content'] == 'written while capture was down' for r in self.store.session_records('ses_old_3')))


class CountingStore:
    def __init__(self):
        self.reads = 0

    def counts(self):
        self.reads += 1
        return {'evidence_total': self.reads}

    def q(self, sql, args=()):
        return []


class BridgeStatusCounts(unittest.TestCase):
    def test_status_reads_the_store_wide_counts_at_most_once_a_minute(self):
        from engmem import bridge
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        b = bridge.Bridge.__new__(bridge.Bridge)
        b.cfg = {'state_dir': tmp.name, 'retrieval': {}}
        b.store = CountingStore(); b.code = b.sop = b.epoch = None
        b.hs = Mock(); b.hs.health.return_value = (True, None)
        b.metrics = Mock(); b.metrics.snapshot.return_value = {}
        b.health = lambda files, ok: {'state': 'HEALTHY'}
        before = time.time()
        with patch('engmem.engine_status.collect', return_value={}):
            first, second = b.status(), b.status()
        self.assertEqual(b.store.reads, 1)
        self.assertEqual(first['canonical'], second['canonical'])
        self.assertGreaterEqual(second['canonical_at'], before)


if __name__ == '__main__':
    unittest.main()
