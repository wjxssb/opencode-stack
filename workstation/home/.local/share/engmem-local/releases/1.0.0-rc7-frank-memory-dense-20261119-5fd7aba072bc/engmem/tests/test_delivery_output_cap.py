"""A retain whose answer was cut at the output cap passes that backend over for its retry when another can serve
(2026-10-22: a dense 24 000-character episode needed more than the 3 200 tokens the local model may write per
extraction - Hindsight's OutputTooLongError - and every retry on the same backend was cut the same way, until the
retain would dead-letter). The ledger tells a cut answer (a settled call that generated its whole reserved completion
in a failed job) from a short one. Real SQLite outbox and job ledger; no network."""
import time
import unittest

from engmem.deliver import Deliverer
from engmem.job_budget import JobLimits, payload_hash
from engmem.tests import test_delivery_unknown_replay as replay
from engmem.tests.test_delivery_backend_choice import GEMINI, LOCAL, gemini, local, status

SCHEMA = 'engmem.remote-model-selection/v1'


class OutputCap(unittest.TestCase):
    setUp = replay.DeliveryUnknownReplayTests.setUp
    claim = replay.DeliveryUnknownReplayTests.claim

    def attempt(self, d, attempt, *, completion, cap=3200, fail=True, model=LOCAL):
        """One finished attempt of d whose single call wrote `completion` of `cap` tokens."""
        bank, _, body = self.worker._item({**d, 'attempts': attempt})
        job = self.worker._job_id(bank, d['delivery_id'], attempt); jobs = self.worker.jobs
        jobs.create(job, bank, 'retain', JobLimits(1, 2, 100000, 100000, time.time() + 60), payload_hash(body),
                    remote_selection={'schema': SCHEMA, 'model_ref': model})
        r = jobs.reserve_round(job, 'first', payload_hash(body)); fence = jobs.start_round(job, r['round_id'], 'fixture')
        call = jobs.reserve_call(job, r['round_id'], payload_hash(body), 100, cap, fence=fence)
        jobs.authorize_dispatch(job, call['reservation_id'], payload_hash(body))
        jobs.settle(job, call['reservation_id'], 100, completion)
        if fail:
            jobs.fail(job, 'worker_RuntimeError')
        return job

    def test_the_ledger_tells_a_cut_answer_from_a_short_one(self):
        d = self.claim(attempt=4)
        cut = self.attempt(d, 1, completion=3200)
        short = self.attempt(d, 2, completion=3199)
        completed = self.attempt(d, 3, completion=3200, fail=False)
        jobs = self.worker.jobs
        self.assertTrue(jobs.hit_output_cap(cut))
        self.assertFalse(jobs.hit_output_cap(short))
        self.assertFalse(jobs.hit_output_cap(completed))
        self.assertFalse(jobs.hit_output_cap('retain:' + 'e' * 64))

    def test_the_backend_that_cut_the_answer_is_passed_over(self):
        d = self.claim(attempt=2)
        self.attempt(d, 1, completion=3200)
        self.assertEqual(self.worker._backends_to_avoid(d), {LOCAL})

    def test_a_short_failed_answer_passes_nothing_over(self):
        d = self.claim(attempt=2)
        self.attempt(d, 1, completion=812)
        self.assertEqual(self.worker._backends_to_avoid(d), set())

    def test_attempts_that_reached_no_backend_are_looked_past(self):
        # local cut the answer (1), the Gemini fallback's reserve timed out before any call (2): avoid local for 3
        d = self.claim(attempt=3)
        self.attempt(d, 1, completion=3200)
        bank, _, body = self.worker._item({**d, 'attempts': 2})
        job = self.worker._job_id(bank, d['delivery_id'], 2)
        self.worker.jobs.create(job, bank, 'retain', JobLimits(1, 2, 100000, 100000, time.time() + 60), payload_hash(body),
                                remote_selection={'schema': SCHEMA, 'model_ref': GEMINI})
        self.worker.jobs.fail(job, 'worker_RuntimeError')
        self.assertEqual(self.worker._backends_to_avoid(d), {LOCAL})

    def test_two_failed_answers_from_one_backend_pass_it_over(self):
        d = self.claim(attempt=3)
        self.attempt(d, 1, completion=3200)  # cut
        self.attempt(d, 2, completion=1312)  # then off-schema: a failed answer, not a cut
        self.assertEqual(self.worker._backends_to_avoid(d), {LOCAL})

    def test_one_failed_answer_or_failures_on_different_backends_retry_in_place(self):
        d = self.claim(attempt=2)
        self.attempt(d, 1, completion=812)
        self.assertEqual(self.worker._backends_to_avoid(d), set())
        d3 = {**d, 'attempts': 3}
        self.attempt(d3, 2, completion=640, model=GEMINI)
        self.assertEqual(self.worker._backends_to_avoid(d3), set())  # local failed once, Gemini once

    def test_the_retry_goes_to_the_backend_that_does_not_cut(self):
        d = self.claim(attempt=2)
        self.attempt(d, 1, completion=3200)
        self.worker.avoid = self.worker._backends_to_avoid(d)
        self.worker.gate_status = lambda: status(local(), gemini())
        self.assertTrue(Deliverer.gate_quiet(self.worker))  # the fixture stubs gate_quiet; this is the real one
        self.assertEqual(self.worker.chosen_model, GEMINI)

    def test_with_no_other_backend_the_same_one_retries(self):
        d = self.claim(attempt=2)
        self.attempt(d, 1, completion=3200)
        self.worker.avoid = self.worker._backends_to_avoid(d)
        self.worker.gate_status = lambda: status(local())
        self.assertTrue(Deliverer.gate_quiet(self.worker))
        self.assertEqual(self.worker.chosen_model, LOCAL)


if __name__ == '__main__':
    unittest.main()
