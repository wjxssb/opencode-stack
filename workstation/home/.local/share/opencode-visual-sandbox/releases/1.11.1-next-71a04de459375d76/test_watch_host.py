"""Watching a real screen with real sound (run under unshare --user --pid): Xvfb host, Xephyr sandbox, a Chromium
page whose video (moving picture, spoken English from ffmpeg's flite voice) starts on a click. The sound goes to
the private, hardware-free audio graph only; the test is skipped where that graph is not running.
OPENCODE_TEST_KEEP=<dir> keeps the sheets and screenshots the calls returned."""
import base64, importlib.util, io, json, os, subprocess, tempfile, time, unittest
from pathlib import Path

CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
AUDIO = os.environ.get("OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME") or f"/run/user/{os.getuid()}/opencode-browser-audio"
SPOKEN = "The quick brown fox jumps over the lazy dog. This video is a test of watching the private screen."
VIDEO = (200, 120, 640, 360)          # in the page; where that is on the screen is read from a screenshot
KEEP = os.environ.get("OPENCODE_TEST_KEEP")


def note(result):
    return json.loads(next(part["text"] for part in result if part.get("type") == "text"))


def keep(name, result):
    if KEEP:
        for i, part in enumerate(p for p in result if p.get("type") == "image"):
            Path(KEEP, f"{name}-{i}.{part['mimeType'].split('/')[1]}").write_bytes(base64.b64decode(part["data"]))


def page_origin(result):
    """Where the page starts on the screen (below the window's title bar and the browser's notices), read from a
    full screenshot result: the video's first picture is the only thing on the page with red in it, and the page
    around it is one flat colour, so the picture's corner is where that colour ends."""
    from PIL import Image
    part = next(p for p in result if p.get("type") == "image")
    view = note(result)["image"]
    image = Image.open(io.BytesIO(base64.b64decode(part["data"]))).convert("RGB")
    red = lambda x, y: (lambda r, g, b: r > 200 and g < 40 and b < 40)(*image.getpixel((x, y)))
    page = lambda x, y: all(abs(a - b) <= 6 for a, b in zip(image.getpixel((x, y)), (241, 245, 249)))
    x, y = next((x, y) for y in range(image.height - 1, 0, -8) for x in range(0, image.width, 8) if red(x, y))
    while y and not page(x, y - 1):
        y -= 1
    while x and not page(x - 1, y):
        x -= 1
    sx, sy = view["source_pixels_per_image_pixel"]["x"], view["source_pixels_per_image_pixel"]["y"]
    return round(x * sx) - VIDEO[0], round(y * sy) - VIDEO[1]


def streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", path],
                         capture_output=True, text=True)
    return sorted(out.stdout.split())


@unittest.skipUnless(os.path.exists(CHROME) and os.path.exists(os.path.join(AUDIO, "pulse", "native")),
                     "needs Playwright Chromium and the private audio graph")
