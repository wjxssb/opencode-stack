"""sandbox_watch without a screen: whose sound is recorded, which moments are shown, how a watch call is checked.
Fixture tests (canned sound-graph objects, drawn frames); the real recording is test_watch_host.py."""
import importlib.util, os, tempfile, unittest
from pathlib import Path
from unittest import mock

os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()
import watch

spec = importlib.util.spec_from_file_location("sandbox_watch_contract", Path(__file__).with_name("server.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def player(at, start=0.0, speed=2.0, left=40, right=600, y=332, thick=3, colour=(0, 174, 236), page=(30, 30, 34),
           track=(72, 72, 76), end=None):
    """A drawn player at one moment (640x360): a picture whose fields move, and under it a track with a bar that
    has filled (start + at) * speed pixels, or `end` pixels. Drawn here: no real screen is shown."""
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (640, 360), page)
    draw = ImageDraw.Draw(image)
    draw.rectangle((left, 40, right, y - 3), fill=(12, 12, 12))
    for i in range(6):          # the video's own picture: flat fields that move, each thicker than any bar
        x = left + (int(at * 7) * (i + 3) + i * 97) % (right - left - 120)
        draw.rectangle((x, 60 + i * 40, x + 120, 90 + i * 40), fill=(40 + i * 30, 200 - i * 25, 90 + i * 20))
    draw.rectangle((left, y, right, y + thick - 1), fill=track)
    filled = int((start + at) * speed if end is None else end)
    if filled >= 1:
        draw.rectangle((left, y, min(right, left + filled), y + thick - 1), fill=colour)
    return image


def client(cid, **props):
    return {"id": cid, "type": "PipeWire:Interface:Client", "info": {"props": props}}


def stream(nid, serial, cid, state="running", **props):
    return {"id": nid, "type": "PipeWire:Interface:Node", "info": {"state": state, "props": {
        "media.class": "Stream/Output/Audio", "object.serial": serial, "client.id": cid, **props}}}


GRAPH = [
    {"id": 30, "type": "PipeWire:Interface:Node", "info": {"state": "running", "props": {"media.class": "Audio/Sink", "node.name": "auto_null", "object.serial": 31}}},
    client(40, **{"client.api": "pipewire-pulse", "pipewire.sec.pid": 3319136, "application.process.binary": "qqmusic",
                  "window.x11.display": ":340", "application.process.id": "99999991"}),
    stream(41, 77, 40, **{"application.name": "Chrome input", "media.name": "Playback"}),
    client(50, **{"client.api": "pipewire-pulse", "pipewire.sec.pid": 3319136, "application.process.binary": "chrome",
                  "window.x11.display": ":341.0", "application.process.id": "99999992"}),
    stream(51, 90, 50, state="idle", **{"media.name": "Playback"}),
    stream(52, 91, 50, **{"media.name": "Playback"}),
    client(60, **{"application.process.binary": "mpv", "application.process.id": "99999993"}),
    stream(61, 95, 60, **{"application.name": "mpv"}),
    {"id": 70, "type": "PipeWire:Interface:Node", "info": {"state": "running", "props": {"media.class": "Stream/Input/Audio", "object.serial": 99, "client.id": 50}}},
]


class WhoseSound(unittest.TestCase):
    def test_only_the_streams_of_programs_on_this_screen_are_its_own(self):
        found = {s["serial"]: s for s in watch.streams(GRAPH, 341)}
        self.assertEqual(sorted(found), [77, 90, 91, 95])               # playback streams only: no sink, no capture
        self.assertEqual([found[k]["own"] for k in (77, 90, 91, 95)], [False, True, True, False])
        self.assertEqual([found[k]["playing"] for k in (90, 91)], [False, True])
        self.assertEqual(found[91]["program"], "chrome")

    def test_another_agents_sandbox_is_never_this_ones(self):
        self.assertEqual([s["serial"] for s in watch.streams(GRAPH, 340) if s["own"]], [77])
        self.assertEqual([s["serial"] for s in watch.streams(GRAPH, 34) if s["own"]], [])   # :34 is not :340

    def test_a_client_that_names_no_display_is_placed_by_its_process(self):
        with mock.patch.object(watch, "process_display", lambda pid: ":342" if str(pid) == "99999993" else None):
            self.assertEqual([s["serial"] for s in watch.streams(GRAPH, 342) if s["own"]], [95])

    def test_without_a_private_graph_nothing_is_recorded_and_the_reason_is_said(self):
        sound = watch.Sound("", 341, tempfile.mkdtemp())
        sound.poll(0.0)
        self.assertEqual(sound.summary()["recorded"], False)
        self.assertIn("no private audio graph", sound.summary()["reason"])
        self.assertIsNone(sound.mix("/nonexistent/out.wav", 3.0))

    def test_other_programs_are_named_not_recorded(self):
        root = tempfile.mkdtemp()
        Path(root, "pipewire-0").touch()
        with mock.patch.object(watch, "graph", lambda r: GRAPH), mock.patch.object(watch.subprocess, "Popen") as popen:
            sound = watch.Sound(root, 341, tempfile.mkdtemp())
            sound.poll(1.5)
            sound.poll(2.0)
        self.assertEqual([call.args[0][2] for call in popen.call_args_list], ["90", "91"])   # one capture each, once
        summary = sound.summary()
        self.assertEqual(summary["other_programs_in_the_same_graph"], ["mpv", "qqmusic"])
        self.assertEqual([s["joined_at"] for s in summary["streams"]], [1.5, 1.5])

    def test_an_open_stream_that_carries_silence_is_not_sound(self):
        """A browser's stream is "running" before its sound and long after: only samples above QUIET count."""
        import array
        root, work = tempfile.mkdtemp(), tempfile.mkdtemp()
        Path(root, "pipewire-0").touch()
        def grow(serial, samples):
            with open(Path(work, f"stream-{serial}.wav"), "ab") as f:
                f.write(array.array("h", samples).tobytes())
        with mock.patch.object(watch, "graph", lambda r: GRAPH), mock.patch.object(watch.subprocess, "Popen"):
            sound = watch.Sound(root, 341, work)
            for serial in (90, 91):
                Path(work, f"stream-{serial}.wav").write_bytes(b"\0" * 128)       # the file's header
            sound.poll(0.5)
            grow(91, [0, 3, -3, watch.QUIET] * 2400)                               # running, and nothing above the floor
            sound.poll(1.0)
            self.assertIsNone(sound.heard)
            self.assertEqual([s["played"] for s in sound.summary()["streams"]], [False, False])
            grow(91, [0, 0, 900, -900] * 2400)
            sound.poll(1.5)
            self.assertEqual(sound.heard, 1.5)
            grow(91, [0] * 9600)                                                   # silence again: the moment stays
            sound.poll(2.0)
            self.assertEqual(sound.heard, 1.5)
            grow(90, [-2000, 0])                                                   # half a frame more is read next time
            grow(90, [0])
            sound.poll(2.5)
            self.assertEqual(sound.heard, 2.5)
        self.assertEqual({s["media"] or s["program"]: s["played"] for s in sound.summary()["streams"]}, {"Playback": True})


