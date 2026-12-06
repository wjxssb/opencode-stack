"""What plays before anyone has seen it play, on a real screen (run under unshare --user --pid): Xvfb host, Xephyr
sandbox, a Chromium page whose sound starts by itself, whose video starts some seconds after a click, and a button
whose text changes. A sound that starts by itself starts the screen's look-back recorder; a video that began after
an earlier click is watched from where it began, however long the agent took; a watched click that was not sent
keeps a recording only when something played. The sound goes to the private, hardware-free audio graph only; the
test is skipped where that graph is not running. OPENCODE_TEST_KEEP=<dir> keeps the sheets and screenshots."""
import importlib.util, json, os, subprocess, tempfile, time, unittest
from pathlib import Path

from test_watch_host import AUDIO, CHROME, VIDEO, keep, note, page_origin

SOUND_AFTER = 16            # seconds after the page loaded
VIDEO_AFTER = 6             # seconds after the click on "play later"
PAGE = """<title>ring</title><body style='margin:0;background:#f1f5f9'>
<video src='clip.webm' loop muted style='position:absolute;left:%dpx;top:%dpx;width:%dpx;height:%dpx;background:#000'></video>
<audio id=tone src='tone.ogg' loop></audio>
<button style='position:absolute;left:900px;top:180px;width:260px;height:70px;font-size:22px'
 onclick="setTimeout(()=>document.querySelector('video').play(),%d);this.textContent='plays soon'">play later</button>
<button style='position:absolute;left:900px;top:300px;width:260px;height:70px;font-size:22px'
 onclick="document.querySelector('video').pause();tone.pause()">stop</button>
<button style='position:absolute;left:900px;top:420px;width:260px;height:70px;font-size:22px'
 onclick="this.textContent=this.textContent=='flip'?'flop':'flip'">flip</button>
<button style='position:absolute;left:900px;top:540px;width:260px;height:70px;font-size:22px'
 onclick="tone.play()">sound</button>
<script>setTimeout(()=>tone.play(),%d)</script>"""
LATER, STOP, FLIP, SOUND = (1030, 215), (1030, 335), (1030, 455), (1030, 575)       # the buttons' middles, in the page


@unittest.skipUnless(os.path.exists(CHROME) and os.path.exists(os.path.join(AUDIO, "pulse", "native")),
                     "needs Playwright Chromium and the private audio graph")
