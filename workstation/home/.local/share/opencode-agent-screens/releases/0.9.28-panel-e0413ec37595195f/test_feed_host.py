"""The screen feed on a real X server (run under unshare --user --pid): a throwaway 800x600 screen with a window manager
and a terminal that writes what is typed into a file, the feed service on it, and a client speaking its protocol as the
OpenCode plugin does (2026-11-10: the agent screen inside the OpenCode terminal, also through SSH)."""
import io, json, os, socket, stat, subprocess, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import screen_feed  # noqa: E402
from test_recorder_host import start_xvfb  # noqa: E402


class Client:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(str(path))
        self.file = self.sock.makefile("rwb")

    def ask(self, **request):
        self.file.write(json.dumps(request).encode() + b"\n")
        self.file.flush()
        answer = json.loads(self.file.readline())
        payload = self.file.read(answer["bytes"]) if answer.get("bytes") else b""
        return answer, payload

    def close(self):
        self.sock.close()


class Sizes(unittest.TestCase):
    def test_a_picture_fits_what_the_client_shows_and_is_never_enlarged(self):
        self.assertEqual(screen_feed.fitted((1920, 1080), (400, 400)), (400, 225))
        self.assertEqual(screen_feed.fitted((1920, 1080), (4000, 4000)), (1920, 1080))
        self.assertEqual(screen_feed.fitted((1920, 1080), (1000, 200)), (356, 200))

    def test_a_large_rectangle_is_read_in_bands_and_comes_out_whole(self):
        import agent_screens

        class Drawable:
            asked = []

            def get_image(self, x, y, width, height, _format, _planes):
                self.asked.append((x, y, width, height))
                return type("Reply", (), {"data": bytes([y % 251]) * (width * height * 4)})()
        raw = agent_screens.read_pixels(Drawable(), 10, 5, 3840, 2160)
        self.assertEqual(len(raw), 3840 * 2160 * 4)
        rows = agent_screens.BAND // 3840
        self.assertEqual(Drawable.asked[:2], [(10, 5, 3840, rows), (10, 5 + rows, 3840, rows)])
        self.assertEqual(sum(a[3] for a in Drawable.asked), 2160)
        self.assertEqual(raw[rows * 3840 * 4], (5 + rows) % 251)            # the second band follows the first
        Drawable.asked.clear()
        agent_screens.read_pixels(Drawable(), 0, 0, 800, 600)
        self.assertEqual(Drawable.asked, [(0, 0, 800, 600)])                 # a small one in one request

    def test_a_screen_that_changes_size_while_it_is_read_is_read_again(self):
        # 2026-11-10: the X server refuses a rectangle that no longer fits the screen; the feed dropped the connection
        # on that and the view in the terminal waited five seconds before it asked again.
        from Xlib.error import XError
        sizes = [(1920, 1080), (800, 600), (800, 600), (800, 600)]
        calls = []

        def read(_root, x, y, width, height):
            calls.append((width, height))
            if len(calls) == 1:
                raise XError.__new__(XError)
            return bytes(width * height * 4)
        screen = object.__new__(screen_feed.Screen)
        screen.root = None
        screen.size = lambda: sizes[min(len(calls), len(sizes) - 1)]
        original, screen_feed.read_pixels = screen_feed.read_pixels, read
        self.addCleanup(setattr, screen_feed, "read_pixels", original)
        data, size, whole = screen.picture((400, 400), 70)
        self.assertEqual((calls, size, whole), ([(1920, 1080), (800, 600)], (400, 300), (800, 600)))

    def test_a_size_that_is_no_size_means_the_whole_screen(self):
        self.assertEqual(screen_feed.clean_limit(None, (1920, 1080)), (1920, 1080))
        self.assertEqual(screen_feed.clean_limit(["a", 3], (1920, 1080)), (1920, 1080))
        self.assertEqual(screen_feed.clean_limit([10, 99999], (1920, 1080)), (64, 4096))


