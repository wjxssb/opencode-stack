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

    def test_the_stops_answer_claims_no_more_than_happened(self):
        # audit 2026-12-03: the live desktop tool reads no stop request, and the answer said "已经让 Agent 停下"
        answer = desktop_card.guard("desktop_stop", {"op": "desktop_stop", "card": self.card.id}, self.card, self.No)
        self.assertEqual((answer["stopped"], answer["requested"], answer["reader"], answer["running"]), (True, True, False, False))
        self.assertIn("停止请求已留给桌面工具", answer["said"])
        self.assertIn("不一定停", answer["said"])
        self.assertNotIn("已经让 Agent 停下", answer["said"])
        self.assertIs(json.loads(Path(self.card.dir, "stopped.json").read_text())["reader"], False)
        # a desktop tool that reads the request says so while it runs: then the step does stop
        reader = desktop_card.stop_path().with_name("stop-reader")
        start = int(Path(f"/proc/{os.getpid()}/stat").read_text().rsplit(")", 1)[1].split()[19])
        reader.write_text(json.dumps({"pid": os.getpid(), "start": start}))
        self.write(begin(time.time() - 1, session="ses_b"))
        answer = desktop_card.guard("desktop_stop", {"op": "desktop_stop", "card": self.card.id}, self.card, self.No)
        self.assertEqual((answer["reader"], answer["running"], answer["session"]), (True, True, "ses_b"))
        self.assertIn("已经让 Agent 停下", answer["said"])
        reader.write_text(json.dumps({"pid": os.getpid(), "start": start + 1}))       # another process had that number
        self.assertFalse(desktop_card.stop_reader())
        reader.unlink()
        self.assertFalse(desktop_card.stop_reader())
        self.assertEqual(desktop_card.stop_answer(None)["card"], desktop_card.ID)       # asleep: answered without the card

    def test_an_agent_is_refused_everything_even_the_stop(self):
        for op, more in (("card", {}), ("still", {}), ("desktop_stop", {}), ("pointer", {"action": "click", "x": 1170, "y": 750})):
            self.assertEqual(self.code(op, by="agent", **more), "NOT_FOR_AGENT", op)
        self.assertFalse(desktop_card.stop_path().exists())

    def test_on_the_live_agent_screen_it_comes_up_on_demand_and_1_keeps_it_always_there(self):
        # audit 2026-12-03: started with the feed, the user's desktop was on the agent screen for every agent command to read
        with mock.patch.dict(os.environ, {"OPENCODE_DESKTOP_CARD": ""}):
            self.assertTrue(desktop_card.enabled(":418") and desktop_card.on_demand())
        with mock.patch.dict(os.environ, {"OPENCODE_DESKTOP_CARD": "demand"}):
            self.assertTrue(desktop_card.enabled(":99") and desktop_card.on_demand())
        with mock.patch.dict(os.environ, {"OPENCODE_DESKTOP_CARD": "1"}):
            self.assertFalse(desktop_card.on_demand())

    def test_on_demand_it_is_due_while_watched_asked_for_or_after_a_step_and_not_before(self):
        import card_watch
        acts = self.tmp / "acts.jsonl"
        directory = self.tmp / "card"
        directory.mkdir()
        with mock.patch.dict(os.environ, {"OPENCODE_DESKTOP_LOG": str(acts), "OPENCODE_DESKTOP_CARD_SLEEP": "60"}):
            acts.write_text('{"at": "2026-11-29T10:00:00+0800", "action": "click"}\n')        # a step from before the feed began
            os.utime(acts, (time.time() - 30, time.time() - 30))
            keeper = desktop_card.Keeper(None, on_demand=True)
            now = time.monotonic()
            self.assertFalse(keeper.due(directory, now), "nothing wants it when the feed starts")
            keeper.want()
            self.assertTrue(keeper.due(directory, time.monotonic()))
            later = lambda: keeper.due(directory, time.monotonic() + 61, time.time() + 61)      # noqa: E731
            self.assertFalse(later(), "asleep again a while after the last look")
            keeper.wanted = None
            card_watch.mark(directory)
            self.assertTrue(keeper.due(directory, time.monotonic()), "someone looks at it")
            (directory / card_watch.NAME).unlink()
            keeper.wanted = None
            os.utime(acts)                                                                   # the desktop tool wrote a step
            self.assertTrue(keeper.due(directory, time.monotonic()))
            self.assertFalse(later())
        record = desktop_card.asleep_record()
        self.assertEqual((record["id"], record["kind"], record["owner"], record["hidden"], record["asleep"], record["xid"]),
                         (desktop_card.ID, "desktop", "user", True, True, None))
        self.assertTrue(record["permanent"] and record["view_only"] and record["size"] == list(desktop_card.SIZE))

    def test_a_desktop_tool_call_the_feed_is_told_of_is_the_step_in_progress_until_it_is_told_the_end(self):
        # Codex on #76, round 3: the live desktop tool writes a step to acts.jsonl only once it ended, so the card showed
        # nothing while the first step after an idle time ran. The in-sight plugin says when a call starts and returns.
        directory = self.tmp / "card"
        directory.mkdir()
        now = time.time()
        self.assertIsNone(desktop_card.tool_running(directory, now))
        desktop_card.tool_begins(directory, "call-1", "ses_desk1", "desktop_act", now)
        tool = desktop_card.tool_running(directory, now + 1)
        self.assertEqual((tool["call"], tool["session"], tool["tool"], tool["calls"]), ("call-1", "ses_desk1", "desktop_act", 1))
        state = desktop_card.with_tool(desktop_card.state([], now + 1), tool)
        first, second, running = desktop_card.lines(state, now + 1)
        self.assertTrue(first.startswith("Agent 正在操作你的桌面") and running)
        told = desktop_card.activity(state, now + 1)
        self.assertEqual((told["running"], told["session"], told["ts"]), (True, "ses_desk1", now))
        # the desktop tool's own row of a step in progress (a newer one, with begin rows) is what is shown, not this
        self.write(begin(now, session="ses_b"))
        own = desktop_card.with_tool(desktop_card.state(now=now + 1), tool)
        self.assertEqual(own["running"]["session"], "ses_b")
        desktop_card.tool_ends(directory, "call-1")
        self.assertIsNone(desktop_card.tool_running(directory, now + 1))
        self.assertFalse((directory / "tool.json").exists())
        desktop_card.tool_ends(directory, "call-1")                 # nothing there: nothing to do
        desktop_card.tool_begins(directory, "call-2", None, "anything else", now)
        self.assertEqual(desktop_card.tool_running(directory, now)["tool"], "desktop_act")
        # while it runs the card is wanted (on demand), whoever looks or not
        with mock.patch.dict(os.environ, {"OPENCODE_DESKTOP_CARD_SLEEP": "60"}):
            keeper = desktop_card.Keeper(None, on_demand=True)
            self.assertTrue(keeper.due(directory, time.monotonic(), now + 5))
            desktop_card.tool_ends(directory, "call-2")
            self.assertTrue(keeper.due(directory, time.monotonic() + 30, now + 35), "and for a while after")
            self.assertFalse(keeper.due(directory, time.monotonic() + 61, now + 66))

    def test_calls_that_overlap_end_one_by_one(self):
        # Codex on #76, round 4: one marker for all calls: the quick second call's end took the word of the first, which
        # still acted, and the card went idle in the middle of it.
        directory = self.tmp / "card"
        directory.mkdir()
        now = time.time()
        desktop_card.tool_begins(directory, "act-1", "ses_a", "desktop_act", now)
        desktop_card.tool_begins(directory, "look-2", "ses_b", "desktop_look", now + 1)
        tool = desktop_card.tool_running(directory, now + 2)
        self.assertEqual((tool["call"], tool["calls"]), ("act-1", 2), "the one that began first is the step shown")
        desktop_card.tool_ends(directory, "look-2", now + 2)        # the quick one returned
        tool = desktop_card.tool_running(directory, now + 3)
        self.assertEqual((tool["call"], tool["session"], tool["calls"]), ("act-1", "ses_a", 1), "the action is still in progress")
        desktop_card.tool_ends(directory, "no-such-call", now + 3)
        self.assertEqual(desktop_card.tool_running(directory, now + 3)["call"], "act-1")
        desktop_card.tool_ends(directory, "act-1", now + 4)
        self.assertIsNone(desktop_card.tool_running(directory, now + 4))
        # the other order: the first returns, the second is the step from then on
        desktop_card.tool_begins(directory, "act-3", "ses_a", "desktop_act", now + 10)
        desktop_card.tool_begins(directory, "act-4", "ses_b", "desktop_act", now + 11)
        desktop_card.tool_ends(directory, "act-3", now + 12)
        self.assertEqual(desktop_card.tool_running(directory, now + 12)["call"], "act-4")
        # many threads telling at once lose no call
        import threading
        threads = [threading.Thread(target=desktop_card.tool_begins, args=(directory, f"many-{n}", "ses_m", "desktop_look", now + 12))
                   for n in range(24)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(desktop_card.tool_running(directory, now + 12)["calls"], 25)

    def test_a_call_stays_open_while_it_is_told_again_and_ends_when_nothing_is_heard_of_it(self):
        # Codex on #76, round 4: the marker ran out 120 s after the call began, though the desktop tool's permission
        # question stays open 600 s: approved after that, the action ran with the card asleep. The plugin tells the feed
        # again every 20 s while the call is open; a call not heard of for TOOL_STALE is over (Core or the plugin ended).
        directory = self.tmp / "card"
        directory.mkdir()
        now = time.time()
        desktop_card.tool_begins(directory, "act-1", "ses_a", "desktop_act", now)
        with mock.patch.dict(os.environ, {"OPENCODE_DESKTOP_CARD_SLEEP": "120"}):
            keeper = desktop_card.Keeper(None, on_demand=True)
            at = 0
            while at < 620:                                         # the user takes ten minutes to answer
                at += 20
                desktop_card.tool_begins(directory, "act-1", "ses_a", "desktop_act", now + at)
                tool = desktop_card.tool_running(directory, now + at + 19)
                self.assertEqual((tool["call"], tool["at"]), ("act-1", now), at)
                self.assertTrue(keeper.due(directory, time.monotonic() + at + 19, now + at + 19), at)
            # approved: the action runs and returns; the card stays a while and may sleep
            desktop_card.tool_ends(directory, "act-1", now + at + 5)
            self.assertIsNone(desktop_card.tool_running(directory, now + at + 5))
            self.assertTrue(keeper.due(directory, time.monotonic() + at + 100, now + at + 100))
            self.assertFalse(keeper.due(directory, time.monotonic() + at + 19 + 121, now + at + 19 + 121))
        # a call whose end is never told (Core restarted, the plugin crashed) is not open for ever
        desktop_card.tool_begins(directory, "lost", "ses_a", "desktop_act", now)
        self.assertIsNotNone(desktop_card.tool_running(directory, now + desktop_card.TOOL_STALE - 1))
        self.assertIsNone(desktop_card.tool_running(directory, now + desktop_card.TOOL_STALE + 1))
        # nor one that is told again for ever
        record = {"at": now, "renewed": now + desktop_card.TOOL_CEILING - 10, "session": "ses_a", "tool": "desktop_act"}
        desktop_card.write_json(directory / "tool.json", {"calls": {"endless": record}})
        self.assertIsNotNone(desktop_card.tool_running(directory, now + desktop_card.TOOL_CEILING - 5))
        record["renewed"] = now + desktop_card.TOOL_CEILING
        desktop_card.write_json(directory / "tool.json", {"calls": {"endless": record}})
        self.assertIsNone(desktop_card.tool_running(directory, now + desktop_card.TOOL_CEILING + 1))
        # a tool.json of the round before (one marker, no calls) is no call
        desktop_card.write_json(directory / "tool.json", {"at": now, "session": "ses_a", "tool": "desktop_act"})
        self.assertIsNone(desktop_card.tool_running(directory, now + 1))

    def test_several_desktop_tools_that_read_the_stop_request_each_say_so(self):
        folder = desktop_card.stop_path().with_name("stop-readers")
        folder.mkdir(parents=True)
        start = int(Path(f"/proc/{os.getpid()}/stat").read_text().rsplit(")", 1)[1].split()[19])
        (folder / "gone.json").write_text(json.dumps({"pid": os.getpid(), "start": start + 1}))
        self.assertFalse(desktop_card.stop_reader())
        (folder / "here.json").write_text(json.dumps({"pid": os.getpid(), "start": start}))
        self.assertTrue(desktop_card.stop_reader(), "one of them runs")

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
        # a press with no desktop tool reading it: no green mark of "stopped" (a quiet one), the words are other ones
        import card_marks
        read = desktop_host.compose(room, picture, desktop_card.state([], now), True, "", desktop_host.Fonts(), now)
        left = desktop_host.compose(room, picture, desktop_card.state([], now), "left", "", desktop_host.Fonts(), now)
        green = lambda image: any(image.getpixel((x, y)) == card_marks.GREEN for x in range(0, sx) for y in range(top, room[1], 2))  # noqa: E731
        self.assertEqual((green(read), green(left)), (True, False))
        self.assertNotEqual(read.tobytes(), left.tobytes())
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


class DesktopCardOnDemand(unittest.TestCase):
    """As on the live agent screen since 0.9.16 (audit 2026-12-03): the card's host runs only while the card is wanted.
    Until then nothing of the user's desktop is on the agent screen; the list keeps the card, asleep."""

    @classmethod
    def setUpClass(cls):
        from testkit import Lab
        cls.acts = Path(tempfile.mkdtemp(prefix="desktop-acts-")) / "acts.jsonl"
        cls.lab = Lab(desktop=True, env={"OPENCODE_DESKTOP_CARD": "demand", "OPENCODE_DESKTOP_LOG": str(cls.acts),
                                         "OPENCODE_DESKTOP_CARD_SLEEP": "6"})
        cls.stop_file = cls.lab.tmp / "opencode-desktop" / "stop"
        cls.log = cls.lab.tmp / "desktop-window.jsonl"
        cls.lab.start([sys.executable, "-B", str(HERE / "testkit_window.py"), "桌面上的程序", "22aa44", str(cls.log), "640x480"],
                      env={"DISPLAY": cls.lab.desk})
        cls.lab.until(lambda: cls.log.exists() and "start" in cls.log.read_text(), 10, "the desktop's window")

    @classmethod
    def tearDownClass(cls):
        errors = cls.lab.errors()
        cls.lab.close()
        shutil.rmtree(cls.acts.parent, True)
        assert not errors, errors

    def host_runs(self):
        from cards import alive
        host = desktop_card.read_json(self.lab.tmp / "cards" / desktop_card.ID / "host.json")
        return bool(alive(host.get("pid"), host.get("start")))

    def windows(self):
        """The titles of the agent screen's windows, read by another X client than the feed."""
        from Xlib import display
        d = display.Display(self.lab.host)
        try:
            return [w.get_wm_name() or "" for w in d.screen().root.query_tree().children]
        finally:
            d.close()

    def asleep(self):
        card = self.lab.card(desktop_card.ID)
        return bool(card and card.get("asleep")) and not self.host_runs()

    def test_1_when_the_feed_starts_it_is_asleep_and_nothing_of_the_desktop_is_on_the_agent_screen(self):
        time.sleep(desktop_card.KEEP_EVERY + 3)                 # (always there, it came within the keeper's first look)
        card = self.lab.card(desktop_card.ID)
        self.assertEqual((card["kind"], card["owner"], card["title"], card["hidden"], card["asleep"], card["xid"]),
                         ("desktop", "user", "整个桌面", True, True, None))
        self.assertTrue(card["permanent"] and card["view_only"])
        self.assertFalse(self.host_runs())
        self.assertFalse([t for t in self.windows() if desktop_card.ID in t], "no window of it on the agent screen")

    def test_2_an_agent_never_wakes_it_and_stop_is_answered_without_it(self):
        for op in ("card", "still", "stage", "watching", "desktop_stop"):
            refused = self.lab.ask(op=op, card=desktop_card.ID, by="agent")
            self.assertEqual(refused.get("code"), "NOT_FOR_AGENT", (op, refused))
        self.assertEqual(self.lab.ask(op="close", card=desktop_card.ID).get("code"), "PERMANENT")
        self.stop_file.unlink(missing_ok=True)
        answer = self.lab.ask(op="desktop_stop")
        self.assertTrue(answer.get("ok") and answer.get("stopped"), answer)
        self.assertEqual(json.loads(self.stop_file.read_text())["by"], "card")
        time.sleep(2.5)
        self.assertTrue(self.asleep(), "still asleep")

    def test_3_the_users_look_wakes_it_and_shows_the_desktop(self):
        answer, picture = self.lab.picture(desktop_card.ID)      # what the panel asks when the user opens the tab
        self.assertTrue(answer.get("ok"), answer)
        card = self.lab.card(desktop_card.ID)
        self.assertTrue(card["xid"] and not card.get("asleep") and self.host_runs(), card)
        _, top, _ = __import__("desktop_host").layout(tuple(card["size"]))

        def green():
            _, image = self.lab.picture(desktop_card.ID)
            r, g, b = image.getpixel((image.width // 2, round(top * image.height / card["size"][1]) // 2))
            return g > 140 and r < 90 and b < 110
        self.lab.until(green, 15, "the desktop's window in the card")

    def test_4_it_sleeps_again_when_nobody_looks(self):
        self.lab.until(lambda: not self.asleep() or True, 1)
        self.lab.until(self.asleep, 30, "the card asleep again")
        self.assertFalse([t for t in self.windows() if desktop_card.ID in t], "its window left the agent screen")

    def test_6_a_desktop_tool_call_wakes_it_before_it_runs_and_the_card_follows_the_step(self):
        """Codex on #76, round 3: as the in-sight plugin tells the feed before desktop_look / desktop_act runs."""
        self.lab.until(self.asleep, 40, "the card asleep")
        began = time.monotonic()
        answer = self.lab.ask(op="desktop_wake", call="call-act-1", session="ses_desk1", tool="desktop_act", wait=12)
        took = time.monotonic() - began
        self.assertTrue(answer.get("ok") and answer.get("awake"), answer)
        card = self.lab.card(desktop_card.ID)
        self.assertTrue(card["xid"] and not card.get("asleep") and self.host_runs(), card)
        _, top, _ = __import__("desktop_host").layout(tuple(card["size"]))

        def colour():                           # read by another X client than the feed: nobody watches the card
            image = self.lab.window_image(self.lab.card(desktop_card.ID)["xid"])
            return image.getpixel((image.width // 2, top // 2))
        first = time.monotonic()
        self.lab.until(lambda: (lambda c: c[1] > 140 and c[0] < 90)(colour()), 10, "the desktop in the card, with nobody looking")
        pictured = time.monotonic() - began
        self.lab.until(lambda: self.lab.card(desktop_card.ID).get("acting"), 5, "the card says the agent is at the desktop")
        step = self.lab.card(desktop_card.ID)["step"]["text"]
        self.assertIn("Agent 正在操作你的桌面", step)
        # what happens on the desktop during the call is in the card, though nobody has it open
        log = self.lab.tmp / f"red-{time.monotonic_ns()}.jsonl"
        self.lab.start([sys.executable, "-B", str(HERE / "testkit_window.py"), "红色", "cc2222", str(log), "640x480"],
                       env={"DISPLAY": self.lab.desk})
        self.lab.until(lambda: log.exists() and "start" in log.read_text(), 10, "a red window on the desktop")
        changed = time.monotonic()
        self.lab.until(lambda: (lambda c: c[0] > 160 and c[1] < 90)(colour()), 6, "the change on the desktop in the card")
        followed = time.monotonic() - changed
        # a second, quick call (a look) comes and returns while the action is still open: the card goes on saying so
        self.assertEqual(self.lab.ask(op="desktop_wake", call="call-look-2", session="ses_desk2", tool="desktop_look").get("open"), 2)
        self.assertEqual(self.lab.ask(op="desktop_done", call="call-look-2", session="ses_desk2", tool="desktop_look").get("open"), 1)
        time.sleep(1.5)
        self.assertTrue(self.lab.card(desktop_card.ID).get("acting"), "the action is still in progress")
        # told again while it is open (as the plugin does every 20 s): still one call, the same step
        self.assertEqual(self.lab.ask(op="desktop_wake", call="call-act-1", session="ses_desk1", tool="desktop_act", renew=True, wait=0).get("open"), 1)
        out = Path(os.environ.get("EVIDENCE_DIR") or self.lab.tmp) / "desktop-wake.json"
        out.write_text(json.dumps({"awake_after_s": round(took, 2), "waited_in_feed_s": answer.get("waited"),
                                   "desktop_pictured_after_s": round(pictured, 2), "change_followed_after_s": round(followed, 2)}))
        self.assertLess(took, 8, "the call is held this long at most")
        # the call returned: the card stops saying so, stays a while, and sleeps again
        self.assertEqual(self.lab.ask(op="desktop_done", call="call-act-1", session="ses_desk1", tool="desktop_act").get("open"), 0)
        self.lab.until(lambda: not self.lab.card(desktop_card.ID).get("acting"), 5, "no step in progress any more")
        self.lab.until(self.asleep, 40, "the card asleep again")
        # an agent's own request about the card still never wakes it
        self.assertEqual(self.lab.ask(op="card", card=desktop_card.ID, by="agent").get("code"), "NOT_FOR_AGENT")
        time.sleep(2)
        self.assertTrue(self.asleep())

    def test_5_a_step_of_the_agent_on_the_desktop_wakes_it(self):
        self.lab.until(self.asleep, 30, "the card asleep")
        with open(self.acts, "a") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": "ses_desk1", "action": "click",
                                "app": "Files", "what": "保存", "outcome": "done"}, ensure_ascii=False) + "\n")
        self.lab.until(lambda: (lambda c: c and c["xid"] and not c.get("asleep"))(self.lab.card(desktop_card.ID)), 30,
                       "the card, for the step")
        self.assertTrue(self.host_runs())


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


class Outcomes(unittest.TestCase):
    """Reviewer of PR 88: the step that ended keeps its outcome's words and its own mark."""

    def test_each_outcome_its_state_and_words(self):
        import desktop_host
        row = {"action": "click", "x": 10, "y": 20}
        words = desktop_card.action_words(row)
        self.assertEqual(desktop_host.outcome_row({**row, "outcome": "done"}), ("done", words))
        self.assertEqual(desktop_host.outcome_row({**row, "outcome": "USER_ACTIVE"}), ("stopped", f"被你停下：{words}"))
        self.assertEqual(desktop_host.outcome_row({**row, "outcome": "CANCELLED"}), ("cancelled", f"取消了：{words}"))
        self.assertEqual(desktop_host.outcome_row({**row, "outcome": "TIMEOUT"}), ("failed", f"没做成：{words}"))
        self.assertEqual(desktop_host.outcome_row(row), ("unknown", words))

    def test_stopped_by_the_user_is_their_hand_not_the_amber_mark(self):
        import card_marks
        import desktop_host
        from PIL import Image
        now = time.time()
        room = (900, 600)
        state = {"running": None, "running_at": None, "last": {"action": "click", "x": 1, "y": 2, "outcome": "USER_ACTIVE"}, "last_at": now - 2}
        canvas = desktop_host.compose(room, desktop_host.scaled(Image.new("RGB", (1920, 1080), (30, 30, 30)), room), state, False, "",
                                      desktop_host.Fonts(), now)
        colours = set(canvas.getdata())
        self.assertIn(card_marks.BLUE, colours, "the user's hand")
        self.assertNotIn(card_marks.AMBER, colours)

