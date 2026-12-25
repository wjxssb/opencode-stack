"""A sandbox that does not act or record blindly (2026-11-10, a real WeChat run): the user took the sandbox twice.
The first hold was answered NOT_SENT_USER_HAD_THE_SANDBOX and the agent's script returned only a view id; the
second began and ended inside a 240 s watch, during which the user scrolled the player out of view, and the answer
was a plain WATCHED. Fixture tests: a scripted screen in place of the recorder, a control file in a temp dir."""
import base64, io, json, os, tempfile, time, unittest
from unittest import mock

os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()
import motion
from test_watch import Ends, m


def state(box, mode, **more):
    return m.write_control(box, mode, "human-bar", **more)


class Rooted(Ends):
    """Ends' scripted watch on a sandbox that has a control file."""

    def watch(self, screen, at=None, back=0.0, prepare=None, press=None, observe=None, whole=False, refused=False, **args):
        """at: the second the user presses 「我来操作」; they hand back `back` s later (in the recorder's time: at once).
        prepare(box) sets the sandbox up further; press makes it a watched click; observe is what the screenshot
        after it returns; whole returns every part of the answer; refused: the watch made for a click that was
        not sent (None when there was nothing to keep). self.looked: the recording's last look, in its seconds."""
        root = tempfile.mkdtemp()
        self.box = box = type("Box", (), {
            "id": "sbx_t", "label": "t", "gui": True, "display": 9, "root": root, "check": lambda self: None,
            "alive": lambda self: True, "geometry": lambda self: (640, 360), "capture": lambda box: self.still(),
            "windows": lambda self: []})()
        m.write_control(box, "agent", "start")
        if prepare is not None:
            prepare(box)
        track = type("Track", (), {"changed": set()})()

        def record(display, size, work, seconds, tick=None, started=None, **_):
            elapsed, stopped = 0.0, "limit"
            if started is not None:
                started()
            while elapsed < seconds:
                if at is not None and elapsed == at:
                    state(box, "human")
                track.changed = set(screen(elapsed))
                self.looked = elapsed
                reason = tick(elapsed)
                if reason:
                    stopped = reason
                    break
                elapsed += 0.5
            if stopped == "user_took_over":
                state(box, "agent", outcome="done")       # the hand-back the call then waits for
            return {"video": os.path.join(work, "screen.mp4"), "seconds": min(elapsed, seconds), "stopped": stopped, "fps": 12, "size": list(size)}
        self.sheets = []
        with mock.patch.object(m, "get", lambda a: box), mock.patch.object(m, "tracker", lambda b: track), \
                mock.patch.object(m, "see", lambda b: None), mock.patch.object(m.watch, "record", record), \
                mock.patch.object(m, "watch_sheet", lambda *a, **k: (self.sheets.append(a) or (None, [1.0], "/x/sheet.jpg", None))), \
                mock.patch.object(m, "observation", observe or (lambda *a: [])), mock.patch.object(m, "journal_event", lambda *a, **k: None), \
                mock.patch.object(m, "screen_journal", lambda: None), mock.patch.object(m, "arm_roll", lambda b: None), \
                mock.patch.object(m.watch, "prune", lambda d: None), mock.patch.object(m, "WATCH_DIR", tempfile.mkdtemp()):
            self.work = m.WATCH_DIR
            answer = m.t_watch({"sandbox_id": "sbx_t", "sound": "off", **args}, **({"press": press, "shot": {}} if press else {}),
                               **({"refused": True} if refused else {}))
            self.kept = os.listdir(self.work)
            return answer if whole or answer is None else json.loads(answer[0]["text"])


FIELD = frozenset(motion.cells_in((40, 40, 600, 330), (640, 360)))
PAGE = frozenset(range(40 * 23))
STRIP = frozenset(motion.cells_in((40, 40, 600, 70), (640, 360)))


class TakenWhileWatched(Rooted):
    def test_the_users_take_over_stops_the_recording_and_the_part_before_is_kept(self):
        note = self.watch(lambda t: FIELD, at=8.0, seconds=60, stop_when_still=False)
        self.assertEqual(note["status"], "WATCH_INTERRUPTED")
        rec = note["recording"]
        self.assertEqual((rec["stopped"], rec["seconds"]), ("user_took_over", 7.5))
        self.assertEqual(rec["interrupted"], {"why": "user_took_over", "at_seconds": 8.0, "good_seconds": 7.5, "recorded_seconds": 8.0})
        self.assertEqual(self.sheets[0][1:3], (0, 7.5))                       # the frames are of the good part
        self.assertIn("RECORDING STOPPED EARLY at 0:08", self.sheets[0][-1]); self.assertIn("the user took over", self.sheets[0][-1])
        self.assertIn("took this sandbox over at 8 s", note["next"]); self.assertIn("do not record it again", note["next"])
        self.assertIn("go on from there", note["next"])

    def test_the_answer_says_what_the_user_changed_and_the_agent_has_been_told(self):
        note = self.watch(lambda t: FIELD, at=8.0, seconds=60)
        held = note["user_control"]
        self.assertEqual(held["hold"]["by"], "user"); self.assertIn("交还 Agent", held["hold"]["ended_with"])
        self.assertEqual(self.box.told_epoch, 2)
        self.assertIsNone(m.untold_handback(self.box))                        # the next call does not say it again

    def test_it_was_playing_when_it_was_stopped_so_the_time_until_the_next_watch_counts(self):
        self.watch(lambda t: FIELD, at=8.0, seconds=60)
        self.assertIs(m.WATCHED["sbx_t"]["playing"], True)

    def test_a_take_over_in_the_first_second_keeps_nothing(self):
        note = self.watch(lambda t: FIELD, at=0.5, seconds=60)
        self.assertEqual((note["status"], note["recording"]["seconds"]), ("WATCH_INTERRUPTED", 0))
        self.assertEqual(note["user_control"]["hold"]["by"], "user")
        self.assertEqual(self.sheets, [])

    def test_a_user_who_keeps_it_is_said_so(self):
        with mock.patch.object(m, "wait_for_agent", lambda box, progress: None):
            note = self.watch(lambda t: FIELD, at=8.0, seconds=60)
        self.assertIs(note["user_control"]["hold"]["still_holding"], True)


