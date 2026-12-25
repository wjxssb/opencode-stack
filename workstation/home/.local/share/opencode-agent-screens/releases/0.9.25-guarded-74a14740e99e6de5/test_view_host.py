"""One view of every agent GUI, on real X servers (run under unshare --user --pid): a 4K Xvfb agent screen with its
window manager, a real visual-sandbox sandbox (Xephyr + Chromium) with this release's bar, a real capkit GUI session
(capkit gui_host: Xephyr, openbox, capkit's own bar), an agent window without a bar, the tiler with its side panel, and
the real Agent 屏幕 view (x11vnc + TigerVNC) on a throwaway desktop. Takes the user's side: what the view shows as each
window is put on the stage, and a take-over.

  VISUAL_SANDBOX_SERVER  visual-sandbox server.py (default: the newest installed release)
  CAPKIT_GUI_HOST        capkit gui_host.py (default: the installed capability kernel)
  EVIDENCE_DIR           where to keep the screenshots (optional)"""
import glob, importlib.util, json, os, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import stage  # noqa: E402

CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
SANDBOX = os.environ.get("VISUAL_SANDBOX_SERVER") or max(
    glob.glob(os.path.expanduser("~/.local/share/opencode-visual-sandbox/releases/*/server.py")), key=os.path.getmtime, default="")
CAPKIT = os.environ.get("CAPKIT_GUI_HOST") or max(
    glob.glob(os.path.expanduser("~/.local/share/opencode-capability-kernel/releases/*/capkit/gui_host.py")), key=os.path.getmtime, default="")
OPENBOX_RC = os.path.expanduser("~/.config/opencode-browser-private-display/openbox-rc.xml")
GREEN, RED = (0x2f, 0x9e, 0x5b), (0x3b, 0x82, 0xf6)                 # this release's bar: agent / user (blue)
CAPKIT_GREEN, CAPKIT_RED = (0x2e, 0x7d, 0x32), (0xc6, 0x28, 0x28)   # capkit's own bar


def start_xvfb(size):
    proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", size, "-nolisten", "tcp"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return proc, ":" + proc.stdout.readline().strip()


def grab(display_name, box=None):
    from PIL import Image
    from Xlib import X, display
    d = display.Display(display_name)
    try:
        root = d.screen().root
        g = root.get_geometry()
        x, y, w, h = box or (0, 0, g.width, g.height)
        # What of the box is on the screen: a 1:1 view of a larger agent screen reaches past the desktop's edge
        x, y = max(0, x), max(0, y)
        w, h = min(w, g.width - x), min(h, g.height - y)
        raw = root.get_image(x, y, w, h, X.ZPixmap, 0xFFFFFFFF)
        return Image.frombytes("RGB", (w, h), raw.data, "raw", "BGRX")
    finally:
        d.close()


def has(image, rgb, tolerance=60):
    return any(sum(abs(a - b) for a, b in zip(px, rgb)) < tolerance for px in image.getdata())


