"""cu-verify/1 levels, the independence rule and the repeat guard (docs/CU-VERIFY-CONTRACT.md)."""
import unittest

import cu_verify as v


class Levels(unittest.TestCase):
    def test_not_sent_is_failed(self):
        self.assertEqual(v.step_level(dispatched="no")["level"], "failed")
        self.assertEqual(v.step_level(error="NOT_SENT_NO_WINDOW_THERE", dispatched="yes")["level"], "failed")

    def test_unknown_dispatch_is_insufficient(self):
        self.assertEqual(v.step_level(dispatched="unknown")["level"], v.INSUFFICIENT)

    def test_a_click_that_changed_nothing_stays_sent_or_executed(self):
        self.assertEqual(v.step_level(dispatched="yes", changed=0)["level"], "sent")
        self.assertEqual(v.step_level(dispatched="yes", reached_target=True, changed=0)["level"], "executed")

    def test_a_caret_or_identical_frame_is_no_screen_change(self):
        got = v.step_level(dispatched="yes", reached_target=True, changed=1, caret_only=True)
        self.assertEqual(got["level"], "executed")
        self.assertEqual(v.step_level(dispatched="yes", changed=0, exact_equal=True)["level"], "sent")

    def test_a_change_without_an_expected_state_is_screen_changed(self):
        got = v.step_level(dispatched="yes", reached_target=True, changed=3)
        self.assertEqual(got["level"], "screen_changed")
        self.assertEqual(v.step_level(dispatched="yes", changed=3)["level"], "screen_changed")
        self.assertEqual(v.step_level(dispatched="yes", reached_target=False, changed=3)["level"], "sent")
        self.assertIn("expect_state", got["missing"])

    def test_a_change_at_another_window_is_not_promoted(self):
        got = v.step_level(dispatched="yes", reached_target=False, changed=3, expect_given=True, expect_status="unavailable",
                           expect_kind="ax_state")
        self.assertEqual(got["level"], v.INSUFFICIENT)

    def test_expected_state_false_is_failed(self):
        got = v.step_level(dispatched="yes", reached_target=True, changed=2, expect_given=True, expect_status="unmatched",
                           expect_kind="ax_state")
        self.assertEqual(got["level"], "failed")

    def test_expected_but_nothing_changed_and_no_reading_is_failed(self):
        got = v.step_level(dispatched="yes", reached_target=True, changed=0, expect_given=True, expect_status=None)
        self.assertEqual(got["level"], "failed")

    def test_pixels_never_verify_independently(self):
        got = v.step_level(dispatched="yes", reached_target=True, changed=2, expect_given=True, expect_status="matched", expect_before="unmatched",
                           expect_kind="roi", aim_family="structure")
        self.assertEqual(got["level"], "expected_state")

    def test_a_structure_readback_of_a_pixel_aim_is_independent(self):
        got = v.step_level(dispatched="yes", reached_target=True, changed=2, expect_given=True, expect_status="matched", expect_before="unmatched",
                           expect_kind="ax_state", aim_family="pixels")
        self.assertEqual(got["level"], "independently_verified")

    def test_the_same_source_as_the_aim_is_not_independent(self):
        got = v.step_level(dispatched="yes", reached_target=True, changed=2, expect_given=True, expect_status="matched", expect_before="unmatched",
                           expect_kind="ax_state", aim_family="structure")
        self.assertEqual(got["level"], "expected_state")

    def test_a_file_readback_is_independent_of_any_aim(self):
        got = v.step_level(dispatched="yes", reached_target=True, changed=2, expect_given=True, expect_status="matched", expect_before="unmatched",
                           expect_kind="file", aim_family="structure")
        self.assertEqual(got["level"], "independently_verified")

    def test_every_verdict_names_its_contract(self):
        self.assertEqual(v.step_level(dispatched="yes")["contract"], "cu-verify/1")


class Task(unittest.TestCase):
    def test_pixels_only_stays_pending(self):
        got = v.task_verdict([{"kind": "roi", "before": "unmatched", "after": "matched"},
                              {"kind": "text", "before": "absent", "after": "matched"}])
        self.assertEqual((got["status"], got["reason"]), ("pending_verification", "pixels_only"))

    def test_pixels_plus_file_verifies(self):
        got = v.task_verdict([{"kind": "roi", "before": "unmatched", "after": "matched"},
                              {"kind": "file_output", "before": "absent", "after": "matched"}])
        self.assertEqual(got["status"], "verified")
        self.assertEqual(got["families"], ["file_output", "pixels"])

    def test_one_unmet_constraint_keeps_it_pending(self):
        got = v.task_verdict([{"kind": "native", "before": "unmatched", "after": "matched"},
                              {"kind": "file", "before": "absent", "after": "absent"}])
        self.assertEqual(got["reason"], "constraint_not_met")
        self.assertEqual([c["status"] for c in got["constraints"]], ["met", "not_observed"])

    def test_already_true_at_configure_is_no_evidence(self):
        got = v.task_verdict([{"kind": "native", "before": "matched", "after": "matched"}])
        self.assertEqual(got["constraints"][0]["status"], "no_initial_difference")

    def test_no_condition_is_pending(self):
        self.assertEqual(v.task_verdict([])["reason"], "no_done_condition")

    def test_a_native_condition_alone_still_verifies(self):
        self.assertEqual(v.task_verdict([{"kind": "native", "before": "unmatched", "after": "matched"}])["status"], "verified")


class Repeat(unittest.TestCase):
    def test_third_identical_no_effect_input_is_refused(self):
        g = v.RepeatGuard()
        k = g.key("sandbox_click", point=(100, 100), action="left")
        for _ in range(2):
            self.assertIsNone(g.check(k))
            g.record(k, "executed", True)
        self.assertEqual(g.check(k), 2)

    def test_a_point_beside_it_may_be_the_next_control(self):
        # Codex round 25: two misses at (100, 100) held back a useful click at (104, 100)
        g = v.RepeatGuard()
        for _ in range(2):
            g.record(g.key("sandbox_click", point=(100, 100)), "sent", True)
        self.assertEqual(g.check(g.key("sandbox_click", point=(100, 100))), 2)
        self.assertIsNone(g.check(g.key("sandbox_click", point=(104, 100))))
        self.assertIsNone(g.check(g.key("sandbox_click", point=(101, 100))))

    def test_what_was_not_measured_is_no_failed_try(self):
        # Codex round 25: a change below the display threshold, and an outcome nobody could tell, counted as "no effect"
        for level, unchanged in (("sent", None), (v.INSUFFICIENT, None), (v.INSUFFICIENT, True)):
            g = v.RepeatGuard()
            k = g.key("sandbox_click", target="p7")
            for _ in range(3):
                g.record(k, level, unchanged)
            self.assertIsNone(g.check(k), (level, unchanged))

    def test_a_change_resets(self):
        g = v.RepeatGuard()
        k = g.key("sandbox_click", target="p7")
        g.record(k, "executed", True)
        g.record(k, "screen_changed", False)
        g.record(k, "executed", True)
        self.assertIsNone(g.check(k))

    def test_a_different_input_resets(self):
        g = v.RepeatGuard()
        a, b = g.key("sandbox_click", target="p7"), g.key("sandbox_key", action="Return")
        g.record(a, "sent", True); g.record(b, "sent", True); g.record(a, "sent", True)
        self.assertIsNone(g.check(a))


if __name__ == "__main__":
    unittest.main()
