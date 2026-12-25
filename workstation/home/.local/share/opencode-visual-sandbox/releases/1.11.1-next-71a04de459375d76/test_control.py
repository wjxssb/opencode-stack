"""capkit's control protocol in the sandbox: while the user holds a sandbox nothing is sent, they decide when it ends
(with the bar's buttons), and a call that meets it waits for them and then answers with what changed."""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

# Never the user's screen journal: closing a sandbox journals "close" in the background (2026-11-10: rows of
# "control test · sbx_control" in the real journal). Before the server makes its one journal per process.
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()

import server as m  # noqa: E402


from test_input_backend import recorded_pointer


class Box:
    id = "sbx_control"
    gui = True
    window = None
    env = {"DISPLAY": ":control-test"}
    views = {}
    label = "control test · sbx_control"
    command = ["app"]
    display = 999

    def __init__(self):
        self.operation_lock = threading.RLock()
        self.root = tempfile.mkdtemp()
        self.app = Mock()
        self.app.poll.return_value = None
        self.touched = time.time()

    def set(self, **state):
        with open(os.path.join(self.root, "control.json"), "w") as f:
            json.dump(dict(state, ts=time.time()), f)

    def control(self):
        with open(os.path.join(self.root, "control.json")) as f:
            return json.load(f)

    def geometry(self):
        return 800, 600

    def alive(self):
        return True

    def close(self):
        self.closed = True


def held(**state):
    box = Box()
    box.set(**state)
    return box


class Refusals(unittest.TestCase):
    CALLS = {
        "sandbox_click": (m.t_click, {"x": 10, "y": 10, "view_id": "view_x"}),
        "sandbox_hover": (m.t_move, {"x": 10, "y": 10, "view_id": "view_x"}),
        "sandbox_drag": (m.t_drag, {"x": 10, "y": 10, "to_x": 50, "to_y": 50, "view_id": "view_x"}),
        "sandbox_scroll": (m.t_scroll, {"direction": "down"}),
        "sandbox_type": (m.t_type, {"text": "hello"}),
        "sandbox_key": (m.t_key, {"keys": ["ctrl+s"]}),
        "sandbox_clipboard": (m.t_clipboard, {"text": "copied"}),
    }

    def refuse(self, box, tool, args):
        with patch.object(m, "get", return_value=box), patch.object(m, "run") as run, \
                patch.object(m, "observation") as observe, patch.object(m.subprocess, "Popen") as popen:
            with self.assertRaises(m.ToolError) as error:
                tool(dict(args))
        self.assertEqual(error.exception.code, "USER_TOOK_OVER")
        run.assert_not_called()
        popen.assert_not_called()
        observe.assert_not_called()
        return error.exception

    def test_every_input_tool_sends_nothing_while_the_user_holds_the_sandbox(self):
        for mode, by in (("human", "human-bar"), ("human", "agent"), ("paused", "human-bar")):
            for name, (tool, args) in self.CALLS.items():
                with self.subTest(tool=name, mode=mode, by=by):
                    err = self.refuse(held(mode=mode, by=by), tool, args)
                    self.assertEqual(err.receipt["phase"], "PRE_INPUT")
                    self.assertIs(err.receipt["input_dispatched"], False)
                    self.assertEqual(err.receipt["control"]["mode"], mode)
                    self.assertIn("nothing was sent", err.message)
                    self.assertIn("「交还 Agent」", err.receipt["next_action"])
                    self.assertIn("sandbox_screenshot", err.receipt["next_action"])

    def test_the_refusal_reaches_the_model_as_the_tool_result(self):
        err = self.refuse(held(mode="human", by="human-bar"), m.t_click, {"x": 1, "y": 1, "view_id": "v"})
        body = json.loads(m.result_error(err)["content"][0]["text"])
        self.assertEqual(body["error"], "USER_TOOK_OVER")
        self.assertIs(body["input_dispatched"], False)
        self.assertEqual(body["control"]["by"], "human-bar")
        self.assertIn("「我来操作」", body["message"])

    def test_a_terminal_sandbox_resize_is_input_too(self):
        box = held(mode="human", by="human-bar")
        box.gui, box.width, box.height, box.window = False, 800, 600, 42
        self.refuse(box, m.t_resize, {"width": 640, "height": 400})

    def test_an_unreadable_control_file_is_never_read_as_the_agents(self):
        box = Box()
        with open(os.path.join(box.root, "control.json"), "w") as f:
            f.write("{half")
        self.assertEqual(m.read_control(box)["mode"], "unknown")
        self.refuse(box, m.t_click, {"x": 1, "y": 1, "view_id": "v"})

    def test_no_control_file_means_the_agent_holds_a_new_sandbox(self):
        self.assertEqual(m.read_control(Box())["mode"], "agent")

    def test_screenshots_stay_allowed_and_say_who_holds_the_sandbox(self):
        from PIL import Image
        box = held(mode="human", by="human-bar")
        image = Image.new("RGB", (800, 600), "white")
        image.info["window_context"] = ()
        box.capture = lambda: image.copy()
        box.windows = lambda: []
        with patch.object(m, "get", return_value=box):
            note = json.loads(m.t_screenshot({"sandbox_id": box.id})[0]["text"])
        self.assertEqual(note["control"]["mode"], "human")


