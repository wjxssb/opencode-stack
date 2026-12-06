"""The shared local model's monitor reads NInfer (2026-11-05): its /metrics is Prometheus text, so reading that left the
lane never ready and retain offline from the cutover on."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from engmem.llmgate import SharedModelMonitor


class Fake(BaseHTTPRequestHandler):
    routes = {}

    def log_message(self, *_):
        pass

    def do_GET(self):
        body = self.routes.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(200)
        self.send_header('content-length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class SharedModelMonitorTest(unittest.TestCase):
    def serve(self, routes):
        handler = type('Handler', (Fake,), {'routes': routes})
        server = HTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}'

    def monitor(self, routes):
        base = self.serve({**routes, '/switch/status': {'state': 'ready', 'active_model': 'bonsai2-27b', 'pid': 1, 'active_requests': 0, 'queued_requests': 0},
                           '/v1/models': {'data': [{'id': 'bonsai2-27b'}]}})
        return SharedModelMonitor({'backend': base, 'gateway_status': base + '/switch/status', 'gateway_model': 'bonsai2-27b', 'model': 'bonsai2-27b'})

    def test_an_idle_ninfer_is_ready_and_not_busy(self):
        monitor = self.monitor({'/metrics': '# HELP text\nninfer:x 1\n', '/v1/load': {'requests': {'admitted': 0, 'waiting': 0}}})
        monitor.sample(verify_model=True)
        self.assertTrue(monitor.last_sample['ready'])
        self.assertFalse(monitor.last_sample['busy'])

    def test_a_working_ninfer_is_busy(self):
        monitor = self.monitor({'/v1/load': {'requests': {'admitted': 2, 'waiting': 1}}})
        monitor.sample(verify_model=True)
        self.assertTrue(monitor.last_sample['busy'])
        self.assertEqual(monitor.last_sample['queued'], 1)

    def test_an_engine_without_load_still_reports_on_metrics(self):
        monitor = self.monitor({'/metrics': {'live': {'state': 'idle', 'queued': 0}}})
        monitor.sample(verify_model=True)
        self.assertEqual(monitor.last_sample['state'], 'idle')
        self.assertFalse(monitor.last_sample['busy'])


class FreeLanes(SharedModelMonitorTest):
    """A retain waits for a free lane, not for the whole engine to fall silent: with one person working, a global quiet
    window never arrived (2026-11-05: no retain for an hour with three of four lanes idle)."""

    def lane(self, admitted, waiting=0, active=None, queued=0, **config):
        base = self.serve({'/switch/status': {'state': 'ready', 'active_model': 'bonsai2-27b', 'pid': 1,
                                              'active_requests': admitted if active is None else active, 'queued_requests': queued},
                           '/v1/models': {'data': [{'id': 'bonsai2-27b'}]},
                           '/v1/load': {'requests': {'admitted': admitted, 'waiting': waiting}}})
        return SharedModelMonitor({'backend': base, 'gateway_status': base + '/switch/status', 'gateway_model': 'bonsai2-27b',
                                   'model': 'bonsai2-27b', 'via_gateway': True, 'max_busy_lanes': 2, **config})

    def test_a_person_on_one_lane_does_not_stop_a_retain(self):
        for admitted in (0, 1, 2):
            with self.subTest(admitted=admitted):
                monitor = self.lane(admitted)
                self.assertTrue(monitor.admit(0))
                self.assertFalse(monitor.last_sample['busy'])
                monitor.finish()

    def test_a_retain_leaves_the_last_lanes_to_people(self):
        for admitted in (3, 4):
            with self.subTest(admitted=admitted):
                self.assertFalse(self.lane(admitted).admit(0))

    def test_anything_waiting_comes_first(self):
        self.assertFalse(self.lane(1, waiting=1).admit(0))
        self.assertFalse(self.lane(1, queued=1).admit(0))

    def test_an_engine_not_ready_admits_nothing(self):
        monitor = self.lane(0)
        monitor.g = {**monitor.g, 'gateway_model': 'another'}
        self.assertFalse(monitor.admit(0))

    def test_one_call_at_a_time_still(self):
        monitor = self.lane(0)
        self.assertTrue(monitor.admit(0))
        self.assertFalse(monitor.admit(0))

    def test_its_own_call_is_not_counted_as_someone_else_s(self):
        monitor = self.lane(3)
        monitor.ours_inflight = True
        monitor.sample()
        self.assertFalse(monitor.last_sample['busy'])

    def test_a_quiet_window_counts_from_the_last_shortage_of_lanes(self):
        monitor = self.lane(1)
        monitor.sample(verify_model=True)
        monitor.last_foreign_busy -= 100
        monitor.sample(verify_model=True)
        self.assertGreater(monitor.quiet_for(), 50)
        self.assertTrue(monitor.admit(30))
        monitor.finish()
        short = self.lane(3)
        short.sample(verify_model=True)
        self.assertLess(short.quiet_for(), 5)

    def test_without_the_setting_any_activity_still_waits(self):
        monitor = self.lane(1, max_busy_lanes=None)
        self.assertFalse(monitor.admit(0))
        monitor = self.lane(0, active=1, max_busy_lanes=None)
        self.assertFalse(monitor.admit(0))

    def test_an_engine_without_a_load_route_keeps_the_old_rule(self):
        base = self.serve({'/switch/status': {'state': 'ready', 'active_model': 'bonsai2-27b', 'pid': 1, 'active_requests': 0, 'queued_requests': 0},
                           '/v1/models': {'data': [{'id': 'bonsai2-27b'}]}, '/metrics': {'live': {'state': 'running', 'queued': 0}}})
        monitor = SharedModelMonitor({'backend': base, 'gateway_status': base + '/switch/status', 'gateway_model': 'bonsai2-27b',
                                      'model': 'bonsai2-27b', 'max_busy_lanes': 2})
        self.assertFalse(monitor.admit(0))


if __name__ == '__main__':
    unittest.main()
