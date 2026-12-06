"""Several wheel ticks in one call on real pixels (run under unshare --user --pid): Xvfb host, Xephyr sandbox, a
Chromium page laid out like a chat window: a still side bar, a still title strip, a still input box, and between
them a pane of messages that scrolls smoothly. The page says in its window title where the pane really is, which
is what the call's own measure is held against.
OPENCODE_TEST_KEEP=<dir> keeps the images the calls returned."""
import base64, importlib.util, json, os, subprocess, tempfile, unittest
from pathlib import Path

CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
AUDIO = os.environ.get("OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME") or f"/run/user/{os.getuid()}/opencode-browser-audio"
KEEP = os.environ.get("OPENCODE_TEST_KEEP")
PAGE = """<title>top 0 max 0</title><body style='margin:0;overflow:hidden;font:15px sans-serif;background:#ededed'>
<div style='position:absolute;left:0;top:0;width:300px;height:800px;background:#2e2e2e;color:#ddd'>chats</div>
<div style='position:absolute;left:300px;top:0;width:980px;height:60px;background:#f5f5f5'>a friend</div>
<div id=pane style='position:absolute;left:300px;top:60px;width:980px;height:600px;overflow-y:scroll'></div>
<div style='position:absolute;left:300px;top:660px;width:980px;height:140px;background:#fff'>write a message</div>
<script>
const pane = document.getElementById('pane')
let seed = 7
const next = () => (seed = seed * 1103515245 + 12345 & 0x7fffffff) / 0x7fffffff
for (let i = 0; i < 90; i++) {
  const row = document.createElement('div'), mine = next() < 0.4
  row.style.cssText = `margin:${8 + Math.floor(next() * 14)}px ${mine ? 20 : 400}px 0 ${mine ? 400 : 20}px;` +
    `height:${30 + Math.floor(next() * 90)}px;background:${mine ? '#95ec69' : '#fff'};border-radius:6px;padding:8px`
  row.textContent = 'message ' + i + ' ' + Math.floor(next() * 1e9).toString(36)
  pane.appendChild(row)
}
const say = () => document.title = 'top ' + Math.round(pane.scrollTop) + ' max ' + (pane.scrollHeight - pane.clientHeight)
pane.scrollTop = pane.scrollHeight          // a chat opens at its newest message
pane.onscroll = say
say()
</script>"""


def note(content):
    return json.loads(next(part["text"] for part in content if part.get("type") == "text"))


@unittest.skipUnless(os.path.exists(CHROME) and os.path.exists(os.path.join(AUDIO, "pulse", "native")),
                     "needs Playwright Chromium and the private audio graph")
