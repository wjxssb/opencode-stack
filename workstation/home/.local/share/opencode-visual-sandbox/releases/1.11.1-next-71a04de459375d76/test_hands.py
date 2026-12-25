"""What the user did while they held a sandbox, as the agent is told it (2026-11-10: after an 18 s hold the agent
wrote "maybe they paused/seeked? I can't know exactly what they did"). Fixture tests on plain events and drawn
screens; the real listener is test_hands_host.py."""
import base64, io, json, os, tempfile, threading, time, unittest
from unittest import mock

os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()
import hands
import server as m
from test_control import Box


def press(t, button, x, y):
    return {"t": t, "type": "press", "button": button, "x": x, "y": y}


def release(t, button, x, y):
    return {"t": t, "type": "release", "button": button, "x": x, "y": y}


def key(t, keysym, state=0):
    return {"t": t, "type": "key", "keysym": keysym, "state": state}


def click(t, x, y, button=1):
    return [press(t, button, x, y), release(t + 0.08, button, x, y)]


class Acts(unittest.TestCase):
    def test_clicks_are_told_with_their_place_and_a_double_click_as_one(self):
        rows = hands.told(hands.acts(click(10.0, 100, 200) + click(12.0, 300, 400) + click(12.2, 301, 400) + click(15.0, 50, 60, 3)), 9.0)
        self.assertEqual(rows, [
            {"n": 1, "at_seconds": 1.0, "what": "click", "button": "left", "x": 100, "y": 200},
            {"n": 2, "at_seconds": 3.0, "what": "click", "button": "left", "count": 2, "x": 300, "y": 400},
            {"n": 3, "at_seconds": 6.0, "what": "click", "button": "right", "x": 50, "y": 60}])

    def test_a_press_that_ends_elsewhere_is_a_drag(self):
        rows = hands.told(hands.acts([press(1.0, 1, 100, 500), release(1.9, 1, 420, 500)]), 0.0)
        self.assertEqual(rows, [{"n": 1, "at_seconds": 1.0, "what": "drag", "button": "left", "x": 100, "y": 500, "to_x": 420, "to_y": 500}])

    def test_wheel_ticks_one_way_are_one_scroll(self):
        ticks = [e for i in range(5) for e in (press(2.0 + i * 0.1, 5, 640, 400), release(2.05 + i * 0.1, 5, 640, 400))]
        rows = hands.told(hands.acts(ticks + [press(9.0, 4, 640, 400), release(9.05, 4, 640, 400)]), 0.0)
        self.assertEqual([(r["what"], r["direction"], r["ticks"]) for r in rows], [("scroll", "down", 5), ("scroll", "up", 1)])

    def test_what_is_typed_is_counted_and_never_kept(self):
        secret = "Hunter2!pass"
        events = [key(1.0 + i * 0.1, ch, 1 if ch.isupper() or ch == "!" else 0) for i, ch in enumerate(secret)] + [key(3.0, "Return")]
        rows = hands.told(hands.acts(events), 0.0)
        self.assertEqual(rows, [{"n": 1, "at_seconds": 1.0, "what": "typed", "characters": 12},
                                {"n": 2, "at_seconds": 3.0, "what": "key", "key": "Enter"}])
        told = json.dumps(rows)
        for ch in ("Hunter", "pass", "!"):
            self.assertNotIn(ch, told)

    def test_keys_that_are_not_characters_and_shortcuts_are_named(self):
        events = [key(1.0, "Control_L"), key(1.1, "w", hands.MOD_CTRL), key(2.0, "Left", hands.MOD_ALT), key(3.0, "Escape"),
                  key(4.0, "F5"), key(5.0, "Down"), key(5.2, "Down"), key(5.4, "Down"), key(6.0, "Shift_L")]
        rows = hands.told(hands.acts(events), 0.0)
        self.assertEqual([(r["what"], r["key"], r.get("times", 1)) for r in rows],
                         [("shortcut", "ctrl+w", 1), ("shortcut", "alt+Left", 1), ("key", "Escape", 1), ("key", "F5", 1), ("key", "Down", 3)])

    def test_a_long_hold_tells_the_first_actions_and_how_many_more(self):
        many = [e for i in range(60) for e in click(1.0 + i, 10 + i * 20, 10)]
        self.assertEqual(len(hands.told(hands.acts(many), 0.0)), hands.MOST)