class OnlyTheButtons(unittest.TestCase):
    """2026-11-09: who operates a sandbox changes only by the bar's buttons; typing or clicking in it does not."""

    def test_there_is_no_input_watcher_that_takes_the_sandbox_over(self):
        self.assertFalse(hasattr(m, "watch_for_person"))
        self.assertFalse(hasattr(m, "person_takes_over"))

    def test_every_change_of_hands_bumps_the_epoch_and_keeps_what_it_replaced(self):
        box = Box()
        first = m.write_control(box, "agent", "start")
        self.assertEqual(first["epoch"], 0)
        second = m.write_control(box, "human", "human-bar")
        third = m.write_control(box, "agent", "human-bar", outcome="done", note="已经登录")
        self.assertEqual((second["epoch"], third["epoch"]), (1, 2))
        self.assertEqual(third["previous"]["mode"], "human")
        self.assertEqual((third["outcome"], third["note"]), ("done", "已经登录"))
        self.assertEqual(m.control_epoch(box), 2)


class Waiting(unittest.TestCase):
    def test_a_call_waits_for_the_hand_back(self):
        import threading
        box = held(mode="human", by="human-bar", epoch=3)
        said = []
        threading.Timer(0.4, lambda: box.set(mode="agent", by="human-bar", epoch=4, outcome="done", note="好了",
                                             previous={"mode": "human", "by": "human-bar", "ts": time.time() - 30})).start()
        with patch.object(m, "CONTROL_PROGRESS", 0.1):
            state = m.wait_for_agent(box, lambda step, text: said.append(text))
        self.assertEqual((state["mode"], state["note"]), ("agent", "好了"))
        self.assertTrue(said and "交还 Agent" in said[0])

    def test_after_the_bound_the_call_says_the_user_still_has_it(self):
        box = held(mode="human", by="human-bar")
        with patch.object(m, "CONTROL_WAIT", 0.3):
            self.assertIsNone(m.wait_for_agent(box, lambda *a: None))
        body = json.loads(m.user_still_holds(box)["content"][0]["text"])
        self.assertEqual((body["status"], body["performed"]), ("USER_STILL_HAS_THE_SANDBOX", False))
        self.assertIs(m.user_still_holds(box)["isError"], False)

    def test_the_wait_is_bounded_and_the_answer_says_go_on(self):
        # 2026-12-06: a hold never makes the session stand still: a short bounded wait, then work goes on.
        self.assertLessEqual(float(os.environ.get("OPENCODE_VISUAL_SANDBOX_CONTROL_WAIT", "90")), 120)
        self.assertLessEqual(m.CONTROL_WAIT, 120)
        box = held(mode="paused", by="human-bar")
        with patch.object(m, "CONTROL_WAIT", 0.3):
            self.assertIsNone(m.wait_for_agent(box, lambda *a: None))
            body = json.loads(m.user_still_holds(box)["content"][0]["text"])
        self.assertIn("within 0 seconds", body["next"])
        self.assertIn("go on with the work that does not need it", body["next"])

    def test_the_digest_says_where_the_screen_changed_since_the_agents_last_view(self):
        from PIL import Image, ImageDraw
        box = Box()
        before = Image.new("RGB", (800, 600), "white")
        box.views = {"view_a": {"view_id": "view_a", "region": {"x": 0, "y": 0, "width": 800, "height": 600},
                                "region_pixels": before.tobytes(), "region_mode": "RGB",
                                "source_pixels_per_image_pixel": {"x": 2.0, "y": 2.0}}}
        box.returned_view = "view_a"
        after = before.copy()
        ImageDraw.Draw(after).rectangle((100, 50, 199, 99), fill="black")
        box.capture = lambda: after.copy()
        box.windows = lambda: [{"title": "设置"}]
        state = {"mode": "agent", "by": "human-bar", "ts": 1000.0, "outcome": "done", "note": "改好了",
                 "previous": {"mode": "human", "by": "human-bar", "ts": 940.0}}
        with patch.object(m, "screen_journal", return_value=None):
            digest = m.sandbox_digest(box, state)
        self.assertEqual((digest["hold"]["seconds"], digest["hold"]["note"]), (60.0, "改好了"))
        self.assertEqual(digest["changed"]["screen"]["box"], [50, 25, 50, 25])   # view_a's image pixels (2 screen px each)
        self.assertEqual(digest["now"]["windows"], ["设置"])
        self.assertIn("交还 Agent", digest["hold"]["ended_with"])