class Started(unittest.TestCase):
    """record(started=...): what starts the thing to watch runs once the recording runs, and its refusal ends it."""
    def fake(self, body):
        script = Path(tempfile.mkdtemp(), "ffmpeg")
        script.write_text("#!/bin/sh\nfor last; do :; done\n" + body.replace("$OUT", '"$last"'))
        script.chmod(0o755)
        return str(script)

    def test_started_runs_once_after_the_recording_file_exists(self):
        work, calls = tempfile.mkdtemp(), []
        ffmpeg = self.fake("sleep 0.3; : > $OUT; trap 'exit 0' INT; sleep 5 & wait")
        with mock.patch.object(watch, "FFMPEG", ffmpeg), mock.patch.object(watch, "duration", lambda path: 1.0), \
                mock.patch.dict(os.environ, {"OPENCODE_VISUAL_SANDBOX_NO_SCOPE": "1"}):
            rec = watch.record(341, (640, 480), work, 5, started=lambda: calls.append(os.path.exists(Path(work, "screen.mp4"))),
                               tick=lambda elapsed: "still" if elapsed >= 0.4 else None)
        self.assertEqual(calls, [True])
        self.assertEqual(rec["stopped"], "still")

    def test_a_refusal_from_started_stops_the_recording_and_is_raised(self):
        work = tempfile.mkdtemp()
        pidfile = Path(work, "pid")
        ffmpeg = self.fake(f"echo $$ > {pidfile}; : > $OUT; exec sleep 30")
        def refuse():
            raise LookupError("not sent")
        with mock.patch.object(watch, "FFMPEG", ffmpeg), mock.patch.dict(os.environ, {"OPENCODE_VISUAL_SANDBOX_NO_SCOPE": "1"}):
            with self.assertRaises(LookupError):
                watch.record(341, (640, 480), work, 30, started=refuse)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pidfile.read_text()), 0)

    def test_a_recorder_that_does_not_start_never_runs_started(self):
        calls = []
        with mock.patch.object(watch, "FFMPEG", self.fake("echo cannot open display >&2; exit 1")), \
                mock.patch.dict(os.environ, {"OPENCODE_VISUAL_SANDBOX_NO_SCOPE": "1"}):
            with self.assertRaises(watch.WatchError) as error:
                watch.record(341, (640, 480), tempfile.mkdtemp(), 5, started=lambda: calls.append(1))
        self.assertEqual((error.exception.code, calls), ("WATCH_NOT_RECORDED", []))
        self.assertIn("cannot open display", error.exception.message)


class Moments(unittest.TestCase):
    def test_frames_are_the_middles_of_equal_parts(self):
        self.assertEqual(watch.frame_times(0, 12, 4), [1.5, 4.5, 7.5, 10.5])
        self.assertEqual(watch.frame_times(10, 12, 2), [10.5, 11.5])

    def test_the_sheet_holds_every_frame_in_reading_order(self):
        from PIL import Image
        shots = [(i * 2.5, Image.new("RGB", (640, 360), (40 * i, 0, 0))) for i in range(6)]
        page = watch.sheet(shots, columns=4, cell_width=320)
        self.assertEqual(page.size, (4 * 320 + 3 * 4, 2 * 180 + 4))
        self.assertEqual(page.getpixel((320 + 4 + 160, 90)), (40, 0, 0))            # second frame, first row
        self.assertEqual(page.getpixel((160, 180 + 4 + 90)), (160, 0, 0))           # fifth frame, second row
        self.assertEqual(page.getpixel((2 * 324 + 160, 184 + 90)), (18, 18, 18))    # the empty place after the last
        self.assertIsNone(watch.sheet([]))

    def test_clock(self):
        self.assertEqual([watch.clock(v) for v in (0, 7.25, 61.5, 600)], ["0:00.0", "0:07.2", "1:01.5", "10:00.0"])