class Back(unittest.TestCase):
    def test_a_scroll_is_undone_by_the_same_ticks_the_other_way(self):
        ways, cannot = hands.back([{"n": 1, "what": "scroll", "direction": "down", "ticks": 5, "x": 640, "y": 400}], {})
        self.assertEqual(ways, [{"undoes": 1, "how": "sandbox_scroll up by 5 ticks at (640, 400)"}])
        self.assertEqual(cannot, [])

    def test_the_newest_action_is_undone_first(self):
        rows = [{"n": 1, "what": "click", "button": "left", "x": 1, "y": 1}, {"n": 2, "what": "scroll", "direction": "up", "ticks": 2, "x": 5, "y": 5}]
        self.assertEqual([w["undoes"] for w in hands.back(rows, {})[0]], [2, 1])

    def test_a_page_that_became_another_one_is_left_with_back_and_a_new_window_is_closed(self):
        ways, cannot = hands.back([], {"opened": ["登录"], "closed": ["设置"],
                                       "retitled": [{"was": "Video one - Google Chrome", "now": "Video two - Google Chrome"}]})
        self.assertIn("close that window", ways[0]["how"]); self.assertEqual(ways[0]["window"], "登录")
        self.assertIn("Back", ways[1]["how"]); self.assertEqual(ways[1]["was"], "Video one - Google Chrome")
        self.assertEqual(cannot[0]["window"], "设置")

    def test_typed_text_and_plain_keys_cannot_be_undone_from_the_record(self):
        ways, cannot = hands.back([{"n": 1, "what": "typed", "characters": 8}, {"n": 2, "what": "key", "key": "Enter"},
                                   {"n": 3, "what": "shortcut", "key": "alt+Left"}], {})
        self.assertEqual(ways, [{"undoes": 3, "how": hands.REVERSE["alt+Left"]}])
        self.assertEqual([c["what"] for c in cannot], [2, 1])

    def test_windows_before_and_after(self):
        self.assertEqual(hands.window_changes({1: "a", 2: "b", 3: "c"}, {1: "a", 2: "B", 4: "d"}),
                         {"opened": ["d"], "closed": ["c"], "retitled": [{"was": "b", "now": "B"}]})
        self.assertEqual(hands.window_changes({1: "a"}, {1: "a"}), {})


def screen(colour=(240, 240, 240)):
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (1600, 1000), colour)
    ImageDraw.Draw(image).rectangle((880, 460, 1120, 540), fill=(30, 120, 220))      # a button
    return image


class Sheet(unittest.TestCase):
    def test_each_pointer_action_is_shown_on_the_screen_as_it_was(self):
        actions = hands.acts(click(1.0, 1000, 500) + [press(3.0, 5, 800, 700), release(3.1, 5, 800, 700)] + [key(4.0, "Return")])
        for a in actions:
            if a["what"] in ("click", "scroll"):
                a["shot"] = hands.around(screen(), a["x"], a["y"])
        rows = hands.told(actions, 0.0)
        page = hands.sheet(actions, rows)
        self.assertEqual(page.size, (2 * 400 + 6, 250 + 24))                # two pictures: the key has none
        self.assertEqual(page.getpixel((10, 5)), (255, 204, 0))             # the label's band
        self.assertEqual(page.getpixel((120, 24 + 125)), (30, 120, 220))    # the button that was clicked, around the spot
        self.assertNotIn("shot", rows[0])
        self.assertEqual(hands.label(rows[0]), "1  left click at 1000,500"); self.assertEqual(hands.label(rows[1]), "2  scroll down x1 at 800,700")

    def test_no_pointer_action_no_sheet(self):
        actions = hands.acts([key(1.0, "Return")])
        self.assertIsNone(hands.sheet(actions, hands.told(actions, 0.0)))

    def test_a_spot_at_the_screens_edge_stays_inside_the_picture(self):
        part, left, top = hands.around(screen(), 1595, 4)
        self.assertEqual((part.size, left, top), ((400, 250), 1200, 0))


