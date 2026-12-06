"""A transient GAP withdraws a session's episodes and deletes their documents; nothing brought them back when the session
was admitted again (2026-11-05: 253 of 1,124 episodes of current sessions invisible, their evidence intact). A real
deletion stays deleted, and a document the engine still holds is not paid for twice."""
import contextlib
import io
import json
import time
import unittest
from unittest.mock import Mock

from engmem import config
from engmem.deliver import Deliverer
from engmem.job_budget import JobLedger, JobLimits, payload_hash
from engmem.store import Store
from engmem.tests import test_coordinator as T

SID = 'ses_test'


class Fixture:
    setUp, add, sync = T.CoordinatorBoundary.setUp, T.CoordinatorBoundary.add, T.CoordinatorBoundary.sync

    def turn(self, text='Remember port 19357', first=1):
        self.add(f'msg_user{first}', 'user', {'text': text}, first)
        self.add(f'msg_idle{first}', 'idle', {'outcome': 'success'}, first + 1)
        self.assertEqual(self.sync()['state'], 'CURRENT')
        return self.store.q('SELECT episode_id FROM episodes ORDER BY created_at DESC, episode_id LIMIT 1')[0][0]

    def run_outbox(self, action=None):
        """Settle what the worker would claim now: state only, no engine."""
        done = []
        while True:
            claimed = [d for d in self.store.claim('fixture', limit=64) if action is None or d['action'] == action]
            if not claimed:
                return done
            for d in claimed:
                self.store.ack(d['delivery_id'], d['lease_token'], {'status': 'fixture'})
                done.append(d)

    def withdraw(self, reason='owner_scope_unavailable'):
        prior = self.store.admission(SID)
        with self.store.tx() as db:
            self.coordinator._withdraw(db, SID, self.scope, reason)
            self.store.set_admission(db, SID, self.scope.as_dict(), prior['owner_revision'], 2, 'GAP', reason,
                                     trust_epoch_id=self.receipt['epoch_id'])

    def rows(self, action='retain', document=None):
        sql = 'SELECT delivery_id,state,payload_hash,body_json FROM deliveries WHERE action=?'
        args = [action]
        if document:
            sql += ' AND document_id=?'
            args.append(document)
        return [dict(r) for r in self.store.q(sql + ' ORDER BY created_at', args)]

    def status(self, eid):
        return self.store.episode(eid)['status']