class Ends(unittest.TestCase):
    """How a watch ends and what it says then, with a scripted screen in place of the recorder: what the screen
    did at each half second decides, not what the caller hoped to see."""

    shots = None        # (seconds) -> the picture the recording holds then, where a test draws one
    still = None        # () -> the whole screen after the recording, where a test draws one

    def setUp(self):
        m.WATCHED.clear()

    def watch(self, screen, **args):
        """screen(elapsed) -> the cells that changed in that half second. Returns the watch's note."""
        import json
        box = type("Box", (), {"id": "sbx_t", "label": "t", "gui": True, "display": 9, "check": lambda self: None,
                               "geometry": lambda self: (640, 360), "capture": lambda box: self.still()})()
        track = type("Track", (), {"changed": set()})()

        def record(display, size, work, seconds, tick=None, **_):
            elapsed, stopped = 0.0, "limit"
            while elapsed < seconds:
                track.changed = set(screen(elapsed))
                reason = tick(elapsed)
                if reason:
                    stopped = reason
                    break
                elapsed += 0.5
            if self.shots is not None:
                open(os.path.join(work, "screen.mp4"), "wb").close()
            return {"video": os.path.join(work, "screen.mp4"), "seconds": min(elapsed, seconds), "stopped": stopped, "fps": 12, "size": list(size)}
        with mock.patch.object(m, "get", lambda a: box), mock.patch.object(m, "tracker", lambda b: track), \
                mock.patch.object(m, "see", lambda b: None), mock.patch.object(m.watch, "record", record), \
                mock.patch.object(m, "watch_sheet", lambda *a, **k: (None, [1.0], "/x/sheet.jpg", None)), \
                mock.patch.object(m, "observation", lambda *a: []), mock.patch.object(m, "journal_event", lambda *a, **k: None), \
                mock.patch.object(m.watch, "frames", lambda video, times, work, crop=None, cancel=None: [(t, self.shots(t)) for t in times]), \
                mock.patch.object(m.watch, "prune", lambda d: None), mock.patch.object(m, "WATCH_DIR", tempfile.mkdtemp()):
            return json.loads(m.t_watch({"sandbox_id": "sbx_t", "sound": "off", **args})[0]["text"])

    BLOCK = set(range(200, 260))

    def test_a_picture_that_never_moves_is_not_watched_for_a_minute(self):
        note = self.watch(lambda t: set(), seconds=60, stop_when_still=False)
        self.assertEqual((note["recording"]["stopped"], note["recording"]["seconds"]), ("nothing_playing", 12.0))
        self.assertIs(note["picture"]["changed"], False)
        self.assertIn("photo", note["next"]); self.assertIn("12 s", note["next"])
        self.assertIn("close it and look further", note["next"]); self.assertIn("sandbox_scroll", note["next"])
        quick = self.watch(lambda t: set(), seconds=60)
        self.assertEqual((quick["recording"]["stopped"], quick["recording"]["seconds"]), ("nothing_playing", 6.0))

    def test_a_limit_reached_on_a_still_screen_is_not_still_playing(self):
        # what the run showed: the click opened a viewer (one change), then a photo sat there for the whole minute
        note = self.watch(lambda t: self.BLOCK if t in (0.5, 1.0) else set(), seconds=60, stop_when_still=False)
        self.assertEqual((note["recording"]["stopped"], note["recording"]["seconds"]), ("limit", 60))
        self.assertIs(note["recording"]["playing_at_the_end"], False)
        self.assertEqual(note["picture"]["last_change_seconds"], 1.0)
        self.assertNotIn("still playing", note["next"])
        self.assertIn("has not changed since 1 s", note["next"]); self.assertIn("a photo, not a video", note["next"])

    def test_a_video_that_plays_to_the_limit_is_still_playing(self):
        note = self.watch(lambda t: self.BLOCK, seconds=20, stop_when_still=False)
        self.assertEqual(note["recording"]["stopped"], "limit")
        self.assertNotIn("playing_at_the_end", note["recording"])
        self.assertIn("still playing after 20 s", note["next"])
        self.assertEqual(note["picture"]["last_change_seconds"], 19.5)

    def test_a_video_that_ends_is_left_three_seconds_later(self):
        note = self.watch(lambda t: self.BLOCK if t < 7 else set(), seconds=60)
        self.assertEqual((note["recording"]["stopped"], note["recording"]["seconds"]), ("still", 9.5))
        through = self.watch(lambda t: self.BLOCK if t < 7 or t > 15 else set(), seconds=20, stop_when_still=False)
        self.assertEqual(through["recording"]["stopped"], "limit")            # false: a still passage is watched through
        self.assertNotIn("playing_at_the_end", through["recording"])