class FakeHands:
    problem = None

    def __init__(self, events, before, shots=True):
        self.events, self.before, self.shots = events, before, shots

    def take(self):
        actions = hands.acts(self.events)
        if self.shots:
            for a in actions:
                if a["what"] in ("click", "drag", "scroll"):
                    a["shot"] = hands.around(screen(), a["x"], a["y"])
        return {"began": 100.0, "windows_before": self.before, "actions": actions}


class Digest(unittest.TestCase):
    """The whole record of a hold, in sections: hold, did, changed, now, before, to_get_back."""

    def held(self, events, before, now, by="human-bar", outcome="done", handed_over=False, **more):
        box = Box()
        box.parts, box.handed_over = {"items": [{"role": "push button", "name": "New"}]}, handed_over
        box.hands = FakeHands(events, before, **more)
        box.capture = lambda: None
        box.last_step = {"id": "sbx_control:8", "tool": "sandbox_click", "t": 95.0, "intent": "pause the video", "expect": "it pauses"}
        state = {"mode": "agent", "by": "human-bar", "ts": 118.0, "epoch": 2, "outcome": outcome, "previous": {"mode": "human", "by": by, "ts": 100.0}}
        self.journaled = []
        with mock.patch.object(m, "screen_journal", return_value=None), mock.patch.object(m, "window_titles", lambda b: now), \
                mock.patch.object(m, "journal_event", lambda kind, b, **data: self.journaled.append((kind, data))):
            return box, m.sandbox_digest(box, state)

    def test_the_record_has_its_sections_in_order(self):
        one, two = {7: "Video one - Google Chrome"}, {7: "Video two - Google Chrome", 9: "登录"}
        box, digest = self.held(click(103.0, 1000, 500) + [press(108.0, 5, 800, 700), release(108.1, 5, 800, 700)], one, two)
        self.assertEqual(list(digest), ["schema", "hold", "did", "changed", "now", "before", "to_get_back"])
        self.assertEqual(digest["hold"], {"by": "user", "taken_with": "「我来操作」 on the sandbox's bar",
                                          "ended_with": "the user handed it back (交还 Agent)", "seconds": 18.0})
        self.assertEqual([(a["n"], a["what"], a["at_seconds"]) for a in digest["did"]["actions"]], [(1, "click", 3.0), (2, "scroll", 8.0)])
        self.assertEqual(digest["did"]["typed_text"], "counted, never recorded")
        self.assertEqual(digest["changed"]["windows"], {"opened": ["登录"], "retitled": [{"was": "Video one - Google Chrome", "now": "Video two - Google Chrome"}]})
        self.assertEqual(digest["now"]["windows"], ["Video two - Google Chrome", "登录"])
        self.assertEqual(digest["before"]["your_last_step"], {"id": "sbx_control:8", "tool": "sandbox_click", "intent": "pause the video",
                                                              "expect": "it pauses", "seconds_before_the_hold": 5.0})
        self.assertIn("sandbox_history step=sbx_control:8", digest["before"]["see_it"])
        self.assertEqual([w["undoes"] for w in digest["to_get_back"]], ["a window opened", "the page changed", 2, 1])
        json.dumps(digest)                                                  # nothing in it that an answer cannot carry

    def test_the_sheet_goes_into_the_answer_before_the_screenshot(self):
        box, digest = self.held(click(103.0, 1000, 500), {}, {})
        self.assertIn("sheet", digest["did"])
        shot = io.BytesIO(); screen().save(shot, "PNG")
        content = [{"type": "text", "text": "{}"}, {"type": "image", "data": base64.b64encode(shot.getvalue()).decode(), "mimeType": "image/png"}]
        m.handback_sheet(box, content)
        self.assertEqual([p.get("mimeType", "text") for p in content], ["text", "text", "image/jpeg", "image/png"])
        self.assertIn("what the user did", content[1]["text"])
        folded = json.loads(m.one_note(content)[0]["text"])                 # one note: the caption names the picture
        self.assertEqual(folded["images"], [{"index": 1, "shows": content[1]["text"]}])
        self.assertIsNone(box.__dict__.get("handback_sheet"))               # attached once

    def test_a_hold_in_which_nothing_was_pressed_says_so(self):
        box, digest = self.held([], {7: "a"}, {7: "a"})
        self.assertEqual(digest["did"]["actions"], []); self.assertIn("no click, scroll or key", digest["did"]["note"])
        self.assertNotIn("to_get_back", digest); self.assertNotIn("sheet", digest["did"])
        self.assertEqual(self.journaled, [])

    def test_whatever_they_did_there_fast_control_asks_them_from_then_on(self):
        """One click may have been "Log in", and no key at all a code they scanned with their phone (quick.they_had_it)."""
        for events in ([key(103.0, "Left")], click(103.0, 1000, 500), []):
            box, _ = self.held(events, {7: "a"}, {7: "a"})
            self.assertIn("你用过", m.quick.why_ask(box), events)

    def test_the_hold_is_in_the_journal_between_the_agents_steps(self):
        self.held(click(103.0, 1000, 500), {}, {})
        (kind, data), = self.journaled
        self.assertEqual((kind, data["actor"], data["after_step"], data["seconds"]), ("user_actions", "human", "sbx_control:8", 18.0))
        self.assertEqual(data["actions"][0]["what"], "click"); self.assertNotIn("shot", data["actions"][0])

    def test_a_sandbox_that_is_not_listened_to_says_why(self):
        box = Box()
        box.capture = lambda: None
        box.windows = lambda: []
        box.hands_problem = "the sandbox's screen cannot be listened to (no RECORD extension)"
        with mock.patch.object(m, "screen_journal", return_value=None):
            digest = m.sandbox_digest(box, {"mode": "agent", "ts": 10.0, "previous": {"mode": "human", "by": "human-bar", "ts": 4.0}})
        self.assertEqual(digest["did"], {"recorded": False, "why": box.hands_problem})
        self.assertTrue(m.quick.why_ask(box))            # nobody can say what they did


