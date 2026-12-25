"""Every change on the agent screen is recorded, from several angles and with its cause (run under unshare --user
--pid): a 4K Xvfb agent screen with its window manager, the tiler, the recorder, and a sandbox-like card (Xephyr
with this release's control bar)."""
import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from agent_screens import BAR_PREFIX, PANEL_TITLE, open_display, read_windows  # noqa: E402
from screen_journal import Journal  # noqa: E402

OPENBOX_RC = os.path.expanduser("~/.config/opencode-browser-private-display/openbox-rc.xml")
TITLE = "录制测试 · sbx_0123abcd"
LOWER = "甲 · sbx_0000000a"     # OnTopHost: the window with the bar
UPPER = "乙 · sbx_0000000b"     # ... and the one under that bar, over the first window


def start_xvfb(size):
    proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", size, "-nolisten", "tcp"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return proc, ":" + proc.stdout.readline().strip()


def free_display():
    return next(n for n in range(460, 520) if not os.path.exists(f"/tmp/.X11-unix/X{n}") and not os.path.exists(f"/tmp/.X{n}-lock"))


def wait_for(probe, seconds=10.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        found = probe()
        if found:
            return found
        time.sleep(0.2)
    return probe()


def windows_on(display):
    """{title: Win} of the managed windows on a test screen (frames, with where the client sits in extents)."""
    d, atoms = open_display(display, "")
    try:
        return {w.title: w for w in read_windows(d, atoms).values()}
    finally:
        d.close()


def pixels(display, rect):
    from Xlib import X, display as xdisplay
    d = xdisplay.Display(display)
    try:
        return d.screen().root.get_image(*rect, X.ZPixmap, 0xFFFFFFFF).data
    finally:
        d.close()


def overlap(a, b):
    x0, y0, x1, y1 = max(a[0], b[0]), max(a[1], b[1]), min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    return (x0, y0, x1 - x0, y1 - y0) if x1 > x0 and y1 > y0 else None


def rect(win):
    return win.x, win.y, win.w, win.h


class RecorderHost(unittest.TestCase):
    def setUp(self):
        self.procs = []
        host_proc, self.host = start_xvfb("3840x2160x24")
        desk_proc, desk = start_xvfb("1280x800x24")
        self.procs += [host_proc, desk_proc]
        self.env = {**os.environ, "DISPLAY": self.host, "NO_AT_BRIDGE": "1", "GSETTINGS_BACKEND": "memory",
                    "OPENCODE_AGENT_SCREEN_SETTINGS": str(Path(tempfile.mkdtemp()) / "screen.json")}  # not the user's
        self.procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC], env=self.env, stderr=subprocess.DEVNULL))
        self.session = Path(tempfile.mkdtemp())
        self.write("control.json", mode="agent", by="start")
        self.nested = f":{free_display()}"
        self.procs.append(subprocess.Popen(["Xephyr", self.nested, "-screen", "1200x800", "-nolisten", "tcp", "-no-host-grab",
                                            "-title", TITLE], env=self.env, stderr=subprocess.DEVNULL))
        time.sleep(1.5)
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(HERE / "control_bar.py"), "--session",
                                            str(self.session), "--title", TITLE], env=self.env, stderr=subprocess.DEVNULL))
        run = Path(tempfile.mkdtemp())
        view = run / "view"
        view.write_text("#!/bin/sh\nexit 0\n")
        view.chmod(0o755)
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(HERE / "agent_screens.py"), "--private", self.host,
                                            "--private-auth", "", "--desktop", desk, "--run-dir", str(run / "screens"),
                                            "--log", str(run / "events.jsonl"), "--view", str(view), "--no-recorder"],
                                           env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.journal_dir = tempfile.mkdtemp()

        def laid_out():                    # the card is on the stage, under its bar, before recording starts
            wins = windows_on(self.host)
            panel, card, bar = wins.get(PANEL_TITLE), wins.get(TITLE), wins.get(BAR_PREFIX + TITLE)
            return panel and card and bar and card.x >= panel.w and (bar.x, bar.y + bar.h) == (card.x, card.y)
        self.assertTrue(wait_for(laid_out, 20), windows_on(self.host))
        time.sleep(1.0)
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(HERE / "agent_recorder.py"), "--display", self.host,
                                            "--auth", "", "--journal", self.journal_dir], env=self.env,
                                           stderr=open(run / "recorder.err", "wb")))
        self.err = run / "recorder.err"
        time.sleep(1.5)

    def tearDown(self):
        for proc in reversed(self.procs):
            proc.terminate()

    def write(self, name, **value):
        (self.session / name).write_text(json.dumps(dict(value, ts=time.time())))

    def nested_app(self, *argv):
        proc = subprocess.Popen(list(argv), env={**os.environ, "DISPLAY": self.nested}, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        return proc

    def events(self, **filters):
        return Journal(self.journal_dir).events(newest=False, limit=1000, **filters)

    def test_changes_are_recorded_from_several_angles_with_their_cause(self):
        # The app changes by itself (a clock): changes recorded, attributed to the app, de-duplicated.
        clock = self.nested_app("xclock", "-update", "1", "-geometry", "200x200+20+20")
        time.sleep(4)
        clock.terminate()
        time.sleep(1.5)
        changes = self.events(owner="sbx_0123abcd", kinds=["change"])
        self.assertTrue(changes, self.err.read_text()[-800:])
        first = changes[0]
        self.assertEqual(first["actor"], "app")
        self.assertEqual(first["card"], TITLE)
        for angle in ("context", "detail"):
            self.assertTrue(os.path.exists(first["frames"][angle]["path"]), angle)
        self.assertTrue(first["regions"] and 0 < first["changed_share"] <= 1)
        self.assertLess(first["frames"]["detail"]["width"], first["frames"]["context"]["width"] * 2.5)
        self.assertTrue(any("previous" in e["frames"] for e in changes))
        quiet_since = time.time()
        time.sleep(2)
        self.assertEqual([e for e in self.events(kinds=["change"]) if e["t"] > quiet_since + 0.5], [])   # a still screen costs nothing

        # The agent's step: a change right after it is the agent's, with the step id.
        self.write("activity.json", op="点击 (100, 100)", step="sbx_0123abcd:7")
        self.nested_app("xclock", "-geometry", "160x160+400+300")
        time.sleep(2.5)
        agent = [e for e in self.events(kinds=["change"]) if e["actor"] == "agent"]
        self.assertTrue(agent)
        self.assertEqual(agent[0]["step"], "sbx_0123abcd:7")
        self.assertTrue(agent[0]["keyframe"])

        # While the agent holds the window, input through the view does not reach it (the agent screen shields it,
        # 2026-11-09): a change then is not the user's.
        time.sleep(3)
        self.write("control.json", mode="agent", by="start", epoch=0)
        time.sleep(1.5)
        subprocess.run(["xdotool", "mousemove", "300", "300", "click", "1"], env=self.env)
        self.nested_app("xclock", "-geometry", "110x110+900+600")
        time.sleep(2.5)
        self.assertEqual([e for e in self.events(kinds=["change"]) if e["actor"] == "human"], [])

        # Who holds the window, as it changes: a control event, with its epoch and the user's note.
        self.write("control.json", mode="human", by="human-bar", epoch=1)
        time.sleep(2.5)
        control = self.events(kinds=["control"])
        self.assertEqual([(e["mode"], e["by"], e["actor"], e["epoch"]) for e in control][-1:],
                         [("human", "human-bar", "human", 1)])
        # The user holds it: input through the view, then a change: the user's.
        time.sleep(3)
        subprocess.run(["xdotool", "mousemove", "300", "300", "click", "1"], env=self.env)
        self.nested_app("xclock", "-geometry", "120x120+700+500")
        time.sleep(2.5)
        self.assertTrue([e for e in self.events(kinds=["change"]) if e["actor"] == "human"])
        self.write("control.json", mode="agent", by="human-bar", epoch=2, note="改好了", outcome="done")
        time.sleep(2.5)
        back = self.events(kinds=["control"])[-1]
        self.assertEqual((back["mode"], back["note"], back["outcome"], back["epoch"]), ("agent", "改好了", "done", 2))
        self.assertTrue(self.events(kinds=["window"]))

    def test_a_click_the_shield_kept_off_is_the_users_refused_input_not_a_change(self):
        # The agent holds the card (setUp): the tiler covers it with a shield, and a click there lights up the bar's
        # hint (hint.json). That is the user's input, refused, and journaled as such; the bar's hint is no change of
        # the window (before 0.6.2 it was journaled as one, by the app).
        card = windows_on(self.host)[TITLE]
        clicked = time.time()
        subprocess.run(["xdotool", "mousemove", str(card.x + card.w // 2), str(card.y + card.h // 2), "click", "1"],
                       env=self.env)
        time.sleep(2.5)
        self.assertGreaterEqual(json.loads((self.session / "hint.json").read_text())["ts"], clicked)
        refused = self.events(kinds=["refused"])
        self.assertEqual([(e["actor"], e["owner"], e["what"], e["reason"], e["mode"]) for e in refused],
                         [("human", "sbx_0123abcd", "click", "SHIELDED", "agent")], self.err.read_text()[-800:])
        self.assertEqual([e for e in self.events(kinds=["change"]) if e["t"] >= clicked], [])


class OnTopHost(unittest.TestCase):
    """A change is the change of the window on top where it happened, and what our bars draw is nobody's (2026-11-10,
    the live agent screen: a bar's 「上一步：…（N 秒前）」 ticked every second, and the recorder journaled each tick as an
    app change of the bar's window and of every window under the bar). Two sandbox-like windows on a 1920x1080 screen,
    one with this release's bar, placed as one-size sandboxes larger than their tiles end up: the second under the
    first one's bar and over part of the first window. No tiler: nothing moves them back."""

    def setUp(self):
        self.procs = []
        host_proc, self.host = start_xvfb("1920x1080x24")
        self.procs.append(host_proc)
        self.env = {**os.environ, "DISPLAY": self.host, "NO_AT_BRIDGE": "1", "GSETTINGS_BACKEND": "memory",
                    "OPENCODE_AGENT_SCREEN_SETTINGS": str(Path(tempfile.mkdtemp()) / "screen.json")}  # not the user's
        self.procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC], env=self.env, stderr=subprocess.DEVNULL))
        self.session = Path(tempfile.mkdtemp())
        (self.session / "control.json").write_text(json.dumps({"mode": "agent", "by": "start", "ts": time.time()}))
        self.nested = {}
        for title, size in ((LOWER, "800x500"), (UPPER, "900x600")):
            n = free_display()
            self.procs.append(subprocess.Popen(["Xephyr", f":{n}", "-screen", size, "-nolisten", "tcp", "-no-host-grab",
                                                "-title", title], env=self.env, stderr=subprocess.DEVNULL))
            self.assertTrue(wait_for(lambda: os.path.exists(f"/tmp/.X11-unix/X{n}")), title)
            self.nested[title] = f":{n}"
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(HERE / "control_bar.py"), "--session",
                                            str(self.session), "--title", LOWER], env=self.env, stderr=subprocess.DEVNULL))
        bar = BAR_PREFIX + LOWER
        self.assertTrue(wait_for(lambda: {LOWER, UPPER, bar} <= set(windows_on(self.host))), "windows did not map")
        on = windows_on(self.host)
        for title, x, y in ((LOWER, 50, 400), (UPPER, 500, 100)):
            subprocess.run(["xdotool", "windowmove", str(on[title].wid), str(x), str(y)], env=self.env)
        subprocess.run(["xdotool", "windowraise", str(on[UPPER].wid)], env=self.env)
        time.sleep(0.5)
        lower = windows_on(self.host)[LOWER]
        subprocess.run(["xdotool", "windowmove", str(on[bar].wid), str(lower.x), str(lower.y - on[bar].h)],
                       env=self.env)             # right on top of its window, as the tiler keeps it
        time.sleep(1.0)
        self.win = windows_on(self.host)
        self.assertEqual(self.win[bar].y + self.win[bar].h, self.win[LOWER].y, self.win)
        self.bar = rect(self.win[bar])
        self.assertTrue(overlap(self.bar, rect(self.win[UPPER])), self.win)                        # under the bar
        self.assertTrue(overlap(rect(self.win[LOWER]), rect(self.win[UPPER])), self.win)          # over the window
        self.journal_dir = tempfile.mkdtemp()
        run = Path(tempfile.mkdtemp())
        self.err = run / "recorder.err"
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(HERE / "agent_recorder.py"), "--display", self.host,
                                            "--auth", "", "--journal", self.journal_dir], env=self.env,
                                           stderr=open(self.err, "wb")))
        time.sleep(2.0)

    def tearDown(self):
        for proc in reversed(self.procs):
            proc.terminate()

    def changes(self, owner, since):
        events = Journal(self.journal_dir).events(newest=False, limit=1000, owner=owner, kinds=["change"])
        return [e for e in events if e["t"] >= since]

    def clock_in(self, title, x, y):
        """xclock ticking every second inside a sandbox-like window, at a point of the agent screen."""
        win = self.win[title]
        left, _, top, _ = win.extents
        proc = subprocess.Popen(["xclock", "-update", "1", "-geometry", f"100x100+{x - win.x - left}+{y - win.y - top}"],
                                env={**os.environ, "DISPLAY": self.nested[title]}, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        return proc

    def test_a_change_is_the_top_windows_and_a_bar_redraw_is_nobodys(self):
        # The current compact bar shows the last operation without a ticking elapsed-time label. Changing that
        # operation causes a real redraw and must still not produce an application's recorded change.
        at = time.time() - 5
        (self.session / "activity.json").write_text(json.dumps({"op": "点击 (1, 1)", "ts": at}))
        time.sleep(1.5)
        quiet = time.time()
        before = pixels(self.host, self.bar)
        (self.session / "activity.json").write_text(json.dumps({"op": "点击 (2, 2)", "ts": at}))
        time.sleep(1.3)
        self.assertNotEqual(pixels(self.host, self.bar), before, "the bar did not redraw")
        time.sleep(2.7)
        for title in (LOWER, UPPER):
            self.assertEqual(self.changes(title.split(" · ")[1], quiet), [], title)

        # A clock in the upper window, where it lies over the lower one: the upper window's change only.
        o = overlap(rect(self.win[LOWER]), rect(self.win[UPPER]))
        ticking = time.time()
        self.clock_in(UPPER, o[0] + 20, o[1] + o[3] // 2)
        time.sleep(3.0)
        upper = self.changes("sbx_0000000b", ticking)
        self.assertTrue(upper and all(e["actor"] == "app" for e in upper), self.err.read_text()[-800:])
        self.assertEqual(self.changes("sbx_0000000a", ticking), [])

        # A clock in the lower window where nothing covers it: the lower window's.
        lower = self.win[LOWER]
        ticking = time.time()
        self.clock_in(LOWER, lower.x + 40, lower.y + lower.h - 140)
        time.sleep(3.0)
        self.assertTrue(self.changes("sbx_0000000a", ticking))


if __name__ == "__main__":
    unittest.main()