class TakenDuringAWatchedClick(Rooted):
    """微信实战 10 (2026-11-10): the user took the sandbox during a click that was being watched. The answer had what
    they did in words; the sheet of their actions and the notice on the screenshot were missing from it."""

    def test_the_clicks_answer_has_the_sheet_of_their_actions_and_the_notice_on_its_screenshot(self):
        from test_hands import FakeHands, click

        def listened(box):
            box.hands = FakeHands(click(103.0, 1000, 500), {})
            box.__class__.windows = lambda self: []

        def observe(box, shot, after=None):
            return [{"type": "text", "text": json.dumps({"sandbox_id": "sbx_t", **(after or {}), "image": {"view_id": "view_now"}})}, picture((640, 360))]
        with mock.patch.object(m, "window_titles", lambda b: {}):
            answer = self.watch(lambda t: FIELD, at=8.0, seconds=60, prepare=listened, press=lambda: {"clicked": {"x": 1, "y": 1}},
                                observe=observe, whole=True)
        note = json.loads(answer[0]["text"])
        self.assertEqual(note["watch"]["status"], "WATCH_INTERRUPTED")
        self.assertEqual(note["watch"]["user_control"]["did"]["actions"][0]["what"], "click")
        kinds = [p.get("mimeType", "text") for p in answer]
        self.assertEqual(kinds, ["text", "text", "image/jpeg", "image/png"])        # the note, the sheet's caption, the sheet, the screen now
        self.assertIn("what the user did", answer[1]["text"])
        self.assertEqual(pixels(answer[-1]).getpixel((634, 4)), (255, 204, 0))       # the notice across the screenshot


