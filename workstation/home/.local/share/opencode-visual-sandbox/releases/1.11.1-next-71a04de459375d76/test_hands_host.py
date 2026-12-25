"""The user's actions on a real screen (run under unshare --user --pid): Xvfb host, Xephyr sandbox, a Chromium page
with buttons. xdotool on the sandbox's own display plays the user while the control file says the sandbox is theirs;
the agent's own input is never in the record. OPENCODE_TEST_KEEP=<dir> keeps the sheet and the screenshot."""
import base64, importlib.util, io, json, os, subprocess, tempfile, time, unittest
from pathlib import Path

from test_watch_host import AUDIO, CHROME, KEEP, keep, note, page_origin

PAGE = """<title>one</title><body style='margin:0;background:#f1f5f9;height:3000px'>
<div style='position:absolute;left:200px;top:120px;width:640px;height:360px;background:#ff0000'></div>
<button id=a style='position:absolute;left:900px;top:180px;width:260px;height:70px;font-size:22px'
 onclick="this.textContent='pressed'">press me</button>
<button id=t style='position:absolute;left:900px;top:300px;width:260px;height:70px;font-size:22px'
 onclick="document.title='two'">other page</button>
<input id=f style='position:absolute;left:900px;top:420px;width:260px;height:40px;font-size:20px'>"""


def images(result):
    return [p for p in result if p.get("type") == "image"]


@unittest.skipUnless(os.path.exists(CHROME), "needs Playwright Chromium")
class HandsHost(unittest.TestCase):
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
        spec = importlib.util.spec_from_file_location("sandbox_hands_host", Path(__file__).with_name("server.py"))
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)
        cls.m.t_open({"gui": True, "title": "hands", "startup_seconds": 6, "width": 1280, "height": 800, "command": [
            CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run", "--disable-gpu",
            "--window-size=1280,800", "--window-position=0,0", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--app=file://" + os.path.join(cls.site, "index.html")]})
        cls.box = next(iter(cls.m.SANDBOXES.values()))

    @classmethod
    def tearDownClass(cls):
        for box in list(cls.m.SANDBOXES.values()):
            box.close()
        cls.host_proc.terminate()

    def call(self, name, **args):
        """One call the way the request handler runs it: what the user changed is looked for before and after."""
        m, box = self.m, self.box
        holds, digest = m.handback_before(box, lambda *a: None)
        self.assertFalse(holds)
        if digest and name in m.INPUT_TOOLS:
            return m.not_sent(box, name, dict(args, sandbox_id=box.id), digest)["content"]
        with box.operation_lock:
            content = m.run_tool(name, dict(args, sandbox_id=box.id), box)
        return m.one_note(m.handback_after(box, {"content": list(content), "isError": False}, digest)["content"])

    def user(self, *argv):
        subprocess.run(["xdotool", *map(str, argv)], env=self.box.env, check=True, capture_output=True)
        time.sleep(0.25)

    def test_1_the_sandbox_is_listened_to_and_the_agents_own_input_is_not_kept(self):
        self.assertIsNotNone(getattr(self.box, "hands", None), getattr(self.box, "hands_problem", None))
        first = self.call("sandbox_screenshot")
        type(self).origin = page_origin(first)
        left, top = self.origin
        pressed = note(self.call("sandbox_click", view_id=note(first)["image"]["view_id"], x=left + 1030, y=top + 215, intent="press me"))
        self.assertIs(pressed["action_receipt"]["input_dispatched"], True)
        time.sleep(0.5)
        self.assertEqual(self.box.hands.events, [])                         # the agent pressed; nobody held the sandbox

    def test_2_what_the_user_did_comes_back_in_order_with_pictures_and_the_way_back(self):
        m, box = self.m, self.box
        left, top = self.origin
        m.write_control(box, "human", "human-bar")                          # 「我来操作」
        time.sleep(1.2)                                                     # the first look at the screen
        self.user("mousemove", left + 1030, top + 335, "click", 1)          # "other page": the window takes another title
        self.user("mousemove", left + 1030, top + 440, "click", 1)          # into the field
        self.user("type", "--delay", 40, "s3cret Pw")                       # nine characters
        self.user("key", "Return")
        self.user("mousemove", left + 500, top + 600)
        for _ in range(3):
            self.user("click", 5)                                           # the wheel, three ticks down
        time.sleep(0.6)
        m.write_control(box, "agent", "human-bar", outcome="done")          # 「交还 Agent」
        result = self.call("sandbox_screenshot")
        keep("handback", result)
        seen = note(result)
        held = seen["user_control"]
        print("\nuser_control:", json.dumps(held, ensure_ascii=False)[:2600])
        self.assertEqual(list(held)[:4], ["schema", "hold", "did", "changed"])
        acts = held["did"]["actions"]
        self.assertEqual([a["what"] for a in acts], ["click", "click", "typed", "key", "scroll"], acts)
        self.assertTrue(abs(acts[0]["x"] - (left + 1030)) <= 2 and abs(acts[0]["y"] - (top + 335)) <= 2, acts[0])
        self.assertEqual(acts[2]["characters"], 9); self.assertEqual(acts[3]["key"], "Enter")
        self.assertEqual((acts[4]["direction"], acts[4]["ticks"]), ("down", 3))
        told = json.dumps(seen, ensure_ascii=False)
        self.assertNotIn("s3cret", told); self.assertNotIn("Pw", told)      # counted, never recorded
        self.assertEqual(held["changed"]["windows"]["retitled"], [{"was": "one", "now": "two"}])
        self.assertEqual(held["now"]["windows"], ["two"])
        self.assertEqual(held["before"]["your_last_step"]["intent"], "press me")
        back = held["to_get_back"]
        self.assertIn("sandbox_scroll up by 3 ticks", " ".join(w["how"] for w in back))
        self.assertEqual(held["cannot_undo"][0]["what"], 4)                 # Enter; then the typed text
        # the answer: the sheet of their pointer actions, then the screen now with the notice across it
        self.assertEqual([p["mimeType"] for p in images(result)], ["image/jpeg", "image/png"])
        self.assertIn("what the user did", seen["images"][0]["shows"])
        from PIL import Image
        sheet = Image.open(io.BytesIO(base64.b64decode(images(result)[0]["data"])))
        self.assertEqual(sheet.size, (3 * 400 + 2 * 6, 250 + 24))           # two clicks and the scroll
        now = Image.open(io.BytesIO(base64.b64decode(images(result)[1]["data"]))).convert("RGB")
        self.assertEqual(now.getpixel((now.width - 6, 4)), (255, 204, 0))
        self.assertNotIn("user_control", note(self.call("sandbox_screenshot")))    # told once

    def test_3_a_hold_between_the_agents_steps_is_in_the_journal(self):
        time.sleep(1.0)
        rows = self.m.screen_journal().events(owner=self.box.id, kinds=("user_actions",), limit=5)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actor"], rows[0]["after_step"].split(":")[0]), ("human", self.box.id))
        self.assertEqual([a["what"] for a in rows[0]["actions"]], ["click", "click", "typed", "key", "scroll"])


if __name__ == "__main__":
    unittest.main()
