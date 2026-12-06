"""Real loopback HTTP cancellation and peer-disconnect boundaries; no models."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
import time
import unittest

from engmem.deliver import BackendError, Hindsight


class HindsightTransport(unittest.TestCase):
    def server(self, action):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                calls.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                action(self)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return Hindsight(f"http://127.0.0.1:{server.server_port}", "fixture"), calls

    def test_timer_interrupt_before_headers_is_deadline_and_never_retries_post(self):
        client, calls = self.server(lambda _: time.sleep(.6))
        started = time.monotonic()
        with self.assertRaisesRegex(TimeoutError, "hindsight_deadline"):
            client.request("POST", "/v1/default/fixture", {}, timeout=.12)
        self.assertLess(time.monotonic() - started, .5)
        self.assertEqual(calls, ["/v1/default/fixture"])

    def test_peer_eof_before_deadline_is_transport_failure_and_never_retries_post(self):
        def close(handler):
            handler.connection.shutdown(socket.SHUT_RDWR)
            handler.close_connection = True

        client, calls = self.server(close)
        with self.assertRaisesRegex(BackendError, "transport_error"):
            client.request("POST", "/v1/default/fixture", {}, timeout=2)
        self.assertEqual(calls, ["/v1/default/fixture"])

    def test_midbody_timer_interrupt_is_deadline(self):
        def partial(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", "100")
            handler.end_headers()
            handler.wfile.write(b"{")
            handler.wfile.flush()
            time.sleep(.6)

        client, calls = self.server(partial)
        with self.assertRaisesRegex(TimeoutError, "hindsight_deadline"):
            client.request("POST", "/v1/default/fixture", {}, timeout=.12)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
