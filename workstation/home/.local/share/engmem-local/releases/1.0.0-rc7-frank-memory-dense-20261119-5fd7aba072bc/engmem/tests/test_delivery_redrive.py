"""A stuck retain gets one more run only when nothing can have been stored unseen; a real job ledger and outbox, no models."""
import json
import time
import unittest

from engmem.delivery_redrive import judge, run
from engmem.deliver import Deliverer, bank_id
from engmem.job_budget import JobLedger, JobLimits, JobStopped, payload_hash
from engmem.tests import test_coordinator as T

SID = 'ses_test'


class FakeEngine:
    def __init__(self):
        self.status = {}
        self.default = 'failed'

    def request(self, method, path, body=None, **kwargs):
        return 200, {'status': self.status.get(path.rsplit('/', 1)[-1], self.default)}


class Fixture:
    setUp_base, add, sync = T.CoordinatorBoundary.setUp, T.CoordinatorBoundary.add, T.CoordinatorBoundary.sync

    def setUp(self):
        self.setUp_base()
        self.jobs = JobLedger(self.root / 'jobs.db', allowed_root=self.root)
        self.engine = FakeEngine()
        self.add('msg_user', 'user', {'text': 'Remember port 19357'}, 1)
        self.add('msg_idle', 'idle', {'outcome': 'success'}, 2)
        self.sync()
        self.d = dict(self.store.q("SELECT * FROM deliveries WHERE action='retain'")[0])
        self.d['body'] = json.loads(self.d['body_json'])
        meta = self.d['body']['metadata']
        h = self.cfg['hindsight']
        self.bank = bank_id(h['service_instance_id'], meta['scope'], 'episodes', h['privacy_epoch'], trust_epoch_id=self.receipt['epoch_id'])

    def stick(self, state='quarantined', attempts=6):
        with self.store.tx() as db:
            db.execute('UPDATE deliveries SET state=?, attempts=?, dispatch_started_at=1 WHERE delivery_id=?', (state, attempts, self.d['delivery_id']))
        self.d.update(state=state, attempts=attempts)

    def job(self, attempt, state, old=True):
        jobs = self.jobs
        job = Deliverer._job_id(self.bank, self.d['delivery_id'], attempt)
        h = payload_hash({'x': attempt})
        jobs.create(job, self.bank, 'retain', JobLimits(1, 2, 100, 100, time.time() + 60), h)
        if state == 'FAILED':
            jobs.fail(job, 'known')
        elif state == 'UNKNOWN':
            r = jobs.reserve_round(job, 'first', h)
            fence = jobs.start_round(job, r['round_id'], 'fixture')
            call = jobs.reserve_call(job, r['round_id'], h, 10, 10, fence=fence)
            jobs.authorize_dispatch(job, call['reservation_id'], h)
            with self.assertRaises(JobStopped):
                jobs.unknown(job, call['reservation_id'], 'fixture_unknown')
        return job

    def verdict(self, now=None):
        def operation(bank, d, attempt):
            return self.engine.status.get(attempt, self.engine.default)
        return judge(self.store, self.jobs, operation, self.d, self.receipt, self.cfg['hindsight'], now or time.time() + 3600)

    def run_it(self, **kw):
        return run(self.cfg, store=self.store, jobs=self.jobs, hs=self.engine, now=time.time() + 3600, **kw)


class Judge(Fixture, unittest.TestCase):
    def test_attempts_that_stored_nothing_are_released_and_the_row_redriven(self):
        self.stick()
        self.job(1, 'FAILED')
        self.job(2, 'UNKNOWN')
        self.assertEqual(self.verdict(), ('redrive', 'quarantined', [2]))

    def test_an_operation_that_completed_is_never_redriven(self):
        self.stick()
        self.job(1, 'UNKNOWN')
        self.engine.status[1] = 'completed'
        self.assertEqual(self.verdict()[:2], ('hold', 'operation_completed'))

    def test_an_operation_still_running_is_never_redriven(self):
        self.stick()
        self.job(1, 'FAILED')
        self.engine.status[1] = 'processing'
        self.assertEqual(self.verdict()[:2], ('hold', 'operation_processing'))

    def test_an_unknown_call_inside_its_window_waits(self):
        self.stick()
        self.job(1, 'UNKNOWN')
        self.assertEqual(self.verdict(now=time.time())[:2], ('hold', 'call_window_open'))

    def test_an_unknown_call_the_engine_has_no_operation_for_waits(self):
        self.stick()
        self.job(1, 'UNKNOWN')
        self.engine.default = None
        self.assertEqual(self.verdict()[:2], ('hold', 'unknown_call_without_an_operation'))

    def test_a_row_of_an_old_revision_is_retired(self):
        self.stick()
        with self.store.tx() as db:
            db.execute("UPDATE episodes SET revision='newer'")
        self.assertEqual(self.verdict()[:2], ('retire', 'newer_revision'))

    def test_a_row_of_a_deleted_episode_is_retired(self):
        self.stick()
        with self.store.tx() as db:
            db.execute("UPDATE episodes SET status='deleted'")
        self.assertEqual(self.verdict()[:2], ('retire', 'episode_gone'))

    def test_a_session_not_current_waits(self):
        self.stick()
        row = self.store.admission(SID)
        with self.store.tx() as db:
            self.store.set_admission(db, SID, row['scope'], row['owner_revision'], 2, 'GAP', 'x', trust_epoch_id=self.receipt['epoch_id'])
        self.assertEqual(self.verdict()[:2], ('hold', 'session_not_current'))


