"""The look-back ring runs before anything is known to play (2026-11-10, a real WeChat run on GLM): a link card
opened a page whose video played by itself. No screenshot ever showed a video region, so the screen's last minutes
were not kept; the click that was to start the video with `watch` was answered NOT_SENT_SCREEN_CHANGED without a
recording, and the first watch that ran had missed the video's first minute. Before that the model had scrolled the
conversation for 17 minutes past the card. Fixture tests: no screen, no recorder, no audio graph."""
import json, os, tempfile, threading, time, unittest
from unittest import mock

os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()
import inside
import server as m

# These tests are the guess machinery (what may play is kept): with replay (2026-12-09) an agent's gui session is
# recorded whole whatever plays, so they run with replay off; Replay below checks the session rule itself.
m.REPLAY = False


class FakeSound:
    heard = None


class FakeRoll:
    """A recorder that was started; plays: what its own pictures say."""
    pinned, made = None, []

    def __init__(self, display=9, size=(640, 360), root="", audio="", keep=None, plays=False, fps=None, preview=None, fingerprint=None,
                 warm_preview=False, preview_allowed=None):
        self.keep, self.playing, self.sound, self.running, self.asked = keep, plays, FakeSound(), False, 0
        self.preview, self.preview_size = preview, None
        FakeRoll.made.append(self)

    def start(self):
        self.running = True
        return True

    def stop(self):
        self.running = False

    def alive(self):
        return self.running

    def bytes(self):
        return 0

    def plays(self, seconds=10):
        self.asked += 1
        return self.playing


def a_box(**more):
    box = type("Box", (), {"id": "sbx_r", "label": "r", "gui": True, "display": 9, "root": tempfile.mkdtemp(),
                           "closed": False, "geometry": lambda self: (640, 360), "windows": lambda self: []})()
    box.touched = time.time()
    for key, value in more.items():
        setattr(box, key, value)
    m.write_control(box, "agent", "start")
    return box


