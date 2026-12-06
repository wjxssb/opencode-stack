"""A memory model that refuses every call (2026-10-21: the hosted provider's quota ran out and it answered 429 to every
retain): retains wait instead of being quarantined or deadlettered, every attempt keeps its own job, and a refusal of
one request (or a call that did generate) still counts toward the retry limit as before. Real SQLite outbox and job
ledger; the gate's settlement and the Hindsight worker's job failure are reproduced on the ledger; no network."""
import time
import unittest

from engmem.job_budget import payload_hash
from engmem.tests import test_delivery_unknown_replay as replay


class BackendRejection(unittest.TestCase):
    setUp = replay.DeliveryUnknownReplayTests.setUp
    claim = replay.DeliveryUnknownReplayTests.claim
    state = replay.DeliveryUnknownReplayTests.state

    def refused(self, d, status=429, usage=(0, 0)):
        """Hindsight runs the retain job: one call through the gate, which the backend answers with `status`."""
        bank, _, body = self.worker._item(d)
        job = self.worker._job_id(bank, d['delivery_id'], d['attempts'])
        self.jobs_seen.append(job)

        def submit(*args, **kwargs):
            jobs = self.worker.jobs
            r = jobs.reserve_round(job, 'first', payload_hash(body)); fence = jobs.start_round(job, r['round_id'], 'fixture')
            call = jobs.reserve_call(job, r['round_id'], payload_hash(body), 10, 10, fence=fence)
            jobs.authorize_dispatch(job, call['reservation_id'], payload_hash(body))
            backend_wide = status in (401, 402, 403, 404, 429)
            jobs.settle(job, call['reservation_id'], *usage, prompt_exact=False,
                        provider_rejected=status if backend_wide and usage == (0, 0) else None)
            jobs.fail(job, 'worker_backend_rejected')
            return 202, {}
        self.backend.request.side_effect = submit
        self.worker.readback = lambda *args: {'status': 'failed'}
        return self.worker.deliver_one(d)

    def next_claim(self):
        with self.store.tx() as db:
            db.execute('UPDATE deliveries SET available_at=0')
        return self.store.claim('component', limit=1)[0]

    def test_a_refusing_backend_never_deadletters_or_quarantines_a_retain(self):
        self.jobs_seen = []
        d = self.claim()
        for attempt in range(1, self.store.max_attempts + 4):
            self.assertEqual(d['attempts'], attempt)
            self.assertEqual(self.refused(d), 'retry')
            row = self.state(d)
            self.assertEqual(row['last_error'], 'retain_failed')
            self.assertLess(row['available_at'] - time.time(), 31)  # no escalating backoff for refusals
            d = self.next_claim()
        self.assertEqual(len(set(self.jobs_seen)), len(self.jobs_seen))  # every attempt is its own job
        # the backend answers again: the next attempt is delivered normally
        self.backend.request.side_effect = None
        self.worker.readback = lambda *args: {'status': 'completed', 'document_id': d['document_id']}
        self.assertEqual(self.worker.deliver_one(d), 'acked')

    def test_a_refusal_of_this_request_still_counts(self):
        self.jobs_seen = []
        d = self.claim()
        states = []
        for _ in range(self.store.max_attempts):
            states.append(self.refused(d, status=400))
            if states[-1] != 'retry':
                break
            d = self.next_claim()
        self.assertEqual(states[-1], 'quarantined')  # retry limit reached, exactly as before
        self.assertEqual(len(states), self.store.max_attempts)

    def test_a_call_that_generated_still_counts(self):
        self.jobs_seen = []
        d = self.claim()
        for _ in range(self.store.max_attempts - 1):
            self.assertEqual(self.refused(d, usage=(10, 3)), 'retry')
            d = self.next_claim()
        self.assertEqual(self.refused(d, usage=(10, 3)), 'quarantined')

    def test_free_attempts_do_not_hide_counted_ones(self):
        self.jobs_seen = []
        d = self.claim()
        for status in (429, 429, 400, 429, 400):
            self.assertEqual(self.refused(d, status=status), 'retry')
            d = self.next_claim()
        bank, _, _ = self.worker._item(d)
        self.assertEqual(self.worker._free_attempts(bank, {**d, 'attempts': 5}), 3)
        row = self.state(d)
        self.assertEqual(row['attempts'], 6)

    def test_retains_are_held_back_while_the_gate_reports_the_backend_refusing(self):
        from engmem.deliver import Deliverer
        self.worker.gate_quiet = Deliverer.gate_quiet.__get__(self.worker)
        self.worker.gate_status = lambda: {'quiet_seconds': 99, 'required_quiet': 5, 'budget_remaining': 10,
                                           'backend_rejecting': {'status': 429, 'selection': 'x', 'retry_in': 30}}
        d = self.claim()
        self.assertEqual(self.worker.deliver_one(d), 'deferred')
        self.backend.request.assert_not_called()
        row = self.state(d)
        self.assertEqual((row['attempts'], row['state'], row['last_error']), (0, 'pending', 'shared_model_busy'))
        self.assertEqual(self.worker.stats['last_defer'], 'backend_rejecting:429')


if __name__ == '__main__':
    unittest.main()
