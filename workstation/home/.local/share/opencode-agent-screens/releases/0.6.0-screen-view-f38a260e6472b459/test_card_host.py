"""A tagged agent window on real X servers (run under unshare --user --pid): a 4K Xvfb agent screen with its window
manager, a Chromium page standing in for the agent Chrome (its server tags it with _OPENCODE_CARD and
_OPENCODE_CONTROL_DIR), and this release's tiler. The tiler starts the window's bar, keeps the user's clicks off the
window while the agent holds it (the bar then points at 「我来操作」), lets them through once the user holds it, and
makes the card the main one on the bar's ⤢ while another window stays visible beside it (2026-11-09: only the
buttons change who operates a window; windows never cover each other)."""
import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
OPENBOX_RC = os.path.expanduser("~/.config/opencode-browser-private-display/openbox-rc.xml")
PAGE = ("data:text/html,<title>clicks 0</title><body style='margin:0;height:100vh;background:%23eef' "
        "onclick=\"document.title='clicks '+(++window.n)\"><script>window.n=0</script>click anywhere")
sys.path.insert(0, str(HERE))
from test_view_host import grab, has, start_xvfb, windows  # noqa: E402


@unittest.skipUnless(os.path.isfile(CHROME), "needs Playwright Chromium")
class TaggedCard(unittest.TestCase):
    def setUp(self):
        self.procs = []
        host_proc, self.host = start_xvfb("3840x2160x24")
        desk_proc, desk = start_xvfb("1280x800x24")
        self.procs += [host_proc, desk_proc]
        self.procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC],
                                           env={**os.environ, "DISPLAY": self.host}, stderr=subprocess.DEVNULL))
        self.env = {**os.environ, "DISPLAY": self.host}
        self.control = Path(tempfile.mkdtemp(dir="/tmp", prefix="card-test-"))
        (self.control / "control.json").write_text(json.dumps({"mode": "agent", "by": "start", "ts": time.time(), "epoch": 0}))
        (self.control / "card.json").write_text(json.dumps({"card": "lease-test01", "title": "Chrome · test",
                                                            "caps": {"maximize": True, "zoom": True}}))
        view = Path(tempfile.mkdtemp()) / "view"
        view.write_text("#!/bin/sh\nexit 0\n")
        view.chmod(0o755)
        run = Path(tempfile.mkdtemp())
        os.environ["XDG_RUNTIME_DIR"] = str(run)
        os.environ["OPENCODE_AGENT_SCREEN_SETTINGS"] = str(run / "screen.json")   # never the user's own settings
        self.procs.append(subprocess.Popen(
            [CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run", "--disable-gpu",
             "--window-size=1200,800", "--window-position=0,0", PAGE], env=self.env, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL))
        self.page = self.wait_for(lambda: next((w for t, w in windows(self.host).items() if t.startswith("clicks")), None))
        for name, value in (("_OPENCODE_CARD", "lease-test01"), ("_OPENCODE_CONTROL_DIR", str(self.control))):
            subprocess.run(["xprop", "-id", str(self.page["id"]), "-f", name, "8u", "-set", name, value], env=self.env,
                           check=True)
        self.procs.append(subprocess.Popen(
            [sys.executable, "-I", "-B", str(HERE / "agent_screens.py"), "--private", self.host, "--private-auth", "",
             "--desktop", desk, "--run-dir", str(run / "screens"), "--log", str(run / "events.jsonl"), "--view", str(view),
             "--no-recorder"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    def tearDown(self):
        for proc in reversed(self.procs):
            proc.terminate()
        subprocess.run(["pkill", "-f", f"--session {self.control}"], capture_output=True)

    def wait_for(self, probe, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                value = probe()
            except Exception:  # noqa: BLE001 - the window manager is not up yet
                value = None
            if value:
                return value
            time.sleep(0.2)
        self.fail("timed out")

    def card(self):
        """The page's window and its bar, once the tiler made them one card."""
        def probe():
            wins = windows(self.host)
            page = next((w for t, w in wins.items() if t.startswith("clicks")), None)
            bar = wins.get("控制 · Chrome · test")
            if page and bar and bar["y"] + bar["h"] <= page["y"] + 2 and abs(bar["x"] - page["x"]) <= 2:
                return page, bar
            return None
        return self.wait_for(probe)

    def title(self):
        import re
        found = next((t for t in windows(self.host) if t.startswith("clicks")), "")
        return re.match(r"clicks \d+", found).group(0) if found else ""

    def click(self, x, y):
        subprocess.run(["xdotool", "mousemove", str(x), str(y), "click", "1"], env=self.env)
        time.sleep(0.8)

    def press(self, bar, from_right=26):
        self.click(bar["x"] + bar["w"] - from_right, bar["y"] + bar["h"] // 2)

    def state(self):
        return json.loads((self.control / "control.json").read_text())

    def test_bar_shield_buttons_and_size(self):
        page, bar = self.card()
        middle = (page["x"] + page["w"] // 2, page["y"] + page["h"] // 2)
        # While the agent holds the page, the user's clicks do not reach it, and the bar points at 「我来操作」.
        time.sleep(1.0)
        self.click(*middle)
        self.click(*middle)
        self.assertEqual(self.title(), "clicks 0")
        hint = json.loads((self.control / "hint.json").read_text())
        self.assertEqual(hint["what"], "click")
        self.assertTrue(has(grab(self.host, (bar["x"], bar["y"], bar["w"], bar["h"])), (0xfc, 0xa5, 0xa5)))
        self.assertEqual(self.state()["mode"], "agent")
        # 「我来操作」: the page is the user's, their clicks go in.
        time.sleep(3.6)
        self.press(bar)
        self.assertEqual((self.state()["mode"], self.state()["by"], self.state()["epoch"]), ("human", "human-bar", 1))
        time.sleep(1.0)
        self.click(*middle)
        self.wait_for(lambda: self.title() == "clicks 1", 6)
        # 「交还 Agent」: shielded again.
        self.press(bar)
        self.assertEqual((self.state()["mode"], self.state()["epoch"], self.state()["outcome"]), ("agent", 2, "done"))
        time.sleep(1.0)
        self.click(*middle)
        self.assertEqual(self.title(), "clicks 1")
        # Alone, the card fills the screen below the screen bar; with another window they share it side by side.
        self.wait_for(lambda: next((w for t, w in windows(self.host).items() if t.startswith("clicks")
                                    and w["w"] >= 3800 and w["h"] >= 1900), None), 10)
        self.procs.append(subprocess.Popen(["xterm", "-T", "other agent window", "-e", "sleep", "120"], env=self.env,
                                           stderr=subprocess.DEVNULL))
        halves = lambda: next((w for t, w in windows(self.host).items() if t.startswith("clicks")  # noqa: E731
                               and 1850 <= w["w"] <= 1950), None)
        self.wait_for(halves, 10)
        # ⤢ on the bar writes view.json (control_bar.view_request, unit-tested): the card becomes the main one, two
        # thirds of the screen, and the other window stays visible beside it; turned off, they share it again.
        (self.control / "view.json").write_text(json.dumps({"maximized": True, "by": "human-bar", "ts": time.time()}))
        main = self.wait_for(lambda: next((w for t, w in windows(self.host).items() if t.startswith("clicks")
                                           and 2500 <= w["w"] <= 2600), None), 10)
        other = windows(self.host)["other agent window"]
        left, right, top, bottom = other["extents"]
        self.assertGreaterEqual(other["x"] - left, main["x"] + main["w"])
        self.assertGreater(other["w"], 1000)
        (self.control / "view.json").write_text(json.dumps({"maximized": False, "by": "human-bar", "ts": time.time()}))
        self.wait_for(halves, 10)


if __name__ == "__main__":
    unittest.main()