def started(box, timeout=3.0):
    """The recorder is started in the background: wait for it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and (getattr(box, "roll_starting", False) or getattr(box, "roll", None) is None):
        time.sleep(0.01)
    return getattr(box, "roll", None)


class Guess(unittest.TestCase):
    def setUp(self):
        FakeRoll.made = []
        m.WATCHED.clear()
        for target, name, value in ((m.watch, "Roll", FakeRoll), (m, "hear_play", lambda box: None)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_nothing_is_kept_of_a_screen_on_which_nothing_may_play(self):
        box = a_box()
        m.arm_roll(box)
        time.sleep(0.05)
        self.assertEqual(FakeRoll.made, [])
        self.assertFalse(m.playing_known(box)); self.assertFalse(m.roll_wanted(box))

    def test_a_guess_keeps_the_screen_for_a_bounded_time_from_the_moment_it_names(self):
        box, now = a_box(), time.monotonic()
        m.may_play(box, since=time.time() - 3)
        self.assertAlmostEqual(box.play_from, now - 3, delta=0.2)
        self.assertAlmostEqual(box.maybe_until, now + m.MAYBE, delta=0.2)
        self.assertIs(started(box).running, True)
        self.assertTrue(m.roll_wanted(box))
        self.assertNotIn("media_seen", box.__dict__)                       # a guess is not knowledge

    def test_an_input_is_trusted_for_less_and_never_shortens_a_longer_guess(self):
        box, now = a_box(), time.monotonic()
        m.may_play(box, trust=m.MAYBE_INPUT)
        self.assertAlmostEqual(box.maybe_until, now + m.MAYBE_INPUT, delta=0.2)
        m.may_play(box)
        m.may_play(box, trust=m.MAYBE_INPUT)
        self.assertAlmostEqual(box.maybe_until, now + m.MAYBE, delta=0.3)
        self.assertIsNotNone(started(box))                                 # asynchronous startup, same 3 s budget
        self.assertEqual(len(FakeRoll.made), 1)                             # one recorder, however many guesses

    def test_the_first_uncovered_moment_stands_until_a_watch_has_recorded_it(self):
        box = a_box()
        m.may_play(box, mark=time.monotonic() - 40)
        first = box.play_from
        m.may_play(box)                                                     # a later click: the earlier start is still unwatched
        self.assertEqual(box.play_from, first)
        m.WATCHED[box.id] = {"ended": time.monotonic()}                     # a watch has ended since
        m.may_play(box)
        self.assertGreater(box.play_from, first + 39)
        box.play_from = time.monotonic() - m.LOOKBACK - 5                   # older than the ring reaches
        m.WATCHED.clear()
        m.may_play(box)
        self.assertGreater(box.play_from, time.monotonic() - 1)

    def test_a_guess_that_runs_out_is_judged_once_by_the_recorders_own_pictures(self):
        box = a_box()
        m.may_play(box)
        roll = started(box)
        box.maybe_until = time.monotonic() - 0.1                            # the time is up
        self.assertFalse(m.roll_wanted(box))                                # nothing moved: the recorder is let go
        self.assertEqual((roll.asked, box.maybe_until), (1, 0.0))
        self.assertFalse(m.roll_wanted(box)); self.assertEqual(roll.asked, 1)
        self.assertNotIn("media_seen", box.__dict__)

    def test_a_silent_video_no_screenshot_showed_is_found_when_the_guess_runs_out(self):
        box = a_box()
        m.may_play(box)
        roll = started(box)
        roll.playing, box.maybe_until = True, time.monotonic() - 0.1
        self.assertTrue(m.roll_wanted(box))
        self.assertIs(box.media_seen, True)
        self.assertTrue(m.roll_wanted(box)); self.assertEqual(roll.asked, 1)

    def test_a_sound_the_recorder_heard_is_knowledge(self):
        box = a_box()
        m.may_play(box)
        roll = started(box)
        box.maybe_until = 0.0                                               # no guess is running
        self.assertFalse(m.playing_known(box))
        roll.sound.heard = 4.2
        self.assertTrue(m.playing_known(box)); self.assertIs(box.media_seen, True)

    def test_not_while_the_user_holds_the_sandbox_and_not_after_it_closed(self):
        box = a_box()
        m.write_control(box, "human", "human-bar")
        m.may_play(box)
        time.sleep(0.05)
        self.assertEqual(FakeRoll.made, [])                                 # what they do is not the agent's to record
        self.assertFalse(m.roll_wanted(box))
        m.write_control(box, "agent", "human-bar", outcome="done")
        box.closed = True
        m.arm_roll(box)
        time.sleep(0.05)
        self.assertEqual(FakeRoll.made, [])

    def test_a_terminal_has_no_recorder(self):
        box = a_box(gui=False)
        m.may_play(box)
        time.sleep(0.05)
        self.assertEqual(FakeRoll.made, [])


class Replay(unittest.TestCase):
    """2026-12-09: record first, analyse later. An agent's gui session is recorded from its opening, with nothing known
    to play; never while the user holds it; a terminal sandbox is not recorded."""
    def setUp(self):
        FakeRoll.made = []
        for target, name, value in ((m.watch, "Roll", FakeRoll), (m, "hear_play", lambda box: None), (m, "REPLAY", True)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_an_agent_gui_session_is_recorded_with_nothing_playing(self):
        box = a_box()
        m.arm_roll(box)
        self.assertIsNotNone(started(box))
        self.assertTrue(m.roll_wanted(box))
        self.assertFalse(m.playing_known(box))         # what is known to play is unchanged by it

    def test_not_while_the_user_holds_it(self):
        box = a_box()
        m.write_control(box, "user", "take over")
        self.assertFalse(m.roll_wanted(box))

    def test_a_terminal_sandbox_is_not_recorded(self):
        box = a_box(gui=False)
        m.arm_roll(box)
        time.sleep(0.05)
        self.assertEqual(FakeRoll.made, [])


class Heard(unittest.TestCase):
    """A page that plays by itself, with no input: its sound starts the guess."""

    def setUp(self):
        FakeRoll.made, self.playing = [], []
        m.WATCHED.clear()
        root = tempfile.mkdtemp()
        open(os.path.join(root, "pipewire-0"), "w").close()
        rows = lambda graph, display: [{"serial": s, "own": own, "playing": True} for s, own in self.playing]
        for patcher in (mock.patch.object(m.watch, "Roll", FakeRoll), mock.patch.object(m.watch, "graph", lambda root: []),
                        mock.patch.object(m.watch, "streams", rows),
                        mock.patch.dict(os.environ, {"OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME": root})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def asked(self, box):
        m.arm_roll(box)
        for thread in threading.enumerate():
            if thread.name == "hear-play":
                thread.join(3)
        return started(box, 0.3)

    def test_a_stream_of_this_screen_that_plays_starts_the_recorder(self):
        box = a_box()
        self.assertIsNone(self.asked(box))                                  # nothing plays
        self.playing = [(71, False)]                                        # another sandbox's sound
        box.heard_asked = -m.HEAR_EVERY
        self.assertIsNone(self.asked(box))
        self.playing = [(71, False), (72, True)]
        box.heard_asked = -m.HEAR_EVERY
        asked = time.monotonic()
        self.assertIsNotNone(self.asked(box))
        self.assertEqual(box.trial, {72})
        self.assertAlmostEqual(box.play_from, asked, delta=0.5)

    def test_the_graph_is_not_asked_at_every_call(self):
        box = a_box()
        self.asked(box)
        self.playing = [(72, True)]
        self.assertIsNone(self.asked(box))                                  # asked a moment ago
        box.heard_asked -= m.HEAR_EVERY
        self.assertIsNotNone(self.asked(box))

    def test_an_open_stream_that_carried_nothing_starts_no_second_guess(self):
        box = a_box()
        self.playing = [(72, True)]                                         # a browser keeps its stream running in silence
        roll = self.asked(box)
        box.maybe_until = time.monotonic() - 0.1
        self.assertFalse(m.roll_wanted(box))                                # neither sound nor motion in 150 s
        self.assertEqual((box.silent, box.trial), ({72}, set()))
        roll.stop(); box.roll = None
        box.heard_asked = -m.HEAR_EVERY
        self.assertIsNone(self.asked(box))
        self.playing = [(72, True), (90, True)]                             # a new stream is a new guess
        box.heard_asked = -m.HEAR_EVERY
        self.assertIsNotNone(self.asked(box))

    def test_without_the_private_graph_nothing_is_asked(self):
        box = a_box()
        self.playing = [(72, True)]
        with mock.patch.dict(os.environ, {"OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME": ""}):
            self.assertIsNone(self.asked(box))


class Triggers(unittest.TestCase):
    """What starts a guess: a click or a key that was sent, a window the app opened."""

    def setUp(self):
        self.guessed = []
        patcher = mock.patch.object(m, "may_play", lambda box, since=None, mark=None, trust=m.MAYBE: self.guessed.append((since, trust)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def observed(self, box, after):
        with mock.patch.object(m, "settle", lambda *a, **k: True), mock.patch.object(m, "app_opened", lambda *a, **k: (None, False)), \
                mock.patch.object(m, "t_screenshot", lambda args: []), mock.patch.object(m, "finish_step", lambda *a, **k: None, create=True):
            try:
                m.observation(box, {"screenshot": False}, after)
            except Exception:  # noqa: BLE001 - the fixture box has no screen; the guess comes before anything is read
                pass

    def test_a_click_and_a_key_start_a_short_guess_and_a_look_does_not(self):
        box = a_box()
        now = time.time()
        self.observed(box, {"clicked": [10, 10]})
        self.observed(box, {"keys": "space"})
        self.assertEqual([t for _, t in self.guessed], [m.MAYBE_INPUT, m.MAYBE_INPUT])
        self.assertTrue(all(abs(s - now) < 1 for s, _ in self.guessed))
        self.guessed.clear()
        self.observed(box, {"status": "WAITED"})
        self.observed(box, None)
        self.observed(a_box(gui=False), {"keys": "q"})                      # a terminal
        self.assertEqual(self.guessed, [])

    def test_a_window_the_app_opened_starts_the_long_one_from_the_input_that_opened_it(self):
        box = a_box(opened_offset=0, known_windows={11}, windows=lambda: [{"window": 11}, {"window": 12}])
        inside.write(box.root, {"id": 5, "targets": ["https://b23.tv/x"], "asked": "google-chrome-stable", "opened": True,
                                "program": "google-chrome-stable", "how": "private_profile"})
        sent = time.time() - 2
        opened, _ = m.app_opened(box, sent)
        self.assertEqual(self.guessed, [(sent, m.MAYBE)])
        said = opened["next"]
        self.assertIn("has been recorded since the window opened", said)
        self.assertIn("a video that plays by itself is not clicked to start it", said)
        self.assertIn("never sign in", said)

    def test_what_was_not_opened_starts_none(self):
        box = a_box(opened_offset=0)
        inside.write(box.root, {"id": 6, "targets": ["https://b23.tv/x"], "asked": "xdg-open", "opened": False, "reason": "no_program"})
        m.app_opened(box)
        self.assertEqual(self.guessed, [])


class Streak(unittest.TestCase):
    def test_from_the_third_scroll_in_a_row_the_note_counts_them(self):
        box = a_box()
        self.assertEqual(m.scroll_streak(box, 5), {})
        self.assertEqual(m.scroll_streak(box, 5), {})
        box.scrolls["since"] -= 40
        said = m.scroll_streak(box, 3)["scroll_streak"]
        self.assertEqual((said["calls"], said["ticks"]), (3, 13)); self.assertTrue(40 <= said["seconds"] <= 41)
        self.assertNotIn("advice", said)

    def test_every_eighth_says_a_way_out(self):
        box, said = a_box(), []
        for _ in range(17):
            said.append(m.scroll_streak(box, 5).get("scroll_streak", {}))
        self.assertEqual([i + 1 for i, row in enumerate(said) if "advice" in row], [8, 16])
        advice = said[7]["advice"]
        self.assertTrue(advice.startswith("8 scrolls in a row"))
        for words in ("link card", "ask the user which one they mean", "scrollbar"):
            self.assertIn(words, advice)

    def test_any_other_input_ends_the_run(self):
        box = a_box(gui=False)
        for _ in range(4):
            m.scroll_streak(box, 5)
        with mock.patch.object(m, "journal_step", lambda *a, **k: None, create=True), mock.patch.object(m, "screen_journal", lambda: None):
            m.begin_step(box, "sandbox_scroll", {})
            self.assertEqual(box.scrolls["calls"], 4)                       # a scroll goes on counting
            m.begin_step(box, "sandbox_click", {})
        self.assertIsNone(box.scrolls)
        self.assertEqual(m.scroll_streak(box, 5), {})


class Refused(unittest.TestCase):
    """A click that was to be watched and was not sent: the watch is made all the same."""

    def setUp(self):
        self.box = a_box(operation_lock=threading.RLock(), stale_count=0)
        self.err = m.ToolError("STALE_VIEW", "the spot changed since that view")
        self.watched, self.events = [], []
        shot = [{"type": "text", "text": json.dumps({"image": {"view_id": "v_fresh"}})},
                {"type": "image", "data": "AAAA", "mimeType": "image/png"}]
        for name, value in (("settle", lambda *a, **k: True), ("t_screenshot", lambda args: list(shot)),
                            ("journal_event", lambda kind, box, **row: self.events.append((kind, row)))):
            patcher = mock.patch.object(m, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def answer(self, name="sandbox_click", plays=True, **args):
        def t_watch(spec, press=None, shot=None, refused=False):
            self.watched.append((spec, refused))
            if not plays:
                return None
            return [{"type": "text", "text": json.dumps({"sandbox_id": self.box.id, "status": "WATCHED", "next": "It is playing.",
                                                         "recording": {"id": "w_1", "began_before_call": 31.0}})},
                    {"type": "image", "data": "BBBB", "mimeType": "image/jpeg"},
                    {"type": "text", "text": json.dumps({"image": {"view_id": "v_after_watch"}})},
                    {"type": "image", "data": "CCCC", "mimeType": "image/png"}]
        self.box.stale_count = 0
        with mock.patch.object(m, "t_watch", t_watch):
            answer = m.look_again(self.box, name, dict(args, x=5, y=6), self.err)
        return json.loads(answer["content"][0]["text"]), answer["content"]

    def test_what_plays_already_comes_back_with_the_refusal(self):
        note, parts = self.answer(watch={"seconds": 40, "sound": "levels"}, intent="start the video")
        self.assertEqual(self.watched, [({"seconds": 40, "sound": "levels", "sandbox_id": "sbx_r"}, True)])
        self.assertEqual((note["status"], note["performed"]), ("NOT_SENT_SCREEN_CHANGED", False))
        self.assertEqual(note["watch"]["recording"], {"id": "w_1", "began_before_call": 31.0})
        self.assertNotIn("sandbox_id", note["watch"])
        self.assertEqual(note["fresh_view_id"], "v_after_watch")            # the screenshot after the watch is the one to act on
        self.assertIn("Nothing was clicked", note["next"]); self.assertIn("do not click it to start it", note["next"])
        self.assertEqual([p.get("mimeType") for p in parts if p["type"] == "image"], ["image/jpeg", "image/png"])
        self.assertEqual(self.events, [("refused", {"tool": "sandbox_click", "intent": "start the video", "expect": None,
                                                    "reason": "STALE_VIEW", "recording": "w_1"})])

    def test_watch_true_is_a_watch_with_the_defaults(self):
        note, _ = self.answer(watch=True)
        self.assertEqual(self.watched, [({"sandbox_id": "sbx_r"}, True)])
        self.assertIn("watch", note)

    def test_when_nothing_played_the_answer_is_the_fresh_screenshot_as_before(self):
        note, parts = self.answer(plays=False, watch=True)
        self.assertEqual(len(self.watched), 1)
        self.assertNotIn("watch", note)
        self.assertEqual(note["fresh_view_id"], "v_fresh"); self.assertEqual(note["next"], m.SOFT_NEXT["STALE_VIEW"])
        self.assertEqual(self.events[0][1].get("recording"), None)

    def test_no_watch_was_asked_or_it_is_not_a_click_or_not_a_changed_spot(self):
        self.answer()
        self.answer(watch=False)
        self.answer(name="sandbox_scroll", watch=True)
        self.err = m.ToolError("VIEW_REQUIRED", "x/y are pixels of a screenshot")
        self.answer(watch=True)
        self.answer(watch={"seconds": 40, "nonsense": 1})
        self.assertEqual(self.watched, [])

    def test_a_watch_that_fails_leaves_the_refusals_own_answer(self):
        def broken(spec, press=None, shot=None, refused=False):
            raise m.ToolError("USER_TOOK_OVER", "the user has the sandbox")
        with mock.patch.object(m, "t_watch", broken):
            answer = m.look_again(self.box, "sandbox_click", {"x": 5, "y": 6, "watch": True}, self.err)
        note = json.loads(answer["content"][0]["text"])
        self.assertNotIn("watch", note); self.assertEqual(note["fresh_view_id"], "v_fresh")


class Seconds(unittest.TestCase):
    """What the ring's own seconds say (Roll.woke, played, plays), with made-up seconds: {second: the part of the
    picture that changed in it}."""
    def roll(self, moved, heard=()):
        roll = m.watch.Roll.__new__(m.watch.Roll)
        roll.changes = lambda first, last: None if moved is None else {k: v for k, v in moved.items() if first <= k <= last}
        roll.sound = type("S", (), {"times": list(heard)})() if heard else None
        roll.began = time.monotonic() - 60.5                                 # the ring is in its 60th second
        return roll

    def test_a_still_screen_never_woke(self):
        roll = self.roll({k: 0.0 for k in range(10, 41)})
        self.assertEqual(roll.woke(10.0, 40.0), 40.0)
        self.assertIs(roll.played(10.0, 40.0), False)

    def test_what_an_input_did_to_the_picture_is_not_something_playing(self):
        moved = {k: 0.0 for k in range(10, 41)}
        moved.update({15: 0.3, 20: 0.2, 21: 0.05, 22: 0.01})                 # a dialog; a scroll that settled
        roll = self.roll(moved)
        self.assertEqual(roll.woke(10.0, 40.0), 40.0)
        self.assertIs(roll.played(10.0, 40.0), False)

    def test_a_video_is_kept_from_a_second_before_it_began(self):
        roll = self.roll({k: 0.02 if k >= 25 else 0.0 for k in range(10, 41)})
        self.assertEqual(roll.woke(10.0, 40.0), 24.0)
        self.assertIs(roll.played(10.0, 40.0), True)

    def test_one_that_began_with_its_window_is_kept_from_the_opening(self):
        roll = self.roll({k: 0.02 if k >= 14 else 0.4 if k == 10 else 0.0 for k in range(10, 41)})
        self.assertEqual(roll.woke(10.3, 40.0), 10.3)                        # within HEAD seconds of the opening

    def test_a_sound_alone_is_something_playing(self):
        roll = self.roll({k: 0.0 for k in range(10, 41)}, heard=[30.2, 31.0, 32.4, 33.1, 34.0, 35.5])
        self.assertEqual(roll.woke(10.0, 40.0), 29.0)
        self.assertIs(roll.played(10.0, 40.0), True)

    def test_what_has_just_begun_is_kept_and_is_not_yet_said_to_play(self):
        roll = self.roll({k: 0.02 if k >= 39 else 0.0 for k in range(10, 41)})
        self.assertEqual(roll.woke(10.0, 40.0), 38.0)                        # it may go on: nothing of it is lost
        self.assertIs(roll.played(10.0, 40.0), False)

    def test_seconds_that_are_not_whole_yet_end_nothing(self):
        roll = self.roll({k: 0.02 if k >= 36 else 0.0 for k in range(10, 39)})     # 39 and 40 are still being written
        self.assertEqual(roll.woke(10.0, 40.0), 35.0)
        self.assertIs(roll.played(10.0, 40.0), False)                        # three seconds are known to have moved

    def test_a_ring_that_cannot_be_read_loses_nothing_and_concludes_nothing(self):
        roll = self.roll(None)
        self.assertEqual(roll.woke(10.0, 40.0), 10.0)
        self.assertIsNone(roll.played(10.0, 40.0))
        self.assertIs(roll.plays(), False)

    def test_a_screen_plays_when_most_of_its_last_seconds_moved(self):
        self.assertIs(self.roll({k: 0.02 for k in range(40, 61)}).plays(), True)
        self.assertIs(self.roll({k: 0.02 if k % 2 else 0.0 for k in range(40, 61)}).plays(), False)     # a blinking cursor's half
        self.assertIs(self.roll({k: 0.02 if k < 52 else 0.0 for k in range(40, 61)}).plays(), False)    # it stopped
        self.assertIs(self.roll({k: 0.001 for k in range(40, 61)}).plays(), False)                       # a clock's digits


class Stalled(unittest.TestCase):
    """A stream that is paused gives its capture nothing: the file stands still and goes on without a gap. The
    sound of a watch is cut by when the samples were written, not by where they are in the file (2026-11-10, a
    real screen: a video started on a stream the browser had kept open came back with 14 s of silence)."""
    QUARTER = 48000                     # bytes in a quarter of a second

    def capture(self, seconds=30, offset=10.0):
        import wave
        path = os.path.join(tempfile.mkdtemp(), "stream-7.wav")
        with wave.open(path, "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000)
            w.writeframes(b"\x01\x02\x03\x04" * (48000 * seconds + 21))   # looks read from byte 128 on, 84 past the header
        return {"path": path, "offset": offset, "read": 128}

    def grow(self, capture, now, seconds=0.25):
        before = capture["read"]
        capture["read"] += int(seconds * 4) * self.QUARTER
        m.watch.written(capture, before, now)

    def stalled(self):
        """Runs from 10 s to 13 s, stands still, runs again from 20 s to 22 s."""
        capture = self.capture(seconds=5)
        for k in range(12):
            self.grow(capture, 10.25 + k * 0.25)
        for k in range(28):
            m.watch.written(capture, capture["read"], 13.25 + k * 0.25)       # looked at, nothing new
        for k in range(8):
            self.grow(capture, 20.25 + k * 0.25)
        return capture

    def test_a_file_that_stood_still_has_two_runs_each_at_its_moment(self):
        capture = self.stalled()
        self.assertEqual(capture["runs"], [[128, 10.0], [128 + 12 * self.QUARTER, 20.0]])
        self.assertEqual(m.watch.pieces(capture, 19.0, 21.5),
                         [(128 + 12 * self.QUARTER, 128 + 18 * self.QUARTER, 20.0)])       # not 9 s into the file
        self.assertEqual(m.watch.pieces(capture, 14.0, 19.0), [])                           # nothing sounded then
        self.assertEqual([(b - a, at) for a, b, at in m.watch.pieces(capture, 12.0, 30.0)],
                         [(4 * self.QUARTER, 12.0), (8 * self.QUARTER, 20.0)])

    def test_looks_that_come_late_make_no_gap(self):
        capture = self.capture()
        self.grow(capture, 10.25)
        self.grow(capture, 11.75, 1.5)                                       # a slow look: all it missed is there
        self.grow(capture, 12.0)
        self.assertEqual(capture["runs"], [[128, 10.0]])

    def test_a_look_that_came_sooner_knows_the_start_better(self):
        capture = self.capture()
        self.grow(capture, 10.4)                                             # 0.15 s after its samples
        self.assertAlmostEqual(capture["runs"][0][1], 10.15)
        self.grow(capture, 10.5)
        self.assertAlmostEqual(capture["runs"][0][1], 10.0)                  # never before the capture began
        self.grow(capture, 10.7)
        self.assertAlmostEqual(capture["runs"][0][1], 10.0)

    def test_a_gap_shorter_than_a_stall_is_not_a_run_of_its_own_and_the_next_one_is(self):
        capture = self.capture()
        self.grow(capture, 10.25)
        self.grow(capture, 10.9)                                             # 0.4 s late
        self.assertEqual(len(capture["runs"]), 1)
        self.grow(capture, 11.55)                                            # and 0.4 s again: 0.8 s behind by now
        self.assertEqual(len(capture["runs"]), 2)
        self.assertAlmostEqual(capture["runs"][1][1], 11.3)

    def test_a_capture_no_look_has_timed_is_one_run_from_its_start(self):
        capture = self.capture(seconds=20)
        self.assertEqual(m.watch.pieces(capture, 15.0, 23.0), [(44 + 5 * 4 * self.QUARTER, 44 + 13 * 4 * self.QUARTER, 15.0)])

    def test_a_watchs_sound_has_each_run_in_its_place(self):
        import wave
        capture, work = self.stalled(), tempfile.mkdtemp()
        sound = type("S", (), {"problem": None, "heard": 21.0, "others": {}, "captures": {7: capture},
                               "own": {7: {"program": "chrome", "media": "Playback", "played": True}}})()
        part = m.watch.RollSound(type("R", (), {"sound": sound})(), 12.0, work)           # 12..22 s of the roll
        ran = []
        with mock.patch.object(m.watch, "run_local", lambda argv, *a, **k: ran.append(argv)):
            self.assertEqual(part.mix(os.path.join(work, "sound.wav"), 10.0), os.path.join(work, "sound.wav"))
        self.assertEqual(sorted(os.listdir(work)), ["stream-7.1.wav", "stream-7.wav"])
        lengths = []
        for name in ("stream-7.wav", "stream-7.1.wav"):
            with wave.open(os.path.join(work, name)) as w:
                lengths.append(w.getnframes() / 48000)
        self.assertEqual(lengths, [1.0, 2.0])                                # 12..13 s and 20..22 s
        said = " ".join(ran[0])
        self.assertIn("[0:a]adelay=0:all=1", said); self.assertIn("[1:a]adelay=8000:all=1", said)
        self.assertIn("amix=inputs=2", said)

    def test_a_watch_of_its_own_lays_a_stalled_stream_out_the_same_way(self):
        root, work = tempfile.mkdtemp(), tempfile.mkdtemp()
        open(os.path.join(root, "pipewire-0"), "w").close()
        with mock.patch.object(m.watch.os, "access", lambda *a: True):
            sound = m.watch.Sound(root, 9, work)
        whole, capture = self.capture(seconds=6, offset=1.0), self.stalled()
        whole["runs"] = [[128, 1.2]]
        sound.captures = {5: whole, 7: capture}
        ran = []
        with mock.patch.object(m.watch, "run_local", lambda argv, *a, **k: ran.append(argv)):
            sound.mix(os.path.join(work, "sound.wav"), 25.0)
        said = " ".join(ran[0])
        self.assertIn(whole["path"], said); self.assertIn("[0:a]adelay=1200:all=1", said)   # one run: the file as it is
        self.assertIn("[1:a]adelay=10000:all=1", said); self.assertIn("[2:a]adelay=20000:all=1", said)
        self.assertNotIn(capture["path"], said)


class Said(unittest.TestCase):
    """What the tools' own descriptions promise."""

    def test_the_agent_is_told_that_a_watch_reaches_back_and_that_a_playing_video_is_not_clicked(self):
        self.assertIn("began to move", m.TOOLS["sandbox_watch"][1])
        self.assertIn("watched all the same", json.dumps(m.TOOLS["sandbox_click"][2]["properties"]["watch"]))


if __name__ == "__main__":
    unittest.main()