ENTRY = {"id": "p1", "role": "entry", "name": "", "states": ["focused"], "dest": ":1.1", "path": "/1"}


@recorded_pointer(m)
class LongInputs(unittest.TestCase):
    def test_a_take_over_stops_typing_between_chunks(self):
        box = Box()
        box.set(mode="agent", by="start")
        typed = []

        def run(args, **kwargs):
            typed.append(args[-1])
            box.set(mode="human", by="human-bar")   # the user presses 「我来操作」 while the first chunk is typed

        with patch.object(m, "get", return_value=box), patch.object(m, "run", side_effect=run), \
                patch.object(m, "guarded_focus", return_value=ENTRY), patch.object(m, "observation") as observe:
            with self.assertRaises(m.ToolError) as error:
                m.t_type({"text": "a" * 60})
        self.assertEqual(typed, ["a" * m.TYPE_CHUNK])
        observe.assert_not_called()
        receipt = error.exception.receipt
        self.assertEqual((receipt["phase"], receipt["input_dispatched"], receipt["typed_characters"]),
                         ("POST_INPUT", True, m.TYPE_CHUNK))
        self.assertIn(f"{m.TYPE_CHUNK} of 60 characters were typed", error.exception.message)
        self.assertIn("retype", receipt["next_action"])

    def test_a_take_over_stops_a_key_list(self):
        box = Box()
        box.set(mode="agent", by="start")
        pressed = []

        def run(args, **kwargs):
            pressed.append(args[-1])
            box.set(mode="paused", by="human-bar")

        with patch.object(m, "get", return_value=box), patch.object(m, "run", side_effect=run), \
                patch.object(m, "observation"), patch.object(m.time, "sleep"):
            with self.assertRaises(m.ToolError) as error:
                m.t_key({"keys": ["Escape", "down", "enter"]})
        self.assertEqual(pressed, ["Escape"])
        self.assertEqual(error.exception.receipt["keys_pressed"], ["Escape"])

    def test_a_take_over_mid_drag_releases_the_button(self):
        box = Box()
        box.set(mode="agent", by="start")
        calls = []

        def run(args, **kwargs):
            calls.append(args[1])
            if args[1] == "mousedown":
                box.set(mode="human", by="human-bar")

        with patch.object(m, "get", return_value=box), patch.object(m, "point", side_effect=[(10, 10), (90, 90)]), \
                patch.object(m, "run", side_effect=run), patch.object(m, "observation"), patch.object(m.time, "sleep"):
            with self.assertRaises(m.ToolError) as error:
                m.t_drag({"view_id": "v", "x": 1, "y": 1, "to_x": 9, "to_y": 9})
        self.assertEqual(calls, ["mousemove", "mousedown", "mouseup"])
        self.assertEqual(error.exception.code, "USER_TOOK_OVER")
        self.assertIn("button was released", error.exception.message)

    def test_typing_goes_through_in_chunks_while_the_agent_holds_it(self):
        box = Box()
        box.set(mode="agent", by="start")
        typed = []
        with patch.object(m, "get", return_value=box), patch.object(m, "run", side_effect=lambda a, **k: typed.append(a[-1])), \
                patch.object(m, "guarded_focus", return_value=ENTRY), patch.object(m, "observation", return_value=[]):
            m.t_type({"text": "b" * 50})
        self.assertEqual([len(part) for part in typed], [m.TYPE_CHUNK, m.TYPE_CHUNK, 50 - 2 * m.TYPE_CHUNK])
        with open(os.path.join(box.root, "activity.json")) as f:
            self.assertEqual(json.load(f)["op"], "输入 50 个字符")


    def test_the_first_character_may_open_a_field_and_the_rest_waits_for_it(self):
        """2026-12-24: a path typed at the file dialog of a GTK 3 program lost what came while its "/" opened the field: "/ome/frank/…"."""
        for focus, parts, waits in ((None, ["/", "home/ann/" + "x" * 15, "y" * 5], 1), ({**ENTRY, "role": "table"}, ["/", "home/ann/" + "x" * 15, "y" * 5], 1),
                                    (m.UNKNOWN_FOCUS, ["/", "home/ann/" + "x" * 15, "y" * 5], 1), (ENTRY, ["/home/ann/" + "x" * 14, "x" + "y" * 5], 0),
                                    ({**ENTRY, "role": "section", "states": ["focused", "editable"]}, ["/home/ann/" + "x" * 14, "x" + "y" * 5], 0)):
            box, typed, slept = Box(), [], []
            box.set(mode="agent", by="start")
            with patch.object(m, "get", return_value=box), patch.object(m, "run", side_effect=lambda a, **k: typed.append(a[-1])), \
                    patch.object(m, "guarded_focus", return_value=focus), patch.object(m, "observation", return_value=[]), \
                    patch.object(m.time, "sleep", side_effect=slept.append):
                m.t_type({"text": "/home/ann/" + "x" * 15 + "y" * 5})
                m.t_type({"text": "7"})
            self.assertEqual((typed, slept.count(m.OPENS_S)), ([*parts, "7"], waits))


