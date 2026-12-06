"""Every change on the agent screen is recorded, from several angles and with its cause (run under unshare --user
--pid): a 4K Xvfb agent screen with its window manager, the tiler, the recorder, and a sandbox-like card (Xephyr
with this release's control bar)."""
import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from screen_journal import Journal  # noqa: E402

OPENBOX_RC = os.path.expanduser("~/.config/opencode-browser-private-display/openbox-rc.xml")
TITLE = "录制测试 · sbx_0123abcd"


def start_xvfb(size):
    proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", size, "-nolisten", "tcp"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return proc, ":" + proc.stdout.readline().strip()


def free_display():
    return next(n for n in range(460, 520) if not os.path.exists(f"/tmp/.X11-unix/X{n}") and not os.path.exists(f"/tmp/.X{n}-lock"))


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
        time.sleep(2.5)                    # the card is laid out before recording starts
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


if __name__ == "__main__":
    unittest.main()
