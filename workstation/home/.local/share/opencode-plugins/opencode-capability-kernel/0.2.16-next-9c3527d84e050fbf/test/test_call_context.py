"""capkit reads the host's call context (OpenCode `_meta["ai.opencode/context"]`) for every capability."""
import os, sys, threading, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from capkit.mcp_stdio import CallContext

TP = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


def ctx(meta):
    return CallContext(tool="t", request_id=1, meta=meta, cancelled=threading.Event(), _progress=lambda *a: None)


class CallContextIds(unittest.TestCase):
    def test_full_context(self):
        c = ctx({"traceparent": TP, "ai.opencode/sessionID": "ses_child",
                 "ai.opencode/context": {"traceID": "0af7651916cd43dd8448eb211c80319c", "spanID": "b7ad6b7169203331",
                                         "parentSpanID": "aaaaaaaaaaaaaaaa", "toolCallID": "call_7", "rootSessionID": "ses_root",
                                         "capability": "media"}})
        ids = c.trace_ids(job_id="job_1")
        self.assertEqual(ids, {"trace_id": "0af7651916cd43dd8448eb211c80319c", "parent_span_id": "b7ad6b7169203331",
                               "tool_call_id": "call_7", "root_session_id": "ses_root", "caller_parent_span_id": "aaaaaaaaaaaaaaaa",
                               "capability_id": "media", "job_id": "job_1"})
        env = c.environment()
        self.assertEqual(env["TRACEPARENT"], TP)
        self.assertEqual(env["OPENCODE_TOOL_CALL_ID"], "call_7")
        self.assertEqual(env["OPENCODE_SESSION_ID"], "ses_child")

    def test_older_host_only_traceparent(self):
        os.environ.pop("OPENCODE_CAP_ID", None)
        ids = ctx({"traceparent": TP}).trace_ids()
        self.assertEqual(ids, {"trace_id": "0af7651916cd43dd8448eb211c80319c", "parent_span_id": "b7ad6b7169203331"})

    def test_no_context(self):
        c = ctx({})
        self.assertEqual(c.trace_ids()["trace_id"], None)
        self.assertIsNone(c.child_traceparent("job"))
        self.assertEqual(c.call, {})

    def test_child_span_is_stable_and_in_trace(self):
        c = ctx({"traceparent": TP})
        a, b = c.child_traceparent("job_1"), c.child_traceparent("job_1")
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("00-0af7651916cd43dd8448eb211c80319c-"))
        self.assertNotEqual(a.split("-")[2], "b7ad6b7169203331")
        self.assertNotEqual(a, c.child_traceparent("job_2"))


if __name__ == "__main__":
    unittest.main()
