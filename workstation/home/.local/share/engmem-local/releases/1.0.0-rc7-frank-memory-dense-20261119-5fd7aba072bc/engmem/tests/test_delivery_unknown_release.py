"""A retain quarantined on an unknown outcome (the caller timed out, the provider's answer could not be verified) is
offered again once that is provably safe: every unknown job terminal, the gate's longest call window passed since, each
of their Hindsight operations failed (nothing stored), and the backend has answered since or the user switched the
memory model, or another backend can serve the retry (which then goes there). Anything short of that stays
quarantined, as before. 2026-10-21: switching away from a backend that kept
timing out left 28 retains quarantined. Real SQLite outbox and job ledger; Hindsight answers are stubbed; no network."""
import sqlite3
import time
import unittest
from unittest.mock import patch

from engmem.deliver import Deliverer
from engmem.job_budget import JobLimits, JobStopped, payload_hash
from engmem.tests import test_delivery_unknown_replay as replay

OLD, NEW = 'antigravity/gemini-3.8-flash#high', 'opencode-go/glm-5.3-flash#max'
LOCAL = 'local-qwen-auto/flash#none'


class UnknownRelease(unittest.TestCase):
    setUp = replay.DeliveryUnknownReplayTests.setUp
    claim = replay.DeliveryUnknownReplayTests.claim
    state = replay.DeliveryUnknownReplayTests.state

    def quarantine_after_unknown(self, *, age=1000.0, model=OLD, attempts=(1,)):
        """Each attempt dispatched one call whose outcome became unknown; delivery quarantined it, as in production."""
        d = self.claim(attempt=attempts[-1])
        for attempt in attempts:
            self.unknown_job(d, attempt, age, model)
        with self.store.tx() as db:
            db.execute("UPDATE deliveries SET state='quarantined', last_error='delivery_prior_job_outcome_unknown', "
                       "dispatch_started_at=?, lease_token=NULL", (time.time() - age,))
        return d

    def unknown_job(self, d, attempt, age, model):
        bank, _, body = self.worker._item({**d, 'attempts': attempt})
        job = self.worker._job_id(bank, d['delivery_id'], attempt)
        jobs = self.worker.jobs
        jobs.create(job, bank, 'retain', JobLimits(1, 2, 100, 100, time.time() + 60), payload_hash(body),
                    remote_selection={'schema': 'engmem.remote-model-selection/v1', 'model_ref': model})
        r = jobs.reserve_round(job, 'first', payload_hash(body)); fence = jobs.start_round(job, r['round_id'], 'fixture')
        call = jobs.reserve_call(job, r['round_id'], payload_hash(body), 10, 10, fence=fence)
        jobs.authorize_dispatch(job, call['reservation_id'], payload_hash(body))
        with self.assertRaises(JobStopped):
            jobs.unknown(job, call['reservation_id'], 'provider_transport_or_response_unknown')
        with sqlite3.connect(jobs.path) as db:
            db.execute('UPDATE jobs SET updated=updated-? WHERE job_id=?', (age, job))
        self.job = job

    def hindsight(self, operations='failed', per_operation=None):
        def request(method, path, *args, **kwargs):
            if method == 'GET' and '/operations/' in path:
                status = (per_operation or {}).get(path.rsplit('/', 1)[-1], operations)
                return (200, {'status': status}) if status != 'not_found' else (404, None)
            return 202, {}
        self.backend.request.side_effect = request

    def gate(self, **status):
        base = {'call_window_seconds': 360.0, 'last_completed_at': time.time(), 'selection': {'active': OLD},
                'selection_rejected': None, 'backend_rejecting': None, 'quiet_seconds': 99, 'required_quiet': 5,
                'budget_remaining': 10}
        self.worker.gate_status = lambda: {**base, **status}

    def released(self, recheck=0.0):
        self.worker.RELEASE_RECHECK_SECONDS = recheck
        self.worker.reconcile_quarantined()
        return self.state(self.d)['state']

    def test_released_once_the_backend_answered_since_then_retried_as_a_new_attempt(self):
        self.d = self.quarantine_after_unknown(); self.hindsight(); self.gate()
        self.assertEqual(self.released(), 'retry')
        self.assertEqual(self.worker.stats['released_unknown'], 1)
        # the next attempt passes the barrier and dispatches under its own job; the unknown job is untouched
        before = self.worker.jobs.get(self.job)
        with self.store.tx() as db:
            db.execute('UPDATE deliveries SET available_at=0')
        d = self.store.claim('component', limit=1)[0]
        self.assertEqual(d['attempts'], 2)
        self.worker.readback = lambda *args: {'status': 'completed', 'document_id': d['document_id']}
        self.assertEqual(self.worker.deliver_one(d), 'acked')
        bank, _, _ = self.worker._item(d)
        self.assertEqual(self.worker.jobs.get(self.worker._job_id(bank, d['delivery_id'], 2))['status'], 'ACTIVE')
        self.assertEqual(self.worker.jobs.get(self.job), before)
        self.assertEqual(sum(1 for c in self.backend.request.call_args_list if c.args[0] == 'POST'), 1)

    def test_released_when_the_user_switched_the_memory_model(self):
        self.d = self.quarantine_after_unknown(); self.hindsight()
        self.gate(last_completed_at=None, selection={'active': NEW})
        self.assertEqual(self.released(), 'retry')

    # 2026-10-21 final round: with Gemini picked and timing out, nothing else answered and the pick never changed, so
    # its retains stayed quarantined; local could have taken them.
    def candidate(self, ref, **kw):
        return {'ref': ref, 'servable': True, 'ready': True, 'rejecting': None, 'quiet_seconds': 99, 'required_quiet': 5, **kw}

    def test_released_when_another_backend_can_take_the_retry_and_the_retry_goes_there(self):
        self.d = self.quarantine_after_unknown(); self.hindsight()
        self.gate(last_completed_at=None, backend_rejecting={'status': 'timeout'},
                  candidates=[self.candidate(OLD, rejecting={'status': 'timeout'}), self.candidate(LOCAL)])
        self.assertEqual(self.released(), 'retry')
        # the retry: Gemini's hold has lapsed and it is first again, yet the attempt goes to local
        self.gate(last_completed_at=None, candidates=[self.candidate(OLD), self.candidate(LOCAL)])
        with self.store.tx() as db:
            db.execute('UPDATE deliveries SET available_at=0')
        d = self.store.claim('component', limit=1)[0]
        self.worker.owner.remote = True
        self.worker.gate_quiet = Deliverer.gate_quiet.__get__(self.worker)
        self.worker.readback = lambda *args: {'status': 'completed', 'document_id': d['document_id']}
        bound = {}
        def bind(cfg, store, reader, document, *, existing_binding=None, model_ref=None):
            bound['model_ref'] = model_ref
            return {'schema': 'engmem.remote-model-selection/v1', 'model_ref': model_ref}
        with patch('engmem.remote_selection.bind_delivery', side_effect=bind):
            self.assertEqual(self.worker.deliver_one(d), 'acked')
        self.assertEqual(bound['model_ref'], LOCAL)

    def test_kept_when_the_only_backend_that_can_serve_is_the_one_whose_outcome_is_unknown(self):
        self.d = self.quarantine_after_unknown(); self.hindsight()
        self.gate(last_completed_at=None, candidates=[self.candidate(OLD), self.candidate(LOCAL, ready=False)])
        self.assertEqual(self.released(), 'quarantined')

    def test_kept_while_the_same_backend_has_not_answered_since(self):
        self.d = self.quarantine_after_unknown(); self.hindsight()
        self.gate(last_completed_at=time.time() - 5000)
        self.assertEqual(self.released(), 'quarantined')
        self.gate(last_completed_at=None)
        self.assertEqual(self.released(), 'quarantined')

    def test_kept_while_its_call_could_still_be_running(self):
        self.d = self.quarantine_after_unknown(age=60); self.hindsight(); self.gate()
        self.assertEqual(self.released(), 'quarantined')

    def test_kept_unless_hindsight_says_the_operation_failed(self):
        for operations in ('not_found', 'pending', 'completed'):
            with self.subTest(operations=operations):
                self.setUp()
                self.d = self.quarantine_after_unknown(); self.hindsight(operations); self.gate()
                self.assertNotEqual(self.released(), 'retry')

    def test_every_unknown_attempt_must_have_failed_not_just_the_last(self):
        self.d = self.quarantine_after_unknown(attempts=(1, 2))
        bank, _, _ = self.worker._item(self.d)
        first = self.worker._operation_id(bank, self.d, 1)
        self.hindsight('failed', {first: 'pending'}); self.gate()
        self.assertEqual(self.released(), 'quarantined')
        self.hindsight('failed'); self.assertEqual(self.released(), 'retry')
        self.assertEqual(self.worker._released_attempts(self.d['delivery_id']), {1, 2})

    def test_kept_while_the_pick_is_unservable_or_the_backend_refusing(self):
        self.d = self.quarantine_after_unknown(); self.hindsight()
        self.gate(selection_rejected='memory_model_not_in_opencode_catalog')
        self.assertEqual(self.released(), 'quarantined')
        self.gate(backend_rejecting={'status': 429})
        self.assertEqual(self.released(), 'quarantined')

    def test_kept_without_a_gate_window(self):
        self.d = self.quarantine_after_unknown(); self.hindsight(); self.gate(call_window_seconds=None)
        self.assertEqual(self.released(), 'quarantined')

    def test_the_retry_limit_still_ends_it(self):
        self.d = self.quarantine_after_unknown(); self.hindsight(); self.gate()
        with self.store.tx() as db:
            db.execute('UPDATE deliveries SET attempts=?', (self.store.max_attempts,))
        self.assertEqual(self.released(), 'quarantined')

    def test_a_stale_revision_is_never_offered_again(self):
        self.d = self.quarantine_after_unknown(); self.hindsight(); self.gate()
        from engmem.deliver import BackendError
        item = self.worker._item
        def admitted(d, check_admission=True):
            if check_admission:
                raise BackendError(None, 'delivery_epoch_or_episode_not_current')
            return item(d, check_admission=False)
        self.worker._item = admitted
        self.assertEqual(self.released(), 'quarantined')

    def test_the_release_check_is_not_repeated_every_pass(self):
        self.d = self.quarantine_after_unknown(); self.hindsight(); self.gate(last_completed_at=None)
        self.assertEqual(self.released(recheck=60.0), 'quarantined')
        self.gate()  # the backend answered since
        self.assertEqual(self.released(recheck=60.0), 'quarantined')  # not due yet
        self.worker._release_checked[self.d['delivery_id']] -= 61
        self.assertEqual(self.released(recheck=60.0), 'retry')

    def test_a_stop_during_the_wait_quarantines_at_once_and_the_next_start_settles_it(self):
        import threading
        d = self.claim(); self.hindsight('running'); self.gate()
        self.worker.stop = threading.Event()
        timer = threading.Timer(0.3, self.worker.stop.set); timer.start()
        started = time.monotonic()
        self.assertEqual(self.worker.deliver_one(d), 'quarantined')
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.state(d)['last_error'], 'worker_stopped_awaiting_operation')
        # next start: Hindsight finished the operation, so readback settles the delivery
        self.worker.stop = None
        self.worker.readback = lambda *args: {'status': 'completed', 'document_id': d['document_id']}
        self.worker.reconcile_quarantined()
        self.assertEqual(self.state(d)['state'], 'acked')

    def test_rows_behind_unresolvable_ones_are_reached(self):
        # 25 quarantined rows; the oldest 20 stay unresolved (operation gone), the newest 5 completed in Hindsight.
        with self.store.tx() as db:
            for n in range(25):
                self.store.enqueue(db, 'episodes', 'retain', f'doc-{n:02d}', {**self.body, 'text': f'material {n}'})
            db.execute("DELETE FROM deliveries WHERE document_id='fixture-document'")
            for n, row in enumerate(db.execute("SELECT delivery_id FROM deliveries ORDER BY document_id").fetchall()):
                db.execute("UPDATE deliveries SET state='quarantined', updated_at=?, last_error='operation_not_settled' "
                           "WHERE delivery_id=?", (1000.0 + n, row[0]))
        self.worker.readback = lambda bank, op, d, text: ({'status': 'completed', 'document_id': d['document_id']}
                                                          if d['document_id'] >= 'doc-20' else {'status': 'not_found'})
        self.worker.reconcile_quarantined(limit=20)
        self.worker.reconcile_quarantined(limit=20)
        states = dict(self.store.q("SELECT document_id, state FROM deliveries"))
        self.assertEqual(sorted(k for k, v in states.items() if v == 'acked'), [f'doc-{n}' for n in range(20, 25)])
        self.assertEqual(sum(v == 'quarantined' for v in states.values()), 20)

    def test_an_unservable_pick_holds_retains_back_without_spending_attempts(self):
        self.worker.gate_quiet = Deliverer.gate_quiet.__get__(self.worker)
        self.gate(selection_rejected='memory_model_not_in_opencode_catalog')
        d = self.claim()
        self.assertEqual(self.worker.deliver_one(d), 'deferred')
        self.backend.request.assert_not_called()
        self.assertEqual((self.state(d)['attempts'], self.state(d)['state']), (0, 'pending'))
        self.assertTrue(self.worker.stats['last_defer'].startswith('memory_model_not_selectable'))


if __name__ == '__main__':
    unittest.main()
