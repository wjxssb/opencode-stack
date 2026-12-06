"""Which memory backend takes a retain (2026-10-21, production order local first, then Gemini): the first the gate says
can serve now. A busy local engine (the user's own traffic) is waited for, never skipped for Gemini; one that cannot
serve (not ready, held off after a refusal, not servable) passes the retain on; with none available the retain waits
and no attempt is spent. The chosen backend is what the retain's job is bound to."""
import unittest
from unittest.mock import patch

from engmem.deliver import Deliverer
from engmem.tests import test_delivery_unknown_replay as replay

LOCAL, GEMINI = 'local-qwen-auto/flash', 'antigravity/gemini-3.8-flash#low'


def status(*candidates):
    return {'quiet_seconds': 0, 'required_quiet': 5, 'budget_remaining': 10, 'candidates': list(candidates)}


def local(**kw): return {'ref': LOCAL, 'servable': True, 'ready': True, 'rejecting': None, 'quiet_seconds': 99, 'required_quiet': 45, **kw}
def gemini(**kw): return {'ref': GEMINI, 'servable': True, 'ready': True, 'rejecting': None, 'quiet_seconds': 99, 'required_quiet': 5, **kw}


def worker(*statuses):
    w = Deliverer.__new__(Deliverer)
    w.d, w.stats = {'quiet_seconds': 45}, {}
    seq = iter(statuses); last = [None]
    def read():
        last[0] = next(seq, last[0]); return last[0]
    w.gate_status = read
    return w


class Choice(unittest.TestCase):
    def test_local_first_when_it_is_ready_and_quiet(self):
        w = worker(status(local(), gemini()))
        self.assertTrue(w.gate_quiet())
        self.assertEqual(w.chosen_model, LOCAL)

    def test_a_busy_local_engine_is_waited_for_not_skipped(self):
        w = worker(status(local(quiet_seconds=3), gemini()))
        self.assertFalse(w.gate_quiet())
        self.assertEqual(w.stats['last_defer'], 'backend_busy:' + LOCAL)

    def test_local_that_cannot_serve_passes_the_retain_to_gemini(self):
        for unavailable in (local(ready=False), local(rejecting={'status': 503}), {'ref': LOCAL, 'servable': False, 'reason': 'x'}):
            with self.subTest(local=unavailable):
                w = worker(status(unavailable, gemini()))
                self.assertTrue(w.gate_quiet())
                self.assertEqual(w.chosen_model, GEMINI)

    def test_gemini_unavailable_with_local_working_stays_local(self):
        w = worker(status(local(), gemini(rejecting={'status': 503})))
        self.assertTrue(w.gate_quiet())
        self.assertEqual(w.chosen_model, LOCAL)

    def test_a_picked_gemini_held_after_a_timeout_passes_the_retain_to_local(self):
        w = worker(status(gemini(rejecting={'status': 'timeout', 'retry_in': 30.0}), local()))
        self.assertTrue(w.gate_quiet())
        self.assertEqual(w.chosen_model, LOCAL)

    def test_none_available_waits_without_a_retry_storm(self):
        w = worker(status(local(ready=False), gemini(rejecting={'status': 429})))
        self.assertFalse(w.gate_quiet())
        self.assertIsNone(w.chosen_model)
        self.assertIn('no_memory_backend_available', w.stats['last_defer'])
        self.assertIn('held_429', w.stats['last_defer'])

    def test_a_short_spacing_on_the_chosen_backend_is_waited_out_then_judged_afresh(self):
        w = worker(status(local(), gemini(quiet_seconds=2)) | {'candidates': [local(ready=False), gemini(quiet_seconds=2)]},
                   status(local(ready=False), gemini()))
        with patch('engmem.deliver.time.sleep') as sleep:
            self.assertTrue(w.gate_quiet())
        self.assertAlmostEqual(sleep.call_args[0][0], 3.0)
        self.assertEqual(w.chosen_model, GEMINI)

    def test_without_candidates_the_previous_admission_still_applies(self):
        w = worker({'quiet_seconds': 9, 'required_quiet': 5, 'budget_remaining': 10})
        self.assertTrue(w.gate_quiet())
        self.assertIsNone(w.chosen_model)


class FailedBackendPassedOver(unittest.TestCase):
    """The backend whose refusal or unknown outcome ended a retain's previous attempt is passed over for its retry
    when another can serve: its hold (30 s at first) can lapse just before the 30 s retry, and a picked Gemini that
    kept refusing or timing out then got every retry while local was never tried."""
    def test_the_failed_backend_is_passed_over_when_another_can_serve(self):
        w = worker(status(gemini(), local()))
        self.assertTrue(w.gate_quiet({GEMINI}))
        self.assertEqual(w.chosen_model, LOCAL)

    def test_it_still_takes_the_retry_when_it_is_the_only_one(self):
        w = worker(status(gemini(), local(ready=False)))
        self.assertTrue(w.gate_quiet({GEMINI}))
        self.assertEqual(w.chosen_model, GEMINI)

    def test_a_busy_local_engine_is_still_waited_for_not_skipped(self):
        w = worker(status(gemini(), local(quiet_seconds=3)))
        self.assertFalse(w.gate_quiet({GEMINI}))
        self.assertEqual(w.stats['last_defer'], 'backend_busy:' + LOCAL)

    def previous(self, status, refused=False, settled=True, attempts=2):
        w = worker(status_fixture := status)
        class Jobs:
            def get(self, job_id):
                return {'status': status_fixture, 'spec': {'remote_selection': {'model_ref': GEMINI}},
                        'call_records': [{'status': 'SETTLED' if settled else 'UNKNOWN'}]}
            def rejected_without_generation(self, job_id): return refused
        w.jobs = Jobs()
        w._item = lambda d: ('bank', None, None)
        return w._backends_to_avoid({'action': 'retain', 'delivery_id': 'd1', 'attempts': attempts})

    def test_which_previous_attempts_pass_their_backend_over(self):
        self.assertEqual(self.previous('FAILED', refused=True), {GEMINI})        # refused outright
        self.assertEqual(self.previous('AMBIGUOUS', settled=False), {GEMINI})   # timed out / unverified
        self.assertEqual(self.previous('FAILED'), set())                        # an answer that failed (bad JSON)
        self.assertEqual(self.previous('AMBIGUOUS', attempts=1), set())         # a first attempt has no previous one


class Binding(unittest.TestCase):
    setUp = replay.DeliveryUnknownReplayTests.setUp
    claim = replay.DeliveryUnknownReplayTests.claim

    def test_the_chosen_backend_is_what_the_retain_job_is_bound_to(self):
        self.worker.owner.remote = True
        self.worker.gate_quiet = Deliverer.gate_quiet.__get__(self.worker)
        self.worker.gate_status = lambda: status(local(ready=False), gemini())
        self.worker.readback = lambda *args: {'status': 'completed', 'document_id': 'fixture-document'}
        seen = {}
        def bind(cfg, store, reader, document, *, existing_binding=None, model_ref=None):
            seen['model_ref'] = model_ref
            return {'schema': 'engmem.remote-model-selection/v1', 'model_ref': model_ref}
        d = self.claim()
        with patch('engmem.remote_selection.bind_delivery', side_effect=bind):
            self.assertEqual(self.worker.deliver_one(d), 'acked')
        self.assertEqual(seen['model_ref'], GEMINI)
        bank, _, _ = self.worker._item(d)
        job = self.worker.jobs.get(self.worker._job_id(bank, d['delivery_id'], 1))
        self.assertEqual(job['spec']['remote_selection']['model_ref'], GEMINI)


if __name__ == '__main__':
    unittest.main()