class Revival(Fixture, unittest.TestCase):
    def test_a_withdrawn_episode_returns_with_a_new_delivery_when_its_session_is_current_again(self):
        eid = self.turn()
        self.run_outbox()
        first = self.rows(document=eid)
        self.withdraw()
        self.run_outbox()
        self.assertEqual(self.status(eid), 'deleted')
        self.assertEqual(self.sync()['state'], 'CURRENT')
        self.assertEqual(self.status(eid), 'current')
        rows = self.rows(document=eid)
        self.assertEqual([r['state'] for r in rows], ['acked', 'pending'])
        self.assertNotEqual(rows[1]['delivery_id'], first[0]['delivery_id'])
        self.assertEqual(json.loads(rows[1]['body_json'])['metadata'], json.loads(first[0]['body_json'])['metadata'])

    def test_a_delete_still_queued_is_cancelled_and_costs_no_new_retain(self):
        eid = self.turn()
        self.run_outbox()
        self.withdraw()
        self.sync()
        self.assertEqual(self.status(eid), 'current')
        self.assertEqual([r['state'] for r in self.rows(document=eid)], ['acked'])
        self.assertEqual({r['state'] for r in self.rows('delete', eid)}, {'superseded'})
        self.assertEqual(self.store.claim('fixture', limit=8), [])

    def test_a_retain_the_withdrawal_superseded_is_sent(self):
        eid = self.turn()
        self.withdraw()
        self.assertEqual([r['state'] for r in self.rows(document=eid)], ['superseded'])
        self.sync()
        self.assertEqual([r['state'] for r in self.rows(document=eid)], ['superseded', 'pending'])
        self.assertEqual({r['state'] for r in self.rows('delete', eid)}, {'superseded'})

    def test_a_failed_earlier_delivery_cannot_run_beside_the_new_one(self):
        for state in ('deadletter', 'quarantined'):
            with self.subTest(state=state):
                self.setUp()
                eid = self.turn()
                with self.store.tx() as db:
                    db.execute('UPDATE deliveries SET state=? WHERE document_id=?', (state, eid))
                self.withdraw()
                self.run_outbox()
                self.sync()
                self.assertEqual([r['state'] for r in self.rows(document=eid)], ['superseded', 'pending'])

    def test_a_real_deletion_stays_deleted(self):
        eid = self.turn()
        self.run_outbox()
        ep = self.store.episode(eid)
        with self.store.tx() as db:
            self.store.add_tombstone(db, f"episode:{eid}:{ep['revision']}", None, 'tombstone')
            self.assertEqual(self.status(eid), 'deleted')
            self.assertFalse(self.store.upsert_episode(db, ep))
        self.assertEqual(self.status(eid), 'deleted')
        self.run_outbox()
        with self.store.tx() as db:
            self.store.add_tombstone(db, 'session:' + SID, None, 'owner_session_deleted')
            self.assertFalse(self.store.upsert_episode(db, ep))
        self.assertEqual(self.status(eid), 'deleted')
        self.assertEqual(self.store.claim('fixture', limit=8), [])

    def test_a_second_withdrawal_after_the_return_deletes_again(self):
        # The delete's delivery id is its payload's: the same reason twice was ignored as already done.
        eid = self.turn()
        self.run_outbox()
        self.withdraw()
        self.run_outbox()
        self.sync()
        self.run_outbox()
        self.withdraw()
        self.assertEqual(sorted(r['state'] for r in self.rows('delete', eid)), ['acked', 'pending'])
        self.run_outbox()
        self.sync()
        self.assertEqual([r['state'] for r in self.rows(document=eid)], ['acked', 'acked', 'pending'])

    def test_a_delete_a_return_cancelled_can_still_be_sent_later(self):
        eid = self.turn()
        self.run_outbox()
        self.withdraw()
        self.sync()
        self.assertEqual([r['state'] for r in self.rows('delete', eid)], ['superseded'])
        self.withdraw()
        self.assertEqual([r['state'] for r in self.rows('delete', eid)], ['superseded', 'pending'])
        self.run_outbox()
        self.sync()
        self.assertEqual([r['state'] for r in self.rows(document=eid)], ['acked', 'pending'])

    def test_withdrawing_again_with_nothing_retained_since_adds_no_delete(self):
        eid = self.turn()
        self.run_outbox()
        self.withdraw()
        self.run_outbox()
        self.withdraw()
        self.assertEqual([r['state'] for r in self.rows('delete', eid)], ['acked'])

    def test_a_new_delivery_is_enqueued_once(self):
        eid = self.turn()
        self.run_outbox()
        self.withdraw()
        self.run_outbox()
        self.sync()
        ep = self.store.episode(eid)
        with self.store.tx() as db:
            self.assertFalse(self.store.upsert_episode(db, ep))
        self.sync()
        self.assertEqual([r['state'] for r in self.rows(document=eid)], ['acked', 'pending'])

    def test_an_unchanged_current_episode_still_changes_nothing(self):
        eid = self.turn()
        self.run_outbox()
        before = self.rows(document=eid)
        self.sync()
        self.assertEqual(self.rows(document=eid), before)