class Interrupted(Ends):
    """What the WeChat run showed on 2026-11-10: a site's sign-in dialog paused the video two seconds before the
    limit, and at its end the player went on to the next video. Neither is "still playing"."""

    def heard(self, silences, seconds, titles=None, screen=None, **args):
        import json
        looks = iter(titles or [])
        last = {"rows": [{"window": 1, "title": "Video one - Browser"}]}

        def windows(box):
            last["rows"] = next(looks, last["rows"])
            return last["rows"]
        sound = type("Sound", (), {"heard": 0.5, "__init__": lambda self, *a: None, "summary": lambda self: {"recorded": True, "heard": True},
                                   "mix": lambda self, out, length, cancel: out})
        with mock.patch.object(m.watch, "Sound", sound), mock.patch.object(m.watch, "mux", lambda v, s, out, c: out), \
                mock.patch.object(m, "watch_sound", lambda *a, **k: ({"file": "/x/sound.wav", "levels": {"silences": silences}}, [])), \
                mock.patch.object(m, "window_titles", lambda box: {w["window"]: w["title"] for w in windows(box)}):
            return self.watch(screen or (lambda t: self.BLOCK), seconds=seconds, stop_when_still=False, **{"sound": "levels", **args})

    def test_sound_that_stops_before_the_limit_is_not_still_playing(self):
        note = self.heard([[27.95, 30.0]], 30)
        self.assertAlmostEqual(note["sound"]["stopped_at_seconds"], 27.95, delta=0.06)
        self.assertNotIn("still playing", note["next"])
        self.assertIn("The sound stopped at 28 s", note["next"]); self.assertIn("a dialog over the video", note["next"])
        open_end = self.heard([[3.0, 5.5], [27.95, None]], 30)
        self.assertAlmostEqual(open_end["sound"]["stopped_at_seconds"], 27.95, delta=0.06)

    def test_a_pause_in_the_middle_or_a_silent_start_is_not_the_sound_stopping(self):
        for silences in ([[10.0, 14.0]], [], [[0.0, 30.0]], [[0.4, 30.0]]):
            note = self.heard(silences, 30)
            self.assertNotIn("stopped_at_seconds", note["sound"], silences)
            self.assertIn("still playing after 30 s", note["next"])
        self.assertIsNone(m.sound_stopped({"heard": False, "levels": {"silences": [[20.0, 30.0]]}}, 30))

    def test_a_title_that_changes_while_watching_is_told_with_its_second(self):
        one, two = [{"window": 1, "title": "Video one - Browser"}], [{"window": 1, "title": "Video two - Browser"}]
        # looks: one at the start, then one every two seconds of the watch
        note = self.heard([], 30, titles=[one] * 7 + [two], stop_on_change=False)
        changed = note["recording"]["windows_changed"]
        self.assertEqual(changed, [{"at_seconds": 14.0, "title": "Video two - Browser", "was": "Video one - Browser"}])
        self.assertIn("title changed at 14 s", note["next"]); self.assertIn("next video starting by itself", note["next"])

    def test_a_title_that_settles_while_the_page_loads_is_listed_but_not_a_next_video(self):
        loading, loaded = [{"window": 1, "title": "b23.tv/x - Browser"}], [{"window": 1, "title": "Video one - Browser"}]
        note = self.heard([], 30, titles=[loading, loaded])
        self.assertEqual(note["recording"]["windows_changed"][0]["at_seconds"], 2.0)
        self.assertNotIn("title changed", note["next"])

    def test_windows_that_open_and_close_and_a_change_after_the_recording(self):
        one = {"window": 1, "title": "Video one - Browser"}
        seen = {"titles": {1: one["title"]}, "windows": []}
        box = object()
        with mock.patch.object(m, "window_titles", lambda b: {1: one["title"], 2: "Sign in"}):
            m.windows_changed(box, seen, 4.0)
        with mock.patch.object(m, "window_titles", lambda b: {1: "Video two - Browser"}):
            m.windows_changed(box, seen, 171.5, after=150.0)
        self.assertEqual(seen["windows"], [
            {"at_seconds": 4.0, "opened": "Sign in"},
            {"at_seconds": 171.5, "after_the_recording": True, "title": "Video two - Browser", "was": "Video one - Browser"},
            {"at_seconds": 171.5, "after_the_recording": True, "closed": "Sign in"}])
        with mock.patch.object(m, "window_titles", lambda b: {}):      # unreadable for a moment: nothing is concluded
            m.windows_changed(box, seen, 180.0)
        self.assertEqual(len(seen["windows"]), 3)
        self.assertEqual(seen["titles"], {1: "Video two - Browser"})


