"""A tagged agent window on real X servers (run under unshare --user --pid): a 4K Xvfb agent screen with its window
manager, a Chromium page standing in for the agent Chrome (its server tags it with _OPENCODE_CARD and
_OPENCODE_CONTROL_DIR), and this release's tiler. The tiler starts the window's bar, keeps the user's clicks off the
window while the agent holds it (the bar then points at 「我来操作」), lets them through once the user holds it
(2026-11-09: only the buttons change who operates a window), and gives the page the whole stage beside the side panel
whatever else is open: under the curtain it keeps its size and Chrome keeps rendering it, and its agent can ask for it
to be shown (2026-11-10: windows never shrink or cover each other, and none affects another)."""
import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
OPENBOX_RC = os.path.expanduser("~/.config/opencode-browser-private-display/openbox-rc.xml")
PAGE = ("data:text/html,<title>clicks 0</title><body style='margin:0;height:100vh;background:%23eef' "
        "onclick=\"window.n++;window.say()\"><script>window.n=0;window.f=0;"
        "window.say=()=>{document.title='clicks '+window.n+' '+document.visibilityState+' frames '+window.f};"
        "(function tick(){window.f++;requestAnimationFrame(tick)})();setInterval(window.say,300)</script>click anywhere")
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
        self.run_dir = run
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

    def test_shield_moves_in_the_same_stack_as_the_frame(self):
        from Xlib import X, display
        import card_input
        page, bar = self.card()
        d = display.Display(self.host)
        self.addCleanup(d.close)
        root = d.screen().root
        w = d.create_resource_object("window", page["id"])
        while w.query_tree().parent.id != root.id:
            w = w.query_tree().parent
        hands = card_input.Hands.__new__(card_input.Hands)
        hands.d, hands.root, hands.atoms = d, root, {"_NET_WM_NAME": d.intern_atom("_NET_WM_NAME")}
        def cover():
            # A separate root sibling may lag a restack even when the geometry is exact.
            return next((c for c in w.query_tree().children if hands.is_shield(c.id)), None)
        shield = self.wait_for(cover, 5)
        self.assertEqual(shield.get_attributes().win_class, X.InputOnly)
        x, y = page["x"] + page["w"] // 2, page["y"] + page["h"] // 2
        self.assertEqual(hands.top_at(x, y), shield.id)
        self.assertNotEqual(hands.top_at(bar["x"] + 8, bar["y"] + 5), shield.id)
        from types import SimpleNamespace
        from unittest.mock import patch
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        card = SimpleNamespace(id="test", wid=page["id"], frame=w.id)
        with patch.object(card_input.stage.screen_settings, "PATH", str(self.run_dir / "screen.json")):
            inputs.parted = {card.id: inputs.part_shield(hands, card, shield.id)}
            try:
                self.assertEqual(hands.top_at(x, y), w.id)
            finally:
                inputs.join_shield(hands, card)
        self.assertEqual(hands.top_at(x, y), shield.id)

    def test_bar_shield_buttons_and_size(self):
        page, bar = self.card()
        middle = (page["x"] + page["w"] // 2, page["y"] + page["h"] // 2)
        # While the agent holds the page, the user's clicks do not reach it, and the bar points at 「我来操作」: its hand
        # symbol flashes amber (2026-11-12: symbols, not a sentence in red).
        time.sleep(1.0)
        self.click(*middle)
        self.click(*middle)
        self.assertEqual(self.title(), "clicks 0")
        hint = json.loads((self.control / "hint.json").read_text())
        self.assertEqual(hint["what"], "click")
        self.assertTrue(has(grab(self.host, (bar["x"], bar["y"], bar["w"], bar["h"])), (0xfb, 0xbf, 0x24)))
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
        # The card has the whole stage: the screen beside the side panel, below its bar.
        panel = self.wait_for(lambda: windows(self.host).get("Agent 屏幕 · 侧栏"))
        stage_width = 3840 - panel["w"]

        def page_on_stage():
            wins = windows(self.host)
            page, bar = next((w for t, w in wins.items() if t.startswith("clicks")), None), wins.get("控制 · Chrome · test")
            return page if page and bar and (page["x"], page["w"], page["y"], page["y"] + page["h"]) == \
                (panel["w"], stage_width, bar["h"], 2160) else None
        whole = self.wait_for(page_on_stage, 10)
        # Another window opens and is shown; the page under the curtain keeps its size, and Chrome keeps rendering it
        # (Chrome stops a page whose window is fully covered unless the X server draws windows off-screen).
        self.procs.append(subprocess.Popen(["xterm", "-T", "other agent window", "-e", "sleep", "120"], env=self.env,
                                           stderr=subprocess.DEVNULL))
        shown = lambda: json.loads((self.run_dir / "stage.json").read_text())["selected"]   # noqa: E731
        other = self.wait_for(lambda: windows(self.host).get("other agent window"))
        self.wait_for(lambda: shown() == other["id"], 10)
        time.sleep(2.0)
        frames = lambda: int(next(t for t in windows(self.host) if t.startswith("clicks")).split(" frames ")[1].split()[0])  # noqa: E731
        before = frames()
        time.sleep(1.5)
        covered = next(t for t in windows(self.host) if t.startswith("clicks"))
        self.assertIn(" visible ", covered)
        self.assertGreater(frames(), before + 20, covered)
        page = next(w for t, w in windows(self.host).items() if t.startswith("clicks"))
        self.assertEqual((page["x"], page["y"], page["w"], page["h"]), (whole["x"], whole["y"], whole["w"], whole["h"]))
        self.assertTrue(has(grab(self.host, (other["x"], other["y"], 600, 300)), (255, 255, 255)))   # the xterm is what shows
        # Its agent asks for the page to be shown (tier1's web_view main writes view.json): back on the stage, by
        # the agent, with its reason.
        (self.control / "view.json").write_text(json.dumps({"maximized": True, "by": "agent", "reason": "结账页需要你看一眼",
                                                            "ts": time.time()}))
        self.wait_for(lambda: shown() == page["id"], 10)
        events = [json.loads(line) for line in (self.run_dir / "events.jsonl").read_text().splitlines()]
        moved = [e for e in events if e["event"] == "stage_changed"][-1]
        self.assertEqual((moved["by"], moved["to"].split(" ")[0]), ("agent", "clicks"))
        self.assertIn("结账页需要你看一眼", moved["reason"])
        time.sleep(1.0)
        self.assertTrue(has(grab(self.host, (page["x"] + 200, page["y"] + 400, 300, 200)), (0xee, 0xee, 0xff), 12))


if __name__ == "__main__":
    unittest.main()