class Follows(unittest.TestCase):
    """Hands keeps only what was done while the user had the sandbox, and the screen around each pointer action."""

    def test_events_count_only_while_the_user_holds_it(self):
        held = {"now": False}
        h = hands.Hands(999, holding=lambda: held["now"], look=screen, windows=lambda: {1: "a"})
        threading.Thread(target=h._mind, daemon=True).start()
        try:
            time.sleep(0.3)
            self.assertFalse(h._held)
            held["now"] = True
            deadline = time.time() + 3
            while time.time() < deadline and not (h._held and h.frames):
                time.sleep(0.05)
            self.assertTrue(h._held); self.assertEqual(h.before["windows"], {1: "a"})
            row = press(time.time(), 1, 1000, 500)
            h._picture(row)
            h.events += [row, release(time.time(), 1, 1000, 500)]
            self.assertEqual(row["shot"][0].size, (400, 250))
            held["now"] = False
            time.sleep(0.6)
            self.assertFalse(h._held)
            taken = h.take()
            self.assertEqual([a["what"] for a in taken["actions"]], ["click"]); self.assertEqual(taken["windows_before"], {1: "a"})
            self.assertEqual(h.take()["actions"], [])                       # taken once
        finally:
            h._halt.set()

    def test_a_hold_nobody_was_told_of_is_not_lost_in_the_next(self):
        """They signed in, gave it back, and took it once more before the agent had looked: the first hold's clicks were gone (review, 2026-12-23)."""
        held = {"now": False}
        h = hands.Hands(999, holding=lambda: held["now"], look=screen, windows=lambda: {1: "a"})
        threading.Thread(target=h._mind, daemon=True).start()
        try:
            for n in range(2):
                held["now"] = True
                deadline = time.time() + 3
                while time.time() < deadline and not h._held:
                    time.sleep(0.02)
                h.events += click(time.time(), 100 + 200 * n, 50)
                held["now"] = False
                while time.time() < deadline and h._held:
                    time.sleep(0.02)
            self.assertEqual([a["x"] for a in h.take()["actions"]], [100, 300])
        finally:
            h._halt.set()

    def test_only_the_first_pointer_actions_keep_a_picture(self):
        h = hands.Hands(999, holding=lambda: True, look=screen)
        h.frames = [(time.time(), screen())]
        for i in range(hands.SHOTS + 5):
            row = press(time.time() + i * 5, 1, 100 + i, 100)
            h._picture(row)
            h.events.append(row)
        self.assertEqual(sum(1 for e in h.events if "shot" in e), hands.SHOTS)


if __name__ == "__main__":
    unittest.main()
