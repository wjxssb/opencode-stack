"""The relay's identity check runs one docker inspect at a time and reuses a positive answer briefly (2026-10-30).

engmem-local-relay (MemoryMax=100M) forked /usr/bin/docker inspect twice per proxied request with up to 8 requests at
once and was OOM-killed by a docker child; deliver's Requires= then restarted deliver as well.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import unittest
import urllib.request

from engmem.relay import IDENTITY_TTL_S, IdentityCheck, RelayServer, make_handler


class FakeInspect:
    def __init__(self, answer=True, seconds=0.05):
        self.answer, self.seconds = answer, seconds
        self.calls = self.running = self.peak = 0
        self.lock = threading.Lock()

    def __call__(self, cfg):
        with self.lock:
            self.calls += 1; self.running += 1; self.peak = max(self.peak, self.running)
        try:
            time.sleep(self.seconds)
            if isinstance(self.answer, BaseException):
                raise self.answer
            return self.answer
        finally:
            with self.lock:
                self.running -= 1


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class IdentityCheckTests(unittest.TestCase):
    def concurrently(self, check, n=8):
        results, barrier = [], threading.Barrier(n)
        def one():
            barrier.wait(); results.append(check({}))
        threads = [threading.Thread(target=one) for _ in range(n)]
        for t in threads: t.start()
        for t in threads: t.join(10)
        return results

    def test_concurrent_checks_share_one_inspect_and_never_overlap(self):
        inspect = FakeInspect()
        self.assertEqual(self.concurrently(IdentityCheck(inspect)), [True] * 8)
        self.assertEqual((inspect.calls, inspect.peak), (1, 1))

    def test_a_positive_answer_expires_after_the_ttl_measured_from_the_inspect_start(self):
        inspect, clock = FakeInspect(seconds=0), Clock()
        check = IdentityCheck(inspect, ttl=2.0, clock=clock)
        self.assertTrue(check({})); self.assertTrue(check({}))
        self.assertEqual(inspect.calls, 1)
        clock.now += 1.99
        self.assertTrue(check({})); self.assertEqual(inspect.calls, 1)
        clock.now += 0.01
        self.assertTrue(check({})); self.assertEqual(inspect.calls, 2)
        clock.now -= 5  # a clock that went back proves nothing
        self.assertTrue(check({})); self.assertEqual(inspect.calls, 3)
        self.assertEqual(IDENTITY_TTL_S, 2.0)

    def test_a_negative_answer_or_a_failure_is_never_reused(self):
        inspect = FakeInspect(answer=True, seconds=0)
        check = IdentityCheck(inspect, ttl=60)
        self.assertTrue(check({}))
        check.ok_at = None
        inspect.answer = False
        self.assertFalse(check({})); self.assertFalse(check({}))
        self.assertEqual(inspect.calls, 3)
        inspect.answer = ValueError('docker output')
        with self.assertRaises(ValueError): check({})
        with self.assertRaises(ValueError): check({})
        self.assertEqual(inspect.calls, 5)
        inspect.answer = True
        self.assertTrue(check({})); self.assertTrue(check({}))
        self.assertEqual(inspect.calls, 6)


class RelayRequests(unittest.TestCase):
    """Actual relay server and stub upstream on loopback: 8 concurrent requests, inspect counted."""

    def setUp(self):
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                raw = json.dumps({'status': 'healthy'}).encode()
                self.send_response(200); self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw))); self.end_headers(); self.wfile.write(raw)
        self.upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.server_close); self.addCleanup(self.upstream.shutdown)
        self.cfg = {'target_ip': '127.0.0.1', 'target_port': self.upstream.server_port, 'timeout_seconds': 10}

    def serve(self, identity_check):
        server = RelayServer(('127.0.0.1', 0), make_handler(self.cfg, identity_check))
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .05}, daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        return 'http://127.0.0.1:%d/health' % server.server_port

    def burst(self, url, n=8):
        statuses, barrier = [], threading.Barrier(n)
        def one():
            barrier.wait()
            try:
                with urllib.request.urlopen(url, timeout=10) as response:
                    statuses.append(response.status)
            except urllib.error.HTTPError as error:
                statuses.append(error.code)
        threads = [threading.Thread(target=one) for _ in range(n)]
        for t in threads: t.start()
        for t in threads: t.join(15)
        return sorted(statuses)

    def test_a_burst_of_eight_requests_forks_one_inspect(self):
        inspect = FakeInspect()
        self.assertEqual(self.burst(self.serve(IdentityCheck(inspect))), [200] * 8)
        self.assertEqual((inspect.calls, inspect.peak), (1, 1))

    def test_an_identity_that_fails_is_refused_for_every_request(self):
        inspect = FakeInspect(answer=False, seconds=0)
        self.assertEqual(self.burst(self.serve(IdentityCheck(inspect))), [503] * 8)
        self.assertEqual(inspect.calls, 8)

    def test_the_default_handler_shares_one_check_across_requests(self):
        route = make_handler(self.cfg).route
        cells = dict(zip(route.__code__.co_freevars, (c.cell_contents for c in route.__closure__)))
        self.assertIsInstance(cells['identity_check'], IdentityCheck)


if __name__ == '__main__':
    unittest.main()
