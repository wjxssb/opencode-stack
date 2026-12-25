"""The view contract on real pixels: Xvfb host, Xephyr sandbox, Chromium page (run under unshare --pid)."""
import importlib.util, json, os, tempfile, unittest
from pathlib import Path

CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
PAGE = ("data:text/html,<title>long</title><body style='margin:0;font:11px sans-serif'>"
        + "".join(f"<div style='height:40px;background:hsl({i * 37 % 360},70%,80%)'>row {i}</div>" for i in range(120)))


def note(result):
    return json.loads(next(part["text"] for part in result if part.get("type") == "text"))


@unittest.skipUnless(os.path.exists(CHROME), "Playwright Chromium not installed")
class ViewContractHost(unittest.TestCase):
    def setUp(self):
        import subprocess
        self.host_proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", "2560x1440x24", "-nolisten", "tcp"],
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        os.environ["OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY"] = ":" + self.host_proc.stdout.readline().strip()
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp()
        os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
        spec = importlib.util.spec_from_file_location("sandbox_view_host", Path(__file__).with_name("server.py"))
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.m.t_open({"gui": True, "title": "view contract", "startup_seconds": 6, "width": 1600, "height": 1000, "command": [
            CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run", "--disable-gpu",
            "--window-size=1600,1000", "--window-position=0,0", PAGE]})
        self.box = next(iter(self.m.SANDBOXES.values()))

    def tearDown(self):
        for box in list(self.m.SANDBOXES.values()):
            box.close()
        self.host_proc.terminate()

    def test_chained_ticks_center_scroll_zoom_and_click_refusal(self):
        shot = note(self.m.t_screenshot({"sandbox_id": self.box.id, "max_side": 800}))["image"]
        self.assertEqual(shot["readability"]["screen_pixels_per_image_pixel"], 2.0)
        with self.assertRaises(self.m.ToolError) as reduced:
            self.m.t_scroll({"sandbox_id": self.box.id, "view_id": shot["view_id"], "x": 400, "y": 250})
        self.assertEqual(reduced.exception.code, "VISION_CHECK_NEEDED")
        self.assertIs(reduced.exception.receipt["input_dispatched"], False)
        # A fresh 1:1 view needs no vision pass. Keep the reduced view for the crop check.
        full = note(self.m.t_screenshot({"sandbox_id": self.box.id, "max_side": 1600}))["image"]
        first = note(self.m.t_scroll({"sandbox_id": self.box.id, "view_id": full["view_id"], "x": 800, "y": 500}))
        self.assertIs(first["action_receipt"]["input_dispatched"], True)
        # The 1:1 screenshot's view_id again, after the page moved under it (and Chromium's overlay scrollbar
        # faded): the same window is under the point, so the tick goes through.
        second = note(self.m.t_scroll({"sandbox_id": self.box.id, "view_id": full["view_id"], "x": 800, "y": 500}))
        self.assertIs(second["action_receipt"]["input_dispatched"], True)
        self.assertEqual(second["action_receipt"]["validation_scope"], "window")
        self.assertNotEqual(second["scroll_evidence"].get("status"), "NO_MOVEMENT")
        center = note(self.m.t_scroll({"sandbox_id": self.box.id, "direction": "up"}))
        self.assertEqual(center["action_receipt"]["target"], "screen_center")
        # Zoom into the first, half-size screenshot: its 200x100 corner is 400x200 screen pixels, returned at full size.
        zoom = note(self.m.t_screenshot({"sandbox_id": self.box.id, "view_id": shot["view_id"],
                                         "region": {"x": 0, "y": 0, "width": 200, "height": 100}}))["image"]
        self.assertEqual((zoom["region"]["width"], zoom["region"]["height"]), (400, 200))
        self.assertNotIn("readability", zoom)
        with self.assertRaises(self.m.ToolError) as error:
            self.m.t_click({"sandbox_id": self.box.id, "view_id": full["view_id"], "x": 800, "y": 500})
        self.assertEqual(error.exception.code, "STALE_VIEW")
        self.assertIs(error.exception.receipt["input_dispatched"], False)
        self.assertIn("returned view_id", error.exception.receipt["next_action"])


if __name__ == "__main__":
    unittest.main()
