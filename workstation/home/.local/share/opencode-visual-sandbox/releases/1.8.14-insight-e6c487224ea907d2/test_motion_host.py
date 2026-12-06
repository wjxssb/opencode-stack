"""A screen that moves by itself does not stop the agent (run under unshare --user --pid): Xvfb host, Xephyr sandbox,
a real Chromium page with a playing picture, a music bar that ticks right above its play button, and a whole page
that ripples. Inputs go the way OpenCode's calls go (run_tool, then the soft answer for an input that was not sent),
and what arrived is read from the page itself (its window title counts the presses).
OPENCODE_TEST_KEEP=<dir> keeps the images the calls returned."""
import base64, importlib.util, io, json, os, subprocess, tempfile, time, unittest
from pathlib import Path

CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
AUDIO = os.environ.get("OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME") or f"/run/user/{os.getuid()}/opencode-browser-audio"
KEEP = os.environ.get("OPENCODE_TEST_KEEP")
# page coordinates of what is pressed
VIDEO, BESIDE, START, RIPPLE, COVER, PLAY = (360, 240), (860, 115), (860, 215), (860, 315), (860, 415), (330, 542)

PAGE = """<title>b0 s0 p0 v0 r0 c0</title><body style='margin:0;background:#f1f5f9;overflow:hidden;font:20px sans-serif'>
<canvas id=bg width=320 height=200 style='position:absolute;left:0;top:0;width:1280px;height:800px;display:none'></canvas>
<div style='position:absolute;left:0;top:0;width:16px;height:16px;background:#ff00ff'></div>
<canvas id=v width=640 height=360 style='position:absolute;left:40px;top:60px;background:#111'></canvas>
<button id=beside style='position:absolute;left:760px;top:80px;width:200px;height:70px'>beside</button>
<button id=start style='position:absolute;left:760px;top:180px;width:200px;height:70px'>start</button>
<button id=ripple style='position:absolute;left:760px;top:280px;width:200px;height:70px'>ripple</button>
<button id=cover style='position:absolute;left:760px;top:380px;width:200px;height:70px'>cover</button>
<div style='position:absolute;left:40px;top:520px;width:600px;height:6px;background:#cbd5e1'>
 <div id=bar style='width:0;height:6px;background:#22c55e'></div></div>
<div id=clock style='position:absolute;left:650px;top:508px;background:#f1f5f9'>0:00</div>
<button id=play style='position:absolute;left:300px;top:528px;width:60px;height:36px'>&#9654;</button>
<div id=sheet style='position:absolute;left:740px;top:60px;width:240px;height:110px;background:#1e293b;color:#fff;display:none'>a dialog</div>
<script>
const n = {b: 0, s: 0, p: 0, v: 0, r: 0, c: 0}, g = id => document.getElementById(id)
const show = () => document.title = Object.entries(n).map(([k, v]) => k + v).join(' ')
let playing = false, rippling = false, t = 0
const vx = g('v').getContext('2d'), bx = g('bg').getContext('2d')
function frame() {
  t++
  if (playing) for (let i = 0; i < 16; i++) { vx.fillStyle = `hsl(${(t * 7 + i * 23) % 360} 80% 50%)`; vx.fillRect(i * 40, 0, 40, 360) }
  if (rippling) for (let y = 0; y < 200; y += 4) { bx.fillStyle = `hsl(${200 + 20 * Math.sin((y + t * 3) / 15)} 60% ${70 + 10 * Math.sin((y + t * 5) / 9)}%)`; bx.fillRect(0, y, 320, 4) }
  requestAnimationFrame(frame)
}
frame()
let ticks = 0
setInterval(() => { ticks++; g('bar').style.width = (ticks * 2 % 600) + 'px'; g('clock').textContent = '0:' + String(ticks % 60).padStart(2, '0') }, 250)
g('beside').onclick = () => { n.b++; show() }
g('start').onclick = () => { n.s++; playing = true; show() }
g('v').onclick = () => { n.v++; playing = !playing; show() }
g('play').onclick = () => { n.p++; show() }
g('ripple').onclick = () => { n.r++; rippling = !rippling; g('bg').style.display = rippling ? 'block' : 'none'; show() }
g('cover').onclick = () => { n.c++; g('sheet').style.display = 'block'; show() }
g('sheet').onclick = () => { g('sheet').style.display = 'none' }
</script>"""


def note(content):
    return json.loads(next(part["text"] for part in content if part.get("type") == "text"))


def keep(name, content):
    if KEEP:
        for i, part in enumerate(p for p in content if p.get("type") == "image"):
            Path(KEEP, f"{name}-{i}.{part['mimeType'].split('/')[1]}").write_bytes(base64.b64decode(part["data"]))


