"""cu-verify/1 at the shared step layer: begin_step refuses a third no-effect input, finish_step's verdict comes from the
host's measurements (server.step_verification, server.repeat_key_of)."""
import types
import unittest

import server


def box(**kw):
    b = types.SimpleNamespace(gui=True, sight=None, **kw)
    return b


class Keys(unittest.TestCase):
    def test_a_named_control_is_the_one_it_was_resolved_to(self):
        # Codex review 26: nth, the role and the resolved place say which of several "Save" it is
        g = server.cu_verify.RepeatGuard()
        key = lambda point, **a: server.repeat_key_of("sandbox_click", {"name": "Save", **a}, point)
        for _ in range(2):
            g.record(key([40, 40], nth=1), "sent", True)
        self.assertEqual(g.check(key([40, 40], nth=1)), 2)
        self.assertIsNone(g.check(key([240, 40], nth=2)))
        self.assertIsNone(g.check(key([40, 40], nth=1, role="link")))
        # p7 is a number of one listing: elsewhere on the screen it is another control
        self.assertNotEqual(server.repeat_key_of("sandbox_click", {"part": "p7"}, [10, 10]),
                            server.repeat_key_of("sandbox_click", {"part": "p7"}, [300, 200]))

    def test_only_the_very_same_point_is_the_same_input(self):
        g = server.cu_verify.RepeatGuard
        self.assertTrue(g.same(server.repeat_key_of("sandbox_click", {}, [100, 100]), server.repeat_key_of("sandbox_click", {}, [100, 100])))
        self.assertFalse(g.same(server.repeat_key_of("sandbox_click", {}, [100, 100]), server.repeat_key_of("sandbox_click", {}, [104, 100])))
        self.assertFalse(g.same(server.repeat_key_of("sandbox_click", {}, [100, 100]), server.repeat_key_of("sandbox_click", {}, [200, 100])))

    def test_a_drag_is_its_pickup_and_its_drop(self):
        # Codex round 27 on #101: two drags to a wrong drop must not block a corrected drop from the same pickup
        g = server.cu_verify.RepeatGuard
        k = lambda *t: server.repeat_key_of("sandbox_drag", {}, list(t))
        self.assertFalse(g.same(k(100, 100, 200, 100), k(100, 100, 400, 300)))
        self.assertTrue(g.same(k(100, 100, 200, 100), k(100, 100, 200, 100)))
        guard = g()
        for _ in range(g.LIMIT):
            guard.record(k(100, 100, 200, 100), "executed", True)
        self.assertIsNotNone(guard.check(k(100, 100, 200, 100)))   # the same drag again is held
        self.assertIsNone(guard.check(k(100, 100, 400, 300)))      # a corrected drop goes

    def test_keys_and_text_are_part_of_the_input(self):
        self.assertNotEqual(server.repeat_key_of("sandbox_key", {"keys": "Return"}, None), server.repeat_key_of("sandbox_key", {"keys": "Tab"}, None))

    def test_scroll_and_hover_are_not_judged(self):
        # Codex round 24: the same text, now with submit, is another input (its Enter was never sent)
        typed = {"sandbox_id": "s", "text": "hello", "intent": "try", "screenshot": False}
        g = server.cu_verify.RepeatGuard()
        for _ in range(2):
            g.record(server.repeat_key_of("sandbox_type", dict(typed, submit=False), None), "sent", True)
        self.assertEqual(g.check(server.repeat_key_of("sandbox_type", dict(typed, intent="again"), None)), 2)
        self.assertIsNone(g.check(server.repeat_key_of("sandbox_type", dict(typed, submit=True), None)))
        self.assertNotEqual(server.repeat_key_of("sandbox_click", {"part": "p1", "button": "right", "count": 2}, None),
                            server.repeat_key_of("sandbox_click", {"part": "p1", "button": "right"}, None))
        self.assertIsNone(server.repeat_key_of("sandbox_scroll", {}, [1, 1]))
        self.assertIsNone(server.repeat_key_of("sandbox_hover", {}, [1, 1]))


