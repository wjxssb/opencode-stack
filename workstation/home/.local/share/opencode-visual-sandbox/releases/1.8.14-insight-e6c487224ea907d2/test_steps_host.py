"""A step on real pixels, recorded twice and linked (run under unshare --user --pid): the sandbox records the click
(before / during / after from its own screen, intent, expect), the agent screen's recorder records how the user saw
it (card with bar, pointer ring), both under the same step id; sandbox_history shows it from several angles.

The bar comes from OPENCODE_AGENT_CONTROL_BAR (default ~/.local/bin/opencode-agent-control-bar); the tiler, the
recorder and the screen journal are read from the same directory as the bar's real path."""
import importlib.util, json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
BAR = os.environ.get("OPENCODE_AGENT_CONTROL_BAR") or os.path.expanduser("~/.local/bin/opencode-agent-control-bar")
SCREENS = Path(os.path.realpath(BAR)).parent
OPENBOX_RC = os.path.expanduser("~/.config/opencode-browser-private-display/openbox-rc.xml")
PAGE = ("data:text/html,<title>ready</title><body style='margin:0;height:100vh;background:%23f1f5f9'>"
        "<button id=b style='position:absolute;left:400px;top:300px;width:300px;height:120px;font-size:32px' "
        "onclick=\"this.style.background='%2316a34a';this.textContent='done';document.title='pressed'\">press</button>")


def start_xvfb(size):
    proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", size, "-nolisten", "tcp"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return proc, ":" + proc.stdout.readline().strip()


@unittest.skipUnless(os.path.exists(CHROME) and (SCREENS / "agent_recorder.py").is_file(),
                     "needs Playwright Chromium and the agent-screens release (recorder, journal)")