class NewDeliveryIdentity(Fixture, unittest.TestCase):
    """Why the row is not reset in place: its job completed, and the worker refuses to repeat a completed job."""

    def worker(self):
        self.cfg['hindsight']['deliver_lanes'] = ['episodes']
        worker = Deliverer.__new__(Deliverer)
        worker.cfg, worker.store, worker.h, worker.d = self.cfg, self.store, self.cfg['hindsight'], self.cfg['delivery']
        worker.hs, worker.gate_status, worker.stop, worker.epoch = Mock(), None, None, None
        worker.hs.request.return_value = (202, {})
        worker.owner, worker.stats = Mock(remote=False), {'acked': 0, 'quarantined': 0, 'failed': 0, 'retain_seconds': []}
        worker.jobs = JobLedger(self.root / 'jobs.db', allowed_root=self.root)
        worker.gate_quiet = lambda: True
        worker.readback = lambda *args: {'status': 'completed'}
        return worker

    def test_the_new_delivery_runs_where_a_reset_row_would_quarantine(self):
        worker = self.worker()
        eid = self.turn()
        retained = self.store.claim('fixture', limit=1)[0]
        bank, _, body = worker._item(retained)
        job = worker._job_id(bank, retained['delivery_id'], retained['attempts'])
        jobs = worker.jobs
        jobs.create(job, bank, 'retain', JobLimits(1, 2, 100, 100, time.time() + 60), payload_hash(body))
        round_ = jobs.reserve_round(job, 'first', payload_hash(body))
        jobs.finish_round(job, round_['round_id'], jobs.start_round(job, round_['round_id'], 'fixture'))
        jobs.complete(job)
        self.store.ack(retained['delivery_id'], retained['lease_token'], {'status': 'completed'})
        self.withdraw()
        self.run_outbox()
        self.assertEqual(worker._prior_job_barrier(bank, retained), 'delivery_prior_job_completed_requires_readback')
        self.sync()
        new = self.store.claim('fixture', limit=1)[0]
        self.assertEqual(new['document_id'], eid)
        self.assertNotEqual(new['delivery_id'], retained['delivery_id'])
        self.assertIsNone(worker._prior_job_barrier(bank, new))
        self.assertEqual(worker.deliver_one(new), 'acked')
        self.assertEqual(worker.hs.request.call_count, 1)
        old_op, new_op = worker._operation_id(bank, retained, 1), worker._operation_id(bank, new, 1)
        self.assertNotEqual(old_op, new_op)