class FeedHost(unittest.TestCase):
    def setUp(self):
        self.procs = []
        proc, self.display = start_xvfb("800x600x24")
        self.procs.append(proc)
        self.tmp = Path(tempfile.mkdtemp())
        self.env = {**os.environ, "DISPLAY": self.display}
        self.env.pop("XAUTHORITY", None)
        self.procs.append(subprocess.Popen(["openbox"], env=self.env, stderr=subprocess.DEVNULL))
        time.sleep(1.0)                     # the window manager is there before the window (else it stays unmanaged)
        self.typed = self.tmp / "typed.txt"
        self.procs.append(subprocess.Popen(["xterm", "-bg", "white", "-fg", "black", "-geometry", "80x24+50+50", "-e",
                                            "sh", "-c", f"cat > {self.typed}"],
                                           env=self.env, stderr=subprocess.DEVNULL))
        self.socket = self.tmp / "run" / "feed.sock"
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(HERE / "screen_feed.py"), "--display",
                                            self.display, "--auth", "", "--socket", str(self.socket)], env=self.env,
                                           stderr=open(self.tmp / "feed.err", "wb")))
        deadline = time.time() + 15
        while not self.socket.exists() and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(2.0)
        self.client = Client(self.socket)

    def tearDown(self):
        self.client.close()
        for proc in reversed(self.procs):
            proc.terminate()

    def test_whole_screen_never_releases_somebody_elses_shift(self):
        from Xlib import X, XK, display
        from Xlib.ext import xtest
        d = display.Display(self.display)
        shift = d.keysym_to_keycode(XK.XK_Shift_L)
        try:
            xtest.fake_input(d, X.KeyPress, shift)
            d.sync()
            for request in (dict(op="text", text="错"), dict(op="key", key="a")):
                with self.subTest(request=request):
                    self.assertFalse(self.client.ask(**request)[0]["ok"])
                    self.assertTrue(d.query_keymap()[shift // 8] & (1 << (shift % 8)))
        finally:
            xtest.fake_input(d, X.KeyRelease, shift)
            d.sync()
            d.close()

    def test_batch_mapping_preserves_adjacent_unicode_and_rejects_truncation(self):
        self.assertTrue(self.client.ask(op="pointer", x=300, y=200, action="click")[0]["ok"])
        text = "中文输入层同步校验，Hello+123! 你好世界。" * 4
        self.assertTrue(self.client.ask(op="text", text=text)[0]["ok"])
        self.assertTrue(self.client.ask(op="key", key="Return")[0]["ok"])
        deadline = time.monotonic() + 5
        while self.typed.read_text() != text + "\n" and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(self.typed.read_text(), text + "\n")
        for invalid in ("bad\x01", "a" * 2001, None):
            with self.subTest(length=len(invalid or "")):
                self.assertFalse(self.client.ask(op="text", text=invalid)[0]["ok"])

    def test_pictures_only_when_the_screen_changed_and_input_reaches_the_screen(self):
        # Only this user reaches the socket.
        self.assertEqual(stat.S_IMODE(self.socket.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.socket.parent.stat().st_mode), 0o700)
        hello, _ = self.client.ask(op="hello")
        self.assertEqual((hello["ok"], hello["screen"]), (True, [800, 600]))

        # The whole screen at the size the client shows, as a picture it can decode.
        from PIL import Image
        first, data = self.client.ask(op="frame", max=[400, 400])
        self.assertEqual((first["changed"], first["width"], first["height"], first["screen"]), (True, 400, 300, [800, 600]))
        image = Image.open(io.BytesIO(data))
        self.assertEqual((image.format, image.size), ("JPEG", (400, 300)))
        self.assertGreater(len(set(image.resize((40, 30)).getdata())), 3)          # a screen with something on it

        # An idle screen sends nothing: the answer waits, then says so.
        self.client.ask(op="frame", max=[400, 400], since=first["stamp"], wait=1.0)   # what was still being drawn
        settled, _ = self.client.ask(op="frame", max=[400, 400])
        started = time.time()
        idle, data = self.client.ask(op="frame", max=[400, 400], since=settled["stamp"], wait=1.5)
        self.assertEqual((idle["changed"], data), (False, b""))
        self.assertGreaterEqual(time.time() - started, 1.3)

        # A click into the terminal and typing: on the screen as from the Agent 屏幕 window, and the next picture
        # request answers as soon as the screen shows it.
        self.assertEqual(self.client.ask(op="pointer", x=300, y=200, action="click")[0], {"ok": True})
        self.assertEqual(self.client.ask(op="text", text="hello 你好")[0], {"ok": True})
        self.assertEqual(self.client.ask(op="key", key="Return")[0], {"ok": True})
        started = time.time()
        after, data = self.client.ask(op="frame", max=[400, 400], since=settled["stamp"], wait=10)
        self.assertTrue(after["changed"] and data)
        self.assertLess(time.time() - started, 5)
        self.assertGreater(after["stamp"], settled["stamp"])
        self.assertEqual(self.client.ask(op="key", key="ctrl+d")[0], {"ok": True})
        deadline = time.time() + 5
        while self.typed.read_text() != "hello 你好\n" and time.time() < deadline:
            time.sleep(0.2)
        self.assertEqual(self.typed.read_text(), "hello 你好\n")

        # A request that makes no sense is refused in words and the connection stays usable.
        for bad in ({"op": "nope"}, {"op": "pointer", "x": 1, "y": 1, "action": "fly"}, {"op": "key", "key": "a b"},
                    {"op": "pointer", "x": 1, "y": 1, "action": "click", "button": 9}):
            answer, _ = self.client.ask(**bad)
            self.assertEqual(answer["ok"], False, bad)
        self.client.file.write(b"not json\n")
        self.client.file.flush()
        self.assertEqual(json.loads(self.client.file.readline())["ok"], False)
        self.assertEqual(self.client.ask(op="hello")[0]["ok"], True)
        self.assertEqual((self.tmp / "feed.err").read_text(), "")


class FollowsTerminal(unittest.TestCase):
    """2026-11-10: the user set the resolution to 跟随窗口 while looking at the screen inside the OpenCode terminal. No
    Agent 屏幕 window was open to follow, the screen stayed 3840x2160 and was shown at a third of its size. A screen
    that follows takes the size the terminal's full view shows it at."""

    def test_a_following_screen_takes_the_size_the_terminal_shows_it_at(self):
        procs = []
        self.addCleanup(lambda: [p.terminate() for p in reversed(procs)])
        host_proc, host = start_xvfb("3840x2160x24")
        desk_proc, desk = start_xvfb("1280x800x24")
        procs += [host_proc, desk_proc]
        tmp = Path(tempfile.mkdtemp())
        env = {k: v for k, v in os.environ.items() if not k.startswith("OPENCODE_") and k != "XAUTHORITY"}
        env.update(XDG_RUNTIME_DIR=str(tmp), DISPLAY=host)
        procs.append(subprocess.Popen(["openbox"], env=env, stderr=subprocess.DEVNULL))
        time.sleep(1.0)
        stub = tmp / "view"
        stub.write_text("#!/bin/sh\nexit 1\n")              # no Agent 屏幕 window is open
        stub.chmod(0o755)
        run = tmp / "screens"
        procs.append(subprocess.Popen(
            [sys.executable, "-I", "-B", str(HERE / "agent_screens.py"), "--private", host, "--private-auth", "",
             "--desktop", desk, "--run-dir", str(run), "--view", str(stub), "--no-recorder"], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        deadline = time.time() + 20
        while not (run / "feed.sock").exists() and time.time() < deadline:
            time.sleep(0.2)
        time.sleep(1.5)
        client = Client(run / "feed.sock")
        self.addCleanup(client.close)
        self.assertEqual(client.ask(op="hello")[0]["screen"], [3840, 2160])      # the settings' default: follow
        # The terminal's full view asks for pictures and says how large it shows the screen.
        deadline = time.time() + 20
        answer = {}
        while answer.get("screen") != [1500, 900] and time.time() < deadline:
            answer, data = client.ask(op="frame", max=[1500, 900], view=[1500, 900], wait=0.4, since=answer.get("stamp"))
        self.assertEqual(answer.get("screen"), [1500, 900])
        answer, data = client.ask(op="frame", max=[1500, 900], view=[1500, 900])
        self.assertEqual((answer["width"], answer["height"]), (1500, 900))        # 1:1: nothing is scaled
        resized = [json.loads(line) for line in (run / "events.jsonl").read_text().splitlines() if '"screen_resized"' in line]
        self.assertEqual((resized[-1]["to"], resized[-1]["by"], resized[-1]["reason"]),
                         ("1500x900", "viewer", "the view in the OpenCode terminal is 1500x900"))
        # A picture in the sidebar says no size: it does not move the screen.
        client.ask(op="frame", max=[300, 300])
        time.sleep(4.0)
        self.assertEqual(client.ask(op="hello")[0]["screen"], [1500, 900])


if __name__ == "__main__":
    unittest.main()
