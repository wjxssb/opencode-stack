"""Automatic history fast path (2026-10-21): what automatic recall asks Hindsight, lanes side by side, a lane that
fails while another answers (partial), every lane failing (timeout / backend unavailable), and what stays exactly as
it was (manual/deep path, tombstones, deletions, main/subagent parity, the client's timings)."""
import copy
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from engmem.deliver import BackendError, Hindsight
from engmem.deliver import bank_id
from engmem.retrieval import AUTO_TEMPORAL_MAX_CHARS, NO_TEMPORAL_WINDOW
from engmem.tests import test_retrieval_production as production

LONG = ('why did the Aurora migration fail earlier with error 75; ' * 12).strip()
SHORT = 'why did Aurora migration fail'


class LaneBackend:
    """Hindsight per lane: the bank path names the lane; each lane can answer, wait, time out or fail."""

    def __init__(self, facts, banks):
        self.facts, self.calls, self.lock = facts, [], threading.Lock()
        self.behaviour, self.banks = {}, banks

    def request(self, method, path, body=None, timeout=None, allow=(), **kwargs):
        lane = next(name for bank, name in self.banks.items() if bank in path)
        with self.lock:
            self.calls.append({'lane': lane, 'body': copy.deepcopy(body), 'at': time.monotonic()})
        timings = kwargs.get('timings')
        if timings is not None:
            timings.update(connect_ms=0.1, server_ms=1.0)
        action = self.behaviour.get(lane)
        if action == 'timeout':
            time.sleep(0.05)
            raise TimeoutError('hindsight_deadline')
        if action == 'backend':
            raise BackendError(503)
        if isinstance(action, (int, float)):
            time.sleep(action)
        return 200, {'results': copy.deepcopy(self.facts) if lane == 'episodes' else []}