class Verdict(unittest.TestCase):
    def test_a_click_that_landed_beside_its_target_is_not_promoted(self):
        got = server.step_verification(box(), {"expect_state": None}, {"landed": {"view_id": "v"}, "nothing_changed": "x"},
                                       {"regions": 0, "exact_rgb_equal": True}, {"action_receipt": {"input_dispatched": True}})
        self.assertEqual(got["level"], "sent")

    def test_not_performed_is_failed(self):
        got = server.step_verification(box(), {}, {}, None, {"performed": False})
        self.assertEqual(got["level"], "failed")

    def test_a_change_without_expectation_is_screen_changed(self):
        got = server.step_verification(box(), {}, {}, {"regions": 2}, {"action_receipt": {"input_dispatched": True}})
        self.assertEqual(got["level"], "screen_changed")

    def step(self, during=lambda: None, after_read=lambda: None, shown=(), click=None):
        """One click through begin_step and finish_step on a drawn screen. `during`: what happens once the input goes;
        `after_read`: what happens between the reading of the state and the picture taken before the input."""
        import json
        from PIL import Image
        frame = [Image.new("RGB", (320, 200), (255, 255, 255))]
        state = {"items": list(shown)}
        b = types.SimpleNamespace(gui=True, id="s1", label="app", views={}, sight=None)
        b.capture = lambda: frame[0].copy()
        b.parts, b.parts_gen = {"items": ["the agent's own list"]}, 4
        reads = []

        def read(_, why="look", until=None):
            got = {"items": list(state["items"]) or [{"role": "label", "name": "Draft", "states": []}]}
            reads.append(1)
            if len(reads) == 1:
                after_read()
            return got
        self.now = types.SimpleNamespace(frame=frame, state=state)
        for name, fake in (("read_parts", read), ("see", lambda box, **k: frame[0].copy())):
            self.addCleanup(setattr, server, name, getattr(server, name))
            setattr(server, name, fake)
        server.begin_step(b, "sandbox_click", {"expect_state": {"role": "label", "name": "Saved", "state": "visible"}}, [20, 20])
        self.assertEqual((b.parts, b.parts_gen), ({"items": ["the agent's own list"]}, 4))
        during()
        out = server.finish_step(b, [{"type": "text", "text": json.dumps({"performed": True, "action_receipt": {"input_dispatched": True}})}])
        return json.loads(out[0]["text"])["step"]["verification"]

    def saved(self, pixels=True):
        self.now.state["items"] = [{"role": "label", "name": "Saved", "states": []}]
        if pixels:
            self.now.frame[0] = self.now.frame[0].copy()
            self.now.frame[0].paste((0, 0, 0), (100, 100, 180, 140))

    def test_a_state_this_input_brought_about_verifies_it(self):
        self.assertEqual(self.step(during=self.saved)["level"], "independently_verified")

    def test_a_state_that_held_before_the_input_verifies_nothing(self):
        # Codex round 24: a "Saved" label stands there, the click misses Save, the label verified the step
        missed = self.step(shown=[{"role": "label", "name": "Saved", "states": []}])
        self.assertEqual(missed["level"], "insufficient_evidence")
        self.assertEqual(missed["evidence"][-1]["result"], "matched_before_too")

    def test_a_state_that_came_true_by_itself_before_a_missed_input_verifies_nothing(self):
        # Codex round 25: "Saved" appears after the baseline was read and before the click, which then misses
        for when, why in ((dict(after_read=self.saved), "held before it"),       # read again, with the picture: it stood there
                          (dict(during=lambda: self.saved(pixels=False)), "by itself")):
            got = self.step(**when)
            self.assertEqual(got["level"], "insufficient_evidence", got)
            self.assertIn(why, got["missing"])

    def test_a_spot_that_became_another_while_the_state_was_read_is_not_pressed(self):
        def moved():
            self.now.frame[0] = self.now.frame[0].copy()
            self.now.frame[0].paste((200, 0, 0), (0, 0, 60, 60))
        with self.assertRaises(server.ToolError) as caught:
            self.step(after_read=moved)
        self.assertEqual((caught.exception.code, caught.exception.receipt["input_dispatched"]), ("STALE_VIEW", False))

    def test_expect_state_read_on_the_sandbox_bus(self):
        orig = server.read_parts
        try:
            server.read_parts = lambda b, why="look", until=None: {"items": [{"role": "check box", "name": "Bold", "states": ["checked"]}]}
            b = box()
            got = server.step_verification(b, {"expect_state": {"role": "check box", "name": "Bold", "state": "checked"}, "expect_before": "unmatched"}, {},
                                           {"regions": 1}, {"action_receipt": {"input_dispatched": True}})
            self.assertEqual(got["level"], "independently_verified")       # aimed by pixels, read back by structure
            b.sight = {"exact": "accessibility"}
            got = server.step_verification(b, {"expect_state": {"role": "check box", "name": "Bold", "state": "checked"}, "expect_before": "unmatched"}, {},
                                           {"regions": 1}, {"action_receipt": {"input_dispatched": True}})
            self.assertEqual(got["level"], "expected_state")               # aimed and read through the same source
            got = server.step_verification(b, {"expect_state": {"role": "check box", "name": "Italic", "state": "checked"}, "expect_before": "unmatched"}, {},
                                           {"regions": 1}, {"action_receipt": {"input_dispatched": True}})
            self.assertEqual(got["level"], "insufficient_evidence")        # absent: nothing tells
            server.read_parts = lambda b, why="look", until=None: {"items": [{"role": "check box", "name": "Bold", "states": []}]}
            got = server.step_verification(b, {"expect_state": {"role": "check box", "name": "Bold", "state": "checked"}, "expect_before": "unmatched"}, {},
                                           {"regions": 1}, {"action_receipt": {"input_dispatched": True}})
            self.assertEqual(got["level"], "failed")
        finally:
            server.read_parts = orig


class Refusal(unittest.TestCase):
    def test_third_identical_no_effect_click_is_refused_before_input(self):
        b = types.SimpleNamespace(gui=False, id="s1", views={})
        guard = b.__dict__.setdefault("repeat_guard", server.cu_verify.RepeatGuard())
        k = server.repeat_key_of("sandbox_click", {"part": "p3"}, None)
        guard.record(k, "sent", True); guard.record(k, "sent", True)
        with self.assertRaises(server.ToolError) as caught:
            server.begin_step(b, "sandbox_click", {"part": "p3"}, None)
        self.assertEqual(caught.exception.code, "REPEATED_NO_EFFECT")
        self.assertIs(caught.exception.receipt["input_dispatched"], False)
        self.assertFalse(hasattr(b, "step"))

    def test_a_terminal_box_counts_no_unmeasured_outcome_as_no_effect(self):
        # a TUI has no screen compare (changed is None): repeated Down keys are ordinary navigation (Codex round 7 on #101)
        import json
        b = types.SimpleNamespace(gui=False, id="s1", label="tui", views={}, sight=None)
        for i in range(4):
            server.begin_step(b, "sandbox_key", {"key": "Down"}, None)
            server.finish_step(b, content=[{"type": "text", "text": json.dumps({"performed": True, "action_receipt": {"input_dispatched": True}, "row": i})}])
        self.assertEqual(b.steps, 4)


if __name__ == "__main__":
    unittest.main()
