#!/usr/bin/env python3
"""panel_watchers.py: a session a side panel shows needs no Agent 屏幕 window on the user's desktop (2026-11-30)."""
import os
import stat
import tempfile
import unittest
from pathlib import Path

import panel_watchers as pw


class PanelWatchers(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "run" / "panels.json"

    def tearDown(self):
        self.dir.cleanup()

    def test_a_panel_that_asked_shows_its_sessions_for_a_while(self):
        pw.note(["ses_aaaaaaaaaaaa", "ses_bbbbbbbbbbbb", "not a session", 7], self.path, now=1000)
        self.assertEqual(pw.watched(self.path, now=1010), {"ses_aaaaaaaaaaaa", "ses_bbbbbbbbbbbb", ""})
        self.assertEqual(pw.watched(self.path, now=1000 + pw.FRESH + 1), set())
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_the_home_screen_is_a_panel_with_no_session(self):
        pw.note([], self.path, now=50)
        self.assertEqual(pw.watched(self.path, now=60), {""})

    def test_old_entries_go_when_the_file_is_written(self):
        pw.note(["ses_aaaaaaaaaaaa"], self.path, now=0)
        pw.note(["ses_bbbbbbbbbbbb"], self.path, now=pw.WAIT + pw.KEEP + 1)
        self.assertEqual(set(pw.read(self.path)), {"ses_bbbbbbbbbbbb"})

    def test_in_sight(self):
        watching = {"ses_aaaaaaaaaaaa", ""}
        self.assertTrue(pw.in_sight("ses_aaaaaaaaaaaa", watching))
        # Another session's window: its panel is not there, so the desktop view comes up for it.
        self.assertFalse(pw.in_sight("ses_cccccccccccc", watching))
        # A window whose session is not known is a card of no session's panel: the desktop view comes up for it.
        self.assertFalse(pw.in_sight(None, watching))
        # No panel at all: nothing is in sight.
        self.assertFalse(pw.in_sight(None, set()))
        self.assertFalse(pw.in_sight("ses_aaaaaaaaaaaa", set()))

    def test_panels_asking_at_once_lose_nothing(self):
        # Codex on wjxssb/opencode-setup#73: the feed answers each panel on its own thread.
        import threading
        errors, sessions = [], [f"ses_{i:012d}" for i in range(16)]

        def ask(session):
            try:
                for _ in range(12):
                    pw.note([session], self.path)
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=ask, args=(s,)) for s in sessions]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(errors, [])
        self.assertEqual(set(pw.read(self.path)), set(sessions))
        self.assertEqual([n for n in os.listdir(self.path.parent) if n.startswith(".panels.json.") and not n.endswith(".lock")], [])

    def test_an_unknown_session_is_in_sight_nowhere_not_even_beside_the_home_screen(self):
        # Review 2026-11-30: with any panel open (the home screen, "") a window without _NET_WM_PID counted as in sight.
        pw.note([], self.path, now=100)
        self.assertFalse(pw.in_sight(None, pw.watched(self.path, now=101)))
        self.assertFalse(pw.in_sight("", pw.watched(self.path, now=101)))

    def test_a_panel_that_left_drops_out_soon_after_its_long_poll(self):
        # Review 2026-11-30: FRESH was 90 s, so a panel that quit "watched" ~70 s on; the TUI's long poll waits 20 s.
        self.assertLessEqual(pw.FRESH, 30)
        pw.note(["ses_aaaaaaaaaaaa"], self.path, now=1000, wait=20)
        self.assertIn("ses_aaaaaaaaaaaa", pw.watched(self.path, now=1000 + 20 + pw.GRACE - 1))
        self.assertEqual(pw.watched(self.path, now=1000 + 20 + pw.GRACE + 1), set())
        # A first ask (no stamp, answered at once) holds only for the grace; the long poll after it renews it.
        pw.note(["ses_bbbbbbbbbbbb"], self.path, now=2000, wait=0)
        self.assertEqual(pw.watched(self.path, now=2000 + pw.GRACE + 1), set())
        # The feed lets no poll wait more than 30 s: neither does a panel's entry.
        pw.note(["ses_cccccccccccc"], self.path, now=3000, wait=600)
        self.assertEqual(pw.watched(self.path, now=3000 + pw.MAX_WAIT + pw.GRACE + 1), set())

    def test_a_window_is_a_card_of_the_session_its_card_json_names_first(self):
        # As cards.py's session_for: card.json (the agents' Chrome pages, tagged windows), then the starting command's pid.
        card = Path(self.dir.name) / "card"
        card.mkdir()
        (card / "card.json").write_text('{"session": "ses_aaaaaaaaaaaa"}')
        asked = []
        by_pid = lambda pid: asked.append(pid) or {7: "ses_bbbbbbbbbbbb", 9: "ses_cccccccccccc"}.get(pid)
        self.assertEqual(pw.window_session([card], [7], by_pid), "ses_aaaaaaaaaaaa")
        self.assertEqual(asked, [])
        # No card.json: _NET_WM_PID's session; no _NET_WM_PID: the X client's pid.
        self.assertEqual(pw.window_session([None, Path(self.dir.name) / "none"], [7, 9], by_pid), "ses_bbbbbbbbbbbb")
        self.assertEqual(pw.window_session([lambda: None], [lambda: None, lambda: 9], by_pid), "ses_cccccccccccc")
        self.assertIsNone(pw.window_session([], [None, 11], by_pid))
        (card / "card.json").write_text('{"session": "not a session"}')
        self.assertIsNone(pw.card_session(card))

    def test_windows_left_to_a_panel_get_the_desktop_view_when_it_goes(self):
        # Review 2026-11-30: a window left to a panel was "known" for good; the panel quit and it had no view anywhere.
        waiting, sessions = pw.Waiting(), {1: "ses_aaaaaaaaaaaa", 2: "ses_aaaaaaaaaaaa", 3: None}
        found = lambda wid: sessions[wid]
        panel = {"ses_aaaaaaaaaaaa", ""}
        self.assertFalse(waiting.check([1], {1}, found, panel))
        self.assertIn(1, waiting)
        self.assertFalse(waiting.check([], {1}, found, panel))          # the panel still shows it: nothing to do
        self.assertTrue(waiting.check([], {1}, found, {""}))            # it turned to the home screen: the view comes up
        self.assertNotIn(1, waiting)
        # A window that closed while waiting is forgotten; one of no known session brings the view up at once.
        self.assertFalse(waiting.check([2], {2}, found, panel))
        self.assertFalse(waiting.check([], set(), found, set()))
        self.assertNotIn(2, waiting)
        self.assertTrue(waiting.check([3], {3}, found, panel))

    def passes(self, waiting, wid, session, start, until, step=0.35):
        """agent_screens.py's passes (POLL 0.35 s) over one new window, reading panels.json each time: when the desktop
        view came up (seconds after the window), or None."""
        t = start
        while t <= until:
            if waiting.check([wid] if t == start else [], {wid}, lambda _: session, pw.watched(self.path, now=t), now=t):
                return round(t - start, 2)
            t = round(t + step, 2)
        return None

    def test_a_new_window_waits_for_the_panel_that_turns_to_its_session(self):
        # 2026-11-30: a session started from the home screen (or turned to, or a subagent begun during the poll) is not in
        # panels.json yet when its first window comes; the panel's next poll, a moment later, names it.
        pw.note([], self.path, now=1000, wait=20)                            # the home screen's poll, in flight
        waiting = pw.Waiting()
        self.assertFalse(waiting.check([7], {7}, lambda _: "ses_aaaaaaaaaaaa", pw.watched(self.path, now=1001), now=1001))
        self.assertIn(7, waiting.pending)
        pw.note(["ses_aaaaaaaaaaaa"], self.path, now=1002, wait=20)          # 1 s after the window: the panel shows it
        self.assertIsNone(self.passes(waiting, 7, "ses_aaaaaaaaaaaa", 1002, 1020))    # while that poll lasts
        self.assertIn(7, waiting)
        self.assertEqual(waiting.pending, set())
        # It was in sight: when that panel turns away, the view comes up at once (no second grace).
        pw.note([], self.path, now=1050, wait=0)
        self.assertTrue(waiting.check([], {7}, lambda _: "ses_aaaaaaaaaaaa", {""}, now=1050))

    def test_a_reused_window_id_is_judged_by_its_new_session(self):
        # Claude review on #73, round 16: a window of session B with the id of a closed window of session A was judged by
        # A's panel and never got the desktop view.
        panel = {"ses_aaaaaaaaaaaa", ""}
        waiting = pw.Waiting()
        self.assertFalse(waiting.check([7], {7}, lambda _: "ses_aaaaaaaaaaaa", panel, now=0))
        waiting.forget(7)
        self.assertFalse(waiting.check([7], {7}, lambda _: "ses_bbbbbbbbbbbb", panel, now=0.35))
        self.assertTrue(waiting.check([], {7}, lambda _: "ses_bbbbbbbbbbbb", panel, now=10))

    def test_a_new_window_no_panel_turns_to_gets_the_view_after_the_grace(self):
        pw.note(["ses_bbbbbbbbbbbb"], self.path, now=1000, wait=20)          # a panel shows another session
        when = self.passes(pw.Waiting(), 7, "ses_aaaaaaaaaaaa", 1001, 1030)
        self.assertIsNotNone(when)
        self.assertGreaterEqual(when, pw.GRACE_NEW_WINDOW_S)
        self.assertLess(when, pw.GRACE_NEW_WINDOW_S + 0.35 + 1e-6)          # on the first pass after it

    def test_a_new_window_with_no_panel_open_gets_the_view_at_once(self):
        self.assertEqual(self.passes(pw.Waiting(), 7, "ses_aaaaaaaaaaaa", 1001, 1030), 0)
        # A panel there no more (its poll long over) is no panel either; nor does a window of no known session wait.
        pw.note(["ses_bbbbbbbbbbbb"], self.path, now=900, wait=20)
        self.assertEqual(self.passes(pw.Waiting(), 8, "ses_aaaaaaaaaaaa", 1001, 1030), 0)
        pw.note([], self.path, now=1000, wait=20)
        self.assertEqual(self.passes(pw.Waiting(), 9, None, 1001, 1030), 0)

    def test_a_panel_that_closes_during_the_grace_brings_the_view_then(self):
        pw.note([], self.path, now=1000, wait=0)                              # first ask: holds only for GRACE (5 s)
        waiting = pw.Waiting()
        self.assertFalse(waiting.check([7], {7}, lambda _: "ses_aaaaaaaaaaaa", pw.watched(self.path, now=1004), now=1004))
        self.assertTrue(waiting.check([], {7}, lambda _: "ses_aaaaaaaaaaaa", pw.watched(self.path, now=1005.5), now=1005.5))
        self.assertNotIn(7, waiting)

    def test_a_broken_file_is_no_panel(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json")
        self.assertEqual(pw.watched(self.path), set())

    def test_windows_kept_while_the_view_stays_shut_are_looked_at_afterwards(self):
        # audit 2026-12-03: a window that came within ten minutes of the user closing the view was never looked at again
        waiting, sessions = pw.Waiting(), {1: "ses_aaaaaaaaaaaa", 2: None}
        found = lambda wid: sessions[wid]
        waiting.keep([1], {1}, found, now=0.0)
        waiting.keep([2], {1, 2}, found, now=5.0)
        self.assertTrue(1 in waiting and 2 in waiting)
        self.assertEqual(waiting.unseen(set()), {"ses_aaaaaaaaaaaa": [1], "": [2]})
        self.assertEqual(waiting.unseen({"ses_aaaaaaaaaaaa", ""}), {"": [2]})
        waiting.keep([], {1}, found, now=6.0)                           # window 2 closed meanwhile
        self.assertNotIn(2, waiting)
        self.assertFalse(waiting.check([], {1}, found, {"ses_aaaaaaaaaaaa", ""}, now=700.0))     # its panel shows it
        self.assertTrue(waiting.check([], {1}, found, set(), now=701.0))                         # nobody does: the view

    def test_the_sessions_with_unseen_windows_are_written_down_and_taken_back(self):
        path = Path(self.dir.name) / "run" / "unseen.json"
        pw.write_unseen({"ses_aaaaaaaaaaaa": [1, 2], "": [3]}, "view_closed_by_user", 1600.0, path, now=1000.0)
        import json
        self.assertEqual(json.loads(path.read_text()), {"at": 1000.0, "why": "view_closed_by_user", "again": 1600.0,
                                                        "sessions": {"ses_aaaaaaaaaaaa": {"windows": 2}, "": {"windows": 1}}})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        pw.write_unseen({}, None, None, path)
        self.assertFalse(path.exists())
        pw.write_unseen({}, None, None, path)                           # nothing there: nothing to do

    def test_present_tracks_open_windows_separately_from_watched_panels(self):
        pfile = Path(self.dir.name) / "present.json"
        pw.note([], self.path, now=1000, wait=20, present=["ses_aaaaaaaaaaaa"], present_file=pfile)
        self.assertEqual(pw.watched(self.path, now=1001), {""})
        self.assertEqual(pw.present(pfile, now=1001), {"ses_aaaaaaaaaaaa"})
        self.assertEqual(pw.present(pfile, now=1020 + pw.GRACE + 1), set())


if __name__ == "__main__":
    unittest.main()
