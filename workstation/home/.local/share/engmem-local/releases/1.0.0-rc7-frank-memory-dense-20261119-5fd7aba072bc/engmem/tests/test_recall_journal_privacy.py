"""A recall's journal line holds ids, digests, counts and the router's own labels, never the request's words (2026-11-10 audit: an exact
lookup reached metrics["intents"], and the bridge wrote its query term to the journal 305 times in 45 h)."""
import json
import tempfile
import threading
import types
import unittest
import urllib.request
from unittest import mock

from engmem import bridge
from engmem.retrieval import INTENT_NAMES, intents

TERM = "JOURNAL_TERM_7Q"
# What metrics["intents"] held before the fix: the last exact lookup, its term with it.
LOOKUP = {"term": TERM, "total": 1, "sessions": 1, "shown": 1, "from": 0, "_positions": {"ev_" + "a" * 64: 0}, "_end": 1, "_total": 1}
BODY = {"session_id": "ses_private_name", "directory": "/private/dir", "query": f"why did {TERM} fail", "mode": "auto"}


class Line(unittest.TestCase):
    def test_whatever_a_metric_holds_the_line_holds_no_request_words(self):
        for value in (LOOKUP, [LOOKUP], ["episodic", LOOKUP, TERM], TERM, {"term": TERM}, None):
            line = bridge.recall_journal_line("rid", BODY, "auto", "available", {"intents": value, "tier": "t1"}, 1.0)
            text = json.dumps(line)
            for words in (TERM, "ses_private_name", "/private/dir"):
                self.assertNotIn(words, text, value)
        self.assertEqual(bridge.recall_journal_line("rid", BODY, "auto", "available", {"intents": ["episodic", LOOKUP]}, 1.0)["intents"],
                         ["episodic"])

    def test_the_router_s_intent_names_stay_in_their_order(self):
        names = intents("why did the deploy fail, and what calls run_step currently")
        self.assertGreater(len(names), 1)
        self.assertLessEqual(set(names), INTENT_NAMES)
        self.assertEqual(bridge.recall_journal_line("rid", BODY, "manual", "available", {"intents": names}, 1.0)["intents"], names)

    def test_a_mode_the_request_made_up_is_named_invalid(self):
        for mode in bridge.RECALL_MODES:
            self.assertEqual(bridge.recall_journal_line("rid", BODY, mode, "available", {}, 1.0)["mode"], mode)
        self.assertEqual(bridge.recall_journal_line("rid", BODY, TERM, "unavailable", {}, 1.0)["mode"], "invalid")


class Handler(unittest.TestCase):
    """The real handler, on a bridge whose metrics still carry a lookup and a request whose mode is made up: neither reaches the journal
    nor the status counters."""

    def test_the_line_the_handler_writes(self):
        servers, bridges = [], []

        class Server(bridge.ThreadingHTTPServer):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                servers.append(self)

        class Fake:
            key, owner = "k" * 32, None

            def __init__(self, cfg):
                self.metrics, self.admission = bridge.Metrics(), threading.BoundedSemaphore(2)
                self.traces = types.SimpleNamespace(event=lambda event: None)
                bridges.append(self)

            def warm_caches(self):
                pass

            def recall(self, body, started_at=None):
                frame = {"type": "ENGINEERING_MEMORY", "version": 1, "status": "available", "reason": None}
                return frame, {"tier": "t1", "intents": LOOKUP, "frame_tokens": 10, "sources": 1, "phases": {"final": 1.0}}

        with tempfile.TemporaryDirectory() as state, mock.patch.object(bridge, "Bridge", Fake), \
                mock.patch.object(bridge, "ThreadingHTTPServer", Server), mock.patch.object(bridge.memtrim, "report_on_signal", lambda *_: None):
            thread = threading.Thread(target=bridge.serve, args=({"bridge": {"host": "127.0.0.1", "port": 0}, "state_dir": state},), daemon=True)
            with self.assertLogs("engmem.bridge", level="INFO") as logged:
                thread.start()
                for _ in range(500):
                    if servers:
                        break
                    threading.Event().wait(.01)
                server = servers[0]
                try:
                    for mode in ("auto", f"{TERM} as a mode"):
                        request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/recall",
                                                         data=json.dumps({**BODY, "mode": mode}).encode(), method="POST",
                                                         headers={"Authorization": "Bearer " + Fake.key, "Content-Type": "application/json"})
                        with urllib.request.urlopen(request, timeout=10) as response:
                            self.assertEqual(json.loads(response.read())["status"], "available")
                    # What the status file would say: its counters and latency keys are named by mode too.
                    counters = json.dumps(bridges[0].metrics.snapshot())
                finally:
                    server.shutdown()
                    thread.join(10)
        lines = [json.loads(entry.split(":", 2)[2]) for entry in logged.output if '"event": "recall"' in entry]
        self.assertEqual([line["mode"] for line in lines], ["auto", "invalid"])
        for line in lines:
            # A lookup where the list belongs is no intent list: nothing is reported.
            self.assertIsNone(line["intents"])
            self.assertEqual(line["tier"], "t1")
        text = json.dumps(lines)
        for words in (TERM, "ses_private_name", "/private/dir"):
            self.assertNotIn(words, text)
            self.assertNotIn(words, counters)
        self.assertIn("latency_ms_invalid", counters)


if __name__ == "__main__":
    unittest.main()