class Bar(unittest.TestCase):
    """A player's progress bar read from the pictures of a recording (drawn ones here): a thin line of any colour
    whose right end moves right at a steady speed. Its length over that speed is the place in the video."""
    LONG = [4.0, 15.1, 26.2, 37.3, 48.4, 59.5]
    SHORT = [3.0, 5.4, 7.8, 10.2, 12.6, 15.0]

    def shots(self, times, **how):
        return [(t, player(t, **how)) for t in times]

    def test_a_bar_that_fills_at_a_steady_speed_says_where_the_video_was(self):
        bar = watch.progress_bar(self.shots(self.LONG, start=48.0))
        self.assertEqual((bar["x0"], bar["thick"], bar["y"]), (40, 3, 333))
        self.assertAlmostEqual(bar["speed"], 2.0, delta=0.03)
        self.assertAlmostEqual((bar["start"] - bar["x0"]) / bar["speed"], 48.0, delta=1.0)
        self.assertFalse(bar["kept"])
        self.assertIsNone(watch.progress_bar(self.shots(self.LONG, start=48.0), rows=(100, 300)))     # not where it was looked for
        self.assertEqual(watch.progress_bar(self.shots(self.LONG, start=48.0), rows=(180, 400))["y"], 333)

    def test_the_colour_and_the_place_do_not_matter(self):
        for how in ({"colour": (255, 255, 255)}, {"colour": (230, 30, 40), "page": (245, 245, 245), "track": (200, 200, 200)},
                    {"left": 0, "right": 640, "y": 350, "thick": 2}, {"thick": 6, "speed": 0.7}):
            bar = watch.progress_bar(self.shots(self.LONG, start=48.0, **how))
            self.assertIsNotNone(bar, how)
            self.assertEqual((bar["x0"], bar["thick"]), (how.get("left", 40), how.get("thick", 3)), how)
            self.assertAlmostEqual((bar["start"] - bar["x0"]) / bar["speed"], 48.0, delta=2.0, msg=how)

    def test_what_is_not_a_bar(self):
        still = [(t, player(t, end=96)) for t in self.LONG]                                                # nothing fills
        dragged = [(t, player(t, end=e)) for t, e in zip(self.LONG, (100, 104, 240, 244, 380, 384))]      # no steady speed
        emptying = [(t, player(t, end=e)) for t, e in zip(self.LONG, (300, 250, 200, 150, 100, 50))]
        field = self.shots(self.LONG, start=48.0, thick=40, y=280)          # grows steadily, as thick as a picture
        for name, shots in (("still", still), ("dragged", dragged), ("emptying", emptying), ("field", field),
                            ("too few", self.shots(self.LONG[:3], start=48.0))):
            self.assertIsNone(watch.progress_bar(shots), name)

    def test_one_picture_with_the_controls_over_the_bar_does_not_hide_it(self):
        from PIL import ImageDraw
        shots = self.shots(self.LONG, start=48.0)
        ImageDraw.Draw(shots[2][1]).rectangle((40, 320, 600, 345), fill=(250, 250, 250))
        bar = watch.progress_bar(shots)
        self.assertAlmostEqual((bar["start"] - bar["x0"]) / bar["speed"], 48.0, delta=1.0)

    def test_a_last_picture_past_the_videos_end_is_left_out(self):
        from PIL import Image
        shots = self.shots(self.LONG, start=48.0)
        shots[-1] = (shots[-1][0], Image.new("RGB", (640, 360), (0, 0, 0)))
        bar = watch.progress_bar(shots)
        self.assertAlmostEqual((bar["start"] - bar["x0"]) / bar["speed"], 48.0, delta=1.0)

    def test_a_short_look_is_less_sure_and_a_longer_look_before_it_tells_the_speed(self):
        long = watch.progress_bar(self.shots(self.LONG, start=48.0))
        short = watch.progress_bar(self.shots(self.SHORT, start=140.0))
        self.assertGreater(short["within"], 3 * long["within"])
        known = {k: long[k] for k in ("x0", "y", "speed", "unsure")}
        kept = watch.progress_bar(self.shots(self.SHORT, start=140.0), known=known)
        self.assertTrue(kept["kept"])
        self.assertEqual((kept["speed"], kept["unsure"]), (long["speed"], long["unsure"]))
        self.assertLess(kept["within"], short["within"] / 2)
        self.assertAlmostEqual((kept["start"] - kept["x0"]) / kept["speed"], 140.0, delta=1.5)
        # another bar is measured by itself: another place, a speed that does not fit, a speed known less well
        for other in (dict(known, x0=90), dict(known, y=300), dict(known, speed=3.5), dict(known, unsure=0.9)):
            self.assertFalse(watch.progress_bar(self.shots(self.SHORT, start=140.0), known=other)["kept"], other)
        self.assertFalse(watch.progress_bar(self.shots(self.SHORT, start=70.0, speed=4.0), known=known)["kept"])

    def test_a_bar_cut_off_by_the_recorded_part_is_followed_to_its_left_end(self):
        screen = player(70.0, start=48.0)                                           # filled from 40 to 276
        self.assertEqual(watch.bar_left(screen, 100, 333, (16, 165, 222)), 40)      # a recording's paler colour
        self.assertEqual(watch.bar_left(screen, 100, 335, (0, 174, 236)), 40)       # one row beside the bar
        self.assertEqual(watch.bar_left(screen, 40, 333, (0, 174, 236)), 40)        # it begins where it was cut
        self.assertIsNone(watch.bar_left(screen, 400, 333, (0, 174, 236)))          # not filled that far: the track
        self.assertIsNone(watch.bar_left(screen, 100, 300, (0, 174, 236)))          # the video's picture
        self.assertIsNone(watch.bar_left(screen, 100, 333, (236, 60, 60)))          # a bar of another colour
        self.assertIsNone(watch.bar_left(screen, 700, 333, (0, 174, 236)))


