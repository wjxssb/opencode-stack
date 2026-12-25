"""Numbers that say how long, how many or how large are brought into their range in the background and the answer
says so; what an input does is never changed. Fixture tests, plus the server over its real stdio protocol."""
import importlib.util, json, os, re, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).parent
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
spec = importlib.util.spec_from_file_location("budgets_sandbox", HERE / "server.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)


class Range(unittest.TestCase):
    def test_a_budget_outside_its_range_is_used_at_the_nearest_bound(self):
        args, changed = m.within_budgets("sandbox_frames", {"sandbox_id": "s", "count": 40, "interval_ms": 9000, "max_side": 50})
        self.assertEqual((args["count"], args["interval_ms"], args["max_side"]), (12, 5000, 200))
        self.assertEqual(changed, [{"argument": "max_side", "asked": 50, "used": 200, "range": "200..4096"},
                                   {"argument": "count", "asked": 40, "used": 12, "range": "1..12"},
                                   {"argument": "interval_ms", "asked": 9000, "used": 5000, "range": "50..5000"}])

    def test_what_the_run_asked_for_is_inside_the_range_now(self):
        asked = {"sandbox_id": "s", "count": 6, "interval_ms": 1200}
        self.assertEqual(m.within_budgets("sandbox_frames", asked), (asked, []))

    def test_an_input_is_never_changed(self):
        for name, args in (("sandbox_click", {"count": 9, "x": -4, "y": 99999}), ("sandbox_scroll", {"direction": "sideways"}),
                           ("sandbox_read_coverage", {"threshold": 7}), ("sandbox_watch", {"from_seconds": -3, "to_seconds": 1e9}),
                           ("sandbox_screenshot", {"region": {"x": -1, "y": 0, "width": 0, "height": 5}})):
            self.assertEqual(m.within_budgets(name, args), (args, []), name)

    def test_a_watch_inside_a_click_has_the_same_budgets(self):
        asked = {"x": 1, "y": 2, "watch": {"seconds": 1, "frames": 99, "sound": "levels"}}
        args, changed = m.within_budgets("sandbox_click", asked)
        self.assertEqual(args["watch"], {"seconds": 2, "frames": 24, "sound": "levels"})
        self.assertEqual([row["argument"] for row in changed], ["watch.seconds", "watch.frames"])
        self.assertEqual(asked["watch"]["seconds"], 1)                      # the caller's own object is left alone
        self.assertEqual(m.within_budgets("sandbox_click", {"watch": True}), ({"watch": True}, []))

    def test_a_whole_number_budget_given_with_a_fraction_is_rounded(self):
        args, changed = m.within_budgets("sandbox_watch", {"seconds": 12.6, "frames": 8.0})
        self.assertEqual((args["seconds"], type(args["seconds"]), args["frames"], type(args["frames"])), (13, int, 8, int))
        self.assertEqual([row["argument"] for row in changed], ["seconds", "frames"])
        self.assertEqual(m.within_budgets("sandbox_open", {"font_size": 13.5, "startup_seconds": 2.5})[1], [])

    def test_what_is_not_a_number_is_left_for_the_tool_to_answer(self):
        for value in ("12", None, True, [3]):
            self.assertEqual(m.within_budgets("sandbox_frames", {"count": value}), ({"count": value}, []))

    def test_every_budget_names_a_ranged_number_of_its_tool(self):
        for name, keys in m.BUDGETS.items():
            for tool in (m.TOOLS if name == "*" else [name]):
                props = m.TOOLS[tool][2]["properties"]
                for key in keys:
                    if name != "*" or key in props:
                        self.assertTrue({"minimum", "maximum"} & set(props[key]), f"{tool}.{key}")


class Published(unittest.TestCase):
    def test_a_budget_carries_its_range_in_words_not_as_a_rule(self):
        for name, (_, _, schema) in m.TOOLS.items():
            shown = m.published(name, schema)["properties"]
            for key in m.budgets(name):
                if key in shown:
                    self.assertFalse({"minimum", "maximum"} & set(shown[key]), f"{name}.{key}")
                    self.assertIn("brought into it", shown[key]["description"])
                    self.assertNotEqual(shown[key].get("type"), "integer")
        frames = m.published("sandbox_frames", m.TOOLS["sandbox_frames"][2])["properties"]
        self.assertIn("Range 50..5000", frames["interval_ms"]["description"])
        self.assertEqual(frames["interval_ms"]["default"], 200)
        self.assertIn("at least 2", m.published("sandbox_watch", m.TOOLS["sandbox_watch"][2])["properties"]["seconds"]["description"])

    def test_a_number_with_a_fraction_is_taken_wherever_a_whole_one_is(self):
        for name, (_, _, schema) in m.TOOLS.items():
            self.assertNotIn('"integer"', json.dumps(m.published(name, schema)), name)
        quick = m.TOOLS["sandbox_quick"][2]
        self.assertEqual(m.whole(quick, {"wait": 16.6, "events": [{"op": "move", "x": 1.5, "y": 2, "ms": 33.4}], "find": [{"color": "#fff", "min_size": 2.7}],
                                         "grid": {"x": 0.5, "columns": 9.98}}),
                         {"wait": 17, "events": [{"op": "move", "x": 1.5, "y": 2, "ms": 33}], "find": [{"color": "#fff", "min_size": 3}],
                          "grid": {"x": 0.5, "columns": 10}})
        self.assertEqual(m.whole(quick, {"wait": "still", "keys": "a"}), {"wait": "still", "keys": "a"})
        self.assertEqual(m.whole(m.TOOLS["sandbox_reflex"][2], {"within": [0.4, 1, 2.6, 3]})["within"], [0, 1, 3, 3])
        self.assertEqual([m.whole(m.TOOLS["sandbox_history"][2], {"checkpoint": v})["checkpoint"] for v in ("2.5", 1.0, True)], ["2.5", 1, True])

    def test_the_first_sentence_of_opening_says_how_to_open_what(self):
        """A search that finds many tools shows the first sentence of most of them, at most 200 characters (Core, tool-runtime.ts briefly), and a model opens a program
        with no more than that. Without this in it, games were opened without waits_for_you in 6 of 8 trials (2 of 23 where the whole was read), and asked for a
        terminal program a model said gui: true 9 times of 12."""
        first = re.match(r"[\s\S]*?[.!?。](?=\s|$)", m.TOOLS["sandbox_open"][1]).group(0)
        self.assertLessEqual(len(first), 200, first)
        self.assertRegex(first, "for the terminal, gui: true for a graphical one, gui: true and waits_for_you: true for a game")

    def test_inputs_keep_their_rules_and_the_source_schema_is_untouched(self):
        click = m.published("sandbox_click", m.TOOLS["sandbox_click"][2])["properties"]
        self.assertEqual((click["count"]["minimum"], click["count"]["maximum"]), (1, 3))
        self.assertEqual(click["region"], m.any_number(m.TOOLS["sandbox_click"][2]["properties"]["region"]))
        self.assertEqual(m.TOOLS["sandbox_click"][2]["properties"]["count"]["type"], "integer")
        inner = next(o for o in click["watch"]["anyOf"] if o.get("type") == "object")["properties"]
        self.assertNotIn("maximum", inner["frames"]); self.assertIn("region", inner)
        self.assertEqual(m.TOOLS["sandbox_frames"][2]["properties"]["interval_ms"]["maximum"], 5000)
        source = next(o for o in m.TOOLS["sandbox_click"][2]["properties"]["watch"]["anyOf"] if o.get("type") == "object")
        self.assertEqual(source["properties"]["frames"]["maximum"], 24)


class Frames(unittest.TestCase):
    """Successive looks: a long wait between them is allowed, and a span over the limit is spread, not refused."""

    def frames(self, **args):
        slept, clock = [], [100.0]
        box = type("Box", (), {"id": "sbx_t", "check": lambda self: None})()

        def sleep(seconds):
            slept.append(seconds); clock[0] += seconds
        view = lambda *_: ({"type": "image", "data": "AAAA", "mimeType": "image/png"}, {"view_id": "v"})
        with patch.object(m, "get", lambda a: box), patch.object(m, "see", lambda b: None), patch.object(m, "image_view", view), \
                patch.object(m.time, "sleep", sleep), patch.object(m.time, "monotonic", lambda: clock[0]):
            return json.loads(m.t_frames(args)[0]["text"]), slept

    def test_a_wait_of_more_than_a_second_between_looks(self):
        note, slept = self.frames(count=6, interval_ms=1200)
        self.assertEqual((note["sampling"]["interval_ms"], len(note["frames"])), (1200, 6))
        self.assertNotIn("interval_note", note["sampling"])
        self.assertEqual([round(s, 3) for s in slept], [1.2] * 5)

    def test_one_look_is_one_image(self):
        # 2026-11-10: a model enlarged parts of the screen with count 1 thirteen times and was sent each one twice
        self.assertEqual(m.within_budgets("sandbox_frames", {"count": 1}), ({"count": 1}, []))
        self.assertEqual(m.within_budgets("sandbox_frames", {"count": 0})[0], {"count": 1})
        slept, clock = [], [100.0]
        box = type("Box", (), {"id": "sbx_t", "check": lambda self: None})()
        view = lambda *_: ({"type": "image", "data": "AAAA", "mimeType": "image/png"}, {"view_id": "v"})
        with patch.object(m, "get", lambda a: box), patch.object(m, "see", lambda b: None), patch.object(m, "image_view", view), \
                patch.object(m.time, "sleep", slept.append), patch.object(m.time, "monotonic", lambda: clock[0]):
            content = m.t_frames({"count": 1, "interval_ms": 1500})
        note = json.loads(content[0]["text"])
        self.assertEqual(len([part for part in content if part["type"] == "image"]), 1)
        self.assertEqual((len(note["frames"]), note["sampling"]["captured_count"], note["sampling"]["partial"]), (1, 1, False))
        self.assertEqual((note["sampling"]["interval_ms"], slept), (1500, []))
        self.assertNotIn("interval_note", note["sampling"])

    def test_a_span_over_the_limit_is_spread_over_it(self):
        note, slept = self.frames(count=12, interval_ms=5000)
        self.assertEqual((note["sampling"]["requested_interval_ms"], note["sampling"]["interval_ms"]), (5000, 1818))
        self.assertIn("sandbox_wait", note["sampling"]["interval_note"])
        self.assertLessEqual(sum(slept), 20.0)
        self.assertEqual(len(note["frames"]), 12)


class Protocol(unittest.TestCase):
    """The server over stdio: the catalog a client validates against, and a call whose number was out of range."""

    def setUp(self):
        self.root = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(os.path.join(self.root, "run"), mode=0o700)
        base = {k: v for k, v in os.environ.items() if not k.startswith("OPENCODE_VISUAL_SANDBOX_")}
        base.update(XDG_DATA_HOME=os.path.join(self.root, "data"), XDG_STATE_HOME=os.path.join(self.root, "state"),
                    XDG_RUNTIME_DIR=os.path.join(self.root, "run"), OPENCODE_VISUAL_SANDBOX_PRIVATE_ONLY="1",
                    OPENCODE_VISUAL_SANDBOX_NO_SCOPE="1")
        self.proc = subprocess.Popen([sys.executable, "-B", str(HERE / "server.py")], env=base, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: (self.proc.kill(), self.proc.wait(), self.proc.stdin.close(), self.proc.stdout.close()))
        self.ask(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})

    def ask(self, rid, method, params=None):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            self.assertTrue(line, "the server closed its output")
            message = json.loads(line)
            if message.get("id") == rid and "method" not in message:
                return message["result"]

    def test_the_catalog_has_no_rule_a_budget_can_fail(self):
        tools = {t["name"]: t["inputSchema"]["properties"] for t in self.ask(2, "tools/list")["tools"]}
        self.assertNotIn("maximum", tools["sandbox_frames"]["interval_ms"])
        self.assertNotIn("maximum", tools["sandbox_wait"]["timeout_seconds"])
        self.assertEqual(tools["sandbox_click"]["count"]["maximum"], 3)

    def test_the_host_is_told_what_may_run_again_once_it_was_cut_off(self):
        tools = {t["name"]: t for t in self.ask(6, "tools/list")["tools"]}
        looks = {n for n, t in tools.items() if t["annotations"]["readOnlyHint"]}
        again = {n for n, t in tools.items() if (t.get("_meta") or {}).get("ai.opencode/repeats") is True}
        self.assertEqual(looks, m.ONLY_LOOKS & set(tools))
        self.assertEqual(again, m.REPEATS)                          # every name in the list is a tool
        self.assertFalse(looks & (m.INPUT_TOOLS | again))
        for name in ("sandbox_open", "sandbox_click", "sandbox_type", "sandbox_act", "sandbox_close"):
            self.assertNotIn(name, looks | again)                   # what may go out only once stays held

    def test_a_call_with_a_number_out_of_range_is_answered_and_says_what_was_used(self):
        answer = self.ask(3, "tools/call", {"name": "window_capture", "arguments": {"query": "x", "max_side": 99999}})
        self.assertFalse(answer["isError"])
        # one note per answer: what was adjusted is a field of it, not a second text part behind it
        texts = [part["text"] for part in answer["content"] if part["type"] == "text"]
        self.assertEqual(len(texts), 1)
        self.assertEqual(json.loads(texts[0])["adjusted"],
                         [{"argument": "max_side", "asked": 99999, "used": 4096, "range": "200..4096"}])
        plain = self.ask(4, "tools/call", {"name": "window_capture", "arguments": {"query": "x", "max_side": 800}})
        self.assertNotIn("adjusted", plain["content"][-1]["text"])

    def test_more_ticks_than_a_scroll_sends_is_in_the_catalog_as_words(self):
        amount = {t["name"]: t["inputSchema"]["properties"] for t in self.ask(5, "tools/list")["tools"]}["sandbox_scroll"]["amount"]
        self.assertNotIn("maximum", amount)
        self.assertEqual(m.within_budgets("sandbox_scroll", {"amount": 500}),
                         ({"amount": 30}, [{"argument": "amount", "asked": 500, "used": 30, "range": "1..30"}]))


if __name__ == "__main__":
    unittest.main()