class Apply(Fixture, unittest.TestCase):
    def state(self):
        return self.store.delivery(self.d['delivery_id'])['state']

    def test_the_dry_run_changes_nothing(self):
        self.stick()
        self.job(1, 'UNKNOWN')
        report = self.run_it()
        self.assertEqual((report['redrive'], report['done']), (1, 0))
        self.assertEqual(self.state(), 'quarantined')

    def test_a_redriven_row_passes_the_worker_s_barrier(self):
        self.stick()
        self.job(1, 'UNKNOWN')
        self.job(2, 'FAILED')
        report = self.run_it(apply=True)
        self.assertEqual((report['done'], self.state()), (1, 'retry'))
        worker = Deliverer.__new__(Deliverer)
        worker.store, worker.jobs = self.store, self.jobs
        row = dict(self.store.q('SELECT * FROM deliveries WHERE delivery_id=?', (self.d['delivery_id'],))[0])
        self.assertIsNone(worker._prior_job_barrier(self.bank, row))
        again = self.run_it()
        self.assertEqual(again['redrive'], 0)

    def test_a_dead_letter_is_redriven_too(self):
        self.stick('deadletter')
        self.run_it(apply=True)
        self.assertEqual(self.state(), 'retry')

    def test_a_retired_row_leaves_the_outbox_on_the_record(self):
        self.stick()
        with self.store.tx() as db:
            db.execute("UPDATE episodes SET status='deleted'")
        self.run_it(apply=True)
        self.assertEqual(self.state(), 'superseded')
        reason = json.loads(self.store.q('SELECT detail_json FROM reconciliations')[0][0])
        self.assertEqual(reason['receipt']['why'], 'episode_gone')

    def test_an_episode_with_no_live_delivery_is_enqueued_again(self):
        with self.store.tx() as db:
            db.execute("UPDATE deliveries SET state='superseded'")
        report = self.run_it(apply=True)
        self.assertEqual((report['enqueue'], report['done']), (1, 1))
        self.assertEqual(self.store.q("SELECT count(*) FROM deliveries WHERE state='pending'")[0][0], 1)
        self.assertEqual(self.run_it()['enqueue'], 0)


if __name__ == '__main__':
    unittest.main()


class Automatic(Fixture, unittest.TestCase):
    def worker(self):
        worker = Deliverer.__new__(Deliverer)
        worker.store, worker.jobs, worker.hs, worker.h, worker.stats = self.store, self.jobs, self.engine, self.cfg['hindsight'], {}
        worker.d = {}
        return worker

    def state(self):
        return self.store.q('SELECT state FROM deliveries WHERE delivery_id=?', (self.d['delivery_id'],))[0][0]

    def test_a_stuck_retain_comes_back_by_itself_and_each_time_later(self):
        self.stick()
        self.job(1, 'FAILED')
        worker = self.worker()
        now = time.time()
        with self.store.tx() as db:
            db.execute('UPDATE deliveries SET updated_at=? WHERE delivery_id=?', (now - Deliverer.REDRIVE_FIRST_S + 60, self.d['delivery_id']))
        self.assertEqual(worker.auto_redrive(now=now), 0)
        self.assertEqual(self.state(), 'quarantined')
        worker._redrive_at = 0
        self.assertEqual(worker.auto_redrive(now=now + 120), 1)
        self.assertEqual(self.state(), 'retry')
        self.assertEqual(worker.stats['auto_redrive'], 1)
        # It fails again: twice the wait now.
        self.stick()
        with self.store.tx() as db:
            db.execute('UPDATE deliveries SET updated_at=? WHERE delivery_id=?', (now, self.d['delivery_id']))
        worker._redrive_at = 0
        self.assertEqual(worker.auto_redrive(now=now + Deliverer.REDRIVE_FIRST_S + 60), 0)
        worker._redrive_at = 0
        self.assertEqual(worker.auto_redrive(now=now + 2 * Deliverer.REDRIVE_FIRST_S + 60), 1)

    def test_what_may_have_been_stored_is_left_alone(self):
        self.stick()
        self.job(1, 'UNKNOWN')
        self.engine.default = 'completed'
        worker = self.worker()
        with self.store.tx() as db:
            db.execute('UPDATE deliveries SET updated_at=1 WHERE delivery_id=?', (self.d['delivery_id'],))
        self.assertEqual(worker.auto_redrive(), 0)
        self.assertEqual(self.state(), 'quarantined')

    def test_it_runs_at_most_every_ten_minutes(self):
        worker = self.worker()
        worker.auto_redrive(now=1000.0 + Deliverer.REDRIVE_EVERY_S)
        at = worker._redrive_at
        worker.auto_redrive(now=at + 5)
        self.assertEqual(worker._redrive_at, at)
