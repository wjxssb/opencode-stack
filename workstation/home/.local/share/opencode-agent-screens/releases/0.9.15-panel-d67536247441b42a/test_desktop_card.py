"""「整个桌面」 (desktop_card.py, desktop_host.py): the user's desktop as a card of the side panel, a view of the agent's
steps there and a stop, never a way in. The rows and the rules without X servers; the card itself on real X servers (a
small screen stands for the desktop), through the feed as the panel and the Watch speak it: run those with ./sealed.sh."""
import json
import os
import shutil
import signal
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import desktop_card  # noqa: E402
from testkit import sealed_only  # noqa: E402


def stamp(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(epoch))


def begin(at, session="ses_a", why="回复妈妈的消息", app="微信", action="click", what="发送"):
    return {"phase": "begin", "at": stamp(at), "session": session, "action": action, "app": app, "why": why, "what": what}


def end(at, session="ses_a", outcome="done", action="click", app="微信", what="发送", **more):
    return {"phase": "end", "at": stamp(at), "session": session, "action": action, "app": app, "what": what,
            "point": [10, 20], "did": ["click"], "outcome": outcome, **more}


class Folder(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="desktop-card-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "acts.jsonl"
        patcher = mock.patch.dict(os.environ, {"OPENCODE_DESKTOP_LOG": str(self.log), "XDG_RUNTIME_DIR": str(self.tmp / "run")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, *rows, junk_first=False):
        with open(self.log, "w") as f:
            if junk_first:
                f.write("x" * (desktop_card.TAIL + 10) + "\n")
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")


class Rows(Folder):
    def test_a_begin_row_without_its_end_is_the_step_in_progress(self):
        now = time.time()
        self.write(end(now - 30), begin(now - 1))
        state = desktop_card.state(now=now)
        self.assertEqual(state["running"]["why"], "回复妈妈的消息")
        first, second, running = desktop_card.lines(state, now)
        self.assertTrue(running)
        self.assertEqual((first, second), ("回复妈妈的消息", "微信 · 点击「发送」"))
        record = desktop_card.activity(state, now)
        self.assertTrue(record["running"])
        self.assertEqual(record["session"], "ses_a")

    def test_its_end_row_ends_it_and_it_is_shown_a_moment(self):
        now = time.time()
        self.write(begin(now - 3), end(now - 2, outcome="USER_ACTIVE"))
        state = desktop_card.state(now=now)
        self.assertIsNone(state["running"])
        first, _, running = desktop_card.lines(state, now)
        self.assertFalse(running)
        self.assertEqual(first, "上一步（被你停下）：微信 · 点击「发送」")
        later = desktop_card.lines(state, now + desktop_card.DONE_SHOWN + 1)[0]
        self.assertEqual(later, "Agent 没有在操作你的桌面")

    def test_old_rows_without_a_phase_are_end_rows(self):
        now = time.time()
        row = end(now - 1)
        del row["phase"]
        self.write(begin(now - 2), row)
        self.assertIsNone(desktop_card.state(now=now)["running"])

    def test_each_session_has_its_own_step_and_a_begin_left_open_long_ago_is_none(self):
        now = time.time()
        self.write(begin(now - desktop_card.STEP_MOST - 5, session="ses_old"), begin(now - 2, session="ses_b", why="开一局游戏"),
                   end(now - 1, session="ses_a"))
        state = desktop_card.state(now=now)
        self.assertEqual(state["running"]["session"], "ses_b")
        self.write(begin(now - desktop_card.STEP_MOST - 5, session="ses_old"))
        self.assertIsNone(desktop_card.state(now=now)["running"])

    def test_what_is_typed_is_never_shown(self):
        now = time.time()
        # The desktop tool writes only how many characters; a row that held a text anyway is not read for it.
        self.write(begin(now - 1, action="type", why="", what="消息框") | {"text": "我的密码 hunter2"})
        first, second, _ = desktop_card.lines(desktop_card.state(now=now), now)
        self.assertNotIn("hunter2", first + second)
        self.assertEqual(first, "微信 · 输入文字「消息框」")

    def test_a_row_cut_off_where_the_reading_began_is_left_out(self):
        now = time.time()
        self.write(begin(now - 1), junk_first=True)
        rows = desktop_card.tail_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(desktop_card.tail_rows(self.tmp / "none.jsonl"), [])


class Stop(Folder):
    def test_the_request_names_the_session_in_progress_and_is_the_users_alone(self):
        now = time.time()
        self.write(begin(now - 1, session="ses_b"))
        told = desktop_card.request_stop()
        path = desktop_card.stop_path()
        self.assertEqual(json.loads(path.read_text()), told)
        self.assertEqual((told["session"], told["by"]), ("ses_b", "card"))
        self.assertAlmostEqual(told["at"], time.time(), delta=2)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["stop"], "nothing half-written is left")

    def test_between_steps_it_names_the_session_that_operated_last_if_recently(self):
        now = time.time()
        self.write(begin(now - 5, session="ses_c"), end(now - 4, session="ses_c"))
        self.assertEqual(desktop_card.request_stop()["session"], "ses_c")
        self.write(end(now - desktop_card.SESSION_RECENT - 5, session="ses_c"))
        self.assertIsNone(desktop_card.request_stop()["session"])
        self.log.unlink()
        self.assertIsNone(desktop_card.request_stop()["session"])

    def test_the_desktop_tools_reader_takes_it(self):
        """What the desktop tool's own reader (act.card_stop, branch everything-cu) goes by: a file of this user's, its
        time, and "at" after the session first used the tool ("session" is written for the reader's words only)."""
        now = time.time()
        self.write(begin(now - 1, session="ses_b"))
        told = desktop_card.request_stop()
        st, record = desktop_card.stop_path().stat(), json.loads(desktop_card.stop_path().read_text())
        self.assertGreaterEqual(st.st_mtime, now - 1)
        self.assertEqual(st.st_uid, os.getuid())
        self.assertGreater(float(record["at"]), now - 1)
        self.assertEqual(record, told)


class Guard(Folder):
    class Card:
        id, kind, info, box = desktop_card.ID, "desktop", {"kind": "desktop"}, (0, 0, 1280, 790)

    class No(Exception):
        def __init__(self, code, words, **facts):
            super().__init__(words)
            self.code, self.facts = code, facts

    def setUp(self):
        super().setUp()
        self.card = self.Card()
        self.card.dir = str(self.tmp / desktop_card.ID)
        os.makedirs(self.card.dir)
        Path(self.card.dir, "host.json").write_text(json.dumps({"stop": [1100, 730, 150, 40]}))

    def code(self, op, **request):
        try:
            answer = desktop_card.guard(op, {"op": op, "card": self.card.id, **request}, self.card, self.No)
        except self.No as refused:
            return refused.code
        return "stopped" if answer and answer.get("stopped") else "ignored" if answer else "goes on"

    def test_only_the_view_its_size_and_its_stop_go(self):
        for op in ("card", "stage", "resize", "handover", "watching"):
            self.assertEqual(self.code(op), "goes on", op)
        for op in ("still", "words", "elements", "at", "about", "key", "text", "paste", "clipboard", "hand_over", "take_over",
                   "control", "navigate", "zoom", "url"):
            self.assertEqual(self.code(op), "VIEW_ONLY", op)
        self.assertEqual(self.code("close"), "PERMANENT")
        self.assertFalse(desktop_card.stop_path().exists())

    def test_a_press_on_stop_stops_and_one_elsewhere_is_refused(self):
        self.assertEqual(self.code("pointer", action="click", x=500, y=300), "VIEW_ONLY")
        self.assertEqual(self.code("pointer", action="scroll", x=1170, y=750, amount=3), "VIEW_ONLY")
        self.assertEqual(self.code("pointer", action="drag", x=1170, y=750, to=[[10, 10]]), "VIEW_ONLY")
        self.assertEqual(self.code("pointer", action="click", x=1170, y=750, button=3), "VIEW_ONLY")
        self.assertEqual(self.code("pointer", action="move", x=500, y=300), "ignored")
        self.assertFalse(desktop_card.stop_path().exists())
        self.assertEqual(self.code("pointer", action="down", x=1170 / 1280, y=750 / 790, unit="fraction"), "stopped")
        self.assertEqual(self.code("pointer", action="up", x=1170, y=750), "ignored")
        self.assertTrue(desktop_card.stop_path().exists())
        self.assertTrue(Path(self.card.dir, "stopped.json").exists(), "the host is told it was pressed")

    def test_the_stop_op_stops(self):
        self.assertEqual(self.code("desktop_stop"), "stopped")

    def test_an_agent_is_refused_everything_even_the_stop(self):
        for op, more in (("card", {}), ("still", {}), ("desktop_stop", {}), ("pointer", {"action": "click", "x": 1170, "y": 750})):
            self.assertEqual(self.code(op, by="agent", **more), "NOT_FOR_AGENT", op)
        self.assertFalse(desktop_card.stop_path().exists())

    def test_it_is_on_only_on_the_live_agent_screen_unless_asked(self):
        with mock.patch.dict(os.environ, {"OPENCODE_DESKTOP_CARD": ""}):
            self.assertTrue(desktop_card.enabled(":418"))
            self.assertFalse(desktop_card.enabled(":99"))
        with mock.patch.dict(os.environ, {"OPENCODE_DESKTOP_CARD": "0"}):
            self.assertFalse(desktop_card.enabled(":418"))
        with mock.patch.dict(os.environ, {"OPENCODE_DESKTOP_CARD": "1"}):
            self.assertTrue(desktop_card.enabled(":99"))


class Drawn(Folder):
    def test_the_bar_says_the_step_and_has_stop_where_host_json_says(self):
        import desktop_host
        from PIL import Image
        now = time.time()
        self.write(begin(now - 1))
        room = (1280, 790)
        desktop = Image.new("RGB", (3840, 2160), (200, 30, 30))
        picture = desktop_host.scaled(desktop, room)
        canvas = desktop_host.compose(room, picture, desktop_card.state(now=now), False, "", desktop_host.Fonts(), now)
        self.assertEqual(canvas.size, room)
        area, top, (sx, sy, sw, sh) = desktop_host.layout(room)
        self.assertEqual(area, (1280, top))
        self.assertGreater(top, 600)
        self.assertEqual(picture[0].size[0] / picture[0].size[1], 16 / 9)
        self.assertEqual(canvas.getpixel((640, top // 2)), (200, 30, 30), "the desktop is above the bar")
        self.assertEqual(canvas.getpixel((sx + 4, sy + sh // 2)), desktop_host.RED, "停止 is red while the agent acts")
        self.assertTrue(sx + sw <= room[0] and sy + sh <= room[1] and sy >= top)
        idle = desktop_host.compose(room, picture, desktop_card.state([], now), False, "", desktop_host.Fonts(), now)
        self.assertEqual(idle.getpixel((sx + 4, sy + sh // 2)), desktop_host.RED_IDLE)
        for size in ((320, 240), (4096, 2304), (800, 1400)):
            _, top, (sx, sy, sw, sh) = desktop_host.layout(size)
            self.assertTrue(0 < top < size[1] and 0 <= sx and sx + sw <= size[0] and top <= sy and sy + sh <= size[1], size)


@sealed_only
class HostAlone(unittest.TestCase):
    def test_it_ends_when_the_desktop_goes_so_that_the_keeper_starts_it_for_the_next_session(self):
        import subprocess
        from testkit import xvfb
        desk_proc, desk = xvfb("640x480x24")
        host_proc, host = xvfb("1280x800x24")
        tmp = Path(tempfile.mkdtemp(prefix="desktop-host-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        env = {**os.environ, "OPENCODE_DESKTOP_LOG": str(tmp / "acts.jsonl"), "XDG_RUNTIME_DIR": str(tmp)}
        env.pop("XAUTHORITY", None)
        card = tmp / desktop_card.ID
        card.mkdir()
        proc = subprocess.Popen([sys.executable, "-I", "-B", str(HERE / "desktop_host.py"), "--dir", str(card), "--title", "t",
                                 "--host-display", host, "--source-display", desk, "--width", "640", "--height", "400"],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.time() + 15
            while not (card / "host.json").exists() and time.time() < deadline:
                time.sleep(0.1)
            self.assertEqual(json.loads((card / "host.json").read_text())["pid"], proc.pid)
            desk_proc.terminate()
            desk_proc.wait(5)
            self.assertEqual(proc.wait(desktop_card_host_wait()), 3, proc.stderr.read().decode()[-2000:])
            self.assertIn(b"desktop_gone", proc.stdout.read())
        finally:
            for p in (proc, desk_proc, host_proc):
                if p.poll() is None:
                    p.kill()
                    p.wait(5)


def desktop_card_host_wait():
    import desktop_host
    return desktop_host.LOOK_IDLE + 5


@sealed_only
class DesktopCard(unittest.TestCase):
    """The card on real X servers: the feed's keeper starts it, it shows the small screen that stands for the desktop with
    the agent's step, its 停止 asks the desktop tool to stop, and nothing reaches the desktop through it."""

    @classmethod
    def setUpClass(cls):
        from testkit import Lab
        cls.acts = Path(tempfile.mkdtemp(prefix="desktop-acts-")) / "acts.jsonl"
        cls.lab = Lab(desktop=True, env={"OPENCODE_DESKTOP_CARD": "1", "OPENCODE_DESKTOP_LOG": str(cls.acts)})
        cls.stop_file = cls.lab.tmp / "opencode-desktop" / "stop"
        # A window on the desktop that says what reaches it, filling the desktop's screen
        cls.window_log = cls.lab.tmp / "desktop-window.jsonl"
        cls.lab.start([sys.executable, "-B", str(HERE / "testkit_window.py"), "桌面上的程序", "22aa44", str(cls.window_log),
                       "640x480"], env={"DISPLAY": cls.lab.desk})
        cls.lab.until(lambda: cls.window_log.exists() and "start" in cls.window_log.read_text(), 10, "the desktop's window")

    @classmethod
    def tearDownClass(cls):
        errors = cls.lab.errors()
        cls.lab.close()
        shutil.rmtree(cls.acts.parent, True)
        assert not errors, errors

    def card(self):
        return self.lab.until(lambda: self.lab.card(desktop_card.ID), 30, "the desktop card")

    def host(self):
        return json.loads((self.lab.tmp / "cards" / desktop_card.ID / "host.json").read_text())

    def reached(self):
        """What reached the desktop's window: presses, keys, motion (its start and being shown are no input)."""
        rows = [json.loads(line) for line in self.window_log.read_text().splitlines()]
        return [r for r in rows if r.get("what") in ("press", "release", "move", "key", "pasted", "copied")]

    def write(self, *rows):
        with open(self.acts, "a") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def desk_pointer(self):
        from Xlib import display
        d = display.Display(self.lab.desk)
        try:
            p = d.screen().root.query_pointer()
            return p.root_x, p.root_y
        finally:
            d.close()

    def test_1_it_is_listed_as_a_permanent_view_only_card_of_the_users(self):
        card = self.card()
        self.assertEqual((card["kind"], card["source"], card["owner"], card["title"]), ("desktop", "panel", "user", "整个桌面"))
        self.assertTrue(card["permanent"] and card["view_only"])
        self.assertEqual(card["holder"]["who"], "user")
        time.sleep(1.0)
        started = [r for r in self.lab.told("bar_started") if r.get("card") == desktop_card.ID]
        self.assertEqual(started, [], "no control bar: it is never handed to an agent")

    def test_2_its_picture_is_the_desktop(self):
        card = self.card()
        _, top, _ = __import__("desktop_host").layout(tuple(card["size"]))

        def green():
            _, picture = self.lab.picture(card["id"])
            r, g, b = picture.getpixel((picture.width // 2, round(top * picture.height / card["size"][1]) // 2))
            return g > 140 and r < 90 and b < 110
        self.lab.until(green, 15, "the desktop's window in the card")

    def test_3_the_step_in_progress_is_shown_and_its_end(self):
        self.card()
        now = time.time()
        self.write(begin(now, session="ses_t", why="打开设置看看", app="桌面上的程序", what="按钮"))
        card = self.lab.until(lambda: (lambda c: c if c and c.get("acting") else None)(self.lab.card(desktop_card.ID)), 10,
                              "the step on the card")
        self.assertIn("打开设置看看", card["step"]["text"])
        time.sleep(0.6)                 # (the bar is drawn on the host's next pass)
        self.lab.picture(card["id"])[1].save(Path(os.environ.get("EVIDENCE_DIR") or self.lab.tmp) / "desktop-card-acting.png")
        self.assertIn("桌面上的程序 · 点击「按钮」", card["step"]["text"])
        self.write(end(time.time(), session="ses_t", app="桌面上的程序", what="按钮"))
        card = self.lab.until(lambda: (lambda c: c if c and not c.get("acting") else None)(self.lab.card(desktop_card.ID)), 10,
                              "the step's end")
        self.assertIn("上一步", card["step"]["text"])

    def test_4_stop_through_the_feed_asks_the_desktop_tool(self):
        card = self.card()
        self.write(begin(time.time(), session="ses_s"))
        self.lab.until(lambda: self.lab.card(desktop_card.ID).get("acting"), 10, "the step")
        x, y, w, h = self.host()["stop"]
        answer = self.lab.ask(op="pointer", card=card["id"], x=x + w // 2, y=y + h // 2, action="click")
        self.assertTrue(answer.get("stopped"), answer)
        told = json.loads(self.stop_file.read_text())
        self.assertEqual((told["session"], told["by"]), ("ses_s", "card"))
        self.assertEqual(stat.S_IMODE(self.stop_file.stat().st_mode), 0o600)
        again = self.lab.ask(op="desktop_stop")
        self.assertTrue(again.get("stopped"), again)
        self.assertGreaterEqual(json.loads(self.stop_file.read_text())["at"], told["at"])
        self.write(end(time.time(), session="ses_s", outcome="USER_ACTIVE"))

    def test_5_nothing_reaches_the_desktop_through_it(self):
        card = self.card()
        before, pointer = len(self.reached()), self.desk_pointer()
        mtime = self.stop_file.stat().st_mtime_ns if self.stop_file.exists() else None
        refused = {
            "click": self.lab.ask(op="pointer", card=card["id"], x=300, y=200, action="click"),
            "scroll": self.lab.ask(op="pointer", card=card["id"], x=300, y=200, action="scroll", amount=3),
            "key": self.lab.ask(op="key", card=card["id"], key="Return"),
            "text": self.lab.ask(op="text", card=card["id"], text="hello"),
            "paste": self.lab.ask(op="paste", card=card["id"], text="hello"),
            "clipboard": self.lab.ask(op="clipboard", card=card["id"], action="get"),
            "still": self.lab.ask(op="still", card=card["id"]),
            "words": self.lab.ask(op="words", card=card["id"]),
            "hand_over": self.lab.ask(op="hand_over", card=card["id"], session="ses_x"),
        }
        for what, answer in refused.items():
            self.assertEqual((answer["ok"], answer["code"]), (False, "VIEW_ONLY"), what)
        self.assertEqual(self.lab.ask(op="close", card=card["id"])["code"], "PERMANENT")
        x, y, w, h = self.host()["stop"]
        agent = self.lab.ask(op="pointer", card=card["id"], x=x + w // 2, y=y + h // 2, action="click", by="agent")
        self.assertEqual(agent["code"], "NOT_FOR_AGENT")
        time.sleep(0.8)
        self.assertEqual(len(self.reached()), before, self.reached()[before:])
        self.assertEqual(self.desk_pointer(), pointer, "the desktop's pointer did not move")
        self.assertEqual(self.stop_file.stat().st_mtime_ns if self.stop_file.exists() else None, mtime, "an agent cannot stop")
        self.assertEqual(self.lab.card(desktop_card.ID)["holder"]["who"], "user")

    def test_6_a_press_on_its_window_on_the_agent_screen_stops_too(self):
        from Xlib import X, display
        from Xlib.ext import xtest
        card = self.card()
        self.lab.ask(op="stage", card=card["id"])
        card = self.lab.until(lambda: (lambda c: c if c and c["on_stage"] else None)(self.lab.card(desktop_card.ID)), 10, "on stage")
        if self.stop_file.exists():
            self.stop_file.unlink()
        x, y, w, h = self.host()["stop"]
        d = display.Display(self.lab.host)
        try:
            xtest.fake_input(d, X.MotionNotify, x=card["box"][0] + x + w // 2, y=card["box"][1] + y + h // 2)
            xtest.fake_input(d, X.ButtonPress, 1)
            xtest.fake_input(d, X.ButtonRelease, 1)
            d.sync()
        finally:
            d.close()
        told = json.loads(self.lab.until(lambda: self.stop_file.exists() and self.stop_file.read_text(), 5, "the stop"))
        self.assertEqual(told["by"], "card")

    def test_8_its_host_reads_the_desktop_only_while_someone_watches(self):
        # 2026-11-29, the user: the hosts work only while the card is watched (card_watch.py). Read straight from the agent
        # screen (another X client than the feed, so the card is not marked watched by reading it).
        import card_watch
        card = self.card()
        _, top, _ = __import__("desktop_host").layout(tuple(card["size"]))
        directory = self.lab.tmp / "cards" / desktop_card.ID

        def colour():
            image = self.lab.window_image(self.lab.card(desktop_card.ID)["xid"])
            return image.getpixel((image.width // 2, top // 2))
        (directory / card_watch.NAME).unlink(missing_ok=True)
        time.sleep(card_watch.WATCHED_FOR + 1)              # nobody watches it now
        log = self.lab.tmp / f"red-{time.monotonic_ns()}.jsonl"
        self.lab.start([sys.executable, "-B", str(HERE / "testkit_window.py"), "红色", "cc2222", str(log), "640x480"],
                       env={"DISPLAY": self.lab.desk})
        self.lab.until(lambda: log.exists() and "start" in log.read_text(), 10, "a red window on the desktop")
        time.sleep(3.0)
        r, g, b = colour()
        self.assertTrue(g > 140 and r < 90, f"unwatched, the card keeps its last picture: {(r, g, b)}")
        # Someone watches (the OpenCode Watch's live view says so): the desktop as it is now, within a moment.
        self.assertEqual(self.lab.ask(op="watching", card=desktop_card.ID).get("ok"), True)
        self.lab.until(lambda: (lambda c: c[0] > 160 and c[1] < 90)(colour()), 2.0, "the red desktop in the card")
        # The card's own pictures through the feed are watching too: an agent refused, as for any request about it.
        refused = self.lab.ask(op="watching", card=desktop_card.ID, by="agent")
        self.assertEqual(refused.get("code"), "NOT_FOR_AGENT", refused)

    def test_9_a_picture_asked_of_an_unwatched_card_is_the_desktop_now(self):
        import card_watch
        card = self.card()
        _, top, _ = __import__("desktop_host").layout(tuple(card["size"]))
        directory = self.lab.tmp / "cards" / desktop_card.ID
        (directory / card_watch.NAME).unlink(missing_ok=True)
        time.sleep(card_watch.WATCHED_FOR + 1)
        log = self.lab.tmp / f"blue-{time.monotonic_ns()}.jsonl"
        self.lab.start([sys.executable, "-B", str(HERE / "testkit_window.py"), "蓝色", "2222cc", str(log), "640x480"],
                       env={"DISPLAY": self.lab.desk})
        self.lab.until(lambda: log.exists() and "start" in log.read_text(), 10, "a blue window on the desktop")
        time.sleep(2.0)
        _, picture = self.lab.picture(desktop_card.ID)          # the feed waits for the host's fresh look
        r, g, b = picture.getpixel((picture.width // 2, round(top * picture.height / card["size"][1]) // 2))
        self.assertTrue(b > 160 and r < 90, f"the first picture is the desktop now: {(r, g, b)}")

    def test_7_it_comes_back_when_its_host_ends(self):
        self.card()
        old = self.host()
        os.kill(old["pid"], signal.SIGKILL)
        self.lab.until(lambda: self.host()["pid"] != old["pid"] and self.lab.card(desktop_card.ID), 30, "the card again")
        self.assertEqual(self.lab.card(desktop_card.ID)["kind"], "desktop")


if __name__ == "__main__":
    unittest.main()


class DesktopCardInAnOpenView(unittest.TestCase):
    """While someone looks at the agent screen (the Agent 屏幕 window open), the user's cards there are watched: the card
    follows the desktop with nobody asking the feed for it (Codex on pull request 68: its sidebar shows their pictures)."""

    @classmethod
    def setUpClass(cls):
        from testkit import Lab
        cls.lab = Lab(desktop=True, view_open=True, env={"OPENCODE_DESKTOP_CARD": "1"})
        cls.log = cls.lab.tmp / "desktop-window.jsonl"
        cls.lab.start([sys.executable, "-B", str(HERE / "testkit_window.py"), "桌面上的程序", "22aa44", str(cls.log), "640x480"],
                      env={"DISPLAY": cls.lab.desk})
        cls.lab.until(lambda: cls.log.exists() and "start" in cls.log.read_text(), 10, "the desktop's window")

    @classmethod
    def tearDownClass(cls):
        errors = cls.lab.errors()
        cls.lab.close()
        assert not errors, errors

    def test_the_card_follows_the_desktop_while_the_view_is_open(self):
        import card_watch
        card = self.lab.until(lambda: self.lab.card(desktop_card.ID), 30, "the desktop card")
        _, top, _ = __import__("desktop_host").layout(tuple(card["size"]))

        def colour():
            image = self.lab.window_image(self.lab.card(desktop_card.ID)["xid"])
            return image.getpixel((image.width // 2, top // 2))
        self.lab.until(lambda: (lambda c: c[1] > 140 and c[0] < 90)(colour()), 15, "the green desktop in the card")
        # Another window on the stage: the desktop card is only among the sidebar's pictures now.
        self.lab.window("agent's page", "2244aa")
        agent = self.lab.titled("agent's page")["id"]
        self.assertTrue(self.lab.ask(op="stage", card=agent).get("ok"))
        self.lab.until(lambda: self.lab.stage().get("selected") == self.lab.titled("agent's page")["xid"], 10, "the agent's page on stage")
        time.sleep(card_watch.WATCHED_FOR + 1)              # what was marked while it had the stage has run out by now
        self.assertTrue(card_watch.watched(self.lab.tmp / "cards" / desktop_card.ID), "watched while the view is open")
        log = self.lab.tmp / f"red-{time.monotonic_ns()}.jsonl"
        self.lab.start([sys.executable, "-B", str(HERE / "testkit_window.py"), "红色", "cc2222", str(log), "640x480"],
                       env={"DISPLAY": self.lab.desk})
        self.lab.until(lambda: log.exists() and "start" in log.read_text(), 10, "a red window on the desktop")
        self.lab.until(lambda: (lambda c: c[0] > 160 and c[1] < 90)(colour()), 5, "the red desktop in the card, unasked")
