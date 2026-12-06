"""Take over and hand back on real pixels: an Xvfb agent screen with its window manager, a sandbox (Xephyr + Chromium),
the real control bar and the real agent-screen tiler; the user's clicks are real clicks on the agent screen, as the
Agent 屏幕 view sends them (run under unshare --user --pid).

The bar comes from OPENCODE_AGENT_CONTROL_BAR (default ~/.local/bin/opencode-agent-control-bar); agent_screens.py is
read from the same directory as the bar's real path."""
import importlib.util, json, os, re, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path

CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
BAR = os.environ.get("OPENCODE_AGENT_CONTROL_BAR") or os.path.expanduser("~/.local/bin/opencode-agent-control-bar")
TILER = os.path.join(os.path.dirname(os.path.realpath(BAR)), "agent_screens.py")
OPENBOX_RC = os.path.expanduser("~/.config/opencode-browser-private-display/openbox-rc.xml")
PAGE = ("data:text/html,<title>clicks 0</title><body style='margin:0;height:100vh;background:%23eef' "
        "onclick=\"document.title='clicks '+(++window.n)\"><script>window.n=0</script>click anywhere")


def start_xvfb(size):
    proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", size, "-nolisten", "tcp"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return proc, ":" + proc.stdout.readline().strip()


def note(result):
    return json.loads(next(part["text"] for part in result if part.get("type") == "text"))


@unittest.skipUnless(os.path.exists(CHROME) and os.path.isfile(BAR) and os.path.isfile(TILER),
                     "needs Playwright Chromium, the control bar and agent_screens.py")
