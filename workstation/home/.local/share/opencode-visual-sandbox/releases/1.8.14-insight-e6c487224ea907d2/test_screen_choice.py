"""Where the user's own installed application opens: the user's answer, asked as a form; an app that already runs is
answered with where it is. Fixture tests (fakes for the client, /proc and the launch), plus the server over its
real stdio protocol with a harmless stand-in program."""
import importlib.util, json, os, shutil, subprocess, sys, tempfile, threading, time, unittest, uuid
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).parent
# Never the user's screen journal: the stand-in's open_main (2026-11-10: rows of 替身 in the real journal); the
# server started over stdio inherits it.
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()
spec = importlib.util.spec_from_file_location("screen_choice_sandbox", HERE / "server.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

APP = {"id": "player.desktop", "name": "播放器", "entry": "/x/player.desktop", "command": ["/opt/player/player"],
       "identities": {"player"}}
USER = {"gui": True, "application_id": "player.desktop", "profile": "user"}


def body(content):
    return json.loads(content[0]["text"])


class Entry(unittest.TestCase):
    def test_name_is_the_entrys_own_localized_first(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "applications"; folder.mkdir()
            (folder / "a.desktop").write_text("[Desktop Entry]\nType=Application\nName=wechat\nName[zh_CN]=微信\nExec=/bin/true %U\n")
            (folder / "b.desktop").write_text("[Desktop Entry]\nType=Application\nExec=/bin/true\n")
            with patch.dict(m.SERVER_ENV, {"XDG_DATA_HOME": root}, clear=True):
                self.assertEqual(m.installed_application("a.desktop")["name"], "微信")
                self.assertEqual(m.installed_application("b.desktop")["name"], "b")


class Where(unittest.TestCase):
    def where(self, rows, boxes=(), main=":1"):
        fake = {f"sbx_{b.display}": b for b in boxes}
        with patch.object(m, "running_instances", return_value=rows), patch.object(m, "SANDBOXES", fake), \
                patch.object(m, "user_session_env", return_value={"DISPLAY": main} if main else {}):
            return m.screen_of(APP)

    def test_each_place(self):
        box = type("Box", (), {"display": 340})()
        self.assertIsNone(self.where([]))
        self.assertEqual(self.where([{"pid": 1, "display": 340}, {"pid": 2, "display": None}], [box]), ("here", box))
        self.assertEqual(self.where([{"pid": 1, "display": 1}, {"pid": 2, "display": None}]), ("main", ":1"))
        self.assertEqual(self.where([{"pid": 1, "display": 340}]), ("private", ":340"))
        self.assertEqual(self.where([{"pid": 1, "display": None}]), ("unknown", None))
        # a private screen wins over the main one only when it is this server's
        self.assertEqual(self.where([{"pid": 1, "display": 1}, {"pid": 2, "display": 340}], [box]), ("here", box))

    def test_display_numbers(self):
        self.assertEqual([m.display_number(v) for v in (":1", ":340.0", "host:12", "", None, "wayland-0")], [1, 340, 12, None, None, None])

    def test_running_instances_reads_the_real_proc(self):
        with tempfile.TemporaryDirectory() as root:
            name = "ocwhere-" + uuid.uuid4().hex[:8]
            exe = shutil.copy("/bin/sleep", os.path.join(root, name))
            proc = subprocess.Popen([exe, "30"], env={"DISPLAY": ":977", "PATH": "/usr/bin"})
            try:
                deadline = time.monotonic() + 5
                rows = []
                while not rows and time.monotonic() < deadline:
                    rows = m.running_instances({"identities": {name}})
                    time.sleep(0.05)
                self.assertEqual(rows, [{"pid": proc.pid, "display": 977}])
            finally:
                proc.kill(); proc.wait()
            self.assertEqual(m.running_instances({"identities": {name}}), [])


class Place(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, self.state, True)
        self.started = []
        for target, value in (("SCREEN_CHOICES", os.path.join(self.state, "kept", "screens.json")), ("MAIN_SCREEN", True),
                              ("screen_of", lambda application: self.running),
                              ("open_on_main_screen", lambda application, by: self.started.append(by) or [{"type": "text", "text": json.dumps({"status": "OPENED_ON_MAIN_SCREEN"})}]),
                              ("ask_user", lambda message, title, options: self.asked.append((message, title, options)) or self.answer)):
            p = patch.object(m, target, value); p.start(); self.addCleanup(p.stop)
        self.running, self.asked, self.answer = None, [], (None, "no_form")

    def test_isolated_copy_is_private_without_a_question(self):
        for args in ({"gui": True, "application_id": "player.desktop"}, {**USER, "profile": "isolated", "screen": "private"}):
            self.assertEqual(m.place(APP, args), (None, {}))
        self.assertEqual(self.asked, [])
        with self.assertRaisesRegex(m.ToolError, "only runs on a private"):
            m.place(APP, {**USER, "profile": "isolated", "screen": "main"})

    def test_running_app_is_an_answer_not_an_error(self):
        for where, status in ((("main", ":1"), "RUNNING_ON_MAIN_SCREEN"), (("private", ":340"), "RUNNING_ON_ANOTHER_PRIVATE_SCREEN"),
                              (("unknown", None), "RUNNING_ELSEWHERE")):
            self.running = where
            answer, note = m.place(APP, {**USER, "screen": "main"})
            self.assertIsNone(note)
            self.assertEqual((body(answer)["status"], body(answer)["opened"]), (status, False))
        self.running = ("main", ":1")
        self.assertIn("open-computer-use", body(m.place(APP, USER)[0])["next"])
        self.assertEqual((self.asked, self.started), ([], []))

    def test_running_here_shows_that_screen(self):
        box = type("Box", (), {"id": "sbx_1", "operation_lock": threading.RLock()})()
        self.running = ("here", box)
        with patch.object(m, "observation", side_effect=lambda b, a, after: [b, a, after]) as look:
            answer, note = m.place(APP, {**USER, "startup_seconds": 9, "scale": 0.5})
        self.assertIs(answer[0], box); self.assertEqual(answer[1], {"scale": 0.5})
        self.assertEqual(answer[2]["status"], "ALREADY_OPEN_ON_THIS_PRIVATE_SCREEN"); self.assertIsNone(note)

    def test_the_users_form_answer_decides(self):
        self.answer = ("private", None)
        answer, note = m.place(APP, USER)
        self.assertIsNone(answer); self.assertEqual(note["screen"], "private"); self.assertIn("the user, just now", note["screen_chosen_by"])
        message, title, options = self.asked[0]
        self.assertIn("播放器", message); self.assertEqual([c for c, _ in options], ["main", "private", "main_always", "private_always"])
        self.answer = ("main", None)
        self.assertEqual(body(m.place(APP, USER)[0])["status"], "OPENED_ON_MAIN_SCREEN")
        self.assertEqual(len(self.started), 1); self.assertIsNone(m.remembered_screen("player.desktop"))

    def test_a_standing_answer_is_kept_used_and_forgotten_on_ask(self):
        self.answer = ("main_always", None)
        m.place(APP, USER)
        self.assertEqual(m.remembered_screen("player.desktop")["screen"], "main")
        self.assertEqual(os.stat(os.path.dirname(m.SCREEN_CHOICES)).st_mode & 0o777, 0o700)
        self.asked.clear(); self.answer = (None, "no_form")
        self.assertEqual(body(m.place(APP, USER)[0])["status"], "OPENED_ON_MAIN_SCREEN")
        self.assertEqual(self.asked, []); self.assertIn("standing answer", self.started[-1])
        self.answer = ("private_always", None)
        answer, note = m.place(APP, {**USER, "screen": "ask"})
        self.assertEqual(len(self.asked), 1); self.assertEqual(note["screen"], "private")
        self.assertEqual(m.remembered_screen("player.desktop")["screen"], "private")

    def test_what_the_user_said_in_chat_needs_no_form(self):
        self.assertEqual(body(m.place(APP, {**USER, "screen": "main"})[0])["status"], "OPENED_ON_MAIN_SCREEN")
        answer, note = m.place(APP, {**USER, "screen": "private"})
        self.assertIsNone(answer); self.assertEqual(note["screen"], "private"); self.assertEqual(self.asked, [])

    def test_no_answer_hands_the_question_to_the_agent(self):
        for why, status in (("no_form", "ASK_THE_USER_WHICH_SCREEN"), ("unanswered", "ASK_THE_USER_WHICH_SCREEN"), ("dismissed", "USER_DID_NOT_CHOOSE")):
            self.answer = (None, why)
            answer, note = m.place(APP, USER)
            self.assertEqual(body(answer)["status"], status); self.assertIsNone(note)
        self.answer = (None, "no_form")
        self.assertIn("screen set to their answer", body(m.place(APP, USER)[0])["next"])
        self.assertEqual(self.started, [])
        self.answer = (None, "cancelled")
        with self.assertRaisesRegex(m.ToolError, "interrupted"):
            m.place(APP, USER)

    def test_main_screen_switched_off(self):
        with patch.object(m, "MAIN_SCREEN", False):
            answer, note = m.place(APP, USER)
            self.assertIsNone(answer); self.assertIn("not switched on", note["screen_chosen_by"]); self.assertEqual(self.asked, [])
            self.assertEqual(body(m.place(APP, {**USER, "screen": "main"})[0])["status"], "MAIN_SCREEN_NOT_AVAILABLE")
        self.assertEqual(self.started, [])


class Ask(unittest.TestCase):
    OPTIONS = [("main", "主屏幕"), ("private", "私有屏幕")]

    def ask(self, reply=None, seconds="5", cancel=None):
        """reply(request) -> the client's message, sent back the way main() routes it; None never answers."""
        sent = []
        def emit(message):
            sent.append(message)
            if message.get("method") == "elicitation/create" and reply is not None:
                def answer():
                    entry = m.ASKED[message["id"]]
                    entry["response"] = dict(reply(message), id=message["id"]); entry["done"].set()
                threading.Timer(0.05, answer).start()
        m.CALL.session, m.CALL.progress, m.CALL.cancel = "ses_1", None, cancel
        with patch.dict(m.CLIENT, {"elicitation": True}), patch.object(m, "EMIT", [emit]), \
                patch.dict(m.SERVER_ENV, {"OPENCODE_VISUAL_SANDBOX_ASK_SECONDS": seconds}):
            return m.ask_user("在哪里打开？", "屏幕", self.OPTIONS), sent

    def test_accept_decline_error(self):
        got, sent = self.ask(lambda r: {"result": {"action": "accept", "content": {"choice": "main"}}})
        self.assertEqual(got, ("main", None))
        request = sent[0]
        self.assertEqual(request["method"], "elicitation/create"); self.assertEqual(request["params"]["_meta"], {"ai.opencode/sessionID": "ses_1"})
        self.assertEqual(request["params"]["requestedSchema"]["properties"]["choice"]["oneOf"][1], {"const": "private", "title": "私有屏幕"})
        self.assertEqual(self.ask(lambda r: {"result": {"action": "decline"}})[0], (None, "dismissed"))
        self.assertEqual(self.ask(lambda r: {"result": {"action": "accept", "content": {"choice": "elsewhere"}}})[0], (None, "dismissed"))
        self.assertEqual(self.ask(lambda r: {"error": {"code": -32601, "message": "no"}})[0], (None, "no_form"))
        self.assertEqual(m.ASKED, {})

    def test_nobody_answers_and_the_form_is_withdrawn(self):
        started = time.monotonic()
        got, sent = self.ask(seconds="2")
        self.assertEqual(got, (None, "unanswered")); self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(sent[-1]["method"], "notifications/cancelled"); self.assertEqual(sent[-1]["params"]["requestId"], sent[0]["id"])

    def test_cancelled_call(self):
        cancel = threading.Event(); threading.Timer(0.3, cancel.set).start()
        got, sent = self.ask(cancel=cancel)
        self.assertEqual(got, (None, "cancelled")); self.assertEqual(sent[-1]["method"], "notifications/cancelled")

    def test_client_without_forms_is_not_asked(self):
        with patch.dict(m.CLIENT, {"elicitation": False}), patch.object(m, "EMIT", [lambda message: self.fail("asked")]):
            self.assertEqual(m.ask_user("?", "t", self.OPTIONS), (None, "no_form"))


class Desktop(unittest.TestCase):
    def test_private_only_points_at_the_desktop_tools(self):
        with patch.object(m, "PRIVATE_ONLY", True), patch.object(m, "SERVER_ENV", {}), patch.object(m, "SANDBOXES", {}):
            for tool in (m.t_windows, m.t_window_capture):
                answer = body(tool({"query": "QQ音乐"}))
                self.assertEqual(answer["status"], "LOOK_WITH_THE_DESKTOP_TOOLS"); self.assertIn("open-computer-use", answer["next"])

    def test_a_window_on_an_own_private_screen_is_shown(self):
        box = type("Box", (), {"id": "sbx_9", "title": "visual sandbox", "command": ["/opt/qq/qqmusic"], "gui": True,
                               "application": {"name": "QQ音乐", "id": "qqmusic.desktop", "identities": {"qqmusic"}},
                               "operation_lock": threading.RLock(), "alive": lambda self: True,
                               "windows": lambda self: [{"title": "QQ音乐"}]})()
        with patch.object(m, "PRIVATE_ONLY", True), patch.object(m, "SERVER_ENV", {}), patch.object(m, "SANDBOXES", {"sbx_9": box}), \
                patch.object(m, "observation", side_effect=lambda b, a, after: [b, a, after]):
            answer = m.t_window_capture({"query": "qq音乐", "scale": 0.5, "window_id": "7"})
            self.assertIs(answer[0], box); self.assertEqual(answer[1], {"scale": 0.5}); self.assertEqual(answer[2]["status"], "ON_YOUR_PRIVATE_SCREEN")
            self.assertEqual(body(m.t_windows({"query": "firefox"}))["private_screens_here"], [{"sandbox_id": "sbx_9", "title": "visual sandbox"}])


class Protocol(unittest.TestCase):
    """The server as OpenCode starts it, over stdio: the form goes out as a request of the server's own and the
    client's answer comes back between the call and its result."""

    def setUp(self):
        self.root = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, self.root, True)
        self.name = "ocmain-" + uuid.uuid4().hex[:8]
        self.exe = shutil.copy("/bin/sleep", os.path.join(self.root, self.name))
        apps = Path(self.root, "data", "applications"); apps.mkdir(parents=True)
        (apps / "standin.desktop").write_text(f"[Desktop Entry]\nType=Application\nName=Stand-in\nName[zh_CN]=替身\nExec={self.exe} 40 %U\n")
        os.makedirs(os.path.join(self.root, "run"), mode=0o700)

    def server(self, elicitation=True, **env):
        base = {k: v for k, v in os.environ.items() if not k.startswith("OPENCODE_VISUAL_SANDBOX_")}
        base.update(XDG_DATA_HOME=os.path.join(self.root, "data"), XDG_STATE_HOME=os.path.join(self.root, "state"),
                    XDG_RUNTIME_DIR=os.path.join(self.root, "run"), XDG_DATA_DIRS=os.path.join(self.root, "none"),
                    OPENCODE_VISUAL_SANDBOX_PRIVATE_ONLY="1", OPENCODE_VISUAL_SANDBOX_NO_SCOPE="1",
                    OPENCODE_VISUAL_SANDBOX_MAIN_DISPLAY=":977", OPENCODE_VISUAL_SANDBOX_ASK_SECONDS="3", **env)
        proc = subprocess.Popen([sys.executable, "-B", str(HERE / "server.py")], env=base, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdin.close(), proc.stdout.close()))
        self.proc = proc
        self.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {"elicitation": {}} if elicitation else {}, "clientInfo": {"name": "t", "version": "0"}}})
        self.instructions = self.read()["result"]["instructions"]
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n"); self.proc.stdin.flush()

    def read(self):
        line = self.proc.stdout.readline()
        self.assertTrue(line, "the server closed its output")
        return json.loads(line)

    def open(self, rid, **args):
        self.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {
            "name": "sandbox_open", "arguments": {"gui": True, "application_id": "standin.desktop", "profile": "user", **args},
            "_meta": {"ai.opencode/sessionID": "ses_t"}}})

    def result(self, rid):
        while True:
            message = self.read()
            if message.get("id") == rid and "method" not in message:
                return message["result"]

    def stand_ins(self):
        return m.running_instances({"identities": {self.name}})

    def tearDown(self):
        for row in self.stand_ins():
            os.kill(row["pid"], 9)

    def test_catalog_hides_what_this_server_does_not_do(self):
        self.server()
        self.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {t["name"]: t for t in self.read()["result"]["tools"]}
        self.assertNotIn("desktop_windows", tools); self.assertNotIn("window_capture", tools)
        self.assertEqual(tools["sandbox_open"]["inputSchema"]["properties"]["screen"]["enum"], ["main", "private", "ask"])
        self.assertIn("watch", self.instructions); self.assertNotIn("window_capture", self.instructions)
        self.send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "window_capture", "arguments": {"query": "QQ音乐"}}})
        answer = self.result(3)
        self.assertFalse(answer["isError"]); self.assertEqual(body(answer["content"])["status"], "LOOK_WITH_THE_DESKTOP_TOOLS")

    def test_the_form_is_asked_and_main_opens_in_the_users_session(self):
        self.server(OPENCODE_VISUAL_SANDBOX_MAIN_SCREEN="1")
        self.open(5)
        request = self.read()
        while request.get("method") != "elicitation/create":
            request = self.read()
        self.assertIn("替身", request["params"]["message"]); self.assertEqual(request["params"]["_meta"], {"ai.opencode/sessionID": "ses_t"})
        self.assertEqual(self.stand_ins(), [])      # nothing starts before the user answers
        self.send({"jsonrpc": "2.0", "id": request["id"], "result": {"action": "accept", "content": {"choice": "main"}}})
        answer = self.result(5)
        self.assertFalse(answer["isError"])
        note = body(answer["content"])
        self.assertEqual((note["status"], note["screen"], note["visible_on_user_desktop"], note["sandbox_id"]), ("OPENED_ON_MAIN_SCREEN", "main", True, None))
        self.assertEqual([row["display"] for row in self.stand_ins()], [977])
        # asked again while it runs: where it is, and no second copy
        self.open(6)
        again = self.result(6)
        self.assertFalse(again["isError"]); self.assertEqual(body(again["content"])["status"], "RUNNING_ON_MAIN_SCREEN")
        self.assertEqual(len(self.stand_ins()), 1)

    def test_declined_and_unanswered_forms_start_nothing(self):
        self.server(OPENCODE_VISUAL_SANDBOX_MAIN_SCREEN="1")
        self.open(5)
        request = self.read()
        while request.get("method") != "elicitation/create":
            request = self.read()
        self.send({"jsonrpc": "2.0", "id": request["id"], "result": {"action": "decline"}})
        answer = self.result(5)
        self.assertFalse(answer["isError"]); self.assertEqual(body(answer["content"])["status"], "USER_DID_NOT_CHOOSE")
        self.open(6)
        seen, answer = [], None
        while answer is None:
            message = self.read()
            seen.append(message.get("method"))
            if message.get("id") == 6 and "method" not in message:
                answer = message["result"]
        self.assertFalse(answer["isError"]); self.assertEqual(body(answer["content"])["status"], "ASK_THE_USER_WHICH_SCREEN")
        self.assertIn("notifications/cancelled", seen)
        self.assertEqual(self.stand_ins(), [])

    def test_a_client_without_forms_gets_the_question_as_the_answer(self):
        self.server(elicitation=False, OPENCODE_VISUAL_SANDBOX_MAIN_SCREEN="1")
        self.open(5)
        answer = self.result(5)
        note = body(answer["content"])
        self.assertFalse(answer["isError"]); self.assertEqual(note["status"], "ASK_THE_USER_WHICH_SCREEN"); self.assertIn("替身", note["question"])
        self.open(6, screen="main")         # the agent asked in the chat and passes the user's answer on
        self.assertEqual(body(self.result(6)["content"])["status"], "OPENED_ON_MAIN_SCREEN")
        self.assertEqual([row["display"] for row in self.stand_ins()], [977])


if __name__ == "__main__":
    unittest.main()
