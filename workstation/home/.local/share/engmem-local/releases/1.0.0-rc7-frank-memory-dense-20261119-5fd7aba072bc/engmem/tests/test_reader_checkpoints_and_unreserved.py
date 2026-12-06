"""2026-10-22: a restarted gate rebuilt a 7.5 MB session's verified fold cold inside a retain's reserve call (35 s,
663 MB), past Hindsight's 20 s reserve limit, and the retain failed without reaching a model; deliver's own owner
reader pays the same cold fold (it was OOM-killed six times on that session on 10-21). Their readers now keep verified
folds across restarts like capture's and the bridge's (restored: ~3 s), and an attempt whose job failed before any call
was reserved - nothing reached a model - does not count toward the retry limit: it is a wait per
delivery. Real SQLite outbox and job ledger; owner readers and Hindsight are stubbed; no network."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from engmem import config, fold_checkpoint, remote_selection
from engmem.deliver import Deliverer
from engmem.job_budget import JobLedger, JobLimits, payload_hash
from engmem.tests import test_delivery_unknown_replay as replay


def fake_reader():
    return SimpleNamespace(remote=True, epoch={'epoch_id': 'memepoch_fixture'}, owner_id='owner_fixture')


class ReaderCheckpoints(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name) / 'bank' / 'state'; self.state.mkdir(parents=True)
        remote_selection._READERS.clear(); self.addCleanup(remote_selection._READERS.clear)

    def test_the_gates_shared_reader_keeps_folds_in_the_banks_gate_store(self):
        registry = self.state / 'infrastructure-owner-service.json'
        binding = {'owner': {'owner_id': 'owner_fixture'}, 'continuation': None}
        with patch('engmem.sources.remote_owner.RemoteOwnerReader.from_registry', return_value=fake_reader()) as made, \
             patch('engmem.sources.remote_owner.identity_key', side_effect=lambda owner: owner):
            reader = remote_selection._shared_reader(registry, binding, {'epoch_id': 'memepoch_fixture'})
            again = remote_selection._shared_reader(registry, binding, {'epoch_id': 'memepoch_fixture'})
        self.assertIs(reader, again); self.assertEqual(made.call_count, 1)  # one reader, kept warm across jobs
        self.assertIsInstance(reader.checkpoints, fold_checkpoint.FoldCheckpoints)
        self.assertEqual(reader.checkpoints.dir, self.state / 'fold-checkpoints' / 'gate')

    def test_attach_dir_needs_a_remote_reader_with_an_epoch(self):
        self.assertIsNone(fold_checkpoint.attach_dir(SimpleNamespace(remote=False, epoch={'x': 1}, owner_id='o'), self.state / 'x'))
        self.assertIsNone(fold_checkpoint.attach_dir(SimpleNamespace(remote=True, epoch=None, owner_id='o'), self.state / 'x'))
        reader = fake_reader()
        self.assertIsNotNone(fold_checkpoint.attach_dir(reader, self.state / 'fold-checkpoints' / 'deliver'))
        self.assertEqual(reader.checkpoints.dir, self.state / 'fold-checkpoints' / 'deliver')

    def test_checkpoints_are_bound_to_the_fold_code_not_the_whole_release(self):
        # A memory release that leaves the fold code alone keeps every checkpoint valid (2026-10-22: five releases in
        # one morning, each one made every reader rebuild long sessions cold).
        store = fold_checkpoint.attach_dir(fake_reader(), self.state / 'fold-checkpoints' / 'gate')
        binding = json.loads(store.binding)
        self.assertEqual(binding['fold_code'], fold_checkpoint.fold_code_digest())
        self.assertNotIn('code', binding)
        self.assertEqual(set(fold_checkpoint.FOLD_CODE), {'sources/owner.py', 'sources/remote_owner.py', 'sources/integrity.py'})
        with patch.object(fold_checkpoint, 'FOLD_CODE', fold_checkpoint.FOLD_CODE[:2]):
            self.assertNotEqual(fold_checkpoint.fold_code_digest(), binding['fold_code'])  # each fold module counts

    def test_delivers_owner_reader_keeps_folds_in_the_deliver_store(self):
        root = self.state.parent.parent
        cfg = config.load(root / 'absent-config.json')
        cfg['hindsight'].update(service_instance_id='checkpoint-fixture', privacy_epoch=2)
        cfg['state_dir'] = str(self.state)
        cfg['llm_gate'].update(require_jobs=True, job_ledger_path=str(root / 'jobs.db'), job_ledger_root=str(root))
        store = Mock(); store.trusted_epoch.return_value = {'epoch_id': 'memepoch_fixture'}
        reader = fake_reader()
        with patch('engmem.coordinator.configured_owner_reader', return_value=reader):
            worker = Deliverer(cfg, store, Mock())
        self.assertIs(worker.owner, reader)
        self.assertIsInstance(reader.checkpoints, fold_checkpoint.FoldCheckpoints)
        self.assertEqual(reader.checkpoints.dir.name, 'deliver')
        self.assertEqual(reader.checkpoints.dir.parent.name, 'fold-checkpoints')


class UnreservedAttempts(unittest.TestCase):
    setUp = replay.DeliveryUnknownReplayTests.setUp
    claim = replay.DeliveryUnknownReplayTests.claim
    state = replay.DeliveryUnknownReplayTests.state

    def job(self, d, attempt, *, calls=0, status='FAILED'):
        bank, _, body = self.worker._item({**d, 'attempts': attempt})
        job = self.worker._job_id(bank, d['delivery_id'], attempt); jobs = self.worker.jobs
        jobs.create(job, bank, 'retain', JobLimits(1, 2, 100, 100, time.time() + 60), payload_hash(body))
        if calls:
            r = jobs.reserve_round(job, 'first', payload_hash(body)); fence = jobs.start_round(job, r['round_id'], 'fixture')
            jobs.reserve_call(job, r['round_id'], payload_hash(body), 10, 10, fence=fence)
        if status == 'FAILED':
            jobs.fail(job, 'worker_RuntimeError')
        return bank, job

    def test_ledger_knows_a_job_that_failed_before_any_call(self):
        d = self.claim(attempt=3)
        _, unreserved = self.job(d, 1)
        _, reserved = self.job(d, 2, calls=1)
        _, running = self.job(d, 3, status='ACTIVE')
        jobs = self.worker.jobs
        self.assertTrue(jobs.failed_before_any_call(unreserved))
        self.assertFalse(jobs.failed_before_any_call(reserved))
        self.assertFalse(jobs.failed_before_any_call(running))
        self.assertFalse(jobs.failed_before_any_call('retain:' + 'f' * 64))

    def test_unreserved_failures_are_all_free(self):
        d = self.claim(attempt=5)
        for attempt in range(1, 6):
            bank, _ = self.job(d, attempt)
        self.assertEqual(self.worker._free_attempts(bank, {**d, 'attempts': 5}), 5)

    def submit_then_fail(self, d, *, reserve_call):
        """Hindsight's side of attempt d: optionally reserve a call, then the job fails (its worker raised)."""
        bank, _, body = self.worker._item(d)
        job = self.worker._job_id(bank, d['delivery_id'], d['attempts']); jobs = self.worker.jobs
        def submit(*args, **kwargs):
            if reserve_call:
                r = jobs.reserve_round(job, 'first', payload_hash(body)); fence = jobs.start_round(job, r['round_id'], 'fixture')
                jobs.reserve_call(job, r['round_id'], payload_hash(body), 10, 10, fence=fence)
            jobs.fail(job, 'worker_RuntimeError')
            return 202, {}
        self.backend.request.side_effect = submit
        self.worker.readback = lambda *args: {'status': 'failed'}

    def refused(self, attempt):
        d = self.claim(attempt=attempt)
        for earlier in range(1, attempt):
            self.job(d, earlier)
        self.submit_then_fail(d, reserve_call=False)
        self.assertEqual(self.worker.deliver_one(d), 'retry')
        row = self.worker.store.q('SELECT available_at,updated_at,state FROM deliveries WHERE delivery_id=?', (d['delivery_id'],))[0]
        self.assertEqual(row[2], 'retry')
        return row[0] - row[1]

    def test_a_refused_lane_waits_a_little_at_first(self):
        self.assertLess(self.refused(1), 60)

    def test_a_lane_that_keeps_refusing_is_still_only_a_longer_wait(self):
        self.assertAlmostEqual(self.refused(9), Deliverer.REFUSED_WAIT_S, delta=2)

    def test_refused_waits_end_after_a_day_where_they_can_be_seen(self):
        d = self.claim(attempt=Deliverer.REFUSED_FREE_MAX + self.worker.store.max_attempts + 1)
        for earlier in range(1, d['attempts']):
            self.job(d, earlier)
        self.submit_then_fail(d, reserve_call=False)
        self.assertIn(self.worker.deliver_one(d), ('deadletter', 'quarantined'))

    def test_an_engine_500_with_no_operation_is_a_wait_not_a_quarantine(self):
        from engmem.deliver import BackendError
        d = self.claim(attempt=1)
        self.backend.request.side_effect = BackendError(500)
        self.worker.readback = lambda *args: {'status': 'not_found'}
        self.assertEqual(self.worker.deliver_one(d), 'retry')
        bank, _, _ = self.worker._item(d)
        job = self.worker._job_id(bank, d['delivery_id'], d['attempts'])
        self.assertTrue(self.worker.jobs.failed_before_any_call(job))

    def test_an_engine_500_that_has_an_operation_stays_unknown(self):
        from engmem.deliver import BackendError
        d = self.claim(attempt=1)
        self.backend.request.side_effect = BackendError(500)
        self.worker.readback = lambda *args: {'status': 'processing'}
        with self.assertRaises(BackendError):
            self.worker.deliver_one(d)

    def test_a_last_attempt_whose_reserve_failed_is_retried_not_quarantined(self):
        d = self.claim(attempt=6)  # the last of max_attempts
        self.job(d, 5)  # attempt 5 failed before reserving a call, as on 2026-10-22 08:04:52
        self.submit_then_fail(d, reserve_call=False)  # and so does this one
        self.assertEqual(self.worker.deliver_one(d), 'retry')
        row = self.state(d)
        self.assertEqual((row['state'], row['last_error']), ('retry', 'retain_failed'))

    def test_a_failure_after_a_reserved_call_still_counts(self):
        d = self.claim(attempt=6)
        self.job(d, 5, calls=1)
        self.submit_then_fail(d, reserve_call=True)
        self.assertNotEqual(self.worker.deliver_one(d), 'retry')


if __name__ == '__main__':
    unittest.main()