@unittest.skipUnless(os.path.exists(CHROME) and os.path.exists(os.path.join(AUDIO, "pulse", "native")),
                     "needs Playwright Chromium and the private audio graph")
class MotionHost(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = tempfile.mkdtemp()
        Path(cls.site, "index.html").write_text(PAGE)
        cls.host_proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", "2560x1440x24", "-nolisten", "tcp"],
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        os.environ.update(OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=":" + cls.host_proc.stdout.readline().strip(),
                          OPENCODE_VISUAL_SANDBOX_PRIVATE_ONLY="1", OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME=AUDIO,
                          OPENCODE_VISUAL_SANDBOX_WATCH_DIR=tempfile.mkdtemp(), OPENCODE_VISUAL_SANDBOX_NO_SCOPE="1",
                          XDG_RUNTIME_DIR=tempfile.mkdtemp(), OPENCODE_SCREEN_JOURNAL=tempfile.mkdtemp())
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        spec = importlib.util.spec_from_file_location("sandbox_motion_host", Path(__file__).with_name("server.py"))
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)
        first = cls.m.t_open({"gui": True, "title": "motion", "startup_seconds": 6, "width": 1280, "height": 800, "command": [
            CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run", "--disable-gpu",
            "--window-size=1280,800", "--window-position=0,0", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--app=file://" + os.path.join(cls.site, "index.html")]})
        cls.box = next(iter(cls.m.SANDBOXES.values()))
        # where the page starts on the screen: its magenta corner mark
        from PIL import Image
        image = Image.open(io.BytesIO(base64.b64decode(next(p for p in first if p.get("type") == "image")["data"]))).convert("RGB")
        view = note(first)["image"]
        x, y = next((x, y) for y in range(image.height) for x in range(image.width) if image.getpixel((x, y)) == (255, 0, 255))
        cls.origin = (round(x * view["source_pixels_per_image_pixel"]["x"]), round(y * view["source_pixels_per_image_pixel"]["y"]))
        cls.log = []

    @classmethod
    def tearDownClass(cls):
        print("\n" + "\n".join(cls.log))
        for box in list(cls.m.SANDBOXES.values()):
            box.close()
        cls.host_proc.terminate()

    def call(self, name, **args):
        """One call the way the server answers OpenCode: a result, isError False for an input that was only not sent."""
        steps = getattr(self.box, "steps", 0)
        try:
            with self.box.operation_lock:
                content = self.m.run_tool(name, dict(args, sandbox_id=self.box.id), self.box)
            if name in self.m.INPUT_TOOLS:
                self.box.stale_count = 0            # as main() does after an input that went through
            return {"content": content, "isError": False}
        except self.m.ToolError as err:
            answer = self.m.soft_answer(self.box, name, dict(args, sandbox_id=self.box.id), err, steps)
            if answer is None:
                return {"content": [{"type": "text", "text": json.dumps({"error": err.code, "message": err.message})}], "isError": True}
            return answer

    def look(self):
        shot = self.call("sandbox_screenshot")
        self.assertFalse(shot["isError"], shot["content"][0])
        return note(shot["content"])["image"]["view_id"]

    def counts(self):
        title = next(w["title"] for w in self.box.windows() if w["title"][:1] == "b")
        return {part[0]: int(part[1:]) for part in title.split()}

    def press(self, what, point, view=None, name=None, **more):
        """Press a page point from a view; if the answer is 'not sent, here is the screen now', go on from the view it
        carries, as an agent would. Returns how many such answers it took; an error result fails the test."""
        view, again, started = view or self.look(), 0, time.time()
        while True:
            answer = self.call("sandbox_click", view_id=view, x=self.origin[0] + point[0], y=self.origin[1] + point[1], intent=what, **more)
            body = note(answer["content"])
            self.assertFalse(answer["isError"], body)
            if body.get("status") is None or not str(body["status"]).startswith("NOT_SENT"):
                break
            again += 1
            keep(f"{name or what.replace(' ', '-')}-notsent{again}", answer["content"])
            self.assertEqual(body["status"], "NOT_SENT_SCREEN_CHANGED", body)
            self.assertLessEqual(again, 2, "the same press was not sent three times")
            view = body["fresh_view_id"]
        self.log.append(f"{what}: sent after {again} 'not sent' answer(s), {time.time() - started:.1f} s")
        return again

    def cover(self):
        """Something happens that the agent did not do: a real click from outside the server opens a dialog over the button."""
        was = self.counts()["c"]
        subprocess.run(["xdotool", "mousemove", str(self.origin[0] + COVER[0]), str(self.origin[1] + COVER[1]), "click", "1"],
                       env=self.box.env, check=True)
        time.sleep(0.8)
        self.assertEqual(self.counts()["c"], was + 1)

    def test_1_a_press_that_starts_a_video_does_not_stale_the_rest_of_the_view(self):
        before = self.look()
        self.assertEqual(self.press("start the picture", START, before), 0)
        time.sleep(1.5)
        self.assertEqual(self.counts()["s"], 1)
        # the view from before the picture started: the button beside it is still what that view showed
        self.assertEqual(self.press("press beside with the old view", BESIDE, before), 0)
        self.assertEqual(self.counts()["b"], 1)

    def test_2_presses_beside_a_playing_video_all_go_through(self):
        for i in range(3):
            self.assertEqual(self.press(f"press beside the playing picture {i + 1}", BESIDE), 0)
        self.assertEqual(self.counts()["b"], 4)
        regions = (note(self.call("sandbox_screenshot")["content"])["image"].get("motion") or {}).get("dynamic_regions")
        self.assertTrue(any(r["kind"] == "video" and abs(r["width"] - 640) <= 32 and abs(r["height"] - 360) <= 32 for r in regions), regions)
        self.log.append("moving regions reported with a screenshot: " + json.dumps(regions))

    def test_3_a_press_on_the_playing_video_itself_goes_through(self):
        again = self.press("press the playing picture", VIDEO)
        self.assertLessEqual(again, 1)
        self.assertEqual(self.counts()["v"], 1)              # it paused
        self.assertEqual(self.press("press the paused picture", VIDEO), 0)
        self.assertEqual(self.counts()["v"], 2)              # playing again

    def test_4_a_progress_bar_right_above_the_play_button_does_not_block_it(self):
        self.assertEqual(self.press("press play under the ticking bar", PLAY), 0)
        old = self.look()
        time.sleep(3)                                        # the bar and the clock went on meanwhile
        self.assertEqual(self.press("press play with a view from 3 s ago", PLAY, old), 0)
        self.assertEqual(self.counts()["p"], 2)

    def test_5_a_whole_screen_that_ripples_is_still_operated(self):
        self.assertEqual(self.press("switch the ripple on", RIPPLE), 0)
        time.sleep(2)
        self.assertEqual(self.counts()["r"], 1)
        started = time.time()
        for i in range(3):
            self.assertLessEqual(self.press(f"press beside while everything moves {i + 1}", BESIDE), 1)
        self.assertEqual(self.counts()["b"], 7)
        self.assertLess(time.time() - started, 45)           # no call waits out a screen that never settles
        self.assertLessEqual(self.press("press play while everything moves", PLAY), 1)
        self.assertEqual(self.counts()["p"], 3)
        # and while everything moves, a dialog that covers the button still holds the press: the key spot changed
        old, before = self.look(), self.counts()["b"]
        self.cover()
        answer = self.call("sandbox_click", view_id=old, x=self.origin[0] + BESIDE[0], y=self.origin[1] + BESIDE[1], intent="press beside")
        keep("covered-in-ripple", answer["content"])
        body = note(answer["content"])
        self.assertEqual((answer["isError"], body.get("status")), (False, "NOT_SENT_SCREEN_CHANGED"), body.get("action_receipt"))
        self.assertEqual(self.counts()["b"], before)
        # the agent goes on from the screen it was shown: the dialog is pressed away, the button is there again
        self.assertEqual(self.press("press the dialog away", BESIDE, body["fresh_view_id"]), 0)
        self.assertEqual(self.counts()["b"], before)
        self.assertLessEqual(self.press("press beside again", BESIDE), 1)
        self.assertEqual(self.counts()["b"], before + 1)
        self.assertLessEqual(self.press("switch the ripple off", RIPPLE), 1)
        self.assertEqual(self.counts()["r"], 2)

    def test_6_a_change_at_the_key_spot_is_the_one_thing_that_holds_a_press(self):
        """A dialog covers the button behind the agent's back (a real click from outside the server). The press from
        the old view is not sent, and the answer is not an error: the looks at the spot and the screen as it is now."""
        old = self.look()
        before = self.counts()["b"]
        self.cover()
        answer = self.call("sandbox_click", view_id=old, x=self.origin[0] + BESIDE[0], y=self.origin[1] + BESIDE[1], intent="press beside")
        keep("covered", answer["content"])
        body = note(answer["content"])
        self.assertFalse(answer["isError"])
        self.assertIn("status", body, json.dumps({k: body.get(k) for k in ("action_receipt", "clicked", "validation")})[:1500])
        self.assertEqual((body["status"], body["performed"], body["action_receipt"]["input_dispatched"]), ("NOT_SENT_SCREEN_CHANGED", False, False))
        self.assertEqual(self.counts()["b"], before)
        self.assertGreaterEqual(len([p for p in answer["content"] if p.get("type") == "image"]), 2)   # the looks, then the screen now
        self.assertTrue(body["fresh_view_id"])
        self.log.append("covered button: " + body["reason"])


if __name__ == "__main__":
    unittest.main()