class Backfill(Fixture, unittest.TestCase):
    def run_backfill(self, **kw):
        from engmem.episode_backfill import run
        return run(self.cfg, **kw)

    def withdrawn(self):
        eid = self.turn()
        self.run_outbox()
        self.withdraw()
        self.run_outbox()
        # Admitted again by a sync that predates the fix: the state production holds.
        row = self.store.admission(SID)
        with self.store.tx() as db:
            self.store.set_admission(db, SID, row['scope'], row['owner_revision'], 2, 'CURRENT', 'exact_owner_epoch_admitted',
                                     trust_epoch_id=self.receipt['epoch_id'])
        return eid

    def snapshot(self):
        return {table: [tuple(r) for r in self.store.q(f'SELECT * FROM {table} ORDER BY 1')]
                for table in ('episodes', 'deliveries', 'admission', 'tombstones')}

    def test_the_dry_run_reports_and_writes_nothing(self):
        eid = self.withdrawn()
        before = self.snapshot()
        report = self.run_backfill()
        self.assertEqual(report['mode'], 'DRY_RUN_READ_ONLY')
        self.assertEqual((report['would_revive'], report['would_redeliver'], report['revived']), (1, 1, 0))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.status(eid), 'deleted')
        self.assertEqual(report['episodes'], [{'episode_id': eid, 'session': SID, 'action': 'redeliver'}])

    def test_apply_revives_and_a_second_run_finds_nothing(self):
        eid = self.withdrawn()
        report = self.run_backfill(apply=True)
        self.assertEqual((report['mode'], report['revived'], report['redelivered']), ('APPLY', 1, 1))
        self.assertEqual(self.status(eid), 'current')
        self.assertEqual([r['state'] for r in self.rows(document=eid)], ['acked', 'pending'])
        after = self.snapshot()
        report = self.run_backfill(apply=True)
        self.assertEqual((report['would_revive'], report['revived'], report['redelivered']), (0, 0, 0))
        self.assertEqual(self.snapshot(), after)

    def test_a_session_that_is_not_current_is_left_alone(self):
        for state in ('GAP', 'QUARANTINED', 'LAGGING'):
            with self.subTest(state=state):
                self.setUp()
                eid = self.withdrawn()
                row = self.store.admission(SID)
                with self.store.tx() as db:
                    self.store.set_admission(db, SID, row['scope'], row['owner_revision'], 2, state, 'fixture',
                                             trust_epoch_id=self.receipt['epoch_id'])
                report = self.run_backfill(apply=True)
                self.assertEqual((report['sessions'], report['revived']), (0, 0))
                self.assertEqual(self.status(eid), 'deleted')

    def test_a_tombstoned_episode_is_left_alone_and_reported(self):
        eid = self.withdrawn()
        ep = self.store.episode(eid)
        with self.store.tx() as db:
            self.store.add_tombstone(db, f"episode:{eid}:{ep['revision']}", None, 'tombstone')
        report = self.run_backfill(apply=True)
        self.assertEqual((report['revived'], report['kept_deleted']), (0, 1))
        self.assertEqual(self.status(eid), 'deleted')

    def test_an_episode_whose_turn_no_longer_composes_is_left_alone_and_reported(self):
        eid = self.withdrawn()
        with self.store.tx() as db:
            db.execute("UPDATE episodes SET episode_id='ep_from_another_epoch' WHERE episode_id=?", (eid,))
        report = self.run_backfill(apply=True)
        self.assertEqual((report['revived'], report['not_recomposed']), (0, 1))

    def test_the_command_writes_its_report_and_defaults_to_the_dry_run(self):
        # The release launcher only reaches engmem.cli.main.
        from engmem import cli
        eid = self.withdrawn()
        path = self.root / 'config.json'
        path.write_text(json.dumps({'state_dir': str(self.root), 'trusted_memory_epoch': self.receipt}))
        out = self.root / 'report.json'
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(['--config', str(path), 'episode-backfill', '--out', str(out)])
            self.assertEqual(json.loads(out.read_text())['mode'], 'DRY_RUN_READ_ONLY')
            self.assertEqual(self.status(eid), 'deleted')
            cli.main(['--config', str(path), 'episode-backfill', '--out', str(out), '--apply'])
        self.assertEqual(json.loads(out.read_text())['revived'], 1)
        self.assertEqual(self.status(eid), 'current')

    def test_the_session_s_current_episodes_are_not_sent_again(self):
        # A later title changes every turn's revision: capture's next sync owns that, not a repair run.
        first = self.turn()
        self.run_outbox()
        second = self.turn('Remember port 2', first=3)
        self.run_outbox()
        ids = {first, second}
        target = next(iter(ids))
        kept = (ids - {target}).pop()
        prior = self.store.admission(SID)
        with self.store.tx() as db:
            db.execute("UPDATE episodes SET status='deleted' WHERE episode_id=?", (target,))
            for lane, doc in (('episodes', target), ('claims', target + ':claim')):
                self.store.enqueue(db, lane, 'delete', doc, {'document_id': doc, 'scope': self.scope.as_dict(), 'reason': 'owner_scope_unavailable'})
        self.run_outbox()
        session = self.store.session(SID)
        with self.store.tx() as db:
            self.store.upsert_session(db, SID, scope_key_=session['scope_key'], directory=session['directory'],
                                      info={**session['info'], 'title': 'renamed later'})
        before = self.rows(document=kept)
        report = self.run_backfill(apply=True)
        self.assertEqual(report['revived'], 1)
        self.assertEqual(self.status(target), 'current')
        self.assertEqual(self.rows(document=kept), before)
        self.assertEqual(self.store.admission(SID)['updated_at'], prior['updated_at'])


if __name__ == '__main__':
    unittest.main()