class Whole(Interrupted):
    """What the WeChat run showed on 2026-11-10: four watches of 60 s each, called half a minute apart, began 48 s
    into a video of under three minutes; the agent then said it had watched the whole video. A watch now says what
    it did not record: the time between two calls, where in the video it began, how long one call can be."""
    FIELD = frozenset(m.motion.cells_in((40, 40, 600, 330), (640, 360)))

    def see(self, start, seconds=60, **args):
        self.shots = lambda t: player(t, start=start)
        return self.watch(lambda t: self.FIELD, seconds=seconds, stop_when_still=False, **args)

    def test_the_bar_says_where_in_the_video_the_recording_began(self):
        note = self.see(48.0)
        bar = note["picture"]["player_bar"]
        self.assertEqual(bar["left_end"], [40, 333])
        self.assertAlmostEqual(bar["pixels_per_second"], 2.0, delta=0.05)
        self.assertEqual(bar["recording_seconds"][0], 0); self.assertIn(bar["recording_seconds"][1], (59, 60))
        self.assertAlmostEqual(bar["video_seconds"][0], 48, delta=1.5); self.assertAlmostEqual(bar["video_seconds"][1], 108, delta=1.5)
        self.assertGreaterEqual(bar["within_seconds"], 1)
        self.assertIn(f"begins about {bar['video_seconds'][0]} s into the video", note["next"])
        self.assertIn("player_bar.left_end", note["next"]); self.assertIn("if this player jumps", note["next"])

    def test_a_video_recorded_from_its_start_is_not_told_to_go_back(self):
        note = self.see(0.0)
        self.assertLessEqual(note["picture"]["player_bar"]["video_seconds"][0], 1)
        self.assertNotIn("was not recorded", note["next"])
        self.shots = None                   # no picture to read a bar from: nothing is said about one
        self.assertNotIn("player_bar", self.watch(lambda t: self.FIELD, seconds=60, stop_when_still=False)["picture"])

    def test_the_time_between_two_watches_is_said(self):
        first = self.see(48.0)
        self.assertNotIn("unwatched_before", first["recording"])
        m.WATCHED["sbx_t"]["ended"] -= 37           # the agent read the first watch for 37 s
        second = self.see(48.0 + 60 + 37)
        gap = second["recording"]["unwatched_before"]
        self.assertIn(gap["seconds"], (37, 38)); self.assertEqual(gap["since_recording"], first["recording"]["id"])
        self.assertAlmostEqual(gap["video_seconds"][0], 108, delta=1.5); self.assertAlmostEqual(gap["video_seconds"][1], 145, delta=1.5)
        self.assertIn("in neither recording", gap["note"])
        m.WATCHED["sbx_t"]["ended"] -= 37
        third = self.see(10.0)                      # the bars do not fit together (the page was reloaded): only the time
        self.assertIn(third["recording"]["unwatched_before"]["seconds"], (37, 38))
        self.assertNotIn("video_seconds", third["recording"]["unwatched_before"])

    def test_only_time_in_which_it_played_is_missed(self):
        self.see(48.0)
        self.assertNotIn("unwatched_before", self.see(108.0)["recording"])          # called again at once
        self.watch(lambda t: self.FIELD if t < 7 else set(), seconds=60)             # the video ended
        self.assertIs(m.WATCHED["sbx_t"]["playing"], False)
        m.WATCHED["sbx_t"]["ended"] -= 37
        self.assertNotIn("unwatched_before", self.see(0.0)["recording"])
        m.WATCHED["sbx_gone"] = dict(m.WATCHED["sbx_t"])                             # a sandbox that was closed since
        self.see(60.0)
        self.assertEqual(list(m.WATCHED), ["sbx_t"])

    def test_the_limit_says_how_long_one_call_can_be(self):
        with mock.patch.dict(os.environ, {"OPENCODE_VISUAL_SANDBOX_WATCH_SECONDS": "240"}):
            note = self.watch(lambda t: self.FIELD, seconds=20, stop_when_still=False)
            self.assertEqual(note["recording"]["longest_per_call"], 240)
            self.assertIn("is in no recording", note["next"]); self.assertIn("records up to 240 s", note["next"])
            cut = self.watch(lambda t: self.FIELD, seconds=900, stop_when_still=False)
            self.assertEqual([cut["recording"][k] for k in ("seconds_requested", "longest_per_call", "seconds")], [900, 240, 240])
            ended = self.watch(lambda t: self.FIELD if t < 7 else set(), seconds=60)
            self.assertNotIn("longest_per_call", ended["recording"])

    def test_which_seconds_the_bar_is_read_in(self):
        def title(at, **more):
            return {"at_seconds": at, "title": "two", "was": "one", **more}
        self.assertEqual(m.watch_span(60, 59.5, None, []), (0.0, 59.5, True))
        self.assertEqual(m.watch_span(60, 59.5, None, [title(2.0)]), (2.5, 59.5, True))             # the click opened it
        self.assertEqual(m.watch_span(60, 59.5, None, [title(20.0)]), (0.0, 17.5, False))           # the next video
        self.assertEqual(m.watch_span(60, 59.5, None, [title(2.0), title(40.0)]), (2.5, 37.5, False))
        self.assertEqual(m.watch_span(60, 59.5, None, [title(6.0), title(12.0)]), (12.5, 59.5, True))
        self.assertEqual(m.watch_span(60, 59.5, None, [title(171.5, after_the_recording=True)]), (0.0, 59.5, True))
        self.assertEqual(m.watch_span(30, 29.5, 28.0, [{"at_seconds": 4.0, "opened": "Sign in"}]), (0.0, 27.5, True))
        self.assertEqual(m.watch_span(60, 20.0, None, []), (0.0, 20.0, True))                       # it stood still after 20 s
        self.assertIsNone(m.watch_span(9, 8.5, None, []))
        self.assertIsNone(m.watch_span(12, -1.0, None, []))

    def test_a_video_the_watch_saw_open_is_read_from_where_its_title_came(self):
        loading, loaded = [{"window": 1, "title": "b23.tv/x - Browser"}], [{"window": 1, "title": "Video one - Browser"}]
        self.shots = lambda t: player(t, start=48.0)
        note = self.heard([], 30, titles=[loading, loaded], screen=lambda t: self.FIELD)
        bar = note["picture"]["player_bar"]
        self.assertIn(bar["recording_seconds"][0], (2, 3))
        self.assertAlmostEqual(bar["video_seconds"][0], 50.5, delta=2)

    def test_the_bar_is_read_only_up_to_the_next_videos_title(self):
        one, two = [{"window": 1, "title": "Video one - Browser"}], [{"window": 1, "title": "Video two - Browser"}]
        self.shots = lambda t: player(t, start=130.0) if t < 13 else player(t - 13)
        note = self.heard([], 30, titles=[one] * 7 + [two], screen=lambda t: self.FIELD)
        bar = note["picture"]["player_bar"]
        self.assertEqual(bar["recording_seconds"][0], 0); self.assertIn(bar["recording_seconds"][1], (11, 12))
        self.assertLessEqual(abs(bar["video_seconds"][0] - 130), bar["within_seconds"])      # nine seconds of a slow bar
        # where the next watch begins is not known from this one
        self.assertIsNone(m.WATCHED["sbx_t"]["video"]); self.assertIsNone(m.WATCHED["sbx_t"]["bar"])

    def test_a_longer_watch_before_tells_the_bars_speed(self):
        def short(start, **more):
            self.shots = lambda t: player(t, start=start)
            return self.heard([], 16, screen=lambda t: self.FIELD, **more)["picture"]["player_bar"]
        alone = short(145.0)
        self.assertNotIn("a longer recording", alone["note"])
        m.WATCHED.clear()
        self.shots = lambda t: player(t, start=48.0)
        self.heard([], 60, screen=lambda t: self.FIELD)
        m.WATCHED["sbx_t"]["ended"] -= 37
        after = short(145.0)
        self.assertIn("a longer recording of the same bar", after["note"])
        self.assertLess(after["within_seconds"], alone["within_seconds"] / 2)
        self.assertAlmostEqual(after["video_seconds"][0], 145, delta=1.5)
        # another title is another video: its bar is measured by itself
        m.WATCHED.clear()
        self.shots = lambda t: player(t, start=48.0)
        self.heard([], 60, screen=lambda t: self.FIELD)
        other = short(145.0, titles=[[{"window": 1, "title": "Video two - Browser"}]])
        self.assertNotIn("a longer recording", other["note"])

    # What the same run showed after it: the agent recorded a region that began 74 px right of the bar's left
    # end, and the bar read from the picture's edge on made the video 12 s shorter than it was.
    PART = {"x": 100, "y": 20, "width": 480, "height": 330}

    def part(self, start, seconds=60, still=None, region=None):
        region = region or self.PART
        box = (region["x"], region["y"], region["x"] + region["width"], region["y"] + region["height"])
        self.shots = lambda t: player(t, start=start).crop(box)
        self.still = still
        return self.heard([], seconds, screen=lambda t: self.FIELD, region=region)

    def test_a_region_that_cuts_the_bars_left_end_off_is_followed_on_the_whole_screen(self):
        note = self.part(48.0, still=lambda: player(70.0, start=48.0))
        bar = note["picture"]["player_bar"]
        self.assertEqual(bar["left_end"], [40, 333]); self.assertEqual(bar["left_of_region_pixels"], 60)
        self.assertAlmostEqual(bar["video_seconds"][0], 48, delta=1.5); self.assertAlmostEqual(bar["video_seconds"][1], 108, delta=1.5)
        self.assertIn("60 px left of the recorded region", bar["note"]); self.assertIn("normal playback speed", bar["note"])
        self.assertIn(f"begins about {bar['video_seconds'][0]} s into the video", note["next"])
        # a later, short watch of the same region knows the bar again and keeps the longer watch's speed
        m.WATCHED["sbx_t"]["ended"] -= 37
        after = self.part(145.0, seconds=16, still=lambda: player(170.0, start=48.0))
        self.assertIn("a longer recording of the same bar", after["picture"]["player_bar"]["note"])
        self.assertAlmostEqual(after["picture"]["player_bar"]["video_seconds"][0], 145, delta=1.5)
        self.assertAlmostEqual(after["recording"]["unwatched_before"]["video_seconds"][1], 145, delta=1.5)

    def test_a_cut_bar_the_screen_no_longer_shows_tells_only_its_speed(self):
        # no screen to look at, a bar that has not filled up to the region now, a screen without the bar
        for still in (None, lambda: player(3.0), lambda: player(70.0, start=48.0, y=300)):
            m.WATCHED.clear()
            note = self.part(48.0, still=still)
            bar = note["picture"]["player_bar"]
            self.assertIs(bar["cut_by_region"], True)
            self.assertAlmostEqual(bar["pixels_per_second"], 2.0, delta=0.05)
            self.assertNotIn("video_seconds", bar); self.assertNotIn("left_end", bar); self.assertNotIn("within_seconds", bar)
            self.assertIn("holds the whole player", bar["note"])
            self.assertNotIn("was not recorded", note["next"])
            self.assertIsNone(m.WATCHED["sbx_t"]["video"]); self.assertIsNone(m.WATCHED["sbx_t"]["bar"])
            m.WATCHED["sbx_t"]["ended"] -= 37
            gap = self.part(145.0, still=still)["recording"]["unwatched_before"]
            self.assertIn(gap["seconds"], (37, 38)); self.assertNotIn("video_seconds", gap)

    def test_a_region_that_holds_the_bars_left_end_needs_no_look_at_the_screen(self):
        whole = self.part(48.0, region={"x": 20, "y": 20, "width": 600, "height": 330})["picture"]["player_bar"]
        self.assertEqual(whole["left_end"], [40, 333]); self.assertNotIn("left_of_region_pixels", whole)
        self.assertAlmostEqual(whole["video_seconds"][0], 48, delta=1.5)
        m.WATCHED.clear()                   # a region that begins exactly where the bar does: nothing is cut off
        edge = self.part(48.0, still=lambda: player(70.0, start=48.0), region={"x": 40, "y": 20, "width": 560, "height": 330})
        self.assertEqual(edge["picture"]["player_bar"]["left_end"], [40, 333])
        self.assertNotIn("left_of_region_pixels", edge["picture"]["player_bar"])
        self.assertAlmostEqual(edge["picture"]["player_bar"]["video_seconds"][0], 48, delta=1.5)