class ScrollHost(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = tempfile.mkdtemp()
        Path(cls.site, "index.html").write_text(PAGE)
        cls.host_proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", "2560x1440x24", "-nolisten", "tcp"],
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        os.environ.update(OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=":" + cls.host_proc.stdout.readline().strip(),
                          OPENCODE_VISUAL_SANDBOX_PRIVATE_ONLY="1", OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME=AUDIO,
                          OPENCODE_VISUAL_SANDBOX_NO_SCOPE="1",
                          XDG_RUNTIME_DIR=tempfile.mkdtemp(), OPENCODE_SCREEN_JOURNAL=tempfile.mkdtemp())
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        spec = importlib.util.spec_from_file_location("sandbox_scroll_host", Path(__file__).with_name("server.py"))
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)
        cls.m.t_open({"gui": True, "title": "scroll", "startup_seconds": 6, "width": 1280, "height": 800, "command": [
            CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run", "--disable-gpu",
            "--window-size=1280,800", "--window-position=0,0", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--app=file://" + os.path.join(cls.site, "index.html")]})
        cls.box = next(iter(cls.m.SANDBOXES.values()))
        cls.log = []

    @classmethod
    def tearDownClass(cls):
        print("\n" + "\n".join(cls.log))
        for box in list(cls.m.SANDBOXES.values()):
            box.close()
        cls.host_proc.terminate()

    def call(self, name, **args):
        with self.box.operation_lock:
            content = self.m.one_note(self.m.run_tool(name, dict(args, sandbox_id=self.box.id), self.box))
        if KEEP:
            for i, part in enumerate(p for p in content if p.get("type") == "image"):
                Path(KEEP, f"scroll-{len(self.log)}-{i}.{part['mimeType'].split('/')[1]}").write_bytes(base64.b64decode(part["data"]))
        return note(content), [p for p in content if p.get("type") == "image"]

    def where(self):
        title = next(w["title"] for w in self.box.windows() if w["title"].startswith("top "))
        return int(title.split()[1]), int(title.split()[3])

    def test_1_a_chat_is_paged_upwards_a_screenful_at_a_time_and_measured(self):
        top, most = self.where()
        self.assertEqual(top, most)
        body, _ = self.call("sandbox_screenshot")
        view = body["image"]
        unit = view["source_pixels_per_image_pixel"]["y"]
        at = {"x": round(790 / view["source_pixels_per_image_pixel"]["x"]), "y": round(360 / unit)}
        for page in range(1, 4):
            body, images = self.call("sandbox_scroll", view_id=view["view_id"], direction="up", amount=30, **at)
            now, _ = self.where()
            ticks, evidence = body["scrolled"], body["scroll_evidence"]
            self.log.append(f"page {page}: {ticks['amount']} tick(s) {ticks['ticks_pixels']} stopped={ticks.get('stopped')} "
                            f"measured {evidence.get('actual_pixels')} really {now - top} overlap {evidence.get('overlap_pixels')}")
            # it stopped by itself with part of the old screen still in the picture, and says so
            self.assertEqual((ticks["stopped"], ticks["amount_requested"]), ("screenful", 30), body)
            self.assertGreater(ticks["amount"], 1)
            self.assertLess(top - now, 600, "more than the pane's height went by: a strip of messages was never shown")
            self.assertGreater(top - now, 240)
            self.assertEqual(evidence["coverage"], "ESTIMATED_OVERLAP", evidence)
            # the measure is the page's own movement
            self.assertAlmostEqual(-evidence["actual_pixels"] * unit, top - now, delta=max(4, evidence["uncertainty_pixels"] * unit))
            self.assertAlmostEqual(sum(ticks["ticks_pixels"]), top - now, delta=max(4, evidence["uncertainty_pixels"] * unit))
            # the shared strip it names is there: never more than the pane really kept, and not far less (the
            # pane is found by the rows seen moving, so its blank edges may be missing from it)
            kept = 600 - (top - now)
            self.assertLessEqual(evidence["overlap_pixels"] * unit, kept + 8, evidence)
            self.assertGreater(evidence["overlap_pixels"] * unit, kept - 96, evidence)
            # one image comes back: the before image is the one the previous call returned
            self.assertEqual((len(images), body["before_image"]["sent"]), (1, False), body["before_image"])
            self.assertEqual(body["before_image"]["same_as_view"], view["view_id"])
            self.assertEqual(body["action_receipt"]["ticks_sent"], ticks["amount"])
            # the ticks moved the page; it does not change by itself
            self.assertNotIn("motion", body["image"], "a paged chat was reported as a changing region")
            view, top = body["image"], now

    def test_2_the_top_of_the_chat_ends_the_ticks_and_is_named(self):
        body, _ = self.call("sandbox_screenshot")
        view, calls = body["image"], 0
        unit = view["source_pixels_per_image_pixel"]["y"]
        at = {"x": round(790 / view["source_pixels_per_image_pixel"]["x"]), "y": round(360 / unit)}
        while True:
            calls += 1
            self.assertLessEqual(calls, 40, "the top was never reached")
            body, _ = self.call("sandbox_scroll", view_id=view["view_id"], direction="up", amount=30, **at)
            view = body["image"]
            if body["scrolled"].get("stopped") != "screenful":
                break
        self.log.append(f"top after {calls} more call(s): {body['scrolled']} {body['scroll_evidence'].get('boundary')}")
        self.assertEqual(self.where()[0], 0)
        self.assertEqual(body["scrolled"]["stopped"], "end", body["scrolled"])
        self.assertEqual(body["scrolled"]["ticks_pixels"][-1], 0)
        self.assertEqual(body["scroll_evidence"]["boundary"], "END_REACHED", body["scroll_evidence"])
        # one more call at the very top: one tick, nothing moved, said
        body, _ = self.call("sandbox_scroll", view_id=view["view_id"], direction="up", amount=30, **at)
        self.assertEqual((body["scrolled"]["amount"], body["scrolled"]["stopped"], body["scrolled"]["ticks_pixels"]), (1, "end", [0]))
        self.assertEqual(self.where()[0], 0)

    def test_3_one_tick_beside_still_bars_is_measured_too(self):
        body, _ = self.call("sandbox_screenshot")
        view, (top, _) = body["image"], self.where()
        unit = view["source_pixels_per_image_pixel"]["y"]
        body, _ = self.call("sandbox_scroll", view_id=view["view_id"], direction="down",
                            x=round(790 / view["source_pixels_per_image_pixel"]["x"]), y=round(360 / unit))
        now = self.where()[0]
        self.log.append(f"one tick: {body['scrolled']} measured {body['scroll_evidence'].get('actual_pixels')} really {now - top}")
        self.assertEqual(body["scrolled"], {"direction": "down", "amount": 1})
        self.assertGreater(now, top)
        self.assertAlmostEqual(body["scroll_evidence"]["actual_pixels"] * unit, now - top,
                               delta=max(4, body["scroll_evidence"].get("uncertainty_pixels", 1) * unit))


if __name__ == "__main__":
    unittest.main()