class WatchHost(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = tempfile.mkdtemp()
        made = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
             "-f", "lavfi", "-i", f"flite=text='{SPOKEN}':voice=slt", "-filter_complex", "[1:a]apad=whole_dur=9[a]",
             "-map", "0:v", "-map", "[a]", "-t", "9", "-c:v", "libvpx", "-b:v", "600k", "-c:a", "libopus",
             os.path.join(cls.site, "clip.webm")], capture_output=True, text=True)
        assert made.returncode == 0, made.stderr
        x, y, w, h = VIDEO
        Path(cls.site, "index.html").write_text(
            "<title>watch</title><body style='margin:0;background:#f1f5f9'>"
            f"<video src='clip.webm' style='position:absolute;left:{x}px;top:{y}px;width:{w}px;height:{h}px;background:#000' "
            "onclick='this.play()'></video>"
            "<button style='position:absolute;left:900px;top:380px;width:200px;height:80px;font-size:28px' "
            "onclick=\"this.textContent=this.textContent=='press'?'done':'press'\">press</button>")
        cls.host_proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", "2560x1440x24", "-nolisten", "tcp"],
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        os.environ.update(OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=":" + cls.host_proc.stdout.readline().strip(),
                          OPENCODE_VISUAL_SANDBOX_PRIVATE_ONLY="1", OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME=AUDIO,
                          OPENCODE_VISUAL_SANDBOX_WATCH_DIR=tempfile.mkdtemp(), OPENCODE_VISUAL_SANDBOX_NO_SCOPE="1",
                          XDG_RUNTIME_DIR=tempfile.mkdtemp(), OPENCODE_SCREEN_JOURNAL=tempfile.mkdtemp())
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        spec = importlib.util.spec_from_file_location("sandbox_watch_host", Path(__file__).with_name("server.py"))
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)
        cls.m.t_open({"gui": True, "title": "watch", "startup_seconds": 6, "width": 1280, "height": 800, "command": [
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

    def test_1_a_video_that_is_not_playing_is_said_so_in_seconds(self):
        started = time.time()
        result = self.call("sandbox_watch", seconds=30, sound="levels")
        seen = note(result)
        self.assertEqual(seen["recording"]["stopped"], "nothing_playing")
        self.assertLess(time.time() - started, 20)
        self.assertIs(seen["sound"]["heard"], False)                       # the browser's stream is open and silent
        self.assertIn("play control", seen["next"])
        self.assertIn("view_id", note(result[-2:])["image"])              # the screen now, to act on

    def test_2_a_click_that_starts_a_video_is_watched_from_its_first_frame_with_its_sound(self):
        first = self.call("sandbox_screenshot")
        keep("before", first)
        left, top = type(self).origin = page_origin(first)
        x, y, w, h = left + VIDEO[0], top + VIDEO[1], VIDEO[2], VIDEO[3]
        bx, by = left + 1000, top + 420                                     # the page's button
        started = time.time()
        result = self.call("sandbox_click", view_id=note(first)["image"]["view_id"], x=x + w // 2, y=y + h // 2,
                           intent="start the video", watch={"seconds": 40, "language": "en"})
        took = time.time() - started
        keep("watched", result)
        clicked = note(result)
        seen = clicked["watch"]
        print("\nwatched:", json.dumps({k: seen[k] for k in ("recording", "picture", "sound", "next")}, ensure_ascii=False)[:3000],
              f"\ncall took {took:.1f} s")
        # the click's own result: sent, its step, the screen afterwards as the last image
        self.assertIs(clicked["action_receipt"]["input_dispatched"], True)
        self.assertEqual(clicked["clicked"]["count"], 1)
        self.assertIn("history", clicked["step"])
        self.assertEqual([p.get("mimeType") for p in result[1:]], ["image/jpeg", "image/png"])
        rec = seen["recording"]
        self.assertEqual(rec["stopped"], "still")                           # it ended by itself, not at the limit
        self.assertTrue(10 <= rec["seconds"] <= 16, rec)                    # a 9 s video, then 3 s of nothing
        self.assertEqual(streams(rec["file"]), ["audio", "video"])          # one file with picture and sound
        # where the picture moved: the video's own rectangle, and the sheet shows that area
        video = next(r for r in seen["picture"]["moving"] if r["kind"] == "video")
        self.assertTrue(abs(video["x"] - x) <= 16 and abs(video["y"] - y) <= 16 and abs(video["width"] - w) <= 32
                        and abs(video["height"] - h) <= 32, (video, (x, y, w, h)))
        self.assertEqual(seen["picture"]["shows"]["why"], "the area that kept changing: the video")
        self.assertTrue(os.path.getsize(seen["picture"]["sheet"]) > 20000)
        # the sound of this screen's own program, heard from its first words and written down
        sound = seen["sound"]
        self.assertIs(sound["recorded"], True)
        self.assertTrue(any(s["played"] for s in sound["streams"]), sound["streams"])
        self.assertGreater(sound["levels"]["max_db"], -30)
        # the words: written down where a transcriber is installed; where none is (a bench jail without whisper), `said`
        # is None with the reason, and this test says so by skipping once the rest of it has passed (2026-12-11, B)
        unheard = None
        if sound["said"] is None and sound.get("transcript", {}).get("error") == "TRANSCRIBER_MISSING":
            self.assertIn("not transcribed", sound["said_unknown"])
            unheard = sound["said_unknown"]
        else:
            said = " ".join(sound["said"]).lower()
            self.assertTrue(sum(word in said for word in ("quick", "brown", "fox", "jumps")) >= 3, said)   # the first sentence
            self.assertTrue(sum(word in said for word in ("lazy", "dog", "video", "test", "screen")) >= 3, said)
        self.assertIn("ended or is paused", seen["next"])
        # the last image is the screen now: its view is good for the next input
        pressed = self.call("sandbox_click", view_id=clicked["image"]["view_id"], x=bx, y=by, intent="press")
        keep("pressed", pressed)
        self.assertIs(note(pressed)["action_receipt"]["input_dispatched"], True)
        self.assertGreater(note(pressed)["step"]["changed_share"], 0)       # the button's text changed
        self.assertNotIn("watch", note(pressed))
        type(self).recording = rec["id"]
        if unheard:
            self.skipTest("picture, sound and recording checked; the words not: " + unheard)

    def test_3_a_kept_recording_is_looked_at_again_without_replaying(self):
        rid = getattr(self, "recording", None)
        if rid is None:
            self.skipTest("no recording from the watch test")
        again = self.m.t_watch({"recording_id": rid, "from_seconds": 2, "to_seconds": 5, "frames": 4, "language": "en",
                                "include_audio": True})
        seen = note(again)
        self.assertEqual(seen["status"], "WATCHED_AGAIN")
        self.assertTrue(all(2 <= t <= 5 for t in seen["picture"]["times"]) and len(seen["picture"]["times"]) == 4)
        audio = next(p for p in again if p.get("type") == "audio")
        self.assertEqual(audio["mimeType"], "audio/wav")
        self.assertEqual(seen["sound"]["native_audio"]["status"], "ATTACHED")
        self.assertTrue(80000 < seen["sound"]["native_audio"]["bytes"] < 110000)     # 3 s of 16 kHz mono

    def test_4_a_watched_click_on_a_control_that_changed_is_not_sent_and_leaves_no_recording(self):
        """The button's text changes behind the agent's back (a real click from outside the server): the click with
        watch is refused before anything is sent, as a click without watch is, and no recording is left."""
        shot = self.call("sandbox_screenshot")
        bx, by = self.origin[0] + 1000, self.origin[1] + 420
        subprocess.run(["xdotool", "mousemove", str(bx), str(by), "click", "1"], env=self.box.env, check=True)
        time.sleep(0.6)
        kept, steps = set(os.listdir(self.m.WATCH_DIR)), getattr(self.box, "steps", 0)
        with self.assertRaises(self.m.ToolError) as refused:
            self.call("sandbox_click", view_id=note(shot)["image"]["view_id"], x=bx, y=by, watch=True)
        self.assertEqual(refused.exception.code, "STALE_VIEW")
        self.assertEqual(getattr(self.box, "steps", 0), steps)                             # nothing was sent: the soft answer applies
        self.assertEqual(set(os.listdir(self.m.WATCH_DIR)), kept)
        answer = self.m.soft_answer(self.box, "sandbox_click", {"x": bx, "y": by}, refused.exception, steps)
        self.assertEqual((answer["isError"], note(answer["content"])["status"]), (False, "NOT_SENT_SCREEN_CHANGED"))

    def test_5_a_watched_click_that_starts_nothing_comes_back_at_its_limit(self):
        shot = self.call("sandbox_screenshot")
        started = time.time()
        result = self.call("sandbox_click", view_id=note(shot)["image"]["view_id"], x=self.origin[0] + 1000,
                           y=self.origin[1] + 420, watch={"seconds": 4, "sound": "levels"})
        seen = note(result)
        self.assertIs(seen["action_receipt"]["input_dispatched"], True)
        self.assertEqual(seen["watch"]["recording"]["stopped"], "limit")
        self.assertIs(seen["watch"]["recording"]["playing_at_the_end"], False)   # a still page is not "still playing"
        self.assertNotIn("still playing", seen["watch"]["next"])
        self.assertLess(time.time() - started, 15)
        self.assertNotIn("said", seen["watch"]["sound"])

    def test_6_bad_watch_arguments_send_nothing(self):
        shot, steps = self.call("sandbox_screenshot"), getattr(self.box, "steps", 0)
        for bad in ({"seconds": 1}, {"frames": 99}, {"recording_id": "w_1"}, "yes"):
            with self.assertRaises(self.m.ToolError, msg=bad) as error:
                self.call("sandbox_click", view_id=note(shot)["image"]["view_id"], x=self.origin[0] + 1000,
                          y=self.origin[1] + 420, watch=bad)
            self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(getattr(self.box, "steps", 0), steps)


if __name__ == "__main__":
    unittest.main()
