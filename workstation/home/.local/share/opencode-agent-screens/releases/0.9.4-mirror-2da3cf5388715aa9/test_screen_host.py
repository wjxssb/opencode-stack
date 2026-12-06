"""The screen as a whole on real X servers (run under unshare --user --pid): a 4K Xvfb agent screen with its window
manager and the tiler, a stand-in for the Agent 屏幕 window on a throwaway desktop (an xterm whose pid the view's
state names, its stream marked as following resizes), plain windows, a one-size Xephyr window and the side panel
with the screen's settings.

2026-11-09, the user: the view was small and blurred, windows overlapped, and neither they nor an agent could change
the resolution or the scale; every change must be recorded."""
import json, os, sqlite3, subprocess, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_view_host import OPENBOX_RC, grab, has, start_xvfb, windows  # noqa: E402

import screen_settings  # noqa: E402

BLUE = (0x3b, 0x82, 0xf6)          # the chosen resolution in the side panel's settings
PANEL = "Agent 屏幕 · 侧栏"


def size_of(display_name):
    out = subprocess.run(["xdpyinfo", "-display", display_name], capture_output=True, text=True).stdout
    return tuple(int(v) for v in out.split("dimensions:")[1].split()[0].split("x"))


class Screen(unittest.TestCase):
    def setUp(self):
        self.procs = []
        host_proc, self.host = start_xvfb("3840x2160x24")
        desk_proc, self.desk = start_xvfb("2560x1440x24")
        self.procs += [host_proc, desk_proc]
        for display_name in (self.host, self.desk):
            self.procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC],
                                               env={**os.environ, "DISPLAY": display_name}, stderr=subprocess.DEVNULL))
        self.tmp = Path(tempfile.mkdtemp())
        self.evidence = Path(os.environ.get("EVIDENCE_DIR") or self.tmp)
        self.settings = self.tmp / "screen.json"
        self.journal = self.tmp / "journal"
        self.events = self.tmp / "events.jsonl"
        self.layout = self.tmp / "layout.json"
        os.environ.update(XDG_RUNTIME_DIR=str(self.tmp), OPENCODE_AGENT_SCREEN_SETTINGS=str(self.settings),
                          OPENCODE_SCREEN_JOURNAL=str(self.journal), OPENCODE_AGENT_PANEL_LAYOUT=str(self.layout))
        # The view's state as opencode-agent-view leaves it: the viewer's pid (an xterm on the desktop standing in for
        # TigerVNC) and the stream's (a process whose command line says -xrandr, as x11vnc's does).
        view = self.tmp / ("opencode-agent-view" + self.host.replace(":", "-"))
        view.mkdir()
        self.viewer = subprocess.Popen(["xterm", "-T", "stand-in viewer - TigerVNC", "-geometry", "80x24",
                                        "-e", "sleep", "600"], env={**os.environ, "DISPLAY": self.desk},
                                       stderr=subprocess.DEVNULL)
        stream = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)", "-xrandr", "resize"])
        self.procs += [self.viewer, stream]
        (view / "viewer.pid").write_text(str(self.viewer.pid))
        (view / "server.pid").write_text(str(stream.pid))
        stub = self.tmp / "view"
        stub.write_text("#!/bin/sh\nexit 0\n")                 # --status: open; --background: nothing to open
        stub.chmod(0o755)
        self.procs.append(subprocess.Popen(
            [sys.executable, "-I", "-B", str(HERE / "agent_screens.py"), "--private", self.host, "--private-auth", "",
             "--desktop", self.desk, "--run-dir", str(self.tmp / "screens"), "--log", str(self.events), "--view",
             str(stub), "--no-recorder"], env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    def tearDown(self):
        for proc in reversed(self.procs):
            proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def until(self, check, timeout=15, what=""):
        deadline = time.time() + timeout
        while True:
            try:
                value = check()
            except (AttributeError, ConnectionError, OSError):     # the window manager is still coming up
                value = None
            if value:
                return value
            if time.time() > deadline:
                self.fail(f"timed out: {what} {windows(self.host)}")
            time.sleep(0.3)

    def window(self, title, display_name=None):
        return next((w for k, w in windows(display_name or self.host).items() if k.startswith(title)), None)

    def frames(self):
        """Every managed window as its frame box (decoration included), by title."""
        out = {}
        for title, w in windows(self.host).items():
            left, right, top, bottom = w["extents"]
            out[title] = (w["x"] - left, w["y"] - top, w["w"] + left + right, w["h"] + top + bottom)
        return out

    def journal_rows(self):
        db = sqlite3.connect(self.journal / "journal.db")
        try:
            return [json.loads(data) for (data,) in db.execute("SELECT data FROM event WHERE kind='screen' ORDER BY id")]
        finally:
            db.close()

    def click(self, box):
        # As a hand does it: the pointer arrives, then the button goes down (a tooltip of where it rested is gone)
        env = {**os.environ, "DISPLAY": self.host}
        subprocess.run(["xdotool", "mousemove", str(box[0] + box[2] // 2), str(box[1] + box[3] // 2)], env=env)
        time.sleep(0.4)
        subprocess.run(["xdotool", "click", "1"], env=env)
        time.sleep(0.8)

    def test_the_screen_follows_the_view_every_card_has_the_stage_and_every_change_is_recorded(self):
        # The side panel runs down the left edge; the first scale is the monitor's (a virtual desktop: 100).
        panel = self.until(lambda: self.window(PANEL), what="side panel")
        self.assertEqual((panel["x"], panel["y"]), (0, 0))
        self.assertEqual(screen_settings.read(self.settings)["scale"], 100)

        # The view's window is resized: the screen takes its size, 1:1, once it held for two looks.
        desk = {**os.environ, "DISPLAY": self.desk}
        viewer = self.until(lambda: subprocess.run(["xdotool", "search", "--name", "stand-in viewer"], env=desk,
                                                   capture_output=True, text=True).stdout.split(), what="stand-in")[0]
        subprocess.run(["xdotool", "windowsize", viewer, "1600", "900"], env=desk)
        time.sleep(0.5)
        shell = subprocess.run(["xdotool", "getwindowgeometry", "--shell", viewer], env=desk, capture_output=True,
                               text=True).stdout
        geometry = dict(line.split("=", 1) for line in shell.split() if "=" in line)
        want = screen_settings.fit((int(geometry["WIDTH"]), int(geometry["HEIGHT"])), (3840, 2160))  # xterm keeps cells
        self.until(lambda: size_of(self.host) == want, what=f"screen follows the view to {want}")
        resized = [json.loads(line) for line in self.events.read_text().splitlines() if '"screen_resized"' in line]
        self.assertEqual((resized[-1]["from"], resized[-1]["to"], resized[-1]["by"]),
                         ("3840x2160", f"{want[0]}x{want[1]}", "viewer"))
        self.assertIn("screen_resized", [row["change"] for row in self.journal_rows()])

        # Three plain windows and a one-size Xephyr screen: each has the stage beside the panel to itself, whole and on
        # the screen, whatever the number of windows; the Xephyr window keeps its size.
        env = {**os.environ, "DISPLAY": self.host}
        for title in ("card one", "card two", "card three"):
            self.procs.append(subprocess.Popen(["xterm", "-T", title, "-e", "sleep", "600"], env=env,
                                               stderr=subprocess.DEVNULL))
        number = next(n for n in range(530, 560)
                      if not os.path.exists(f"/tmp/.X11-unix/X{n}") and not os.path.exists(f"/tmp/.X{n}-lock"))
        self.procs.append(subprocess.Popen(["Xephyr", f":{number}", "-screen", "500x300", "-title", "fixed box",
                                            "-nolisten", "tcp"], env=env, stderr=subprocess.DEVNULL))

        def staged():
            boxes = self.frames()
            cards = {t: b for t, b in boxes.items() if t.startswith("card ")}
            panel, curtain = boxes.get(PANEL), boxes.get("Agent 屏幕 · 幕布")
            if len(cards) < 3 or "fixed box" not in boxes or not panel or not curtain:
                return None
            area = (panel[2], 0, want[0] - panel[2], want[1])
            whole = all((x, y) == area[:2] and area[2] - 20 <= w <= area[2] and area[3] - 30 <= h <= area[3]
                        for x, y, w, h in cards.values())                    # an xterm keeps whole character cells
            x, y, w, h = boxes["fixed box"]
            inside = x >= area[0] and y >= 0 and x + w <= want[0] and y + h <= want[1]
            return cards if panel[:2] == (0, 0) and panel[3] == want[1] and curtain == area and whole and inside else None

        self.until(staged, timeout=25, what="every card has the whole stage")
        box = windows(self.host)["fixed box"]
        self.assertEqual((box["w"], box["h"]), (500, 300))
        grab(self.host).save(self.evidence / "stage-follow.png")

        # An agent fixes the resolution, with its reason: applied, journaled, and the panel marks the chosen size.
        screen_settings.change(self.settings, by="agent", who="lease:test", reason="页面需要更宽的视口",
                               resolution="1920x1080")
        self.until(lambda: size_of(self.host) == (1920, 1080), what="fixed resolution applied")
        rows = self.until(lambda: [r for r in self.journal_rows() if r.get("what") == "resolution"], what="journaled")
        self.assertEqual((rows[-1]["by"], rows[-1]["from"], rows[-1]["to"], rows[-1]["reason"]),
                         ("agent", "follow", "1920x1080", "页面需要更宽的视口"))
        time.sleep(1.5)
        before = self.window(PANEL)
        self.assertEqual((before["x"], before["y"], before["h"]), (0, 0, 1080))
        # The settings open at the panel's foot: the chosen size is marked.
        self.click(json.loads(self.layout.read_text())["summary"])
        sizes = self.until(lambda: json.loads(self.layout.read_text())["sizes"], what="the settings opened")
        time.sleep(1.0)
        sizes = json.loads(self.layout.read_text())["sizes"]
        self.assertTrue(has(grab(self.host, tuple(sizes["1920x1080"])), BLUE))
        self.assertFalse(has(grab(self.host, tuple(sizes["2560x1440"])), BLUE))
        # The view no longer decides the size while a resolution is fixed.
        subprocess.run(["xdotool", "windowsize", viewer, "1400", "800"], env=desk)
        time.sleep(3)
        self.assertEqual(size_of(self.host), (1920, 1080))

        # A resize not made by agent-screens (the launcher opening the view) is journaled too, then the fixed
        # resolution comes back.
        subprocess.run([sys.executable, "-I", "-B", str(HERE / "screen_settings.py"), "--apply-size", "1600x1000"],
                       env={**os.environ, "DISPLAY": self.host}, capture_output=True)
        self.until(lambda: size_of(self.host) == (1920, 1080), what="fixed resolution back")
        other = self.until(lambda: [r for r in self.journal_rows() if r.get("by") == "other"], what="other resize")
        self.assertEqual((other[-1]["from"], other[-1]["to"]), ("1920x1080", "1600x1000"))

        # The interface scale: the panel keeps its size (its buttons stay under the pointer: 2026-11-09, live, a
        # second click after A+ on the screen bar hit 3840×2160), so the stage and every window keep theirs.
        before = (before["x"], before["w"], before["h"])
        screen_settings.change(self.settings, by="user", who="side-panel", scale=200)
        time.sleep(2.0)
        panel = self.window(PANEL)
        self.assertEqual((panel["x"], panel["w"], panel["h"]), before)
        grab(self.host).save(self.evidence / "fixed-1920x1080-200.png")
        changes = self.until(lambda: [(r["by"], r["to"]) for r in self.journal_rows() if r.get("what") == "scale"
                                      ] if len([r for r in self.journal_rows() if r.get("what") == "scale"]) >= 2 else None,
                             what="scale change journaled")
        self.assertEqual(changes, [("default", 100), ("user", 200)])
        self.assertEqual(screen_settings.read(self.settings)["monitor_scale"], 100)

        # A click on a size in the panel: the user's choice, applied and journaled as theirs.
        self.click(json.loads(self.layout.read_text())["sizes"]["2560x1440"])
        self.until(lambda: size_of(self.host) == (2560, 1440), what="the size clicked in the panel")
        rows = self.until(lambda: [r for r in self.journal_rows() if r.get("what") == "resolution"
                                   and r.get("to") == "2560x1440"], what="journaled")
        self.assertEqual((rows[-1]["by"], rows[-1]["who"], rows[-1]["from"]), ("user", "side-panel", "1920x1080"))
        self.until(lambda: self.window(PANEL)["h"] == 1440, what="the panel follows the screen's height")


class Apart(unittest.TestCase):
    """A tiler on a test's X server started without naming any state, as tests elsewhere did until 2026-11-10 (their
    tilers wrote copies of the settings history and resizes "by user" into the user's screen journal): its settings,
    journal, events and recorder stay in its run dir; the user's home (a stand-in here) gets none of them."""

    def test_a_tiler_on_another_screen_writes_nothing_of_the_users(self):
        procs = []
        self.addCleanup(lambda: [p.terminate() for p in reversed(procs)])
        host_proc, host = start_xvfb("2560x1440x24")
        desk_proc, desk = start_xvfb("1920x1080x24")
        procs += [host_proc, desk_proc]
        tmp = Path(tempfile.mkdtemp())
        home = tmp / "home"
        home.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("OPENCODE_")}
        env.update(HOME=str(home), XDG_RUNTIME_DIR=str(tmp))
        procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC], env={**env, "DISPLAY": host},
                                      stderr=subprocess.DEVNULL))
        stub = tmp / "view"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
        run = tmp / "screens"
        procs.append(subprocess.Popen(
            [sys.executable, "-I", "-B", str(HERE / "agent_screens.py"), "--private", host, "--private-auth", "",
             "--desktop", desk, "--run-dir", str(run), "--view", str(stub)], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        procs.append(subprocess.Popen(["xterm", "-T", "card", "-geometry", "100x30", "-e", "sleep", "600"],
                                      env={**env, "DISPLAY": host}, stderr=subprocess.DEVNULL))
        self.host = host

        def journaled():
            try:
                db = sqlite3.connect(f"file:{run / 'journal' / 'journal.db'}?mode=ro", uri=True)
                try:
                    kinds = {kind for (kind,) in db.execute("SELECT kind FROM event")}
                finally:
                    db.close()
            except sqlite3.Error:
                return None
            return {"screen", "window"} <= kinds        # the tiler's first scale; the recorder seeing the card

        self.until(journaled, timeout=30, what="the tiler and the recorder journal into the run dir")
        bar = None
        deadline = time.time() + 15
        while bar is None and time.time() < deadline:
            bar = next((w for k, w in windows(host).items() if k.startswith(PANEL)), None)
            time.sleep(0.3)
        self.assertIsNotNone(bar, "the side panel runs on the run dir's settings")
        self.assertTrue((run / "stage.json").exists())
        self.assertEqual(screen_settings.read(run / "screen.json")["scale"], 100)
        self.assertIn('"screen_setting"', (run / "events.jsonl").read_text())
        self.assertEqual(sorted(str(p.relative_to(home)) for p in home.rglob("*")
                                if "opencode" in str(p.relative_to(home))), [])

    until = Screen.until


class Backdrop(unittest.TestCase):
    """2026-11-10, the user, switching the resolution: "花屏". The backdrop is a picture as large as the screen; after
    the screen grew, the X server repeated the old one like a tile (its title twice across and twice down) until the
    new one was drawn, a second later; and the curtain kept whatever background it was first drawn with. The empty
    screen's mark is one symbol in the middle of the stage (2026-11-12; it was a title and four lines near the bottom):
    a step brighter than the background, whose green never passes 34."""

    def test_a_screen_that_grows_never_shows_the_old_backdrop_repeated(self):
        from Xlib import X, display
        procs = []
        self.addCleanup(lambda: [p.terminate() for p in reversed(procs)])
        host_proc, host = start_xvfb("3840x2160x24")
        desk_proc, desk = start_xvfb("1280x800x24")
        procs += [host_proc, desk_proc]
        tmp = Path(tempfile.mkdtemp())
        settings = tmp / "screen.json"
        settings.write_text(json.dumps({"resolution": "1920x1080", "scale": 150, "monitor_scale": 150, "seq": 1, "history": []}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("OPENCODE_") and k != "XAUTHORITY"}
        env.update(XDG_RUNTIME_DIR=str(tmp), DISPLAY=host, OPENCODE_AGENT_SCREEN_SETTINGS=str(settings),
                   OPENCODE_SCREEN_JOURNAL=str(tmp / "journal"))
        procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC], env=env, stderr=subprocess.DEVNULL))
        time.sleep(0.8)
        stub = tmp / "view"
        stub.write_text("#!/bin/sh\nexit 1\n")
        stub.chmod(0o755)
        procs.append(subprocess.Popen(
            [sys.executable, "-I", "-B", str(HERE / "agent_screens.py"), "--private", host, "--private-auth", "",
             "--desktop", desk, "--run-dir", str(tmp / "screens"), "--view", str(stub), "--no-recorder"], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        d = display.Display(host)
        self.addCleanup(d.close)
        root = d.screen().root
        size = lambda: (root.get_geometry().width, root.get_geometry().height)  # noqa: E731

        def brightest(x, y, w, h):
            return max(root.get_image(x, y, w, h, X.ZPixmap, 0xFFFFFFFF).data[1::4])

        # The empty screen's symbol sits in the middle of the stage (right of the 288-pixel side panel): 180 pixels
        # at 150%, around (1104, 540) on 1920x1080, around (2064, 1080) on 3840x2160.
        MARK = 45
        old, new = (1024, 460, 160, 160), (1984, 1000, 160, 160)
        deadline = time.time() + 20
        while (size() != (1920, 1080) or brightest(*old) < MARK) and time.time() < deadline:
            time.sleep(0.3)
        self.assertGreater(brightest(*old), MARK, "the backdrop's symbol is not where this test looks for it")
        # The screen grows: at no look is that symbol still there (the old picture, repeated), and the new one comes.
        screen_settings.change(settings, by="user", who="test", resolution="3840x2160")
        repeated, started = [], time.time()
        while time.time() - started < 5:
            if size() == (3840, 2160) and brightest(*old) > MARK:
                repeated.append(round(time.time() - started, 2))
            time.sleep(0.05)
        self.assertEqual(size(), (3840, 2160))
        self.assertEqual(repeated, [])
        self.assertGreater(brightest(*new), MARK, "the new backdrop was not drawn")

        # With a card on the stage the curtain shows the screen's background: after another change of size it is one
        # even shade from top to bottom, not the earlier picture's shades starting over part of the way down.
        number = next(n for n in range(560, 590)
                      if not os.path.exists(f"/tmp/.X11-unix/X{n}") and not os.path.exists(f"/tmp/.X{n}-lock"))
        procs.append(subprocess.Popen(["Xephyr", f":{number}", "-screen", "500x300", "-title", "small card", "-nolisten", "tcp"],
                                      env=env, stderr=subprocess.DEVNULL))
        deadline = time.time() + 20
        while "Agent 屏幕 · 幕布" not in windows(host) and time.time() < deadline:
            time.sleep(0.3)
        screen_settings.change(settings, by="user", who="test", resolution="2560x1440")
        deadline = time.time() + 10
        while size() != (2560, 1440) and time.time() < deadline:
            time.sleep(0.2)
        screen_settings.change(settings, by="user", who="test", resolution="3840x2160")
        deadline = time.time() + 10
        while size() != (3840, 2160) and time.time() < deadline:
            time.sleep(0.2)
        time.sleep(3.0)
        left = windows(host)["Agent 屏幕 · 幕布"]["x"] + 6
        if os.environ.get("EVIDENCE_DIR"):
            grab(host).resize((1280, 720)).save(Path(os.environ["EVIDENCE_DIR"]) / "backdrop-curtain.png")
        shade = lambda y: root.get_image(left, y, 1, 1, X.ZPixmap, 0xFFFFFFFF).data[2]  # noqa: E731
        for y in (1075, 1435):                              # where a 1080 or 1440 pixel high picture would start over
            self.assertLessEqual(abs(shade(y) - shade(y + 12)), 2, (y, shade(y), shade(y + 12)))
        self.assertGreater(shade(2100), shade(60))           # one gradient over the whole height
        far = root.get_image(3700, 2000, 40, 40, X.ZPixmap, 0xFFFFFFFF).data
        self.assertLess(max(far[1::4]), 60, "the part of the stage the screen gained is not drawn")


if __name__ == "__main__":
    unittest.main()