class ControlHost(unittest.TestCase):
    def setUp(self):
        self.procs = []
        host_proc, self.host = start_xvfb("2560x1440x24")
        desk_proc, desktop = start_xvfb("1280x800x24")
        self.procs += [host_proc, desk_proc]
        self.procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC],
                                           env={**os.environ, "DISPLAY": self.host}, stderr=subprocess.DEVNULL))
        os.environ.update(OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=self.host, OPENCODE_AGENT_CONTROL_BAR=BAR,
                          XDG_RUNTIME_DIR=tempfile.mkdtemp(), OPENCODE_SCREEN_JOURNAL=tempfile.mkdtemp(),
                          OPENCODE_AGENT_SCREEN_SETTINGS=os.path.join(tempfile.mkdtemp(), "screen.json"))
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        spec = importlib.util.spec_from_file_location("sandbox_control_host", Path(__file__).with_name("server.py"))
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        view = Path(tempfile.mkdtemp()) / "view"
        view.write_text("#!/bin/sh\nexit 0\n")     # the Agent 屏幕 window itself is test_agent_screen.sh's subject
        view.chmod(0o755)
        self.events = Path(tempfile.mkdtemp()) / "events.jsonl"
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", TILER, "--private", self.host, "--private-auth", "",
                                            "--desktop", desktop, "--run-dir", tempfile.mkdtemp(), "--log", str(self.events),
                                            "--view", str(view), "--no-recorder"], stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))
        self.m.t_open({"gui": True, "title": "接管测试", "startup_seconds": 6, "width": 1200, "height": 800, "command": [
            CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run", "--disable-gpu",
            "--window-size=1200,800", "--window-position=0,0", PAGE]})
        self.box = next(iter(self.m.SANDBOXES.values()))

    def tearDown(self):
        for box in list(self.m.SANDBOXES.values()):
            box.close()
        for proc in reversed(self.procs):
            proc.terminate()

    # ---- the agent screen, as the user sees it --------------------------------------------------------------------
    def host_windows(self):
        from Xlib import X, Xatom, display
        d = display.Display(self.host)
        try:
            root = d.screen().root
            out = {}
            for wid in root.get_full_property(d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType).value:
                w = d.create_resource_object("window", wid)
                name = w.get_full_property(d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING")) or \
                    w.get_full_property(Xatom.WM_NAME, X.AnyPropertyType)
                raw = name.value if isinstance(name.value, bytes) else name.value.encode("latin-1")
                g, at = w.get_geometry(), w.translate_coords(root, 0, 0)
                try:
                    title = raw.decode("utf-8")
                except UnicodeDecodeError:
                    title = raw.decode("latin-1")      # ICCCM STRING; Xephyr puts UTF-8 bytes there
                out[title] = (wid, -at.x, -at.y, g.width, g.height)
            return out
        finally:
            d.close()

    def card(self, timeout=15):
        """The sandbox's window and its bar, once the tiler has made them one card."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            wins = self.host_windows()
            win, bar = wins.get(self.box.label), wins.get("控制 · " + self.box.label)
            if win and bar and bar[1:3] == win[1:3][:1] + (win[2] - bar[4],) and bar[3] == win[3]:
                return win, bar
            time.sleep(0.3)
        self.fail(f"no card for {self.box.label}: {self.host_windows()}")

    def bar_pixels(self, bar):
        from PIL import Image
        from Xlib import X, display
        d = display.Display(self.host)
        try:
            raw = d.screen().root.get_image(bar[1], bar[2], bar[3], bar[4], X.ZPixmap, 0xFFFFFFFF)
            return Image.frombytes("RGB", (bar[3], bar[4]), raw.data, "raw", "BGRX")
        finally:
            d.close()

    def shows(self, bar, rgb, timeout=4):
        """The bar re-drew with a color only one state uses (the chip, or the agent's request to the user)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any(sum(abs(a - b) for a, b in zip(px, rgb)) < 30 for px in self.bar_pixels(bar).getdata()):
                return True
            time.sleep(0.2)
        return False

    def user_clicks(self, x, y):
        subprocess.run(["xdotool", "mousemove", str(x), str(y), "click", "1"], env={**os.environ, "DISPLAY": self.host})
        time.sleep(0.8)

    def press_bar_button(self, bar):
        """The rightmost button: 「我来操作」 while the agent holds the sandbox, 「交还 Agent」 while the user does."""
        self.user_clicks(bar[1] + bar[3] - 26, bar[2] + bar[4] // 2)

    def page_title(self, expect=None, timeout=6):
        """The page's click counter (its window title). With expect, waits for it; without, reads it once after a
        pause long enough for a click that did arrive to have shown."""
        deadline = time.time() + (timeout if expect else 1.5)
        if not expect:
            time.sleep(1.5)
        while True:
            out = subprocess.run(["wmctrl", "-l"], env={**os.environ, "DISPLAY": f":{self.box.display}"},
                                 capture_output=True, text=True).stdout
            found = re.search(r"clicks \d+", out)
            title = found.group(0) if found else out
            if not expect or title == expect or time.time() > deadline:
                return title
            time.sleep(0.2)

    def agent_clicks(self):
        view = note(self.m.t_screenshot({"sandbox_id": self.box.id}))["image"]["view_id"]
        return self.m.t_click({"sandbox_id": self.box.id, "view_id": view, "x": 600, "y": 500})

    def marker_at(self, point):
        """An agent pointer mark (override-redirect, mapped) covering this point of the agent screen."""
        from Xlib import X, display
        d = display.Display(self.host)
        try:
            for child in d.screen().root.query_tree().children:
                attrs = child.get_attributes()
                # Input-only windows are the agent screen's shields, not marks.
                if attrs.override_redirect and attrs.map_state == X.IsViewable and attrs.win_class != X.InputOnly:
                    g = child.get_geometry()
                    if g.x <= point[0] < g.x + g.width and g.y <= point[1] < g.y + g.height:
                        return True
            return False
        finally:
            d.close()

    def marker_seen_during(self, action, point):
        seen, stop = [], threading.Event()

        def watch():
            while not stop.is_set() and not seen:
                seen.extend([True] if self.marker_at(point) else [])
                time.sleep(0.05)

        watcher = threading.Thread(target=watch)
        watcher.start()
        try:
            action()
            time.sleep(0.3)
        finally:
            stop.set()
            watcher.join()
        return bool(seen)

    def control(self):
        with open(os.path.join(self.box.root, "control.json")) as f:
            return json.load(f)

    def control_by(self, expect, timeout=5):
        deadline = time.time() + timeout
        while self.control().get("by") != expect and time.time() < deadline:
            time.sleep(0.2)
        return self.control().get("by")

    # ---- the contract ---------------------------------------------------------------------------------------------
    def test_take_over_and_hand_back(self):
        win, bar = self.card()
        self.assertTrue(self.shows(bar, (0x2f, 0x9e, 0x5b)), "the bar does not show 「Agent 操作中」")
        # The user sees where the agent clicks: a mark on the agent screen at that point (never in the agent's image).
        self.assertTrue(self.marker_seen_during(self.agent_clicks, (win[1] + 600, win[2] + 500)), "no agent pointer shown")
        self.assertEqual(self.page_title("clicks 1"), "clicks 1")

        # 1. The user presses 「我来操作」: the agent's next click sends nothing.
        self.press_bar_button(bar)
        self.assertEqual((self.control()["mode"], self.control()["by"]), ("human", "human-bar"))
        self.assertTrue(self.shows(bar, (0x3b, 0x82, 0xf6)), "the bar does not show 「你在操作」")
        with self.assertRaises(self.m.ToolError) as refused:
            self.agent_clicks()
        self.assertEqual(refused.exception.code, "USER_TOOK_OVER")
        self.assertIs(refused.exception.receipt["input_dispatched"], False)
        self.assertEqual(self.page_title(), "clicks 1")       # nothing reached the page
        shot = note(self.m.t_screenshot({"sandbox_id": self.box.id}))
        self.assertEqual(shot["control"]["mode"], "human")
        with self.assertRaises(self.m.ToolError):
            self.m.t_control({"sandbox_id": self.box.id, "mode": "agent"})    # only the user ends their take-over
        with self.assertRaises(self.m.ToolError):
            self.m.t_close({"sandbox_id": self.box.id})                      # nor closes what they are using

        # 2. 「交还 Agent」: the agent goes on.
        self.press_bar_button(bar)
        self.assertEqual(self.control()["mode"], "agent")
        self.agent_clicks()
        self.assertEqual(self.page_title("clicks 2"), "clicks 2")

        # 3. While the agent holds the sandbox the user's clicks and keys do not reach it (a shield covers it) and
        #    nothing changes hands by itself (2026-11-09: only the buttons do); the bar points at 「我来操作」.
        self.user_clicks(win[1] + 500, win[2] + 400)
        self.user_clicks(win[1] + 500, win[2] + 400)
        subprocess.run(["xdotool", "type", "abc"], env={**os.environ, "DISPLAY": self.host})
        self.assertEqual(self.page_title(), "clicks 2")
        self.assertEqual((self.control()["mode"], self.control()["by"]), ("agent", "human-bar"))
        self.user_clicks(win[1] + 500, win[2] + 400)
        self.assertTrue(self.shows(bar, (0xfc, 0xa5, 0xa5)), "the bar does not point at 「我来操作」")
        # The wheel turning while the pointer crosses the sandbox takes nothing either.
        subprocess.run(["xdotool", "mousemove", str(win[1] + 600), str(win[2] + 300), "click", "5", "click", "4"],
                       env={**os.environ, "DISPLAY": self.host})
        time.sleep(1.5)
        self.assertEqual(self.control()["mode"], "agent")
        time.sleep(3.5)       # the hint fades

        # 4. The agent asks for help: the bar shows it, the shield goes, the user works in the sandbox and
        #    「完成，交还 Agent」 gives it back with the request answered.
        self.m.t_control({"sandbox_id": self.box.id, "mode": "human", "reason": "请在页面上登录"})
        self.assertTrue(self.shows(bar, (0xd9, 0x77, 0x06)), "the bar does not show the agent's request")
        self.m.t_control({"sandbox_id": self.box.id, "mode": "agent"})
        self.m.t_control({"sandbox_id": self.box.id, "mode": "human", "reason": "请在页面上登录"})
        time.sleep(1.0)
        self.user_clicks(win[1] + 500, win[2] + 400)
        self.assertEqual(self.page_title("clicks 3"), "clicks 3")
        self.press_bar_button(bar)
        state = self.control()
        self.assertEqual((state["mode"], state["by"], state.get("outcome"), state.get("answered")),
                         ("agent", "human-bar", "done", "请在页面上登录"))
        events = [json.loads(line) for line in self.events.read_text().splitlines()]
        self.assertTrue(any(e["event"] == "agent_window" and e.get("controlled") for e in events), events)


if __name__ == "__main__":
    unittest.main()
