"""Deleted-owner-session recall must be fail-closed unavailable, not an error.

No owner, provider, model or production API is invoked by these tests.
"""
import unittest
from unittest.mock import patch

from engmem.bridge import Bridge
from engmem.sources.opencode import ExportError


def minimal_bridge():
    bridge = Bridge.__new__(Bridge)
    bridge.cfg = {"retrieval": {"auto_recall_directories": [], "manual_recall": True}}
    return bridge


class DeletedSessionRecall(unittest.TestCase):
    def _recall(self, side_effect):
        bridge = minimal_bridge()
        with patch.object(Bridge, "refresh_config", lambda self: None), \
             patch.object(Bridge, "session_directory", lambda self, session_id: side_effect(session_id)):
            return bridge.recall({"mode": "manual", "directory": "/work", "session_id": "ses_x", "query": "q"})

    def test_missing_owner_session_returns_unavailable_frame(self):
        frame, metrics = self._recall(lambda session_id: (_ for _ in ()).throw(ExportError("http_status_404", 404)))
        self.assertEqual(frame["status"], "unavailable")
        self.assertEqual(frame["reason"], "owner_session_deleted")
        self.assertEqual(frame["binding"], {"session_id": "ses_x", "directory": "/work"})
        self.assertEqual(metrics["tier"], "admission")

    def test_other_export_failures_still_raise(self):
        with self.assertRaises(ExportError):
            self._recall(lambda session_id: (_ for _ in ()).throw(ExportError("unavailable_OSError", 503)))

    def test_directory_mismatch_still_refuses(self):
        with self.assertRaises(PermissionError):
            self._recall(lambda session_id: "/elsewhere")


if __name__ == "__main__":
    unittest.main()