class Words(unittest.TestCase):
    """Whisper's last window is padded to thirty seconds; what it writes over silence or past the end is not speech."""

    def listen(self, segments, silences, seconds):
        import json

        def run_local(argv, *a, **k):
            if argv[0] == watch.WHISPER_CLI:
                base = argv[argv.index("-of") + 1]
                with open(base + ".json", "w") as f:
                    json.dump({"result": {"language": "zh"}, "transcription": [
                        {"text": text, "offsets": {"from": int(a_ * 1000), "to": int(b_ * 1000)}} for a_, b_, text in segments]}, f)
            return ""
        with mock.patch.object(watch, "run_local", run_local), mock.patch.object(watch, "duration", lambda p: seconds), \
                mock.patch.object(watch, "sound_levels", lambda wav, cancel=None: {"mean_db": -16.0, "max_db": 0.0, "silences": silences}), \
                mock.patch.object(watch, "verified_model", lambda spec: ("/x/model.bin", None)), \
                mock.patch.object(watch.os, "access", lambda p, mode: True), mock.patch.object(watch, "mem_available_mib", lambda: 8000):
            return watch.listen("/x/sound.wav", tempfile.mkdtemp())["transcript"]

    def test_a_segment_past_the_end_is_cut_to_it_and_dropped_when_only_silence_is_left(self):
        script = self.listen([(118.0, 120.0, "第四集"), (148.0, 178.0, "by bwd6")], [[113.42, 116.99], [148.12, 150.0]], 150.0)
        self.assertEqual(script["segments"], [[118.0, 120.0, "第四集"]])
        self.assertEqual(script["dropped_in_silence"], 1)

    def test_speech_that_runs_into_the_end_is_kept_and_ends_with_the_sound(self):
        script = self.listen([(140.0, 170.0, "最后一句")], [], 150.0)
        self.assertEqual(script["segments"], [[140.0, 150.0, "最后一句"]])
        script = self.listen([(100.0, 110.0, "一句话"), (112.0, 113.0, "嗯")], [[111.5, 114.0]], 150.0)
        self.assertEqual([s[2] for s in script["segments"]], ["一句话"])