def windows(display_name):
    from Xlib import X, Xatom, display
    d = display.Display(display_name)
    try:
        root, out = d.screen().root, {}
        for wid in root.get_full_property(d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType).value:
            w = d.create_resource_object("window", wid)
            name = w.get_full_property(d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING")) or \
                w.get_full_property(Xatom.WM_NAME, X.AnyPropertyType)
            raw = name.value if isinstance(name.value, bytes) else name.value.encode("latin-1")
            ext = w.get_full_property(d.intern_atom("_NET_FRAME_EXTENTS"), X.AnyPropertyType)
            g, at = w.get_geometry(), w.translate_coords(root, 0, 0)
            try:
                title = raw.decode("utf-8")
            except UnicodeDecodeError:
                title = raw.decode("latin-1")          # ICCCM STRING (xterm); Xephyr puts UTF-8 bytes there
            out[title] = dict(id=wid, x=-at.x, y=-at.y, w=g.width, h=g.height,
                                                       extents=list(ext.value) if ext else [0, 0, 0, 0])
        return out
    finally:
        d.close()


def stacking(display_name):
    """Window manager's managed windows, ordered from bottom to top."""
    from Xlib import X, display
    d = display.Display(display_name)
    try:
        prop = d.screen().root.get_full_property(d.intern_atom("_NET_CLIENT_LIST_STACKING"), X.AnyPropertyType)
        return [int(wid) for wid in prop.value] if prop else []
    finally:
        d.close()


@unittest.skipUnless(all(map(os.path.isfile, (CHROME, SANDBOX, CAPKIT))), "needs Chromium, visual-sandbox and capkit")
class OneView(unittest.TestCase):
    def setUp(self):
        self.procs, self.boxes = [], []
        host_proc, self.host = start_xvfb("3840x2160x24")
        desk_proc, self.desk = start_xvfb("2560x1440x24")
        self.procs += [host_proc, desk_proc]
        for display_name in (self.host, self.desk):
            self.procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC],
                                               env={**os.environ, "DISPLAY": display_name}, stderr=subprocess.DEVNULL))
        self.evidence = Path(os.environ.get("EVIDENCE_DIR") or tempfile.mkdtemp())
        self.run = Path(tempfile.mkdtemp(prefix="run-", dir=self.evidence))
        # The whole 4K screen, fixed: this test is about one view of every agent GUI, with a one-size sandbox
        # (1600x1000) among the cards (the view's own size is test_screen_host.py's).
        settings = self.settings = Path(tempfile.mkdtemp()) / "screen.json"
        settings.write_text(json.dumps({"resolution": "3840x2160", "scale": 100, "seq": 1, "history": []}))
        os.environ.update(XDG_RUNTIME_DIR=str(self.run), OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=self.host,
                          OPENCODE_AGENT_CONTROL_BAR=str(HERE / "control_bar.py"),
                          OPENCODE_AGENT_SCREEN_SETTINGS=str(settings),
                          OPENCODE_SCREEN_JOURNAL=tempfile.mkdtemp())     # the recorder and steps write here, never the real journal
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        self.events = self.run / "events.jsonl"
        view_env = {**os.environ, "DISPLAY": self.desk, "OPENCODE_AGENT_DISPLAY": self.host, "OPENCODE_AGENT_XAUTHORITY": ""}
        with (self.evidence / "agent-screens.log").open("wb") as output:
            self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(HERE / "agent_screens.py"), "--private", self.host,
                                                "--private-auth", "", "--desktop", self.desk, "--run-dir", str(self.run / "screens"),
                                                "--log", str(self.events), "--view", str(HERE / "opencode-agent-view")],
                                               env=view_env, stdout=output, stderr=subprocess.STDOUT))

    def tearDown(self):
        for box in self.boxes:
            box.close()
        for proc in reversed(self.procs):
            proc.terminate()
        subprocess.run(["pkill", "-f", f"x11vnc -display {self.host}"], capture_output=True)   # this namespace only
        subprocess.run(["pkill", "-f", "vncviewer.*127.0.0.1"], capture_output=True)

    def open_sandbox(self):
        spec = importlib.util.spec_from_file_location("sandbox_for_view", SANDBOX)
        m = importlib.util.module_from_spec(spec)
        sys.path.insert(0, os.path.dirname(SANDBOX))
        spec.loader.exec_module(m)
        page = "data:text/html,<title>sandbox page</title><body style='margin:0;height:100vh;background:%23dbeafe'>sandbox"
        m.t_open({"gui": True, "title": "Apple 选配", "startup_seconds": 6, "width": 1600, "height": 1000, "command": [
            CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run", "--disable-gpu",
            "--window-size=1600,1000", "--window-position=0,0", page]})
        box = next(iter(m.SANDBOXES.values()))
        self.boxes.append(box)
        return m, box

    def open_capkit(self):
        session = Path(tempfile.mkdtemp(prefix="capkit-", dir=self.evidence))
        env = {**os.environ, "DISPLAY": self.host}
        xclock = shutil.which("xclock")
        self.assertIsNotNone(xclock, "the integration test needs xclock")
        number = next(n for n in range(460, 520)
                      if not os.path.exists(f"/tmp/.X11-unix/X{n}") and not os.path.exists(f"/tmp/.X{n}-lock"))
        log = self.evidence / "capkit-host.log"
        with log.open("wb") as output:
            self.procs.append(subprocess.Popen(
                [sys.executable, "-B", CAPKIT, "--session", str(session), "--display", str(number), "--host-display", self.host,
                 "--host-xauthority", "", "--width", "1600", "--height", "900", "--scale", "1", "--title", "GIMP · poster",
                 "--", xclock, "-update", "1"], env=env, stdout=output, stderr=subprocess.STDOUT))
        deadline = time.time() + 20
        while not (session / "gui.json").exists() and self.procs[-1].poll() is None and time.time() < deadline:
            time.sleep(0.2)
        xephyr_log = session / "xephyr.log"
        details = log.read_text(errors="replace") + (xephyr_log.read_text(errors="replace") if xephyr_log.exists() else "")
        self.assertTrue((session / "gui.json").exists(), f"capkit gui_host did not start: {details}")
        return session

    def cards(self, titles, timeout=20):
        deadline = time.time() + timeout
        while True:
            wins = windows(self.host)
            found = {t: (next((v for k, v in wins.items() if k == t or k.startswith(t + " [")), None), wins.get("控制 · " + t))
                     for t in titles}
            if all(w and b and b["x"] == w["x"] and b["y"] + b["h"] == w["y"] and b["w"] == w["w"]
                   and w["extents"] == [0, 0, 0, 0] for w, b in found.values()):
                return found, wins
            if time.time() > deadline:
                self.fail(f"cards not formed: {wins}")
            time.sleep(0.4)

    def show(self, win):
        """Put a window on the stage as a click on its picture in the side panel does, and wait until it is there
        and the view has it."""
        stage.request("select", self.settings.with_name("panel.json"), wid=win["id"])
        self.on_stage(win)

    def on_stage(self, win, timeout=10):
        deadline = time.time() + timeout
        while stage.read_state(self.settings.with_name("stage.json"))["selected"] != win["id"]:
            self.assertLess(time.time(), deadline, f"not on the stage: {win}")
            time.sleep(0.2)
        time.sleep(3)

    def viewer(self, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            wins = windows(self.desk)
            title = next((k for k in wins if "TigerVNC" in k), None)
            if title:
                return wins[title]
            time.sleep(0.3)
        self.fail(f"no Agent 屏幕 view on the desktop: {windows(self.desk)}")

    def test_a_sandbox_and_a_capkit_gui_in_one_view_with_who_holds_them(self):
        m, box = self.open_sandbox()
        session = self.open_capkit()
        self.xterm_log = self.run / "xterm.log"
        chrome_like = subprocess.Popen(["xterm", "-T", "agent chrome · example.com", "-geometry", "120x30", "-e", "sleep", "120"],
                                       env={**os.environ, "DISPLAY": self.host}, stderr=open(self.xterm_log, "wb"))
        self.procs.append(chrome_like)
        # Labeled cards, each with the stage to itself (the window without a bar keeps its own title bar).
        deadline = time.time() + 15
        while True:
            found, wins = self.cards([box.label, "GIMP · poster"])
            if "agent chrome · example.com" in wins or time.time() > deadline:
                break
            time.sleep(0.4)
        self.assertIn("agent chrome · example.com", wins, (list(wins), self.xterm_log.read_text()[-400:]))
        self.assertNotEqual(wins["agent chrome · example.com"]["extents"], [0, 0, 0, 0])
        panel = wins["Agent 屏幕 · 侧栏"]
        for title in (box.label, "GIMP · poster"):
            win, bar = found[title]
            self.assertTrue(bar["y"] == 0 and win["x"] >= panel["w"] and win["x"] + win["w"] <= 3840
                            and win["y"] + win["h"] <= 2160, (title, win, bar))

        # Who holds each, on the agent screen and in the Agent 屏幕 view on the user's desktop, as each is put on
        # the stage (the other one's bar is under the curtain with its window).
        view = self.viewer()
        swin, sbar = found[box.label]
        cwin, cbar = found["GIMP · poster"]
        self.show(swin)
        self.assertTrue(has(grab(self.host, (sbar["x"], sbar["y"], sbar["w"], sbar["h"])), GREEN))
        cover = windows(self.host)["Agent 屏幕 · 幕布"]["id"]
        order = stacking(self.host)
        self.assertLess(order.index(cbar["id"]), order.index(cover), "the capkit bar must be below the curtain")
        self.assertLess(order.index(cover), order.index(sbar["id"]), "the sandbox bar must be above the curtain")
        shot = grab(self.desk, (view["x"], view["y"], view["w"], view["h"]))
        shot.save(self.evidence / "view-sandbox-agent.png")
        sandbox_agent = shot.copy()
        self.assertTrue(has(shot.crop((panel["w"], 0, shot.width, min(60, shot.height))), GREEN, 20),
                        "the view does not show the sandbox's bar")
        self.show(cwin)
        grab(self.host).save(self.evidence / "host-capkit-agent.png")
        self.assertTrue(has(grab(self.host, (cbar["x"], cbar["y"], cbar["w"], cbar["h"])), CAPKIT_GREEN))
        order = stacking(self.host)
        self.assertLess(order.index(sbar["id"]), order.index(cover), "the sandbox bar must be below the curtain")
        self.assertLess(order.index(cover), order.index(cbar["id"]), "the capkit bar must be above the curtain")
        shot = grab(self.desk, (view["x"], view["y"], view["w"], view["h"]))
        shot.save(self.evidence / "view-capkit-agent.png")
        from PIL import ImageChops
        area = (panel["w"], min(60, shot.height), shot.width, shot.height)
        difference = ImageChops.difference(sandbox_agent.crop(area), shot.crop(area)).convert("L").point(lambda n: 255 if n > 24 else 0)
        self.assertGreater(difference.histogram()[255], difference.width * difference.height * 0.05,
                           "the viewer's stage stayed on the sandbox")
        self.assertTrue(has(shot.crop((panel["w"], 0, shot.width, min(60, shot.height))), GREEN, 20),
                        "the view does not show the capkit GUI's bar")

        # The agent asks the user for a step: the user is told on their desktop (once), and its window comes on the
        # stage with the request on its bar.
        m.t_control({"sandbox_id": box.id, "mode": "human", "reason": "请在页面上登录"})
        deadline = time.time() + 6
        while time.time() < deadline and '"help_requested"' not in self.events.read_text():
            time.sleep(0.2)
        asked = [json.loads(line) for line in self.events.read_text().splitlines() if '"help_requested"' in line]
        self.assertEqual([(e["title"], e["reason"]) for e in asked], [(box.label, "请在页面上登录")])
        self.on_stage(swin)
        moved = [json.loads(line) for line in self.events.read_text().splitlines() if '"stage_changed"' in line][-1]
        self.assertEqual((moved["by"], moved["to"]), ("agent", box.label))

        # Clicking into the sandbox takes nothing (2026-11-09: only the buttons change hands; the window is shielded
        # while the agent holds it). The user takes over both with their bars: the sandbox's 「完成，交还 Agent」 ends
        # the agent's request, then its 「我来操作」 takes it; the capkit session through its bar's state file.
        m.t_control({"sandbox_id": box.id, "mode": "agent"})
        time.sleep(1.0)
        for _ in range(2):
            subprocess.run(["xdotool", "mousemove", str(swin["x"] + 700), str(swin["y"] + 500), "click", "1"],
                           env={**os.environ, "DISPLAY": self.host})
            time.sleep(0.5)
        time.sleep(1.0)
        self.assertEqual(m.read_control(box)["mode"], "agent")
        subprocess.run(["xdotool", "mousemove", str(sbar["x"] + sbar["w"] - 26), str(sbar["y"] + sbar["h"] // 2), "click",
                        "1"], env={**os.environ, "DISPLAY": self.host})
        (session / "control.json").write_text(json.dumps({"mode": "human", "by": "human-bar", "ts": time.time()}))
        deadline = time.time() + 6
        while time.time() < deadline and m.read_control(box).get("by") != "human-bar":
            time.sleep(0.2)
        self.assertEqual((m.read_control(box)["mode"], m.read_control(box)["by"]), ("human", "human-bar"))
        with self.assertRaises(m.ToolError) as refused:
            view_id = json.loads(m.t_screenshot({"sandbox_id": box.id})[0]["text"])["image"]["view_id"]
            m.t_click({"sandbox_id": box.id, "view_id": view_id, "x": 100, "y": 100})
        self.assertEqual(refused.exception.code, "USER_TOOK_OVER")
        time.sleep(3)
        shot = grab(self.desk, (view["x"], view["y"], view["w"], view["h"]))
        shot.save(self.evidence / "view-sandbox-user.png")
        self.assertTrue(has(shot.crop((panel["w"], 0, shot.width, min(60, shot.height))), RED, 20),
                        "the view does not show the sandbox taken over")
        self.show(cwin)
        shot = grab(self.desk, (view["x"], view["y"], view["w"], view["h"]))
        shot.save(self.evidence / "view-capkit-user.png")
        self.assertTrue(has(shot.crop((panel["w"], 0, shot.width, min(60, shot.height))), RED, 20),
                        "the view does not show the capkit GUI taken over")
        grab(self.host).resize((1920, 1080)).save(self.evidence / "agent-screen.png")
        events = [json.loads(line) for line in self.events.read_text().splitlines()]
        self.assertEqual(sum(1 for e in events if e["event"] == "view_opened"), 1, events)


if __name__ == "__main__":
    unittest.main()
