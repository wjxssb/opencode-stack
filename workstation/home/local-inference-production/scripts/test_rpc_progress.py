import json
import tempfile
import unittest
from pathlib import Path
from rpc_progress import stalled_workers


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.rows = [dict(event='gpu_model_runner_stage', stage='sampler_index_copy_wait',
                          process_role=f'worker-rank-{rank}', generation=75, rpc_id=66776,
                          request_id='request', monotonic_ns=1_000_000_000) for rank in range(2)]

    def check(self, now=92_000_000_000):
        for rank, row in enumerate(self.rows):
            (self.root/f'worker-rank-{rank}.jsonl').write_text(json.dumps(row)+'\n')
        return stalled_workers(self.root, now)

    def test_observed_sampling_stall(self):
        result = self.check()
        self.assertEqual(result['reason'], 'OWNED_NVIDIA_RPC_STALLED_90S')
        self.assertEqual(result['stall_kind'], 'both_pending')
        self.assertEqual(result['unfinished_ranks'], [0, 1])

    def test_observed_prefill_stall(self):
        for row in self.rows:
            row.update(event='decoder_sync_boundary', decoder={'status': 'pending', 'layer': 'layer.5'})
        self.assertIsNotNone(self.check())

    def test_progress_on_either_worker_prevents_recovery(self):
        self.rows[1]['monotonic_ns'] = 90_000_000_000
        self.assertIsNone(self.check())

    def test_idle_completed_request_is_never_stalled(self):
        for row in self.rows:
            row.update(event='worker_rpc_function_return', method='sample_tokens')
        self.assertIsNone(self.check(now=1_000_000_000_000))

    def test_completed_stage_is_not_pending(self):
        self.rows[0]['stage'] = 'sampler_complete'
        self.assertIsNone(self.check())

    def test_one_worker_returned_does_not_hide_stalled_peer(self):
        for returned_rank in range(2):
            for event in ('worker_rpc_function_return', 'worker_response_enqueue_end'):
                with self.subTest(returned_rank=returned_rank, event=event):
                    self.rows[returned_rank].update(event=event, async_output=True)
                    self.rows[1 - returned_rank]['event'] = 'gpu_model_runner_stage'
                    result = self.check()
                    self.assertEqual(result['stall_kind'], 'peer_returned')
                    self.assertEqual(result['unfinished_ranks'], [1 - returned_rank])

    def test_recent_return_waits_for_full_no_progress_window(self):
        self.rows[1].update(event='worker_rpc_function_return', monotonic_ns=2_000_000_000)
        self.assertIsNone(self.check(now=91_999_999_999))
        self.assertIsNotNone(self.check(now=92_000_000_000))

    def test_recent_pending_progress_prevents_asymmetric_recovery(self):
        self.rows[1]['event'] = 'worker_response_enqueue_end'
        self.rows[0]['monotonic_ns'] = 90_000_000_000
        self.assertIsNone(self.check())

    def test_both_responses_enqueued_are_idle_even_when_old(self):
        for row in self.rows:
            row['event'] = 'worker_response_enqueue_end'
        self.assertIsNone(self.check(now=1_000_000_000_000))

    def test_return_from_other_rpc_generation_or_request_is_not_evidence(self):
        self.rows[1]['event'] = 'worker_rpc_function_return'
        for key, other in (('rpc_id', 66777), ('generation', 76), ('request_id', 'other')):
            with self.subTest(key=key):
                original = self.rows[1][key]
                self.rows[1][key] = other
                self.assertIsNone(self.check())
                self.rows[1][key] = original

    def test_nonterminal_and_unknown_events_do_not_authorize_recovery(self):
        for event in ('worker_response_enqueue_begin', 'worker_rpc_dequeued',
                      'worker_rpc_exception', 'unknown_event'):
            with self.subTest(event=event):
                self.rows[1]['event'] = event
                self.assertIsNone(self.check())

    def test_malformed_correlation_and_stage_fields_fail_closed(self):
        for fields in ({'request_id': []}, {'request_id': {'id': 'request'}},
                       {'generation': True}, {'rpc_id': True}, {'monotonic_ns': True},
                       {'stage': None}, {'stage': []},
                       {'event': 'decoder_sync_boundary', 'decoder': None},
                       {'event': 'async_stall_breadcrumb', 'stage': []}):
            with self.subTest(fields=fields):
                original = dict(self.rows[0])
                self.rows[0].update(fields)
                self.assertIsNone(self.check())
                self.rows[0] = original

    def test_startup_is_not_an_admitted_request(self):
        self.rows[0]['generation'] = 0
        self.assertIsNone(self.check())

    def test_different_rpc_cannot_establish_pair_stall(self):
        self.rows[1]['rpc_id'] += 1
        self.assertIsNone(self.check())

    def test_missing_wrong_rank_and_clock_anomaly(self):
        self.assertIsNone(stalled_workers(self.root, 92_000_000_000))
        self.assertIsNone(self.check(now=500_000_000))
        self.rows[1]['process_role'] = 'worker-rank-0'
        self.assertIsNone(self.check())

    def test_partial_append_does_not_expose_old_pending_record(self):
        self.check()
        with (self.root/'worker-rank-0.jsonl').open('a') as stream:
            stream.write('{"event":')
        self.assertIsNone(stalled_workers(self.root, 92_000_000_000))

    def test_partial_peer_append_does_not_expose_old_return(self):
        self.rows[1]['event'] = 'worker_rpc_function_return'
        self.check()
        with (self.root/'worker-rank-1.jsonl').open('a') as stream:
            stream.write('{"event":')
        self.assertIsNone(stalled_workers(self.root, 92_000_000_000))


if __name__ == '__main__':
    unittest.main()