class Calls(unittest.TestCase):
    def test_arguments_are_checked_before_anything_is_recorded(self):
        for bad in ({"frames": 1}, {"frames": 25}, {"sound": "loud"}, {"quality": "best"}, {"language": "中文"},
                    {"include_audio": True, "sound": "off"}):
            with self.assertRaises(m.ToolError, msg=bad) as error:
                m.watch_args(bad)
            self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(m.watch_args({}), (12, "transcribe", "standard", "auto"))
        self.assertEqual(m.watch_args({"language": "ZH", "sound": "levels", "frames": 6}), (6, "levels", "standard", "zh"))

    def test_a_region_is_clipped_to_the_screen(self):
        self.assertIsNone(m.watch_region({}, (1280, 800)))
        self.assertEqual(m.watch_region({"region": {"x": 1000, "y": 600, "width": 500, "height": 500}}, (1280, 800)), (1000, 600, 280, 200))
        with self.assertRaises(m.ToolError) as error:
            m.watch_region({"region": {"x": 1250, "y": 0, "width": 200, "height": 200}}, (1280, 800))
        self.assertEqual(error.exception.code, "INVALID_REGION")

    def test_one_call_is_capped_and_the_cap_is_the_operators(self):
        with mock.patch.dict(os.environ, {"OPENCODE_VISUAL_SANDBOX_WATCH_SECONDS": ""}):
            os.environ.pop("OPENCODE_VISUAL_SANDBOX_WATCH_SECONDS")
            self.assertEqual(m.watch_limit(), 60)
        with mock.patch.dict(os.environ, {"OPENCODE_VISUAL_SANDBOX_WATCH_SECONDS": "240"}):
            self.assertEqual(m.watch_limit(), 240)
        with mock.patch.dict(os.environ, {"OPENCODE_VISUAL_SANDBOX_WATCH_SECONDS": "100000"}):
            self.assertEqual(m.watch_limit(), 300)

    def test_an_unknown_recording_is_said_plainly(self):
        for rid in ("w_0123456789", "../../etc", 7):
            with self.assertRaises(m.ToolError) as error:
                m.t_watch({"recording_id": rid})
            self.assertEqual(error.exception.code, "UNKNOWN_RECORDING")

    def test_the_tool_is_listed_read_only_and_sends_no_input(self):
        self.assertIn("sandbox_watch", m.TOOLS)
        self.assertNotIn("sandbox_watch", m.INPUT_TOOLS)
        props = m.TOOLS["sandbox_watch"][2]["properties"]
        self.assertEqual(sorted(props), sorted(["sandbox_id", "seconds", "stop_when_still", "stop_on_change", "before", "region", "frames", "sound", "language",
                                                "quality", "include_audio", "recording_id", "from_seconds", "to_seconds", "max_side", "scale"]))

    def test_the_tool_says_what_one_call_holds(self):
        text, props = m.TOOLS["sandbox_watch"][1], m.TOOLS["sandbox_watch"][2]["properties"]
        for words in ("is in no recording", "recording.unwatched_before", "picture.player_bar"):
            self.assertIn(words, text)
        self.assertIn(f"at most {m.watch_limit()} on this server", props["seconds"]["description"])

    def test_whisper_models_are_the_pinned_ones_or_none(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(watch, "WHISPER_DIR", d):
            spec = watch.TRANSCRIBERS["standard"]
            self.assertIn("not installed", watch.verified_model(spec)[1])
            Path(d, spec["file"]).write_bytes(b"another file under the same name")
            self.assertIn("pinned sha256", watch.verified_model(spec)[1])


if __name__ == "__main__":
    unittest.main()