class HistoryFastPath(unittest.TestCase):
    # The production retrieval fixture (store, real tokenizer, one acked episode), without its own tests.
    add_episode = production.Retrieval.add_episode
    tearDown = production.Retrieval.tearDown

    def setUp(self):
        production.Retrieval.setUp(self)
        instance = self.cfg['hindsight']['service_instance_id']
        epoch = self.router.epoch['epoch_id'] if self.router.epoch else None
        banks = {bank_id(instance, self.scope, lane, 2, trust_epoch_id=epoch): lane for lane in ('episodes', 'claims')}
        self.hs = LaneBackend(self.hs.facts, banks)
        self.router.hs = self.hs

    def auto(self, query=LONG, session='ses1'):
        frame, metrics = self.router.frame(self.scope, query, mode='auto', binding={'directory': str(self.path), 'session_id': session})
        return frame, (metrics.get('providers') or {}).get('history') or {}

    def test_long_automatic_query_skips_date_analysis_short_one_keeps_it(self):
        self.assertGreater(len(LONG), AUTO_TEMPORAL_MAX_CHARS)
        frame, history = self.auto(LONG)
        self.assertTrue(self.hs.calls)
        self.assertTrue(all(c['body'].get('temporal_window') == NO_TEMPORAL_WINDOW for c in self.hs.calls))
        self.assertEqual(history.get('outcome'), 'history_available')
        self.assertEqual({lane: info.get('temporal') for lane, info in history['lanes'].items()}, {lane: 'skipped' for lane in history['lanes']})
        self.hs.calls.clear()
        self.auto(SHORT)
        self.assertTrue(self.hs.calls)
        self.assertTrue(all('temporal_window' not in c['body'] for c in self.hs.calls))

    def test_fast_path_returns_the_same_relevant_history_as_the_full_path(self):
        fast, _ = self.auto(LONG)
        full = self.router.frame(self.scope, LONG, mode='manual', binding={'directory': str(self.path), 'session_id': 'ses1'})[0]
        ids = lambda f: [item.get('episode_id') for item in f['relevant_history']]
        self.assertTrue(ids(fast))
        self.assertEqual(ids(fast)[:1], ids(full)[:1])

    def test_manual_and_deep_recalls_keep_the_full_path(self):
        for mode in ('manual', 'deep'):
            self.hs.calls.clear()
            self.router.frame(self.scope, LONG, mode=mode, binding={'directory': str(self.path), 'session_id': 'ses1'})
            self.assertTrue(self.hs.calls)
            self.assertTrue(all('temporal_window' not in c['body'] for c in self.hs.calls), mode)
            # lanes one after the other, as before
            lanes = [c['lane'] for c in self.hs.calls]
            self.assertEqual(lanes, sorted(lanes, key=['episodes', 'claims'].index))

    def test_lanes_run_side_by_side(self):
        self.hs.behaviour = {'episodes': 0.15, 'claims': 0.15}
        frame, history = self.auto(LONG)
        self.assertEqual(set(history['lanes']), {'episodes', 'claims'})
        self.assertLess(history['ms'], 280)  # two 150 ms lanes: one after the other would be 300+
        self.assertLess(abs(self.hs.calls[0]['at'] - self.hs.calls[1]['at']), 0.1)

    def test_a_lane_failing_while_another_answered_is_partial_never_unavailable(self):
        self.hs.behaviour = {'claims': 'timeout'}
        frame, history = self.auto(LONG)
        self.assertEqual(frame['status'], 'partial')
        self.assertIn('history_partial:claims_timeout', frame['warnings'])
        self.assertTrue(frame['relevant_history'])
        self.assertEqual(history['outcome'], 'history_partial')
        self.assertEqual(history['lanes']['claims']['error'], 'timeout')

    def test_every_lane_timing_out_is_unavailable_with_no_results(self):
        self.hs.behaviour = {'episodes': 'timeout', 'claims': 'timeout'}
        frame, history = self.auto(LONG)
        self.assertEqual(frame['status'], 'unavailable')
        self.assertEqual(frame['relevant_history'], [])
        self.assertIn('history_unavailable:TimeoutError', frame['warnings'])
        self.assertEqual(history['outcome'], 'history_timeout')

    def test_backend_unavailable_is_its_own_outcome(self):
        self.hs.behaviour = {'episodes': 'backend', 'claims': 'backend'}
        frame, history = self.auto(LONG)
        self.assertEqual(frame['status'], 'unavailable')
        self.assertEqual(history['outcome'], 'history_backend_unavailable')

    def test_empty_history_is_empty(self):
        self.hs.facts.clear()
        frame, history = self.auto(LONG)
        self.assertEqual(frame['status'], 'empty')
        self.assertEqual(history['outcome'], 'history_empty')

    def test_tombstoned_and_deleted_episodes_never_come_back(self):
        frame, _ = self.auto(LONG)
        self.assertTrue(frame['relevant_history'])
        episode = self.store.episode('ep_one')
        with self.store.tx() as db:
            self.store.add_tombstone(db, 'session:' + episode['session_id'], None, 'fixture_delete')
        frame, _ = self.auto(LONG)
        self.assertEqual(frame['relevant_history'], [])
        with self.store.tx() as db:
            db.execute("UPDATE episodes SET status='deleted' WHERE episode_id='ep_one'")
        frame, _ = self.auto(LONG)
        self.assertEqual(frame['relevant_history'], [])

    def test_retained_history_is_seen_by_the_next_recall(self):
        # No result cache on this path: a newly retained episode is in the very next recall.
        self.add_episode('ep_two', text='Aurora migration failed with error 75 again; staged rollback worked.')
        frame, _ = self.auto(LONG)
        self.assertIn('ep_two', [item.get('episode_id') for item in frame['relevant_history']])

    def test_main_and_subagent_sessions_get_the_same_request(self):
        self.auto(LONG, session='ses_main')
        main = [c['body'] for c in self.hs.calls]
        self.hs.calls.clear()
        self.auto(LONG, session='ses_child')
        self.assertEqual(sorted(json.dumps(b, sort_keys=True) for b in main),
                         sorted(json.dumps(c['body'], sort_keys=True) for c in self.hs.calls))


class ClientTimings(unittest.TestCase):
    def setUp(self):
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                time.sleep(case.delay)
                raw = json.dumps({'results': [{'id': 'x'}]}).encode()
                try:
                    self.send_response(200); self.send_header('Content-Length', str(len(raw))); self.end_headers(); self.wfile.write(raw)
                except OSError:
                    pass  # the client gave up (the deadline test)
        self.delay = 0.0
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)
        self.hs = Hindsight(f'http://127.0.0.1:{self.server.server_port}', 'fixture')

    def test_timings_name_each_stage_and_change_nothing_else(self):
        timings = {}
        status, value = self.hs.request('POST', '/v1/x/memories/recall', {'query': 'q'}, timeout=2, allow=(200,), timings=timings)
        self.assertEqual((status, value), (200, {'results': [{'id': 'x'}]}))
        self.assertTrue({'connect_ms', 'send_ms', 'server_ms', 'read_ms', 'decode_ms', 'request_bytes', 'response_bytes'} <= set(timings))
        self.assertEqual(self.hs.request('POST', '/v1/x/memories/recall', {'query': 'q'}, timeout=2, allow=(200,)), (200, value))

    def test_a_deadline_is_still_a_timeout_and_says_where_it_stopped(self):
        self.delay, timings = 0.5, {}
        with self.assertRaises(TimeoutError):
            self.hs.request('POST', '/v1/x/memories/recall', {'query': 'q'}, timeout=0.15, allow=(200,), timings=timings)
        self.assertIn('send_ms', timings)
        self.assertNotIn('server_ms', timings)  # timed out waiting for the server


if __name__ == '__main__':
    unittest.main()
