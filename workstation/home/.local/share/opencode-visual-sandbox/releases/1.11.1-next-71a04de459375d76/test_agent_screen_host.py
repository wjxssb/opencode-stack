"""A GUI sandbox on the agents' screen: real Xvfb host, real Xephyr, real Chromium (run under unshare --pid)."""
import importlib.util, os, re, subprocess, sys, tempfile, time, unittest
from pathlib import Path

CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")


def start_xvfb(size):
    proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", size, "-nolisten", "tcp"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return proc, ":" + proc.stdout.readline().strip()


def x(display, *argv):
    return subprocess.run(list(argv), env={**os.environ, "DISPLAY": display}, capture_output=True, text=True).stdout


@unittest.skipUnless(os.path.exists(CHROME), "Playwright Chromium not installed")
class AgentScreenHost(unittest.TestCase):
    def setUp(self):
        self.host_proc, self.host = start_xvfb("2560x1440x24")
        os.environ["OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY"] = self.host
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp()
        os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
        spec = importlib.util.spec_from_file_location("sandbox_host", Path(__file__).with_name("server.py"))
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.profile = tempfile.mkdtemp()

    def tearDown(self):
        for box in list(self.m.SANDBOXES.values()):
            box.close()
        self.host_proc.terminate()

    def test_sandbox_is_a_window_on_the_agent_screen_and_still_takes_input(self):
        page = ("data:text/html,<title>start</title><body style='margin:0;height:100vh' "
                "onclick=\"document.title='clicked'\">click anywhere")
        opened = self.m.t_open({"gui": True, "title": "Apple test", "startup_seconds": 6, "command": [
            CHROME, "--no-sandbox", f"--user-data-dir={self.profile}", "--no-first-run", "--disable-gpu",
            "--window-size=1200,800", page]})
        text = str(opened)
        self.assertIn("side panel", text)
        box = next(iter(self.m.SANDBOXES.values()))
        self.assertTrue(box.on_agent_screen)
        # The sandbox's own X server shows as one window on the host screen, named for the sandbox ("<title> · <id>";
        # its control bar, when one runs, is "控制 · <title> · <id>").
        self.assertRegex(x(self.host, "xdotool", "search", "--name", f"^Apple test.*{box.id}$").strip(), r"^\d+$")
        # The sandbox's own screenshots and pointer input work as they did on Xvfb.
        shot = self.m.t_screenshot({"sandbox_id": box.id, "max_side": 1600})
        view = re.search(r'"view_id": ?"([^"]+)"', str(shot)) or re.search(r"'view_id': '([^']+)'", str(shot))
        self.assertIsNotNone(view, str(shot)[:300])
        self.m.t_click({"sandbox_id": box.id, "view_id": view.group(1), "x": 600, "y": 400})
        time.sleep(1)
        self.assertIn("clicked", x(f":{box.display}", "wmctrl", "-l"))
        # A user's click through the agent screen (what the Agent 屏幕 window sends) reaches the app too.
        ephyr = x(self.host, "xdotool", "search", "--name", f"^Apple test.*{box.id}$").split()[0]
        geo = x(self.host, "xdotool", "getwindowgeometry", ephyr)
        px, py = map(int, re.search(r"Position: (\d+),(\d+)", geo).groups())
        x(f":{box.display}", "xdotool", "key", "--clearmodifiers", "F5")   # reload: title back to "start"
        time.sleep(2)
        self.assertIn("start", x(f":{box.display}", "wmctrl", "-l"))
        x(self.host, "xdotool", "mousemove", str(px + 600), str(py + 400), "click", "1")
        time.sleep(1)
        self.assertIn("clicked", x(f":{box.display}", "wmctrl", "-l"))


if __name__ == "__main__":
    unittest.main()
