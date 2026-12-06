"""Current session privacy authorization: fixtures only, no model/backend calls."""
import copy
import unittest

from engmem.session_privacy import privacy_allowed
from engmem.tests.test_capture import Base, NOW, info, msg


class SessionPrivacy(Base):
    def capture(self, sid="ses_a", **extra):
        self.api.add(info(sid, self.d, NOW, **extra), [msg("msg_" + sid, "user", NOW - 10, text="public task")])
        self.cap.sync_session(self.api.session(sid))

    def check(self, sid="ses_a"):
        return privacy_allowed(self.api, self.store, sid, self.d)

    def test_current_public_capture_allowed(self):
        self.capture()
        self.assertEqual(self.check(), {"allowed": True, "status": "allowed", "reason": "current_capture_privacy_verified", "checked_sessions": 1})

    def test_unknown_or_missing_owner_never_allowed(self):
        self.assertFalse(self.check()["allowed"])
        self.api.add(info("ses_a", self.d, NOW), [])
        self.assertEqual(self.check()["reason"], "privacy_capture_missing_or_incomplete")

    def test_public_query_in_private_session_excluded(self):
        self.api.add(info("ses_a", self.d, NOW), [msg("msg_1", "user", NOW - 2, text="/private project secret"),
                    msg("msg_2", "user", NOW - 1, text="why did project fail")])
        self.cap.sync_session(self.api.session("ses_a"))
        result = self.check()
        self.assertEqual(result["status"], "excluded")
        self.assertFalse(result["allowed"])
        self.assertNotIn("project secret", str(result))

    def test_stale_capture_revision_denied(self):
        self.capture()
        self.api.sessions_["ses_a"]["time"]["updated"] += 1
        self.assertEqual(self.check()["reason"], "privacy_capture_stale")

    def test_incomplete_or_deleted_capture_denied(self):
        self.capture()
        for sql in ("UPDATE sessions SET backfill_done=0", "UPDATE sessions SET backfill_done=1,deleted_at=1"):
            self.store.db.execute(sql)
            self.assertEqual(self.check()["reason"], "privacy_capture_missing_or_incomplete")

    def test_old_policy_and_missing_coverage_denied(self):
        import json
        self.capture()
        original = self.store.session("ses_a")["info"]
        for key, value in (("policy", "engmem-privacy/1"), ("coverage", None), ("checked", False)):
            changed = copy.deepcopy(original)
            changed["capture_privacy"][key] = value
            self.store.db.execute("UPDATE sessions SET info_json=?", (json.dumps(changed),))
            self.assertEqual(self.check()["reason"], "privacy_policy_or_coverage_unproven")

    def test_parent_must_also_have_current_captured_privacy(self):
        self.capture("ses_parent")
        self.capture(parentID="ses_parent")
        self.assertEqual(self.check()["checked_sessions"], 2)
        self.api.sessions_["ses_parent"]["time"]["updated"] += 1
        self.assertEqual(self.check()["reason"], "privacy_capture_stale")

    def test_live_fork_parent_mismatch_denied(self):
        self.capture("ses_parent")
        self.capture(parentID="ses_parent")
        self.api.sessions_["ses_parent"]["projectID"] = "foreign"
        self.assertEqual(self.check()["reason"], "privacy_owner_scope_unproven")

    def test_both_parent_and_fork_ancestors_are_required(self):
        from engmem.sources.opencode import ExportError
        self.capture("ses_parent")
        with self.assertRaises(ExportError):
            self.capture(parentID="ses_parent", fork={"sessionID": "ses_unseen", "boundary": {"messageID": "msg_0"}})
        self.assertFalse(self.check()["allowed"])

    def test_owner_change_during_check_denied(self):
        self.capture()
        original = self.api.session
        calls = [0]
        def changed(sid):
            calls[0] += 1
            result = copy.deepcopy(original(sid))
            if calls[0] == 2:
                result["time"]["updated"] += 1
            return result
        self.api.session = changed
        self.assertEqual(self.check()["reason"], "privacy_owner_changed_during_check")

    def test_owner_deleted_between_checks_denied(self):
        self.capture()
        self.assertTrue(self.check()["allowed"])
        del self.api.sessions_["ses_a"]
        self.assertFalse(self.check()["allowed"])


if __name__ == "__main__":
    unittest.main()
