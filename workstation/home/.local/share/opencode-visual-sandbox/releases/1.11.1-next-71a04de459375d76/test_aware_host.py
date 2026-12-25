"""A real screen that is not watched blindly (run under unshare --user --pid): Xvfb host, Xephyr sandbox, a Chromium
page whose video loops with spoken sound. The screen's last minutes are kept once the video has been seen playing,
a watch begins before its own call, and it ends where the user takes the sandbox, where the page scrolls the player
away and where the window takes another title. The sound goes to the private, hardware-free audio graph only; the
test is skipped where that graph is not running. OPENCODE_TEST_KEEP=<dir> keeps the sheets and screenshots."""
import base64, importlib.util, io, json, os, subprocess, tempfile, threading, time, unittest
from pathlib import Path

from test_watch_host import AUDIO, CHROME, KEEP, SPOKEN, VIDEO, keep, note, page_origin, streams

PAGE = """<title>one</title><body style='margin:0;background:#f1f5f9;height:3000px'>
<video src='clip.webm' loop style='position:absolute;left:%dpx;top:%dpx;width:%dpx;height:%dpx;background:#000'
 onclick='this.play()'></video>
<button id=scroll style='position:absolute;left:900px;top:180px;width:260px;height:70px;font-size:22px'
 onclick="setTimeout(()=>window.scrollTo(0,520),7000);this.textContent='scrolls in 7 s'">scroll away</button>
<button id=title style='position:absolute;left:900px;top:300px;width:260px;height:70px;font-size:22px'
 onclick="setTimeout(()=>document.title='two',14000);this.textContent='next in 14 s'">next video</button>
<button id=back style='position:absolute;left:900px;top:940px;width:260px;height:70px;font-size:22px'
 onclick="window.scrollTo(0,0)">back up</button>"""


def top_right(result):
    """The colour in the top right corner of the last image of a result."""
    from PIL import Image
    part = [p for p in result if p.get("type") == "image"][-1]
    image = Image.open(io.BytesIO(base64.b64decode(part["data"]))).convert("RGB")
    return image.getpixel((image.width - 6, 4))


@unittest.skipUnless(os.path.exists(CHROME) and os.path.exists(os.path.join(AUDIO, "pulse", "native")),
                     "needs Playwright Chromium and the private audio graph")