class RingHost(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = tempfile.mkdtemp()
        for made in (
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                            "-t", "9", "-c:v", "libvpx", "-b:v", "1M", "-an", os.path.join(cls.site, "clip.webm")],
                           capture_output=True, text=True),
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                            "-c:a", "libvorbis", os.path.join(cls.site, "tone.ogg")], capture_output=True, text=True)):
            assert made.returncode == 0, made.stderr
        Path(cls.site, "index.html").write_text(PAGE % (*VIDEO, VIDEO_AFTER * 1000, SOUND_AFTER * 1000))
        cls.host_proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", "2560x1440x24", "-nolisten", "tcp"],
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        os.environ.update(OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=":" + cls.host_proc.stdout.readline().strip(),
                          OPENCODE_VISUAL_SANDBOX_PRIVATE_ONLY="1", OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME=AUDIO,
                          OPENCODE_VISUAL_SANDBOX_WATCH_DIR=tempfile.mkdtemp(), OPENCODE_VISUAL_SANDBOX_NO_SCOPE="1",
                          XDG_RUNTIME_DIR=tempfile.mkdtemp(), OPENCODE_SCREEN_JOURNAL=tempfile.mkdtemp())
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        spec = importlib.util.spec_from_file_location("sandbox_ring_host", Path(__file__).with_name("server.py"))
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)
        cls.loaded = time.time()
        cls.m.t_open({"gui": True, "title": "ring", "startup_seconds": 6, "width": 1280, "height": 800, "command": [
            CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run", "--disable-gpu",
            "--window-size=1280,800", "--window-position=0,0", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--autoplay-policy=no-user-gesture-required",
            "--app=file://" + os.path.join(cls.site, "index.html")]})
        cls.box = next(iter(cls.m.SANDBOXES.values()))

    @classmethod
    def tearDownClass(cls):
        for box in list(cls.m.SANDBOXES.values()):
            box.close()
        cls.host_proc.terminate()

    def call(self, name, **args):
        with self.box.operation_lock:
            return self.m.run_tool(name, dict(args, sandbox_id=self.box.id), self.box)

    def at(self, spot):
        return {"x": self.origin[0] + spot[0], "y": self.origin[1] + spot[1]}

    def shot(self):
        result = self.call("sandbox_screenshot")
        return result, note(result)["image"]["view_id"]

    def click(self, spot, intent):
        self.call("sandbox_click", view_id=self.shot()[1], intent=intent, **self.at(spot))

    def test_1_a_sound_that_starts_by_itself_starts_the_recorder(self):
        box, m = self.box, self.m
        first, _ = self.shot()
        type(self).origin = page_origin(first)
        self.assertLess(time.time() - self.loaded, SOUND_AFTER - 2)         # the page is still silent
        self.assertIsNone(m.live_roll(box))                                 # nothing has played, nothing was sent: nothing is recorded
        self.assertFalse(getattr(box, "maybe_until", 0.0))
        deadline = time.time() + SOUND_AFTER + 20
        while time.time() < deadline and m.live_roll(box) is None:
            time.sleep(1)
            self.shot()                                                     # looks at the screen, as an agent's steps do
        roll = m.live_roll(box)
        self.assertIsNotNone(roll, "the look-back recorder did not start")
        self.assertGreater(time.time() - self.loaded, SOUND_AFTER - 1)      # not before the sound
        self.assertTrue(getattr(box, "trial", None), "no stream of this screen was heard")
        deadline = time.time() + 10
        while time.time() < deadline and roll.sound.heard is None:
            time.sleep(0.5)
        self.assertIsNotNone(roll.sound.heard, "the recorder did not hear the sound")
        self.shot()
        self.assertIs(box.media_seen, True)                                 # known to play from now on: no guess needed
        seen = note(self.call("sandbox_watch", seconds=4, stop_when_still=False, sound="levels"))
        self.assertEqual((seen["status"], seen["recording"]["stopped"]), ("WATCHED", "limit"))
        self.assertIs(seen["sound"]["heard"], True)

    def test_2_a_video_that_began_after_an_earlier_click_is_watched_from_where_it_began(self):
        m = self.m
        before = time.monotonic()
        self.click(STOP, "stop the sound")
        time.sleep(3)
        view = self.shot()[1]
        clicked, mark = time.time(), time.monotonic()
        self.call("sandbox_click", view_id=view, intent="play the video", **self.at(LATER))
        took = time.monotonic() - mark                                      # the click went out somewhere in the call
        while time.time() - clicked < VIDEO_AFTER + 13:                     # the model takes its time; its looks show the video
            time.sleep(3)
            self.shot()
        roll = m.live_roll(self.box)
        woke = roll.woke(roll.at(before), roll.at(time.monotonic())) - roll.at(mark)   # searched from the input before it
        self.assertTrue(VIDEO_AFTER - 2.5 <= woke <= VIDEO_AFTER + took + 0.5, (woke, took))  # the ring's own pictures say where it began
        self.assertIs(roll.plays(5), True)
        started = time.time()
        result = self.call("sandbox_watch", seconds=4, stop_when_still=False, sound="levels")
        keep("later", result)
        seen = note(result)
        rec = seen["recording"]
        began = started - clicked - VIDEO_AFTER                             # the video began at most so long before the call
        print("\nlater:", json.dumps(rec, ensure_ascii=False)[:900], f"\nthe video began {began:.1f} s before the call")
        self.assertEqual((seen["status"], rec["stopped"]), ("WATCHED", "limit"))
        self.assertTrue(began - took - 1 <= rec["began_before_call"] <= began + 3.5, (rec, began, took))
        self.assertGreater(rec["began_before_call"], 8)                     # not at the previous call, three seconds ago
        self.assertIn("began to move", rec["began_before_call_note"])
        self.assertTrue(seen["picture"]["times"][-1] > began - took, seen["picture"]["times"])
        type(self).first = rec

    def test_3_what_a_watch_has_recorded_is_not_recorded_again(self):
        self.shot()
        time.sleep(4)
        rec = note(self.call("sandbox_watch", seconds=4, stop_when_still=False, sound="levels"))["recording"]
        self.assertTrue(3.5 <= rec["began_before_call"] <= 8, rec)          # back to the screenshot
        self.assertIn("at your previous call", rec["began_before_call_note"])

    def test_4_the_recorder_knows_when_the_screen_stops_playing(self):
        roll = self.m.live_roll(self.box)
        self.assertIs(roll.plays(5), True)
        self.click(STOP, "stop the video")
        time.sleep(9)
        self.assertIs(roll.plays(5), False)
        now = int(roll.at(time.monotonic()))
        moved = roll.changes(now - 6, now)
        self.assertTrue(moved and all(v < roll.MOVES for v in moved.values()), moved)
        self.assertIs(roll.played(roll.at(time.monotonic()) - 7, roll.at(time.monotonic())), False)

    def refuse(self, **watch):
        """A click with watch on the button whose text changed behind the agent's back (a real click from outside the
        server): (the answer in place of the refusal, how long it took, the recordings it left)."""
        m, box = self.m, self.box
        _, view = self.shot()
        spot = self.at(FLIP)
        subprocess.run(["xdotool", "mousemove", str(spot["x"]), str(spot["y"]), "click", "1"], env=box.env, check=True)
        time.sleep(0.6)
        kept, steps = set(os.listdir(m.WATCH_DIR)), getattr(box, "steps", 0)
        args = dict(spot, view_id=view, intent="start the video", **watch)
        with self.assertRaises(m.ToolError) as refused:
            self.call("sandbox_click", **args)
        self.assertEqual(refused.exception.code, "STALE_VIEW")
        self.assertEqual(getattr(box, "steps", 0), steps)                   # nothing was sent: the soft answer applies
        started = time.time()
        answer = m.soft_answer(box, "sandbox_click", args, refused.exception, steps)
        return answer, time.time() - started, set(os.listdir(m.WATCH_DIR)) - kept

    def test_5_a_watched_click_that_was_not_sent_keeps_nothing_while_nothing_plays(self):
        answer, took, left = self.refuse(watch=True)
        seen = note(answer["content"])
        self.assertEqual((answer["isError"], seen["status"]), (False, "NOT_SENT_SCREEN_CHANGED"))
        self.assertNotIn("watch", seen)
        self.assertEqual(left, set())
        self.assertTrue(seen["fresh_view_id"])
        self.assertEqual(seen["next"], self.m.SOFT_NEXT["STALE_VIEW"])
        self.assertTrue(3 <= took <= 14, took)                              # four seconds of looking, then the plain answer

    def test_6_and_is_watched_all_the_same_when_something_plays(self):
        self.click(LATER, "play the video")
        time.sleep(VIDEO_AFTER + 6)
        answer, took, left = self.refuse(watch={"seconds": 5, "stop_when_still": False, "sound": "levels"})
        keep("unsent", answer["content"])
        seen = note(answer["content"])
        print("\nunsent:", json.dumps({k: seen[k] for k in ("status", "next", "fresh_view_id")}, ensure_ascii=False)[:700],
              "\n", json.dumps(seen["watch"]["recording"], ensure_ascii=False)[:700], f"\nanswer took {took:.1f} s")
        self.assertEqual((answer["isError"], seen["status"], seen["performed"]), (False, "NOT_SENT_SCREEN_CHANGED", False))
        rec = seen["watch"]["recording"]
        self.assertEqual((seen["watch"]["status"], rec["stopped"]), ("WATCHED", "limit"))
        self.assertEqual(left, {rec["id"]})
        self.assertTrue(rec["began_before_call"] >= 5 and rec["seconds"] >= 9.5, rec)       # from where the video began
        self.assertEqual(seen["next"], self.m.WATCHED_UNSENT)
        self.assertEqual(seen["fresh_view_id"], self.box.returned_view)
        self.assertTrue(sum(p.get("type") == "image" for p in answer["content"]) >= 2)      # the sheet and the screen now
        # the id it names is the screen now: the click can be sent with it
        result = self.call("sandbox_click", view_id=seen["fresh_view_id"], intent="flip", **self.at(FLIP))
        self.assertIs(note(result)["action_receipt"]["input_dispatched"], True)

    def test_6b_a_sound_that_went_on_after_a_pause_is_heard_where_it_went_on(self):
        """A paused stream gives its capture nothing, so the capture's file is shorter than the time it was open:
        the sound of a later watch is cut by when the samples were written."""
        self.click(SOUND, "play the sound")
        time.sleep(5)
        self.click(STOP, "stop it")
        time.sleep(7)                                                       # the stream stands still
        self.click(SOUND, "play the sound again")
        sent = time.time()                                                  # it sounds by now
        time.sleep(4)
        started = time.time()
        seen = note(self.call("sandbox_watch", seconds=5, stop_when_still=False, sound="levels"))
        rec, sound = seen["recording"], seen["sound"]
        print("\npaused:", json.dumps(sound, ensure_ascii=False)[:700], rec.get("began_before_call"), f"{started - sent:.1f}")
        self.assertEqual(rec["stopped"], "limit")
        self.assertIs(sound["heard"], True)
        on = max(0.0, rec.get("began_before_call", 0.0) - (started - sent))  # in the recording's seconds
        self.assertTrue(rec["seconds"] - on >= 8, (rec, on))                # four seconds before the call and the five asked for
        late = [gap for gap in sound["levels"].get("silences", []) if gap[1] > on + 1.0]
        self.assertEqual(late, [], (sound["levels"], on))                   # from there on it sounds to the end

    def test_7_closing_the_sandbox_ends_its_recorder(self):
        roll = self.m.live_roll(self.box)
        self.assertIsNotNone(roll)
        self.box.close()
        self.assertFalse(roll.alive()); self.assertFalse(os.path.exists(roll.dir))


if __name__ == "__main__":
    unittest.main()
