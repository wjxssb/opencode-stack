"""A retain dead-lettered only because its worker kept dying before dispatch gets one more run once the worker has proven
healthy (it acked a retain since it started); a superseded, deleted, other-epoch, dispatched or otherwise failed dead
letter is never revived, and a row is requeued at most once. 2026-10-21 02:32-03:21: deliver was OOM-killed six times
while holding one episode's lease; every lease expired with nothing sent, the claim sweep dead-lettered the row, and
that session's latest episode never reached memory. The attempt count is kept (attempt numbers name job identities), so
the run is a new attempt and a worker that still dies dead-letters it again at once. An operator redrive (one more run
for a quarantined or dead-lettered retain) is refused unless every attempt that reached Hindsight ended FAILED and the
episode is still current. Real SQLite outbox and job ledger; no network."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from engmem import config
from engmem.deliver import Deliverer
from engmem.scope import resolve
from engmem.job_budget import JobLedger, JobLimits, payload_hash
from engmem.store import LeaseConflict, Store

EPOCH = 'trust-epoch-fixture'


class CrashRequeue(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name); self.store = Store(self.root / 'store.db'); self.addCleanup(self.store.close)
        cfg = config.load(self.root / 'absent-config.json')
        cfg['hindsight'].update(service_instance_id='crash-requeue-fixture', privacy_epoch=2)
        self.scope = resolve('candidate', str(self.root), git=False).as_dict()
        self.worker = Deliverer(cfg, self.store, Mock())
        self.worker.epoch = {'epoch_id': EPOCH}
        self.worker.stats['acked'] = 1  # this worker has delivered since it started

    def episode(self, eid='ep_fixture', revision='rev1', status='current', epoch=EPOCH):
        ep = {'episode_id': eid, 'session_id': 'ses_fixture', 'scope_key': 'scope', 'closing_ref': 'closing:' + eid,
              'revision': revision, 'member_ids': [], 'doc': {'trust_epoch_id': epoch}, 'status': status}
        with self.store.tx() as db:
            self.store.upsert_episode(db, ep)

    def dead_letter(self, eid='ep_fixture', revision='rev1', epoch=EPOCH, error='lease_expired_before_dispatch',
                    dispatched=False):
        body = {'text': 'retained ' + eid, 'member_ids': [],
                'metadata': {'scope': self.scope, 'episode_id': eid, 'revision': revision, 'trust_epoch_id': epoch}}
        with self.store.tx() as db:
            did = self.store.enqueue(db, 'episodes', 'retain', eid, body)
            db.execute("UPDATE deliveries SET state='deadletter', attempts=6, last_error=?, dispatch_started_at=? "
                       "WHERE delivery_id=?", (error, time.time() if dispatched else None, did))
        return did

    def row(self, did):
        return dict(self.store.q('SELECT * FROM deliveries WHERE delivery_id=?', (did,))[0])

    def expire_lease(self, did):
        with self.store.tx() as db:
            db.execute('UPDATE deliveries SET lease_until=? WHERE delivery_id=?', (time.time() - 1, did))

    # --------------------------------------------------------------------------------------------------- store
    def test_store_requeues_once_keeping_the_attempt_count(self):
        did = self.dead_letter()
        self.store.requeue_after_crashes(did)
        row = self.row(did)
        self.assertEqual((row['state'], row['attempts'], row['lease_token'], row['lease_until']), ('retry', 6, None, None))
        with self.assertRaisesRegex(LeaseConflict, 'already requeued'):
            with self.store.tx() as db:
                db.execute("UPDATE deliveries SET state='deadletter', last_error='lease_expired_before_dispatch'")
            self.store.requeue_after_crashes(did)

    def test_store_never_requeues_a_dispatched_or_otherwise_failed_dead_letter(self):
        for did in (self.dead_letter('ep_a', dispatched=True),
                    self.dead_letter('ep_b', error='BackendError:delivery_epoch_or_episode_not_current'),
                    self.dead_letter('ep_c', error='retain_failed')):
            with self.assertRaises(LeaseConflict):
                self.store.requeue_after_crashes(did)
            self.assertEqual(self.row(did)['state'], 'deadletter')

    # -------------------------------------------------------------------------------------------------- worker
    def test_worker_requeues_the_current_revision_as_a_new_attempt(self):
        self.episode(); did = self.dead_letter()
        self.assertEqual(self.worker.requeue_crash_dead_letters(), 1)
        self.assertEqual((self.row(did)['state'], self.row(did)['attempts']), ('retry', 6))
        claimed = self.store.claim('component', limit=1)
        self.assertEqual((claimed[0]['delivery_id'], claimed[0]['attempts']), (did, 7))  # a new job identity

    def test_worker_needs_health_evidence_first(self):
        self.episode(); did = self.dead_letter()
        self.worker.stats['acked'] = 0
        self.assertEqual(self.worker.requeue_crash_dead_letters(), 0)
        self.assertEqual(self.row(did)['state'], 'deadletter')

    def test_superseded_deleted_and_other_epoch_rows_are_never_revived(self):
        self.episode('ep_new', revision='rev2'); superseded = self.dead_letter('ep_new', revision='rev1')
        self.episode('ep_gone', status='deleted'); deleted = self.dead_letter('ep_gone')
        self.episode('ep_old', epoch='older-epoch'); old_epoch = self.dead_letter('ep_old', epoch='older-epoch')
        missing = self.dead_letter('ep_unknown')
        self.assertEqual(self.worker.requeue_crash_dead_letters(), 0)
        for did in (superseded, deleted, old_epoch, missing):
            self.assertEqual(self.row(did)['state'], 'deadletter')

    def test_passes_are_rate_limited(self):
        self.episode('ep_one'); self.dead_letter('ep_one')
        self.assertEqual(self.worker.requeue_crash_dead_letters(), 1)
        self.episode('ep_two'); two = self.dead_letter('ep_two')
        self.assertEqual(self.worker.requeue_crash_dead_letters(), 0)
        self.assertEqual(self.row(two)['state'], 'deadletter')
        self.worker._crash_requeue_at -= self.worker.CRASH_REQUEUE_SECONDS
        self.assertEqual(self.worker.requeue_crash_dead_letters(), 1)

    def test_a_worker_that_still_dies_dead_letters_it_again_and_it_is_not_revived_twice(self):
        self.episode(); did = self.dead_letter()
        self.worker.requeue_crash_dead_letters()
        self.store.claim('component', limit=1); self.expire_lease(did)  # the one more run dies before dispatch too
        self.store.claim('sweeper', limit=0)
        self.assertEqual((self.row(did)['state'], self.row(did)['last_error']), ('deadletter', 'lease_expired_before_dispatch'))
        self.worker._crash_requeue_at -= self.worker.CRASH_REQUEUE_SECONDS
        self.assertEqual(self.worker.requeue_crash_dead_letters(), 0)
        self.assertEqual(self.row(did)['state'], 'deadletter')

    # ------------------------------------------------------------------------------------------------- redrive
    def with_jobs(self, did, statuses):
        """Jobs for attempts 1..n of did, ending in the given statuses (FAILED, ACTIVE, COMPLETED or AMBIGUOUS)."""
        self.worker.jobs = jobs = JobLedger(self.root / 'jobs.db', allowed_root=self.root)
        row = self.row(did); d = {**row, 'body': __import__('json').loads(row['body_json'])}
        bank = self.worker._item(d, check_admission=False)[0]
        for attempt, status in enumerate(statuses, 1):
            job = self.worker._job_id(bank, did, attempt)
            jobs.create(job, bank, 'retain', JobLimits(1, 2, 100, 100, time.time() + 60), payload_hash(d['body']))
            if status == 'FAILED':
                jobs.fail(job, 'worker_RuntimeError')
            elif status in ('COMPLETED', 'AMBIGUOUS'):
                r = jobs.reserve_round(job, 'first', payload_hash(d['body'])); fence = jobs.start_round(job, r['round_id'], 'f')
                call = jobs.reserve_call(job, r['round_id'], payload_hash(d['body']), 10, 10, fence=fence)
                jobs.authorize_dispatch(job, call['reservation_id'], payload_hash(d['body']))
                if status == 'COMPLETED':
                    jobs.settle(job, call['reservation_id'], 10, 10); jobs.finish_round(job, r['round_id'], fence); jobs.complete(job)
                else:
                    try: jobs.unknown(job, call['reservation_id'], 'fixture_unknown')
                    except Exception: pass
        with self.store.tx() as db:
            db.execute("UPDATE deliveries SET state='quarantined', attempts=?, last_error='retain_failed' WHERE delivery_id=?",
                       (len(statuses), did))

    def test_redrive_runs_a_quarantined_retain_once_more_and_records_it(self):
        self.episode(); did = self.dead_letter()
        self.with_jobs(did, ['FAILED', 'FAILED', 'FAILED'])
        self.worker.redrive(did, 'cause fixed: output cap failover')
        row = self.row(did)
        self.assertEqual((row['state'], row['attempts']), ('retry', 3))
        self.assertEqual(self.store.q("SELECT count(*) FROM reconciliations WHERE delivery_id=? AND "
                                      "json_extract(detail_json,'$.reason')='operator_redrive'", (did,))[0][0], 1)

    def test_redrive_refuses_when_anything_could_have_been_stored_or_is_running(self):
        for status in ('ACTIVE', 'COMPLETED', 'AMBIGUOUS'):
            with self.subTest(status=status):
                eid = 'ep_' + status.lower(); self.episode(eid); did = self.dead_letter(eid)
                self.with_jobs(did, ['FAILED', status])
                with self.assertRaisesRegex(ValueError, 'redrive_attempt_2'):
                    self.worker.redrive(did, 'x')
                self.assertEqual(self.row(did)['state'], 'quarantined')

    def test_redrive_refuses_a_stale_episode_or_a_live_row(self):
        self.episode('ep_new', revision='rev2'); stale = self.dead_letter('ep_new', revision='rev1')
        self.with_jobs(stale, ['FAILED'])
        with self.assertRaisesRegex(ValueError, 'redrive_episode_not_current'):
            self.worker.redrive(stale, 'x')
        self.episode('ep_live'); live = self.dead_letter('ep_live')
        with self.store.tx() as db:
            db.execute("UPDATE deliveries SET state='retry' WHERE delivery_id=?", (live,))
        with self.assertRaisesRegex(ValueError, 'redrive_needs_a_quarantined'):
            self.worker.redrive(live, 'x')


if __name__ == '__main__':
    unittest.main()