class StepsHost(unittest.TestCase):
    def setUp(self):
        self.procs = []
        host_proc, self.host = start_xvfb("2560x1440x24")
        desk_proc, desk = start_xvfb("1280x800x24")
        self.procs += [host_proc, desk_proc]
        env = {**os.environ, "DISPLAY": self.host}
        self.procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC], env=env, stderr=subprocess.DEVNULL))
        self.journal_dir = tempfile.mkdtemp()
        os.environ.update(OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=self.host, OPENCODE_AGENT_CONTROL_BAR=BAR,
                          XDG_RUNTIME_DIR=tempfile.mkdtemp(), OPENCODE_SCREEN_JOURNAL=self.journal_dir,
                          OPENCODE_AGENT_SCREEN_SETTINGS=os.path.join(tempfile.mkdtemp(), "screen.json"))
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        # the tiler and the recorder get the temp journal and settings too, never the ones this run was started with
        env = {**os.environ, "DISPLAY": self.host}
        spec = importlib.util.spec_from_file_location("sandbox_steps_host", Path(__file__).with_name("server.py"))
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        run = Path(tempfile.mkdtemp())
        view = run / "view"
        view.write_text("#!/bin/sh\nexit 0\n")
        view.chmod(0o755)
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(SCREENS / "agent_screens.py"), "--private", self.host,
                                            "--private-auth", "", "--desktop", desk, "--run-dir", str(run / "s"),
                                            "--log", str(run / "events.jsonl"), "--view", str(view), "--no-recorder"],
                                           env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(SCREENS / "agent_recorder.py"), "--display",
                                            self.host, "--auth", "", "--journal", self.journal_dir], env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.opened = self.m.t_open({"gui": True, "title": "步骤", "startup_seconds": 6, "width": 1200, "height": 800, "command": [
            CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run", "--disable-gpu",
            "--window-size=1200,800", "--window-position=0,0", PAGE]})
        self.box = next(iter(self.m.SANDBOXES.values()))
        time.sleep(3)                          # the card is laid out; the recorder has seen it

    def tearDown(self):
        for box in list(self.m.SANDBOXES.values()):
            box.close()
        for proc in reversed(self.procs):
            proc.terminate()

    def test_a_click_recorded_by_the_sandbox_and_the_agent_screen_under_one_step(self):
        shot = json.loads(self.m.t_screenshot({"sandbox_id": self.box.id})[0]["text"])["image"]
        # The button is at 400..700 x 300..420 in the page, below Chromium's toolbar and two info bars (~205 px).
        result = self.m.run_tool("sandbox_click", {"sandbox_id": self.box.id, "view_id": shot["view_id"], "x": 550, "y": 560,
                                                   "intent": "press the button", "expect": "it turns green and says done"},
                                 self.box)
        step = json.loads(result[0]["text"])["step"]
        self.assertGreater(step["changed_share"], 0)
        self.assertNotIn("nothing_changed", step)
        time.sleep(3)                          # the recorder captures after the card is quiet
        history = self.m.t_history({"step": step["id"]})
        summary = json.loads(history[0]["text"])
        self.assertEqual((summary["step"]["intent"], summary["step"]["expect"]),
                         ("press the button", "it turns green and says done"))
        self.assertGreaterEqual(summary["step"]["frames"]["during"], 1)
        self.assertTrue(summary["recorded_changes"], "the agent screen's recorder linked no change to the step")
        self.assertTrue(all(c["actor"] == "agent" for c in summary["recorded_changes"]))
        captions = [p["text"] for p in history[1:] if p["type"] == "text"]
        self.assertEqual(captions, ["before / during / after", "changed areas outlined on the result",
                                    "zoom around (550, 560): before | after, 2x",
                                    "as the user saw it on the agent screen (bar, pointer ring)"])
        evidence = os.environ.get("EVIDENCE_DIR")
        if evidence:
            import base64
            for i, part in enumerate(p for p in history if p["type"] == "image"):
                Path(evidence, f"step-view-{i}.png").write_bytes(base64.b64decode(part["data"]))

    def test_a_click_beside_the_button_is_answered_with_the_click_that_hits_it(self):
        # what open returned is an image the agent holds (a first miss right after open is not sent the screen again)
        opened = json.loads(self.opened[0]["text"])["image"]
        self.assertEqual((self.box.returned_view, self.box.returned_sha), (opened["view_id"], opened["sha256"]))
        shot = self.m.run_tool("sandbox_screenshot", {"sandbox_id": self.box.id}, self.box)
        held = json.loads(shot[0]["text"])["image"]
        # about 25 px above the button's upper edge: the page's plain background
        result = self.m.run_tool("sandbox_click", {"sandbox_id": self.box.id, "view_id": held["view_id"], "x": 550, "y": 480},
                                 self.box)
        note = json.loads(result[0]["text"])
        landed = note["step"]["landed"]
        self.assertEqual((note["step"]["changed_share"], landed["on"]), (0, "plain surface"), note["step"])
        first = landed["nearest"][0]
        # Chromium's button is an outline around a face of nearly the page's colour: found by its outline
        self.assertEqual(first["direction"], "below", landed)
        self.assertLessEqual(abs(first["size"]["width"] - 300) + abs(first["size"]["height"] - 120), 8, first)
        self.assertEqual(len([p for p in result if p["type"] == "image"]), 1)      # the spot; the whole screen is held
        self.assertEqual((note["image"]["sent"], note["image"]["same_as_view"]), (False, held["view_id"]))
        again = self.m.run_tool("sandbox_click", dict(first["click"], sandbox_id=self.box.id), self.box)
        step = json.loads(again[0]["text"])["step"]
        self.assertGreater(step["changed_share"], 0)                           # pressed: it turned green
        self.assertNotIn("nothing_changed", step)
        evidence = os.environ.get("EVIDENCE_DIR")
        if evidence:
            import base64
            Path(evidence, "missed-click-landed.png").write_bytes(base64.b64decode(
                next(p for p in result if p["type"] == "image")["data"]))
            Path(evidence, "missed-click.json").write_text(json.dumps(note["step"], ensure_ascii=False, indent=1))


if __name__ == "__main__":
    unittest.main()