class AwareHost(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = tempfile.mkdtemp()
        made = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
             "-f", "lavfi", "-i", f"flite=text='{SPOKEN}':voice=slt", "-filter_complex", "[1:a]apad=whole_dur=9[a]",
             "-map", "0:v", "-map", "[a]", "-t", "9", "-c:v", "libvpx", "-b:v", "1M", "-c:a", "libvorbis",
             os.path.join(cls.site, "clip.webm")], capture_output=True, text=True)
        assert made.returncode == 0, made.stderr
        Path(cls.site, "index.html").write_text(PAGE % VIDEO)
        cls.host_proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", "2560x1440x24", "-nolisten", "tcp"],
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        os.environ.update(OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=":" + cls.host_proc.stdout.readline().strip(),
                          OPENCODE_VISUAL_SANDBOX_PRIVATE_ONLY="1", OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME=AUDIO,
                          OPENCODE_VISUAL_SANDBOX_WATCH_DIR=tempfile.mkdtemp(), OPENCODE_VISUAL_SANDBOX_NO_SCOPE="1",
                          XDG_RUNTIME_DIR=tempfile.mkdtemp(), OPENCODE_SCREEN_JOURNAL=tempfile.mkdtemp())
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        spec = importlib.util.spec_from_file_location("sandbox_aware_host", Path(__file__).with_name("server.py"))
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)
        cls.m.t_open({"gui": True, "title": "aware", "startup_seconds": 6, "width": 1280, "height": 800, "command": [
            CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run", "--disable-gpu",
            "--window-size=1280,800", "--window-position=0,0", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--app=file://" + os.path.join(cls.site, "index.html")]})
        cls.box = next(iter(cls.m.SANDBOXES.values()))

    @classmethod
    def tearDownClass(cls):
        for box in list(cls.m.SANDBOXES.values()):
            box.close()
        cls.host_proc.terminate()

    def call(self, name, **args):
        with self.box.operation_lock:
            return self.m.run_tool(name, dict(args, sandbox_id=self.box.id), self.box)

    def at(self, dx, dy):
        left, top = self.origin
        return {"x": left + dx, "y": top + dy}

    def shot(self):
        result = self.call("sandbox_screenshot")
        return result, note(result)["image"]["view_id"]

    def test_1_once_a_video_plays_the_screens_last_minutes_are_kept(self):
        first, view = self.shot()
        type(self).origin = page_origin(first)
        self.assertIsNone(self.m.live_roll(self.box))                       # nothing has played: nothing is recorded
        x, y, w, h = VIDEO
        type(self).called = time.time()
        self.call("sandbox_click", view_id=view, intent="start the video", **self.at(x + w // 2, y + h // 2))
        type(self).clicked = time.time()                                    # the click went out between the two
        deadline = time.time() + 12
        while time.time() < deadline and not (self.m.live_roll(self.box) and getattr(self.box, "media_seen", False)):
            time.sleep(0.5)
            self.shot()                                                     # looks at the screen, as an agent's steps do
        roll = self.m.live_roll(self.box)
        self.assertIsNotNone(roll, "the look-back recorder did not start")  # on the click: it may have started something
        self.assertIs(self.box.media_seen, True)                            # and a screenshot has shown that it did
        self.assertTrue(os.path.isdir(roll.dir) and roll.dir.startswith(self.box.root))

    def test_2_the_first_watch_begins_where_the_video_began(self):
        self.shot()                                                         # what the agent decides on
        time.sleep(9)                                                       # the model thinks
        started = time.time()
        result = self.call("sandbox_watch", seconds=6, stop_when_still=False, language="en")
        took = time.time() - started
        keep("before", result)
        seen = note(result)
        rec = seen["recording"]
        print("\nbefore:", json.dumps({k: seen[k] for k in ("status", "recording", "next")}, ensure_ascii=False)[:1800], f"\ncall took {took:.1f} s")
        self.assertEqual((seen["status"], rec["stopped"]), ("WATCHED", "limit"))
        since = started - self.clicked                                      # the click started the video; no watch has held that
        lead = rec["began_before_call"]
        self.assertTrue(since - 4 <= lead <= started - self.called + 0.5, (rec, since))   # so: back past the screenshot, to that start
        self.assertGreater(lead, 10.5)
        self.assertIn("began to move", rec["began_before_call_note"])
        self.assertTrue(lead + 5 <= rec["seconds"] <= lead + 8.5, rec)      # those seconds and the 6 asked for
        self.assertEqual(streams(rec["file"]), ["audio", "video"])
        sound = seen["sound"]
        self.assertIs(sound["recorded"], True); self.assertIs(sound["heard"], True)
        said = " ".join(sound["said"]).lower()                              # more than 15 s of a 9 s loop: the sentence is in it whole
        self.assertTrue(sum(word in said for word in ("quick", "brown", "fox", "jumps", "lazy", "dog")) >= 4, said)
        self.assertTrue(seen["picture"]["times"][0] < 2 and seen["picture"]["times"][-1] > 12, seen["picture"]["times"])
        self.assertTrue(os.path.getsize(seen["picture"]["sheet"]) > 20000)

    def test_2b_a_later_watch_begins_at_the_previous_call_not_at_its_own(self):
        self.shot()                                                         # what the agent decides on
        time.sleep(9)                                                       # the model thinks
        seen = note(self.call("sandbox_watch", seconds=4, stop_when_still=False, sound="levels"))
        rec = seen["recording"]
        self.assertEqual((seen["status"], rec["stopped"]), ("WATCHED", "limit"))
        self.assertTrue(8.5 <= rec["began_before_call"] <= 11.5, rec)       # back to the screenshot, no further
        self.assertIn("at your previous call", rec["began_before_call_note"])
        self.assertTrue(12 <= rec["seconds"] <= 16.5, rec)
        type(self).first = rec

    def test_3_the_next_watch_joins_the_one_before(self):
        time.sleep(6)                                                       # the model reads the first
        seen = note(self.call("sandbox_watch", seconds=4, stop_when_still=False, sound="levels"))
        rec = seen["recording"]
        # from where the first recording ended (it was read for some seconds after that, then the model read it for 6);
        # how long the first was read depends on what else the host is doing: 22 s were seen beside other suites
        self.assertTrue(6 <= rec["began_before_call"] <= 45, rec)
        self.assertNotIn("unwatched_before", rec)

    def test_4_the_users_take_over_ends_the_recording_and_the_part_before_is_kept(self):
        box, m = self.box, self.m
        out = {}
        worker = threading.Thread(target=lambda: out.update(result=self.call("sandbox_watch", seconds=40, stop_when_still=False,
                                                                           sound="levels", before=0)))
        started = time.time()
        worker.start()
        time.sleep(6)
        m.write_control(box, "human", "human-bar")                          # 「我来操作」
        time.sleep(4)
        self.assertTrue(worker.is_alive())                                  # the call waits for the hand-back
        m.write_control(box, "agent", "human-bar", outcome="done")          # 「交还 Agent」
        worker.join(60)
        took = time.time() - started
        self.assertFalse(worker.is_alive())
        result = out["result"]
        keep("taken", result)
        seen = note(result)
        rec = seen["recording"]
        print("\ntaken:", json.dumps({k: seen[k] for k in ("status", "recording", "user_control", "next")}, ensure_ascii=False)[:2200], f"\ncall took {took:.1f} s")
        self.assertEqual((seen["status"], rec["stopped"]), ("WATCH_INTERRUPTED", "user_took_over"))
        self.assertTrue(4.5 <= rec["seconds"] <= 7.5, rec)                  # what played before they took it
        self.assertTrue(5 <= rec["interrupted"]["at_seconds"] <= 8, rec)
        self.assertLess(took, 25)                                           # not the 40 s asked for
        held = seen["user_control"]
        self.assertEqual(held["hold"]["by"], "user"); self.assertTrue(3 <= held["hold"]["seconds"] <= 6, held)
        # the recorder was let go at the take-over; the good part still has its sound
        self.assertIs(seen["sound"]["recorded"], True, seen["sound"]); self.assertEqual(streams(rec["file"]), ["audio", "video"])
        self.assertEqual(top_right(result), (255, 204, 0))                  # the screen now, with the notice across it
        self.assertEqual([p.get("mimeType") for p in result if p.get("type") == "image"], ["image/jpeg", "image/png"])
        self.assertEqual(held["did"]["actions"], [])                        # they pressed nothing: said, with no sheet
        self.assertIsNone(m.untold_handback(box))
        after = self.call("sandbox_screenshot")                             # the next look is clean and says nothing again
        self.assertNotIn("user_control", note(after)); self.assertNotEqual(top_right(after), (255, 204, 0))
        deadline = time.time() + 10                                         # the recorder stopped while they had it; it is back
        while time.time() < deadline and m.live_roll(box) is None:
            time.sleep(0.5)
        self.assertIsNotNone(m.live_roll(box))

    def test_5_a_page_that_scrolls_the_player_away_ends_the_recording(self):
        time.sleep(5)                                                       # the picture is known again after the hold
        _, view = self.shot()
        pressed = note(self.call("sandbox_click", view_id=view, intent="scroll away in 7 s", **self.at(1000, 215)))
        self.assertIs(pressed["action_receipt"]["input_dispatched"], True, pressed)
        # The next case starts at the top, even when this watch missed the scroll.
        try:
            started = time.time()
            result = self.call("sandbox_watch", seconds=40, stop_when_still=False, sound="levels", before=0)
            took = time.time() - started
            keep("scrolled", result)
            seen = note(result)
            rec = seen["recording"]
            print("\nscrolled:", json.dumps({k: seen[k] for k in ("status", "recording", "next")}, ensure_ascii=False)[:1800], f"\ncall took {took:.1f} s")
            self.assertEqual((seen["status"], rec["stopped"]), ("WATCH_INTERRUPTED", "picture_moved"))
            self.assertTrue(3.5 <= rec["seconds"] <= 8, rec)
            self.assertLess(took, 25)
            self.assertIn("bring the picture back into view", seen["next"])
        finally:
            _, view = self.shot()
            back = note(self.call("sandbox_click", view_id=view, intent="back up", **self.at(1000, 975 - 520)))
            self.assertIs(back["action_receipt"]["input_dispatched"], True, back)

    def test_6_a_window_that_takes_another_title_ends_the_recording(self):
        time.sleep(1)
        _, view = self.shot()
        pressed = note(self.call("sandbox_click", view_id=view, intent="next video in 14 s", **self.at(1000, 335)))
        self.assertIs(pressed["action_receipt"]["input_dispatched"], True, pressed)
        self.assertGreater(pressed["step"]["changed_share"], 0, pressed)    # the button's text changed
        started = time.time()
        result = self.call("sandbox_watch", seconds=40, stop_when_still=False, sound="levels", before=0)
        took = time.time() - started
        seen = note(result)
        rec = seen["recording"]
        print("\nretitled:", json.dumps({k: seen[k] for k in ("status", "recording", "next")}, ensure_ascii=False)[:1800], f"\ncall took {took:.1f} s",
              "\nwindows now:", self.m.window_titles(self.box))
        self.assertEqual((seen["status"], rec["stopped"]), ("WATCH_INTERRUPTED", "another_title"))
        self.assertEqual((rec["interrupted"]["was"][:3], rec["interrupted"]["title"][:3]), ("one", "two"))
        self.assertTrue(9 <= rec["seconds"] <= 14.5, rec)
        self.assertLess(took, 30)

    def test_7_closing_the_sandbox_ends_its_recorder(self):
        roll = self.m.live_roll(self.box)
        self.assertIsNotNone(roll)
        self.box.close()
        self.assertFalse(roll.alive()); self.assertFalse(os.path.exists(roll.dir))


if __name__ == "__main__":
    unittest.main()