class ControlTool(unittest.TestCase):
    def call(self, box, **args):
        with patch.object(m, "get", return_value=box):
            return json.loads(m.t_control(dict(args, sandbox_id=box.id))[0]["text"])

    def test_without_mode_it_only_reports(self):
        box = held(mode="human", by="human-bar")
        self.assertEqual(self.call(box)["control"]["mode"], "human")
        self.assertEqual(box.control()["by"], "human-bar")

    def test_the_agent_asks_for_help_and_resumes_its_own_handoff(self):
        box = held(mode="agent", by="start")
        out = self.call(box, mode="human", reason="请登录 Apple ID")
        self.assertEqual((box.control()["mode"], box.control()["by"], box.control()["reason"]), ("human", "agent", "请登录 Apple ID"))
        self.assertIn("交还 Agent", out["next"])
        with patch.object(m, "get", return_value=box), patch.object(m, "run") as run, self.assertRaises(m.ToolError) as error:
            m.t_click({"x": 1, "y": 1, "view_id": "v"})
        run.assert_not_called()
        self.assertIn("You handed this sandbox to the user", error.exception.message)
        self.call(box, mode="agent")
        self.assertEqual(box.control()["mode"], "agent")
        self.assertNotIn("reason", box.control())

    def test_the_agent_never_ends_the_users_take_over_on_its_own(self):
        box = held(mode="human", by="human-bar")
        for mode in ("agent", "human", "paused"):
            with self.subTest(mode=mode), self.assertRaises(m.ToolError) as error:
                self.call(box, mode=mode)
            self.assertEqual(error.exception.code, "USER_TOOK_OVER")
            self.assertEqual(box.control()["by"], "human-bar")

    def test_the_users_words_in_the_chat_end_their_take_over(self):
        box = held(mode="human", by="human-bar")
        self.call(box, mode="agent", user_said="我弄好了，你继续")
        state = box.control()
        self.assertEqual((state["mode"], state["by"], state["outcome"]), ("agent", "agent-on-user-word", "word"))
        self.assertEqual(state["note"], "我弄好了，你继续")

    def test_reason_is_a_short_sentence(self):
        with self.assertRaises(m.ToolError):
            self.call(held(mode="agent", by="start"), mode="human", reason="x" * 201)


class Bar(unittest.TestCase):
    """The bar is started from its release's own file: started through the link in ~/.local/bin it cannot find the
    modules beside it and dies at once, and the sandbox then has no buttons for the user."""

    def test_the_bar_is_started_from_the_file_its_link_points_to(self):
        with tempfile.TemporaryDirectory() as root:
            release = os.path.join(root, "release")
            os.mkdir(release)
            real, link = os.path.join(release, "control_bar.py"), os.path.join(root, "opencode-agent-control-bar")
            open(real, "w").close()
            os.symlink(real, link)
            box = Mock(root=root, label="a sandbox", aux_procs=[])
            with patch.object(m, "CONTROL_BAR", link), patch.object(m, "base_env", lambda: {}):
                m.Sandbox._start_bar(box)
            argv = box.spawn.call_args[0][1]
            self.assertEqual(argv[3:], [os.path.realpath(real), "--session", root, "--title", "a sandbox"])


class Closing(unittest.TestCase):
    def setUp(self):
        self.saved = dict(m.SANDBOXES)
        m.SANDBOXES.clear()

    def tearDown(self):
        m.SANDBOXES.clear()
        m.SANDBOXES.update(self.saved)

    def test_a_sandbox_the_user_holds_stays_open(self):
        box = held(mode="human", by="human-bar")
        m.SANDBOXES[box.id] = box
        with self.assertRaises(m.ToolError) as error:
            m.t_close({"sandbox_id": box.id})
        self.assertEqual(error.exception.code, "USER_TOOK_OVER")
        self.assertIn(box.id, m.SANDBOXES)

    def test_close_all_keeps_the_ones_the_user_holds(self):
        mine, theirs = held(mode="agent", by="start"), held(mode="paused", by="human-bar")
        theirs.id = "sbx_theirs"
        m.SANDBOXES.update({mine.id: mine, theirs.id: theirs})
        out = json.loads(m.t_close({"sandbox_id": "all"})[0]["text"])
        self.assertEqual(out["closed"], [mine.id])
        self.assertIn(theirs.id, out["kept_for_user"])
        self.assertEqual(list(m.SANDBOXES), [theirs.id])


if __name__ == "__main__":
    unittest.main()