class PictureGone(Rooted):
    @staticmethod
    def scrolled(t):
        return FIELD if t < 10 else PAGE if t == 10 else STRIP

    def test_a_page_that_scrolls_the_player_away_stops_the_recording(self):
        note = self.watch(self.scrolled, seconds=60, stop_when_still=False)
        rec = note["recording"]
        self.assertEqual((note["status"], rec["stopped"], rec["seconds"]), ("WATCH_INTERRUPTED", "picture_moved", 9.5))
        self.assertEqual(rec["interrupted"]["at_seconds"], 10.0); self.assertIs(rec["interrupted"]["plays_now"], True)
        self.assertIn("no longer", note["next"]); self.assertIn("bring the picture back into view", note["next"])
        self.assertLess(rec["interrupted"]["recorded_seconds"], 14)           # noticed three seconds later, not at the limit

    def test_stop_on_change_false_records_through_it_and_still_says_so(self):
        note = self.watch(self.scrolled, seconds=30, stop_when_still=False, stop_on_change=False)
        self.assertEqual((note["status"], note["recording"]["stopped"]), ("WATCHED", "limit"))
        self.assertEqual(note["recording"]["picture_left_its_place"], [{"at_seconds": 10.0, "kind": "moved"}])

    def test_a_change_beside_a_picture_that_plays_on_is_told_not_stopped(self):
        side = frozenset(motion.cells_in((0, 0, 640, 40), (640, 360))) | frozenset(motion.cells_in((0, 330, 640, 360), (640, 360)))
        note = self.watch(lambda t: FIELD | side if t == 10 else FIELD, seconds=20, stop_when_still=False)
        self.assertEqual((note["status"], note["recording"]["stopped"]), ("WATCHED", "limit"))
        self.assertNotIn("picture_left_its_place", note["recording"])        # nothing to act on: nothing is said

    def test_a_player_that_leaves_an_almost_empty_page_is_noticed_too(self):
        # the real page of the host test: scrolling moved two buttons and the player went out of view, nothing else
        few = frozenset(motion.cells_in((0, 0, 640, 16), (640, 360)) | motion.cells_in((0, 352, 640, 360), (640, 360)))   # 80 cells beside it
        note = self.watch(lambda t: FIELD if t < 10 else few if t == 10 else set(), seconds=60, stop_when_still=False)
        self.assertEqual(note["recording"]["stopped"], "picture_moved")
        self.assertIs(note["recording"]["interrupted"]["plays_now"], False)

    def test_a_video_that_pauses_or_ends_in_place_is_not_a_move(self):
        note = self.watch(lambda t: FIELD if t < 10 else set(), seconds=60)
        self.assertEqual((note["status"], note["recording"]["stopped"]), ("WATCHED", "still"))
        small = frozenset(motion.cells_in((0, 0, 100, 30), (640, 360)))     # a clock in the corner ticks as it pauses
        note = self.watch(lambda t: FIELD if t < 10 else small if t == 10 else set(), seconds=60)
        self.assertEqual((note["status"], note["recording"]["stopped"]), ("WATCHED", "still"))

    def test_one_scroll_during_warmup_after_consistent_play_is_not_lost(self):
        for n in range(4, 8):
            with self.subTest(looks=n):
                stay = motion.Stay((640, 360))
                looks = [FIELD] * n + [PAGE] + [STRIP] * 6
                events = [stay.feed(change, k * 0.5) for k, change in enumerate(looks)]
                self.assertEqual(events[:-1], [None] * (len(events) - 1))
                self.assertEqual(events[-1]["kind"], "moved")
                self.assertEqual(events[-1]["at_seconds"], n * 0.5)

    def test_scroll_during_another_change_gets_its_own_six_looks(self):
        # Real playback: a side change began a confirmation window. The page
        # scrolled four ticks later, while that first window was still open.
        side = frozenset(range(40)) | frozenset(range(880, 920))
        for warm in (4, 10):
            for gap in range(1, 7):
                with self.subTest(warm=warm, gap=gap):
                    stay = motion.Stay((640, 360))
                    looks = [FIELD] * warm + [FIELD | side] + [FIELD] * (gap - 1) + [PAGE] + [set()] * 12
                    moved = []
                    for k, change in enumerate(looks):
                        event = stay.feed(change, k * 0.5)
                        if event and event["kind"] == "moved":
                            moved.append((k, event["at_seconds"]))
                    self.assertEqual(moved, [(warm + gap + 6, (warm + gap) * 0.5)])

    def test_a_still_pulse_beside_the_player_does_not_erase_a_provisional_picture(self):
        side = frozenset(range(40)) | frozenset(range(880, 920))
        for pulse in (side, side | STRIP):
            for tail in (STRIP, set()):
                for warm in range(4, 9):
                    for gap in (3, 4, 5, 6):
                        with self.subTest(warm=warm, gap=gap, pulse=len(pulse), tail=len(tail)):
                            stay = motion.Stay((640, 360))
                            looks = [FIELD] * warm + [pulse] + [FIELD] * (gap - 1) + [PAGE] + [tail] * 12
                            events = [(k, stay.feed(c, k * .5)) for k, c in enumerate(looks)]
                            moved = [(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"]
                            self.assertEqual(moved, [(warm + gap + 6, (warm + gap) * .5)])

    def test_sustained_pan_to_viewport_boundary_is_not_an_interruption(self):
        lower = FIELD & motion.cells_in((40, 144, 600, 330), (640, 360))
        for before, full, inside in ((lower, FIELD, FIELD), (FIELD, PAGE, None)):
            for warm in (4, 10):
                for n in (7, 9, 13, 18):
                    with self.subTest(warm=warm, cropped=inside is not None, duration=n):
                        stay = motion.Stay((640, 360), inside=inside)
                        looks = [before] * warm + [full] * n + [set()] * 12
                        events = [stay.feed(c, k * .5) for k, c in enumerate(looks)]
                        self.assertFalse([e for e in events if e and e["kind"] == "moved"])

    def test_intermittent_flashes_with_a_static_margin_cannot_hide_a_scroll(self):
        for margin in (0, 20, 39, 40, 41, 60, 79, 80, 120):
            with self.subTest(margin=margin):
                stay = motion.Stay((640, 360))
                flash = PAGE - set(range(margin))
                looks = [FIELD] * 10 + [flash, FIELD, FIELD, flash, flash, FIELD, FIELD, PAGE] + [set()] * 14
                events = [(k, stay.feed(c, k * .5)) for k, c in enumerate(looks)]
                self.assertEqual([(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"],
                                 [(23, 8.5)])

    def test_pause_before_the_player_has_warmed_up(self):
        # Two parts of one video, separated by a stationary 16px stripe.
        # The second part changes regularly, but not on every look.
        core = motion.cells_in((96, 64, 288, 224), (640, 360))
        flank = motion.cells_in((304, 64, 464, 224), (640, 360))
        for length in (6, 7, 8):
            for scroll in (False, True):
                with self.subTest(length=length, scroll=scroll):
                    stay = motion.Stay((640, 360))
                    looks = [core | flank if k in (0, 1, 3) or k >= 5 else core for k in range(length)]
                    looks += ([PAGE] if scroll else []) + [set()] * 10
                    events = [(k, stay.feed(c, k * .5)) for k, c in enumerate(looks)]
                    self.assertEqual([(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"],
                                     [(length + 6, length * .5)] if scroll else [])

    def test_bars_visible_during_initial_play_cannot_hide_a_scroll(self):
        for size, region in [((640, 360), None), ((960, 480), (80, 64, 720, 432))]:
            x, y, r, b = region or (0, 0, 640, 368)
            page = motion.cells_in((x, y, r, b), size)
            for width in (16, 32):
                for horizontal in (True, False):
                    for inset in (0, 16, 64):
                        for delay in (0, 1):
                            with self.subTest(size=size, width=width, horizontal=horizontal, delay=delay, inset=inset):
                                dx, dy = (0, width) if horizontal else (width, 0)
                                bars = page - motion.cells_in((x+dx, y+dy, r-dx, b-dy), size)
                                mx, my = (inset, 0) if horizontal else (0, inset)
                                bars &= motion.cells_in((x+mx, y+my, r-mx, b-my), size)
                                player = motion.cells_in((x+dx+16, y+dy+16, r-dx-16, b-dy-16), size)
                                stay = motion.Stay(size, inside=page if region else None)
                                looks = [player]*2 + [player | bars]*2 + [player]*delay + [page] + [set()]*10
                                events = [(k, stay.feed(c, k*.5)) for k,c in enumerate(looks)]
                                self.assertEqual([(k,e["at_seconds"]) for k,e in events if e and e["kind"]=="moved"],
                                                 [(10+delay, 2+delay*.5)])

    def test_disconnected_controls_never_expand_the_picture_over_a_scroll(self):
        side = frozenset(range(40)) | frozenset(range(880, 920))
        for warm in (4, 10):
            for duration in (2, 3, 4, 5, 6, 10, 15):
                with self.subTest(warm=warm, duration=duration):
                    stay = motion.Stay((640, 360))
                    looks = [FIELD] * warm + [FIELD | side] * duration + [PAGE] + [set()] * 12
                    events = [(k, stay.feed(c, k * .5)) for k, c in enumerate(looks)]
                    boundary = warm + duration
                    self.assertEqual([(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"],
                                     [(boundary + 6, boundary * .5)])

    def test_a_recurring_status_bar_or_page_flash_cannot_mask_a_later_scroll(self):
        side = frozenset(range(40)) | frozenset(range(880, 920))
        for overlay in (FIELD | side, PAGE):
            with self.subTest(overlay=len(overlay)):
                stay = motion.Stay((640, 360))
                looks = [FIELD] * 10 + [overlay, FIELD, FIELD, overlay, overlay, FIELD, FIELD, PAGE] + [set()] * 14
                events = [(k, stay.feed(c, k * .5)) for k, c in enumerate(looks)]
                moved = [(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"]
                self.assertEqual(moved, [(23, 8.5)])

    def test_overlapping_changes_beside_continuing_play_do_not_stop(self):
        stay = motion.Stay((640, 360))
        for k, look in enumerate([FIELD] * 8 + [PAGE, FIELD] * 20 + [FIELD] * 10):
            self.assertNotEqual((stay.feed(look, k * 0.5) or {}).get("kind"), "moved")

    def test_subsequent_scroll_still_requires_enough_change_beyond_the_player(self):
        stay = motion.Stay((640, 360))
        looks = [FIELD] * 8 + [PAGE] + [FIELD] * 3 + [set(range(39))] + [set()] * 8
        for k, look in enumerate(looks):
            self.assertNotEqual((stay.feed(look, k * 0.5) or {}).get("kind"), "moved")

    def test_growing_edges_beside_a_remnant_never_defer_a_confirmed_move(self):
        edges = sorted(PAGE - motion.cells_in((16, 16, 624, 352), (640, 360)))
        stay = motion.Stay((640, 360))
        looks = [FIELD] * 10 + [FIELD | set(edges[:40])] + [STRIP | set(edges[:n]) for n in range(41, 81)]
        events = [(k, stay.feed(look, k * 0.5)) for k, look in enumerate(looks)]
        self.assertEqual([(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"], [(16, 5.)])

    def test_later_weaker_or_equal_change_after_continued_play_is_the_boundary(self):
        edges = sorted(PAGE - motion.cells_in((16, 16, 624, 352), (640, 360)))
        for count in (40, 80):
            stay = motion.Stay((640, 360))
            looks = [FIELD] * 10 + [FIELD | set(edges[:80]), FIELD, FIELD | set(edges[:count])] + [set()] * 8
            events = [(k, stay.feed(look, k * 0.5)) for k, look in enumerate(looks)]
            self.assertEqual([(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"], [(18, 6.)])

    def test_different_parts_of_one_player_can_move_then_stop_in_place(self):
        # A moving center with two alternating flanks: neither flank is
        # changing on every tick, but both belong to the same player.
        center = motion.cells_in((208, 40, 432, 330), (640, 360))
        left = FIELD & motion.cells_in((40, 40, 432, 330), (640, 360))
        right = FIELD & motion.cells_in((208, 40, 600, 330), (640, 360))
        self.assertTrue(center <= left & right)
        for n in (5, 7, 12, 19):
            for scroll in (False, True):
                with self.subTest(looks=n, scroll=scroll):
                    stay = motion.Stay((640, 360))
                    looks = ([left, right] * n)[:n] + ([PAGE] if scroll else []) + [set()] * 10
                    events = [(k, stay.feed(look, k * 0.5)) for k, look in enumerate(looks)]
                    moved = [(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"]
                    self.assertEqual(moved, [(n + 6, n * .5)] if scroll else [])

    def test_confirmed_playback_learns_recurring_flanks_before_a_still_end(self):
        # For the first four looks only the lower part moves. A pan
        # uncovers the rest of the same picture. A real scroll at any
        # point during that pan must still be timed from its own look.
        lower = FIELD & motion.cells_in((40, 144, 600, 330), (640, 360))
        for n in range(7, 19):
            for scroll in (False, True):
                with self.subTest(looks=n, scroll=scroll):
                    stay = motion.Stay((640, 360))
                    looks = [lower] * 4 + [FIELD] * n + ([PAGE] if scroll else []) + [set()] * 12
                    events = [(k, stay.feed(c, k * .5)) for k, c in enumerate(looks)]
                    moved = [(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"]
                    self.assertEqual(moved, [(n + 10, (n + 4) * .5)] if scroll else [])

    def test_revisited_picture_edge_is_not_a_scroll_but_an_unrelated_change_is(self):
        # A small patch spanning four rows changes only three times in
        # fourteen looks. On the last frame the entire strip lights up.
        core = motion.cells_in((160, 128, 480, 304), (640, 360))
        patch = motion.cells_in((288, 48, 336, 128), (640, 360))
        strip = motion.cells_in((160, 48, 480, 128), (640, 360))
        for outside in (0, 39, 40):
            with self.subTest(outside=outside):
                stay = motion.Stay((640, 360))
                looks = [core | patch if k in (7, 10, 12) else core for k in range(14)]
                looks += [core | strip | set(range(outside))] + [set()] * 8
                events = [(k, stay.feed(c, k * .5)) for k, c in enumerate(looks)]
                moved = [(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"]
                self.assertEqual(moved, [(20, 7.)] if outside == 40 else [])

    def test_old_page_load_does_not_enlarge_the_current_player(self):
        for loading, warm in [(2, 4), (2, 5), (3, 6), (4, 9)]:
            with self.subTest(loading=loading, looks=warm):
                stay = motion.Stay((640, 360))
                looks = [PAGE] * loading + [FIELD] * (warm - loading) + [PAGE] + [set()] * 9
                events = [(k, stay.feed(look, k * .5)) for k, look in enumerate(looks)]
                self.assertEqual([(k, e["at_seconds"]) for k, e in events if e and e["kind"] == "moved"],
                                 [(warm + 6, warm * .5)])

    def test_progress_strip_that_yields_to_a_video_is_not_a_departing_player(self):
        stay = motion.Stay((640, 360))
        for k, change in enumerate([STRIP] * 4 + [PAGE] + [FIELD - STRIP] * 6):
            self.assertIsNone(stay.feed(change, k * 0.5))

    def test_early_pause_loading_and_change_beside_a_playing_video_do_not_interrupt(self):
        for looks in ([FIELD] * 4 + [set()] * 8, [FIELD] * 2 + [set()] * 2 + [PAGE] + [set()] * 8,
                      [PAGE] * 3 + [FIELD] * 8, [FIELD] * 4 + [PAGE] + [FIELD] * 8):
            stay = motion.Stay((640, 360))
            for k, change in enumerate(looks):
                event = stay.feed(change, k * 0.5)
                self.assertNotEqual((event or {}).get("kind"), "moved")

    def test_a_picture_that_fills_the_screen_never_looks_moved(self):
        stay = motion.Stay((640, 360))
        self.assertTrue(all(stay.feed(PAGE, k * 0.5) is None for k in range(60)))

    def test_what_changes_before_the_picture_is_known_is_not_a_move(self):
        stay = motion.Stay((640, 360))
        looks = [PAGE] * 3 + [FIELD] * 20                                     # the page loads, then the video plays
        self.assertTrue(all(stay.feed(look, k * 0.5) is None for k, look in enumerate(looks)))


class NextVideo(Rooted):
    ONE, TWO = {1: "Video one - Browser"}, {1: "Video two - Browser"}

    def titled(self, titles, **args):
        looks = iter(titles)
        last = [titles[0]]

        def windows(box):
            last[0] = next(looks, last[0])
            return last[0]
        with mock.patch.object(m, "window_titles", windows):
            return self.watch(lambda t: FIELD, seconds=30, stop_when_still=False, **args)

    def test_a_player_that_goes_on_to_the_next_video_stops_the_recording(self):
        note = self.titled([self.ONE] * 7 + [self.TWO])
        rec = note["recording"]
        self.assertEqual((note["status"], rec["stopped"], rec["seconds"]), ("WATCH_INTERRUPTED", "another_title", 11.5))
        self.assertEqual(rec["interrupted"]["title"], "Video two - Browser")
        self.assertIn('took the title "Video two - Browser"', note["next"]); self.assertIn("you are done watching", note["next"])
        self.assertIs(m.WATCHED["sbx_t"]["playing"], False)

    def test_the_title_a_click_opens_and_a_counter_in_front_are_not_the_next_video(self):
        early = self.titled([{1: "b23.tv/x - Browser"}, self.ONE])            # it settles at 2 s
        self.assertEqual((early["status"], early["recording"]["stopped"]), ("WATCHED", "limit"))
        counted = self.titled([self.ONE] * 7 + [{1: "(3) Video one - Browser"}])
        self.assertEqual((counted["status"], counted["recording"]["stopped"]), ("WATCHED", "limit"))
        self.assertEqual(m.plain_title("(12) Inbox"), "Inbox"); self.assertEqual(m.plain_title("[2] Chat"), "Chat")


class Told(unittest.TestCase):
    """Every hold reaches the agent once: one that ended before a call, between two calls, or inside one."""

    def box(self):
        from test_control import Box
        box = Box()
        m.write_control(box, "agent", "start")
        box.capture = lambda: None
        box.windows = lambda: []
        return box

    def hold(self, box, seconds=15):
        state(box, "human")
        with open(os.path.join(box.root, "control.json")) as f:
            now = json.load(f)
        now["ts"] -= seconds
        with open(os.path.join(box.root, "control.json"), "w") as f:
            json.dump(now, f)
        return state(box, "agent", outcome="done")

    def test_a_hold_that_began_and_ended_between_two_calls_is_found_by_the_next_call(self):
        box = self.box()
        self.assertEqual(m.handback_before(box, None), (False, None))         # nothing happened
        self.hold(box)
        with mock.patch.object(m, "screen_journal", lambda: None):
            holds, digest = m.handback_before(box, None)
        self.assertIs(holds, False)
        self.assertEqual((digest["hold"]["by"], digest["hold"]["seconds"]), ("user", 15.0))
        self.assertEqual(digest["schema"], "user-control/2")
        self.assertEqual(m.handback_before(box, None), (False, None))         # said once

    def test_a_hold_inside_a_call_is_said_on_that_calls_answer(self):
        box = self.box()
        self.assertEqual(m.handback_before(box, None), (False, None))
        self.hold(box)                                                        # while the tool ran
        result = {"content": [{"type": "text", "text": json.dumps({"sandbox_id": box.id})}], "isError": False}
        with mock.patch.object(m, "screen_journal", lambda: None):
            m.handback_after(box, result, None)
        first = json.loads(result["content"][0]["text"])["user_control"]
        self.assertIs(first["hold"]["during_this_call"], True); self.assertIn("fresh sandbox_screenshot", first["hold"]["note_for_you"])
        self.assertEqual(len(m.one_note(result["content"])), 1)               # one note: a script still gets an object
        self.assertIn("user_control", json.loads(m.one_note(result["content"])[0]["text"]))
        again = {"content": [{"type": "text", "text": "{}"}], "isError": False}
        m.handback_after(box, again, None)
        self.assertEqual(len(again["content"]), 1)

    def test_the_agents_own_change_of_hands_is_not_a_hold(self):
        box = self.box()
        m.write_control(box, "agent", "agent")                                # it took the sandbox back itself
        self.assertIsNone(m.untold_handback(box))
        self.assertEqual(box.told_epoch, 1)

    def test_while_the_user_holds_it_nothing_is_told_yet(self):
        box = self.box()
        state(box, "human")
        self.assertIsNone(m.untold_handback(box))
        with mock.patch.object(m, "CONTROL_WAIT", 0.2):
            self.assertEqual(m.handback_before(box, lambda *a: None), (True, None))


class FakeRoll:
    """A running look-back recorder that keeps `kept` seconds. woke: its picture began to move that many seconds
    ago (None: it never did); playing: it still moves."""
    fps, pinned, sound = 12, None, None
    # where its pictures are on the screen's root (Roll.geometry): a 640x360 screen, its clock not measured
    size = root_size = (640, 360)
    fingerprint = epoch0 = pts0 = None
    anchored = False

    def geometry(self, captured_at=None, basis=None):
        return m.watch.Roll.geometry(self, captured_at, basis)

    def __init__(self, kept=60.0, woke=None, playing=False):
        self.kept, self.began, self.cuts = kept, time.monotonic() - kept, []
        self.woken, self.playing = woke, playing

    def woke(self, since, until):
        return until if self.woken is None else min(max(self.kept - self.woken, since), until)

    def plays(self, seconds=10):
        return self.playing

    def played(self, since, until):
        return self.woken is not None and self.kept - self.woken < until

    def alive(self):
        return True

    def at(self, moment):
        return moment - self.began

    def reach(self):
        return self.kept

    def bytes(self):
        return 0

    def pin(self, since):
        self.pinned = since

    def unpin(self):
        self.pinned = None

    def cut(self, since, until, out, crop=None, cancel=None):
        self.cuts.append((since, until, crop))
        start = float(int(since))                      # whole segments: up to a second earlier
        return start, until - start


class Before(Rooted):
    """A watch begins before its own call: the seconds the model took to decide are in it."""

    def box_with(self, roll, called=None, watched=None, may=None, before=None):
        """called: the previous call began that long ago (before: and the one before it); watched: a watch ended;
        may: something may have begun to play (a click, a window that opened, a sound)."""
        box = type("Box", (), {"id": "sbx_t", "root": tempfile.mkdtemp()})()
        m.write_control(box, "agent", "start")
        if called is not None:
            box.called = {"name": "sandbox_click", "began": time.monotonic() - called, "ended": time.monotonic() - called + 1,
                          "after": None if before is None else time.monotonic() - before}
        if may is not None:
            box.play_from = time.monotonic() - may
        m.WATCHED.clear()
        if watched is not None:
            m.WATCHED["sbx_t"] = {"ended": time.monotonic() - watched}
        return box

    def lead(self, roll, args=None, own=False, pressed=False, **how):
        self.box = self.box_with(roll, **how)
        return m.watch_lead(self.box, roll, args or {}, time.monotonic(), own=own, pressed=pressed)

    def test_it_reaches_back_to_the_agents_previous_call(self):
        self.assertAlmostEqual(self.lead(FakeRoll(), called=25), 25, delta=0.2)

    def test_after_a_watch_it_begins_where_that_one_ended(self):
        self.assertAlmostEqual(self.lead(FakeRoll(), called=70, watched=30), 30, delta=0.2)   # the watch call began 70 s ago

    def test_not_further_than_is_kept_and_not_without_a_recorder(self):
        self.assertAlmostEqual(self.lead(FakeRoll(kept=12.0), called=25), 12, delta=0.2)
        self.assertEqual(self.lead(None, called=25), 0.0)
        self.assertEqual(self.lead(FakeRoll()), 0.0)                          # the first call on this sandbox
        self.assertEqual(self.lead(FakeRoll(), called=0.4), 0.0)              # under a second is not worth a cut

    def test_the_caller_can_set_it(self):
        self.assertEqual(self.lead(FakeRoll(), {"before": 0}, called=25), 0.0)
        self.assertEqual(self.lead(FakeRoll(), {"before": 40}, called=25), 40.0)
        for wrong in (-1, 500, "10", True):
            with self.assertRaises(m.ToolError):
                self.lead(FakeRoll(), {"before": wrong}, called=25)

    def test_never_into_the_time_the_user_held_the_sandbox(self):
        roll = FakeRoll()
        box = self.box_with(roll, called=50)
        state(box, "human")
        state(box, "agent", outcome="done")                                   # handed back just now
        self.assertEqual(m.watch_lead(box, roll, {}, time.monotonic()), 0.0)

    def recorded(self, roll, lead_asked, screen, seconds=20, called=None, may=None, refused=False, **args):
        """A scripted watch cut from a look-back recorder. may: something may have begun to play that long ago."""
        def record(display, size, work, seconds, tick=None, roll=None, lead=0.0, **_):
            self.given = {"roll": roll, "lead": lead}
            elapsed, stopped = 0.0, "limit"
            while elapsed < seconds:
                self.track.changed = set(screen(elapsed))
                reason = tick(elapsed)
                if reason:
                    stopped = reason
                    break
                elapsed += 0.5
            lead = lead + 0.4                                                 # the cut begins on a whole segment
            return {"video": os.path.join(work, "screen.mp4"), "seconds": min(elapsed, seconds) + lead, "stopped": stopped,
                    "fps": 12, "size": list(size), "lead": lead, "zero": roll.at(time.monotonic()) - lead}
        root = tempfile.mkdtemp()
        self.box = box = type("Box", (), {
            "id": "sbx_t", "label": "t", "gui": True, "display": 9, "root": root, "check": lambda self: None,
            "alive": lambda self: True, "geometry": lambda self: (640, 360), "capture": lambda box: None,
            "windows": lambda self: []})()
        m.write_control(box, "agent", "start")
        box.roll = roll
        box.called = called or {"name": "sandbox_click", "began": time.monotonic() - lead_asked, "ended": time.monotonic()}
        if may is not None:
            box.play_from = time.monotonic() - may
        self.track = type("Track", (), {"changed": set()})()
        with mock.patch.object(m, "get", lambda a: box), mock.patch.object(m, "tracker", lambda b: self.track), \
                mock.patch.object(m, "see", lambda b: None), mock.patch.object(m.watch, "record", record), \
                mock.patch.object(m, "watch_sheet", lambda *a, **k: (None, [1.0], "/x/sheet.jpg", None)), \
                mock.patch.object(m, "observation", lambda *a: []), mock.patch.object(m, "journal_event", lambda *a, **k: None), \
                mock.patch.object(m, "arm_roll", lambda b: None), \
                mock.patch.object(m.watch, "prune", lambda d: None), mock.patch.object(m, "WATCH_DIR", tempfile.mkdtemp()):
            answer = m.t_watch({"sandbox_id": "sbx_t", "sound": "off", "seconds": seconds, **args},
                               **({"refused": True} if refused else {}))
            self.kept = os.listdir(m.WATCH_DIR)
            return answer and json.loads(answer[0]["text"])

    def test_the_recording_begins_before_the_call_and_its_seconds_count_from_there(self):
        note = self.recorded(FakeRoll(), 25, lambda t: FIELD, stop_when_still=False)
        self.assertAlmostEqual(self.given["lead"], 25, delta=0.3)
        rec = note["recording"]
        self.assertAlmostEqual(rec["began_before_call"], 25.4, delta=0.3)
        self.assertAlmostEqual(rec["seconds"], 45.4, delta=0.3)              # the 20 s asked for and what came before
        self.assertAlmostEqual(note["picture"]["last_change_seconds"], 19.5 + 25.4, delta=0.3)
        self.assertIn("before this call", rec["began_before_call_note"])

    def test_two_watches_join_without_a_gap(self):
        first = self.recorded(FakeRoll(), 0, lambda t: FIELD, stop_when_still=False)
        self.assertNotIn("began_before_call", first["recording"])            # under a second is the cut's grid, not said
        self.assertIs(m.WATCHED["sbx_t"]["playing"], True)
        m.WATCHED["sbx_t"]["ended"] -= 37                                    # the agent read the first for 37 s
        watched = {"name": "sandbox_watch", "began": time.monotonic() - 60, "ended": time.monotonic() - 37}
        note = self.recorded(FakeRoll(), 0, lambda t: FIELD, called=watched, stop_when_still=False)
        self.assertAlmostEqual(self.given["lead"], 37, delta=0.3)            # from the end of the first, not from its call
        self.assertNotIn("unwatched_before", note["recording"])              # nothing was missed
        self.assertIn("begins where this recording ended", note["next"])

    def test_a_break_is_told_in_the_recordings_seconds(self):
        note = self.recorded(FakeRoll(), 25, lambda t: FIELD if t < 10 else PAGE if t == 10 else STRIP, seconds=60, stop_when_still=False)
        rec = note["recording"]
        self.assertEqual(rec["stopped"], "picture_moved")
        self.assertAlmostEqual(rec["interrupted"]["at_seconds"], 35.4, delta=0.3)
        self.assertAlmostEqual(rec["seconds"], 34.9, delta=0.3)

    def test_a_video_that_ended_while_the_agent_was_deciding_is_on_the_sheet(self):
        note = self.recorded(FakeRoll(), 25, lambda t: set(), seconds=60)
        rec = note["recording"]
        self.assertEqual(rec["stopped"], "nothing_playing")
        self.assertIn("recording begins 25 s before the call", note["next"]); self.assertNotIn("for 31 s: no video", note["next"])

    def test_a_click_that_is_watched_begins_at_the_click(self):
        self.assertEqual(self.lead(FakeRoll(), called=25) > 0, True)
        self.assertEqual(self.lead(FakeRoll(), called=25, pressed=True), 0.0)          # the click is its beginning
        self.assertIsNone(self.box.lead_why)
        # something moved for a while after an earlier click and stopped: not what this click is about
        self.assertEqual(self.lead(FakeRoll(woke=40), called=25, may=50, pressed=True), 0.0)

    def test_a_watched_click_on_what_already_plays_begins_where_that_began(self):
        self.assertAlmostEqual(self.lead(FakeRoll(woke=40, playing=True), called=25, may=50, pressed=True), 40, delta=0.3)
        self.assertEqual(self.box.lead_why, "opened")

    def test_what_began_to_play_before_the_previous_call_and_no_watch_has_recorded_is_in_it(self):
        # 2026-11-10: a click opened a page whose video played by itself; three calls later the watch began at the
        # call before it, and the video's first minute was in no recording
        self.assertAlmostEqual(self.lead(FakeRoll(woke=40), called=10, may=50), 40, delta=0.3)
        self.assertEqual(self.box.lead_why, "opened")
        self.assertAlmostEqual(self.lead(FakeRoll(), called=10, may=50), 10, delta=0.3)   # nothing began to move
        self.assertEqual(self.box.lead_why, "previous")
        self.assertAlmostEqual(self.lead(FakeRoll(woke=8), called=10, may=50), 10, delta=0.3)   # it began after that call
        self.assertAlmostEqual(self.lead(FakeRoll(kept=30, woke=28), called=10, may=100), 28, delta=0.3)   # as far as is kept
        self.assertAlmostEqual(self.lead(FakeRoll(woke=55), called=10, may=50), 50, delta=0.3)   # not before the input

    def test_what_a_watch_has_recorded_is_not_looked_for_again(self):
        self.assertAlmostEqual(self.lead(FakeRoll(woke=40), called=70, watched=30, may=50), 30, delta=0.3)
        self.assertEqual(self.box.lead_why, "previous")

    def test_the_watch_of_a_click_that_was_not_sent_begins_at_the_call_before_it(self):
        self.assertAlmostEqual(self.lead(FakeRoll(), called=3, before=25, own=True), 25, delta=0.3)
        self.assertEqual(self.box.lead_why, "refused")
        self.assertEqual(self.lead(FakeRoll(), called=3, own=True), 0.0)       # the click was the first call here
        self.assertAlmostEqual(self.lead(FakeRoll(woke=40), called=3, before=25, may=50, own=True), 40, delta=0.3)
        self.assertEqual(self.box.lead_why, "opened")

    def test_the_watch_of_a_click_that_was_not_sent_keeps_nothing_when_nothing_played(self):
        self.assertIsNone(self.watch(lambda t: set(), refused=True, seconds=60))
        self.assertEqual((self.looked, self.kept), (4.0, []))                # four seconds, not the twelve of a watch that was asked for
        note = self.watch(lambda t: FIELD if t < 20 else set(), refused=True, seconds=60)
        self.assertEqual((note["status"], note["recording"]["stopped"]), ("WATCHED", "still"))               # it played: kept
        self.assertEqual(len(self.kept), 1)

    def test_and_keeps_what_the_screen_did_before_it_when_the_ring_has_that(self):
        now = time.monotonic()
        at = {"name": "sandbox_click", "began": now - 3, "ended": now - 2, "after": now - 25}
        self.assertIsNone(self.recorded(FakeRoll(), 0, lambda t: set(), called=dict(at), refused=True, seconds=60))
        self.assertEqual(self.kept, [])                                      # the spot changed once and nothing played: nothing kept
        rec = self.recorded(FakeRoll(woke=20), 0, lambda t: set(), called=at, refused=True, seconds=60)["recording"]
        self.assertEqual(rec["stopped"], "nothing_playing")                  # it played for a while before the call: kept
        self.assertAlmostEqual(rec["began_before_call"], 25.4, delta=0.4)
        self.assertIn("your call before the click that was not sent", rec["began_before_call_note"])

    def test_the_answer_says_why_it_begins_where_it_does(self):
        at = {"name": "sandbox_screenshot", "began": time.monotonic() - 10, "ended": time.monotonic() - 9}
        plain = self.recorded(FakeRoll(), 10, lambda t: FIELD, called=dict(at), stop_when_still=False)["recording"]
        self.assertIn("at your previous call", plain["began_before_call_note"])
        m.WATCHED.clear()
        opened = self.recorded(FakeRoll(woke=40), 10, lambda t: FIELD, called=dict(at), may=50, stop_when_still=False)["recording"]
        self.assertAlmostEqual(self.given["lead"], 40, delta=0.4)
        self.assertIn("began to move or to sound", opened["began_before_call_note"])
        self.assertIn("which no watch had recorded", opened["began_before_call_note"])
        self.assertIn("before this call", opened["began_before_call_note"])


class CutFromTheRoll(unittest.TestCase):
    def test_a_watch_is_cut_from_the_recorder_and_begins_lead_seconds_earlier(self):
        roll, ticks = FakeRoll(), []
        with mock.patch.object(m.watch.time, "sleep", lambda s: None):
            rec = m.watch.record(9, (640, 360), tempfile.mkdtemp(), 60, tick=lambda e: ticks.append(e) or ("still" if len(ticks) >= 4 else None),
                                 roll=roll, lead=25.0)
        (since, until, crop), = roll.cuts
        self.assertAlmostEqual(until - since, 25.0, delta=1.0)
        self.assertIsNone(crop); self.assertIsNone(roll.pinned)
        self.assertEqual(rec["stopped"], "still")
        self.assertGreaterEqual(rec["lead"], 25.0); self.assertLess(rec["lead"], 26.1)
        self.assertEqual(rec["zero"], float(int(since)))

    def test_the_sound_is_copied_out_while_the_recorder_is_still_held(self):
        # the user's take-over lets the recorder go, and it removes its files: the watch's sound must be out by then
        roll, seen = FakeRoll(), {}
        sound = type("S", (), {"zero": None, "keep": lambda self, seconds: seen.update(pinned=roll.pinned, zero=self.zero, seconds=seconds)})()
        rec = m.watch.record(9, (640, 360), tempfile.mkdtemp(), 60, tick=lambda e: "user_took_over", roll=roll, lead=0.0, sound=sound)
        self.assertIsNotNone(seen["pinned"]); self.assertIsNone(roll.pinned)
        self.assertEqual(seen["zero"], rec["zero"]); self.assertAlmostEqual(seen["seconds"], rec["seconds"], delta=0.01)

    def test_a_kept_sound_is_mixed_after_the_recorder_has_removed_its_files(self):
        import shutil, wave
        work, base = tempfile.mkdtemp(), tempfile.mkdtemp()
        path = os.path.join(base, "stream-7.wav")
        with wave.open(path, "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000)
            w.writeframes(b"\x01\x02\x03\x04" * 48000 * 20)
        sound = type("S", (), {"problem": None, "heard": 12.0, "others": {}, "captures": {7: {"path": path, "offset": 0.0}},
                               "own": {7: {"program": "chrome", "media": "Playback", "played": True}}})()
        part = m.watch.RollSound(type("R", (), {"sound": sound})(), 2.0, work)
        part.keep(10.0)
        shutil.rmtree(base)                                                  # the recorder stopped
        ran = []
        with mock.patch.object(m.watch, "run_local", lambda argv, *a, **k: ran.append(argv)):
            self.assertEqual(part.mix(os.path.join(work, "sound.wav"), 8.0), os.path.join(work, "sound.wav"))
        with wave.open(os.path.join(work, "stream-7.wav")) as w:
            self.assertAlmostEqual(w.getnframes() / 48000, 10.0, delta=0.01)
        self.assertIn("8.000", " ".join(ran[0]))                             # mixed to the good part's length

    def test_a_region_is_cropped_from_the_whole_screen(self):
        roll = FakeRoll()
        m.watch.record(9, (640, 360), tempfile.mkdtemp(), 60, region=(40, 40, 561, 291), tick=lambda e: "still", roll=roll, lead=0.0)
        self.assertEqual(roll.cuts[0][2], (40, 40, 560, 290))

    def test_the_sound_of_a_watch_is_its_part_of_the_recorders_streams(self):
        import wave
        work, base = tempfile.mkdtemp(), tempfile.mkdtemp()
        path = os.path.join(base, "stream-7.wav")
        with wave.open(path, "wb") as w:                                     # a stream that joined 10 s into the roll, 20 s long
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000)
            w.writeframes(b"\x01\x02\x03\x04" * 48000 * 20)
        sound = type("S", (), {"problem": None, "heard": 28.0, "others": {},
                               "captures": {7: {"path": path, "offset": 10.0}},
                               "own": {7: {"program": "chrome", "media": "Playback", "played": True}}})()
        roll = type("R", (), {"sound": sound})()
        part = m.watch.RollSound(roll, 15.0, work)                           # the watch begins at 15 s of the roll
        self.assertEqual(part.heard, 13.0)
        ran = []
        with mock.patch.object(m.watch, "run_local", lambda argv, *a, **k: ran.append(argv)):
            self.assertEqual(part.mix(os.path.join(work, "sound.wav"), 8.0), os.path.join(work, "sound.wav"))
        with wave.open(os.path.join(work, "stream-7.wav")) as w:
            self.assertAlmostEqual(w.getnframes() / 48000, 8.0, delta=0.01)   # 15..23 s of the roll: 5..13 s of the stream
        self.assertIn("adelay=0:all=1", " ".join(ran[0]))
        early = m.watch.RollSound(roll, 4.0, work)                           # the stream joins 6 s into this watch
        with mock.patch.object(m.watch, "run_local", lambda argv, *a, **k: ran.append(argv)):
            self.assertIsNotNone(early.mix(os.path.join(work, "sound.wav"), 10.0))
        self.assertIn("adelay=6000:all=1", " ".join(ran[1]))
        self.assertEqual(early.summary()["streams"][0]["joined_at"], 6.0)
        sound.heard = 3.0
        self.assertIsNone(early.heard)                                       # it sounded before this watch began


def picture(size=(1600, 1000), mime="image/png"):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", size, (30, 60, 90)).save(out, "PNG" if mime == "image/png" else "JPEG")
    return {"type": "image", "data": base64.b64encode(out.getvalue()).decode(), "mimeType": mime}


def pixels(part):
    from PIL import Image
    return Image.open(io.BytesIO(base64.b64decode(part["data"]))).convert("RGB")


class OnTheImage(unittest.TestCase):
    """A script that returns only a view id drops the answer's words; the image reaches the model all the same."""
    DIGEST = {"schema": "user-control/2", "hold": {"by": "user", "seconds": 44.2}}

    def test_the_notice_is_written_across_the_top_and_the_image_keeps_its_size(self):
        part = picture()
        self.assertIs(m.notice_on_image(part, m.handback_notice(self.DIGEST, "sandbox_hover")), True)
        image = pixels(part)
        self.assertEqual(image.size, (1600, 1000))                            # coordinates stay true
        self.assertEqual(image.getpixel((1590, 4)), (255, 204, 0))
        strip = next(y for y in range(1000) if image.getpixel((1590, y)) == (30, 60, 90))
        self.assertLess(strip, 90)                                            # a strip, not the screen
        self.assertEqual(image.getpixel((800, 999)), (30, 60, 90))
        self.assertTrue(any(image.getpixel((x, 14)) == (0, 0, 0) for x in range(8, 400)))   # words

    def test_what_the_notice_says(self):
        text = m.handback_notice(self.DIGEST, "sandbox_hover")
        for words in ("not part of the app", "for 44 s", "handed it back", "sandbox_hover was NOT sent", "user_control"):
            self.assertIn(words, text)
        self.assertNotIn("NOT sent", m.handback_notice(self.DIGEST))

    def test_a_small_or_jpeg_image_is_marked_too(self):
        for part in (picture((640, 400)), picture((1280, 800), "image/jpeg")):
            before = pixels(part).size
            self.assertIs(m.notice_on_image(part, m.handback_notice(self.DIGEST)), True)
            self.assertEqual(pixels(part).size, before)

    def test_the_fresh_screenshot_of_an_input_that_was_not_sent_carries_it(self):
        from test_control import Box
        box = Box()
        box.operation_lock = __import__("threading").RLock()
        shot = [{"type": "text", "text": json.dumps({"image": {"view_id": "view_new"}})}, picture()]
        plain = shot[1]["data"]
        with mock.patch.object(m, "t_screenshot", lambda a: shot):
            answer = m.not_sent(box, "sandbox_hover", {"x": 600, "y": 845}, dict(self.DIGEST))
        body = json.loads(answer["content"][0]["text"])
        self.assertEqual(body["status"], "NOT_SENT_USER_HAD_THE_SANDBOX")
        self.assertNotEqual(answer["content"][-1]["data"], plain)
        self.assertEqual(pixels(answer["content"][-1]).getpixel((1590, 4)), (255, 204, 0))
        import hashlib
        self.assertEqual(box.returned_sha, hashlib.sha256(base64.b64decode(answer["content"][-1]["data"])).hexdigest())

    def test_a_change_of_hands_without_a_hold_leaves_the_image_alone(self):
        from test_control import Box
        box = Box()
        box.operation_lock = __import__("threading").RLock()
        shot = [{"type": "text", "text": json.dumps({"image": {"view_id": "view_new"}})}, picture()]
        plain = shot[1]["data"]
        with mock.patch.object(m, "t_screenshot", lambda a: shot):
            answer = m.not_sent(box, "sandbox_hover", {"x": 1, "y": 1}, None)
        self.assertEqual(answer["content"][-1]["data"], plain)

    def test_the_sheet_of_a_recording_that_was_cut_says_so_under_its_frames(self):
        from PIL import Image
        page = Image.new("RGB", (1932, 600), (18, 18, 18))
        out = m.watch.captioned(page, m.watch_cut_caption({"why": "user_took_over", "at_seconds": 82.0}, 81.5))
        self.assertEqual(out.size[0], 1932); self.assertGreater(out.size[1], 600)
        self.assertEqual(out.getpixel((10, 300)), (18, 18, 18)); self.assertEqual(out.getpixel((1925, out.size[1] - 2)), (255, 204, 0))


if __name__ == "__main__":
    unittest.main()
