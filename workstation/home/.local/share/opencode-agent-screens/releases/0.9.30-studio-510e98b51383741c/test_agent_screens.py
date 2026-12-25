"""Cards on the agent screen: which bar heads which window, which card is on the stage and what the side panel says
(no X server needed)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_screens as a  # noqa: E402

import control_bar  # noqa: E402
import screen_settings  # noqa: E402
import side_panel  # noqa: E402
import stage  # noqa: E402


def win(wid, title, x=0, y=0, w=800, h=600, extents=(0, 0, 0, 0)):
    return a.Win(wid, title, x, y, w, h, extents)


class Pairing(unittest.TestCase):
    def test_a_bar_heads_the_window_with_its_title(self):
        windows = {1: win(1, "Apple 选配 · sbx_1a2b"), 2: win(2, "控制 · Apple 选配 · sbx_1a2b", h=40),
                   3: win(3, "GIMP · poster [1920x1080 @2x]"), 4: win(4, "控制 · GIMP · poster", h=88),
                   5: win(5, "Example Domain - Google Chrome")}
        self.assertEqual(a.pair(windows), {1: 2, 3: 4})

    def test_a_title_that_only_starts_alike_is_not_the_bars_window(self):
        windows = {1: win(1, "GIMP · poster-2 [1920x1080 @2x]"), 2: win(2, "控制 · GIMP · poster", h=40)}
        self.assertEqual(a.pair(windows), {})

    def test_a_bar_without_its_window_heads_nothing(self):
        self.assertEqual(a.pair({2: win(2, "控制 · Kdenlive · cut", h=40)}), {})

    def test_a_tagged_window_pairs_by_its_card_whatever_its_title(self):
        # The agent Chrome's title is the page's: it changes with every page, the card id does not.
        page = a.Win(1, "购物袋 - Apple (中国大陆) - Google Chrome", 0, 0, 1280, 900, (0, 0, 0, 0), "lease-dd22")
        other = a.Win(3, "Example - Google Chrome", 0, 0, 1280, 900, (0, 0, 0, 0), "lease-ee33")
        bar = a.Win(2, "控制 · Chrome · www.apple.com.cn", 0, 0, 1280, 40, (0, 0, 0, 0), "lease-dd22")
        self.assertEqual(a.pair({1: page, 2: bar, 3: other}), {1: 2})
        # A tagged bar never falls back to its title.
        titled = win(4, "Chrome · www.apple.com.cn")
        self.assertEqual(a.pair({2: bar, 4: titled}), {})

    def test_only_this_users_state_directories_get_a_bar(self):
        import tempfile
        from pathlib import Path
        ok = Path(tempfile.mkdtemp(dir="/tmp"))
        self.assertEqual(a.allowed_control_dir(str(ok)), ok.resolve())
        self.assertIsNone(a.allowed_control_dir("/etc"))
        self.assertIsNone(a.allowed_control_dir("relative/dir"))
        self.assertIsNone(a.allowed_control_dir(str(ok / "missing")))
        self.assertIsNone(a.allowed_control_dir(""))

    def test_frames_include_the_window_managers_decoration(self):
        w = win(1, "t", x=101, y=224, w=484, h=316, extents=(1, 1, 24, 5))
        self.assertEqual((w.x, w.y, w.w, w.h), (100, 200, 486, 345))


class HelpRequests(unittest.TestCase):
    def test_a_bars_session_is_its_own_argument(self):
        import subprocess, sys as _sys, time
        proc = subprocess.Popen([_sys.executable, "-c", "import time; time.sleep(30)", "--session", "/tmp/capkit-session-x",
                                 "--title", "T"])
        try:
            time.sleep(0.2)
            self.assertEqual(str(a.session_of(proc.pid)), "/tmp/capkit-session-x")
        finally:
            proc.kill()
            proc.wait()
        self.assertIsNone(a.session_of(2 ** 22 + 7))

    def test_only_a_recent_handoff_by_the_agent_is_a_request(self):
        now = 1_800_000_000
        self.assertTrue(a.asks_for_help({"mode": "human", "by": "agent", "ts": now - 5, "reason": "登录"}, now))
        self.assertFalse(a.asks_for_help({"mode": "human", "by": "human-bar", "ts": now - 5}, now))
        self.assertFalse(a.asks_for_help({"mode": "human", "by": "human-input", "ts": now - 5}, now))
        self.assertFalse(a.asks_for_help({"mode": "human", "by": "agent", "ts": now - 600}, now))
        self.assertFalse(a.asks_for_help({"mode": "agent", "by": "agent", "ts": now}, now))


class Stage(unittest.TestCase):
    """2026-11-10: every window has the whole stage and one of them is on it (the user: windows "一直在重叠 覆盖 压缩",
    "点击切换放大到这个观察"). Which one: stage.decide."""

    def test_the_first_window_goes_on_the_stage_and_an_empty_screen_has_none(self):
        self.assertEqual(stage.decide(None, [7])[:2], (7, "auto"))
        self.assertIsNone(stage.decide(None, []))
        self.assertEqual(stage.decide(7, [])[:2], (None, "auto"))

    def test_the_users_pick_is_shown_whatever_else_is_asked(self):
        choice = stage.decide(1, [1, 2, 3], picked=2, wanted=[(3, "agent", "asks")], new=[3], held=True)
        self.assertEqual(choice[:2], (2, "user"))
        self.assertIsNone(stage.decide(2, [1, 2, 3], picked=2))            # it is there already
        self.assertIsNone(stage.decide(1, [1, 2], picked=9))               # a window that is gone

    def test_a_new_window_is_shown_only_while_the_user_left_that_on(self):
        self.assertEqual(stage.decide(1, [1, 2, 3], new=[2, 3])[:2], (3, "auto"))
        self.assertIsNone(stage.decide(1, [1, 2, 3], new=[2, 3], follow_new=False))

    def test_an_agent_asking_is_shown_also_with_new_windows_off(self):
        choice = stage.decide(1, [1, 2], wanted=[(2, "agent", "the agent asks the user for a step: 请登录")],
                              follow_new=False)
        self.assertEqual(choice, (2, "agent", "the agent asks the user for a step: 请登录"))

    def test_nothing_takes_the_stage_from_a_window_the_user_operates(self):
        self.assertIsNone(stage.decide(1, [1, 2, 3], wanted=[(2, "agent", "asks")], new=[3], held=True))

    def test_when_its_window_closes_the_stage_goes_back_to_the_one_before(self):
        self.assertEqual(stage.decide(3, [1, 2, 4], recent=[2, 1, 3])[:2], (1, "auto"))
        self.assertEqual(stage.decide(3, [1, 2, 4], recent=[3])[0], 4)       # none of the earlier ones is left: the newest

    def test_panel_requests_are_acted_on_once_in_order_and_stale_ones_dropped(self):
        import tempfile
        from pathlib import Path
        path = Path(tempfile.mkdtemp()) / "panel.json"
        stage.request("select", path, now=1000.0, wid=5)
        stage.request("close", path, now=1001.0, wid=6)
        found = stage.pending(0, 1002.0, path)
        self.assertEqual([(r["seq"], r["action"], r["wid"], r["stale"]) for r in found],
                         [(1, "select", 5, False), (2, "close", 6, False)])
        self.assertEqual([r["seq"] for r in stage.pending(1, 1002.0, path)], [2])
        self.assertTrue(all(r["stale"] for r in stage.pending(0, 1001.0 + stage.FRESH + 1, path)))
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        for n in range(stage.KEEP + 5):
            stage.request("select", path, now=1003.0, wid=n)
        self.assertEqual(len(stage.read_json(path)["requests"]), stage.KEEP)

    def test_a_stage_never_written_reads_as_empty_with_new_windows_shown(self):
        import tempfile
        from pathlib import Path
        state = stage.read_state(Path(tempfile.mkdtemp()) / "stage.json")
        self.assertEqual((state["selected"], state["follow_new"], state["handled"], state["cards"]), (None, True, 0, []))

    def test_our_own_windows_are_no_cards_and_owners_are_named_as_the_journal_names_them(self):
        self.assertTrue(all(a.ours(win(1, t)) for t in ("控制 · GIMP", a.PANEL_TITLE, a.CURTAIN_TITLE)))
        self.assertFalse(a.ours(win(1, "GIMP · poster")))
        self.assertEqual([a.owner_of(t) for t in ("微信 · sbx_0123abcd", "GIMP · poster [1600x900 @1.0x]", "新标签页 - Google Chrome")],
                         ["sbx_0123abcd", "capkit:GIMP · poster", "window:新标签页 - Google Chrome"])


class PanelText(unittest.TestCase):
    """What the side panel says under a window's picture, and how large the panel and its pictures are."""
    NOW = 1_800_000_000

    def test_who_operates_and_the_agents_step_in_one_line(self):
        agent = {"mode": "agent", "by": "start", "ts": self.NOW - 500}
        self.assertEqual(side_panel.brief(agent, {"op": "点击「登录」", "ts": self.NOW - 1}, self.NOW),
                         ("agent", "正在：点击「登录」", True))
        self.assertEqual(side_panel.brief(agent, {"op": "点击「登录」", "ts": self.NOW - 30}, self.NOW),
                         ("agent", "30 秒前：点击「登录」", False))
        self.assertEqual(side_panel.brief(agent, {}, self.NOW), ("agent", "Agent 操作中", False))
        self.assertEqual(side_panel.brief({"mode": "human", "by": "human-bar", "ts": self.NOW - 90}, {}, self.NOW),
                         ("human", "你在操作 · 1 分钟", False))
        self.assertEqual(side_panel.brief({"mode": "paused", "ts": self.NOW - 5}, {}, self.NOW)[0], "paused")

    def test_an_agents_request_is_shown_as_a_request(self):
        state = {"mode": "human", "by": "agent", "reason": "请扫码登录", "ts": self.NOW - 3}
        self.assertEqual(side_panel.brief(state, {}, self.NOW), ("ask", "请你帮忙：请扫码登录", False))

    def test_a_window_without_control_is_anyones_and_an_unreadable_state_is_said(self):
        self.assertEqual(side_panel.brief({}, {}, self.NOW)[0], "free")
        self.assertEqual(side_panel.brief(None, {}, self.NOW)[0], "unknown")
        self.assertEqual(side_panel.brief({"mode": "robot"}, {}, self.NOW)[0], "unknown")

    def test_the_panel_keeps_the_monitors_scale_and_a_one_size_sandbox_fits_beside_it(self):
        self.assertEqual(side_panel.panel_width(150), 288)
        self.assertEqual(side_panel.panel_width(100), 192)
        self.assertGreaterEqual(1920 - side_panel.panel_width(150), 1600)     # visual-sandbox's 1600x1000 on 1920x1080
        width, height = side_panel.picture_size(150)
        self.assertLess(width, 288)
        self.assertEqual(height, round(width * side_panel.PICTURE))

    def test_a_picture_is_the_whole_window_scaled_down_and_centered(self):
        from PIL import Image
        small = side_panel.fit_picture(Image.new("RGB", (1600, 1000), (255, 0, 0)), (252, 156))
        self.assertEqual(small.size, (252, 156))
        self.assertEqual(small.getpixel((126, 78)), (255, 0, 0))
        tall = side_panel.fit_picture(Image.new("RGB", (500, 1000), (0, 255, 0)), (252, 156))
        self.assertEqual((tall.getpixel((126, 78)), tall.getpixel((5, 78))), ((0, 255, 0), (11, 14, 19)))


class ScreenSettings(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.path = Path(tempfile.mkdtemp()) / "screen.json"

    def test_a_change_records_who_why_from_and_to_and_no_change_writes_nothing(self):
        screen_settings.change(self.path, by="default", who="agent-screens", reason="monitor", scale=150)
        record = screen_settings.change(self.path, by="agent", who="lease:abc", reason="读小字", scale=175,
                                        resolution="1920x1080")
        self.assertEqual(record["seq"], 2)
        self.assertEqual([(e["seq"], e["by"], e["what"], e["from"], e["to"]) for e in record["history"]],
                         [(1, "default", "scale", None, 150), (2, "agent", "scale", 150, 175),
                          (2, "agent", "resolution", "follow", "1920x1080")])
        self.assertEqual(record["history"][-1]["reason"], "读小字")
        again = screen_settings.change(self.path, by="user", who="screen-bar", scale=175)
        self.assertEqual((again["seq"], len(again["history"])), (2, 3))

    def test_values_off_the_ladder_or_the_size_pattern_read_as_unset(self):
        self.path.write_text('{"resolution": "huge", "scale": 133, "seq": "x"}')
        self.assertEqual({k: screen_settings.read(self.path)[k] for k in ("resolution", "scale", "seq")},
                         {"resolution": "follow", "scale": None, "seq": 0})

    def test_the_first_scale_is_the_monitors_dpi_over_96(self):
        self.assertEqual(screen_settings.scale_for(
            "HDMI-A-1 connected primary 3840x2160+0+0 (normal left inverted right x axis y axis) 699mm x 395mm"), 150)
        self.assertEqual(screen_settings.scale_for("DP-1 connected 1920x1080+0+0 (normal) 531mm x 299mm"), 100)
        self.assertEqual(screen_settings.scale_for("screen connected 3840x2160+0+0 0mm x 0mm"), 100)

    def test_the_scale_steps_along_chromes_zoom_levels(self):
        self.assertEqual([screen_settings.step_scale(v, d) for v, d in ((150, 1), (150, -1), (200, 1), (100, -1),
                                                                       (None, 1), (103, 1))],
                         [175, 125, 200, 100, 110, 110])

    def test_a_screen_size_is_even_and_within_the_screens_limits(self):
        self.assertEqual(screen_settings.fit((2881, 1621), (3840, 2160)), (2880, 1620))
        self.assertEqual(screen_settings.fit((5000, 400), (3840, 2160)), (3840, 720))


class BarScale(unittest.TestCase):
    def test_bars_grow_with_the_interface_scale_from_their_former_size(self):
        self.assertEqual(control_bar.scaled(b".a { font-size: 10px; padding: 0 2px; }", 100),
                         b".a { font-size: 15.0px; padding: 0 3.0px; }")
        self.assertIn(b"font-size: 22.5px", control_bar.scaled(b".a { font-size: 10px; }", 150))

    def test_the_last_change_says_who_from_to_and_an_agents_reason(self):
        text, by_agent = side_panel.last_change({"history": [
            {"seq": 1, "ts": 0, "by": "default", "what": "scale", "from": None, "to": 150},
            {"seq": 2, "ts": 0, "by": "agent", "what": "resolution", "from": "follow", "to": "1920x1080",
             "reason": "读页面上的小字"}]})
        self.assertTrue(text.endswith("Agent：分辨率 跟随窗口 → 1920×1080（读页面上的小字）"), text)
        self.assertTrue(by_agent)
        text, by_agent = side_panel.last_change({"history": [
            {"seq": 3, "ts": 0, "by": "user", "what": "scale", "from": 150, "to": 125}]})
        self.assertTrue(text.endswith("你：界面 150% → 125%"), text)
        self.assertFalse(by_agent)


class TypedSize(unittest.TestCase):
    """2026-11-12, the user: "不要只是几个选项 而是可以自己填长宽高，但是有上限下限"."""

    def test_the_bounds_are_the_smallest_screen_and_the_framebuffer(self):
        self.assertEqual(screen_settings.bounds(), ((1280, 720), (3840, 2160)))
        self.assertEqual(screen_settings.bounds((2561, 1441)), ((1280, 720), (2560, 1440)))

    def test_a_typed_size_is_even_and_within_the_bounds(self):
        typed = screen_settings.typed_size
        self.assertEqual(typed("1700", "1000"), ((1700, 1000), True))
        self.assertEqual(typed(" 2560 ", "1440"), ((2560, 1440), True))
        self.assertEqual(typed("1701", "999"), ((1700, 998), False))
        self.assertEqual(typed("9000", "300"), ((3840, 720), False))
        self.assertEqual(typed("100", "5000", (2560, 1440)), ((1280, 1440), False))
        self.assertEqual(typed("abc", "800"), ((1280, 800), False))
        self.assertEqual(typed("", ""), (None, False))
        self.assertEqual(screen_settings.fit(typed("1701", "999")[0], (3840, 2160)), (1700, 998))

    def test_the_last_typed_size_is_kept_without_a_change_of_the_screen(self):
        import json, tempfile
        from pathlib import Path
        path = Path(tempfile.mkdtemp()) / "screen.json"
        screen_settings.change(path, by="user", resolution="1700x998", custom="1700x998")
        first = json.loads(path.read_text())
        self.assertEqual((first["resolution"], first["custom"], first["seq"]), ("1700x998", "1700x998", 1))
        self.assertEqual([e["what"] for e in first["history"]], ["resolution"])
        screen_settings.change(path, by="user", custom="2000x1000")
        second = json.loads(path.read_text())
        self.assertEqual((second["custom"], second["seq"], len(second["history"])), ("2000x1000", 1, 1))
        self.assertEqual(screen_settings.read(path)["resolution"], "1700x998")


class BarText(unittest.TestCase):
    NOW = 1_800_000_000

    def test_agent_states(self):
        self.assertEqual(control_bar.describe({"mode": "agent", "ts": self.NOW}, {"op": "点击 (1, 2)", "ts": self.NOW - 1}, self.NOW),
                         ("agent", "正在：点击 (1, 2)", "", True))
        look, text, style, live = control_bar.describe({}, {"op": "点击 (1, 2)", "ts": self.NOW - 30}, self.NOW)
        self.assertEqual((look, live), ("agent", False))
        self.assertIn("上一步：点击 (1, 2)（30 秒前）", text)

    def test_nothing_but_the_button_is_named_as_a_way_to_stop_the_agent(self):
        look, text, _, _ = control_bar.describe({"mode": "agent"}, {}, self.NOW)
        self.assertIn("「我来操作」", text)
        self.assertNotIn("打字", text)
        self.assertNotIn("连点", text)

    def test_the_agents_request_is_shown_as_a_request(self):
        look, text, style, _ = control_bar.describe({"mode": "human", "by": "agent", "ts": self.NOW, "reason": "请登录"}, {}, self.NOW)
        self.assertEqual((look, style), ("ask", "ask"))
        self.assertIn("Agent 请你：请登录", text)
        self.assertEqual(control_bar.ORDER["ask"], ("give", "decline", "note"))

    def test_the_user_holding_a_window_is_told_how_to_give_it_back(self):
        look, text, _, _ = control_bar.describe({"mode": "human", "by": "human-bar", "ts": self.NOW - 75}, {}, self.NOW)
        self.assertEqual(look, "human")
        self.assertIn("1 分钟", text)
        self.assertIn("「交还 Agent」", text)

    def test_a_click_on_the_shielded_window_points_at_the_button_for_a_moment(self):
        hint = {"ts": self.NOW - 1}
        look, text, style, _ = control_bar.describe({"mode": "agent"}, {}, self.NOW, hint)
        self.assertEqual((look, style), ("agent", "hint"))
        self.assertIn("「我来操作」", text)
        self.assertEqual(control_bar.describe({"mode": "agent"}, {}, self.NOW + 10, hint)[2], "")
        # Not while the user holds the window: there is no shield then.
        self.assertEqual(control_bar.describe({"mode": "human", "ts": self.NOW}, {}, self.NOW, hint)[0], "human")

    def test_every_click_bumps_the_epoch_and_a_hand_back_carries_the_note(self):
        state = {"mode": "human", "by": "agent", "ts": self.NOW - 30, "reason": "移除 Mac Studio", "epoch": 4}
        record = control_bar.control_record(state, "agent", "已经移除了", "done", now=self.NOW)
        self.assertEqual((record["mode"], record["by"], record["epoch"]), ("agent", "human-bar", 5))
        self.assertEqual((record["note"], record["outcome"], record["answered"]), ("已经移除了", "done", "移除 Mac Studio"))
        self.assertEqual(record["previous"]["mode"], "human")
        taken = control_bar.control_record({"mode": "agent"}, "human", "ignored", now=self.NOW)
        self.assertEqual((taken["mode"], taken["epoch"]), ("human", 1))
        self.assertNotIn("note", taken)
        self.assertEqual(control_bar.control_record(None, "human", now=self.NOW)["epoch"], 1)

    def test_size_and_zoom_requests_count_up(self):
        import json, tempfile
        from pathlib import Path
        path = Path(tempfile.mkdtemp()) / "view.json"
        control_bar.view_request(path, zoom="in")
        control_bar.view_request(path, zoom="in")
        control_bar.view_request(path, maximized=True)
        record = json.loads(path.read_text())
        self.assertEqual((record["zoom"], record["maximized"], record["by"]), ({"op": "in", "seq": 2}, True, "human-bar"))

    def test_beside_its_symbols_the_bar_says_only_the_agents_step_its_request_or_the_users_note(self):
        headline = control_bar.headline
        self.assertEqual(headline({"mode": "agent"}, {"op": "点击 (1, 2)", "ts": self.NOW - 1}, self.NOW), "点击 (1, 2)")
        self.assertEqual(headline({}, {"op": "点击 (1, 2)", "ts": self.NOW - 30}, self.NOW), "点击 (1, 2)")
        self.assertEqual(headline({"mode": "agent"}, {"op": "点击 (1, 2)", "ts": self.NOW - 600}, self.NOW), "")
        self.assertEqual(headline({"mode": "agent"}, {}, self.NOW), "")
        self.assertEqual(headline({"mode": "human", "by": "agent", "reason": "请登录"}, {}, self.NOW), "请登录")
        self.assertEqual(headline({"mode": "human", "by": "human-bar", "ts": self.NOW - 75}, {}, self.NOW), "")
        self.assertEqual(headline({"mode": "agent", "by": "human-bar", "note": "已登录"}, {}, self.NOW), "“已登录”")
        self.assertEqual(headline({"mode": "paused"}, {}, self.NOW), "")
        self.assertEqual(headline(None, {}, self.NOW), "")
        self.assertEqual(set(control_bar.STATE_GLYPH), set(control_bar.LABEL))
        import glyphs
        self.assertLessEqual(set(control_bar.STATE_GLYPH.values()), set(glyphs.NAMES))

    def test_every_symbol_draws_in_one_colour_inside_its_square(self):
        import glyphs
        for name in glyphs.NAMES:
            picture = glyphs.image(name, 48, "#93c5fd")
            alpha = picture.getchannel("A")
            self.assertTrue(alpha.getbbox(), name)
            box = alpha.getbbox()
            self.assertTrue(box[0] >= 1 and box[1] >= 1 and box[2] <= 47 and box[3] <= 47, (name, box))
            colours = {c for a, c in zip(alpha.getdata(), picture.convert("RGB").getdata()) if a > 0}
            self.assertEqual(colours, {(0x93, 0xc5, 0xfd)}, name)

    def test_an_unreadable_state_asks_who_operates(self):
        self.assertEqual(control_bar.describe(None, {}, self.NOW)[0], "unknown")
        self.assertEqual(control_bar.describe({"mode": "robot"}, {}, self.NOW)[0], "unknown")

    def test_a_click_writes_capkits_record(self):
        import json, tempfile
        from pathlib import Path
        path = Path(tempfile.mkdtemp()) / "control.json"
        control_bar.write_control(path, "human")
        record = json.loads(path.read_text())
        self.assertEqual((record["mode"], record["by"]), ("human", "human-bar"))
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")


class Links(unittest.TestCase):
    """Callers start these scripts through links in other directories with python -I (visual-sandbox 1.7.0:
    python -I -B ~/.local/bin/opencode-agent-control-bar). 2026-11-10: 0.6.0's bar died there on import screen_settings
    and no sandbox had its 我来操作 / 交还 Agent bar."""

    def link(self, name):
        import tempfile
        from pathlib import Path
        link = Path(tempfile.mkdtemp()) / f"opencode-{name}"
        link.symlink_to(Path(__file__).resolve().with_name(name))
        return link

    def test_every_script_finds_its_neighbours_through_a_link(self):
        import subprocess
        for name in ("control_bar.py", "side_panel.py", "stage.py", "agent_screens.py", "agent_recorder.py"):
            out = subprocess.run([sys.executable, "-I", "-B", "-c", "import runpy, sys; runpy.run_path(sys.argv[1])",
                                  str(self.link(name))], capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, f"{name}: {out.stderr[-400:]}")

    def test_the_bar_starts_through_its_link_as_visual_sandbox_starts_it(self):
        import subprocess
        out = subprocess.run([sys.executable, "-I", "-B", str(self.link("control_bar.py")), "--help"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-400:])
        self.assertIn("--session", out.stdout)


class KeepApart(unittest.TestCase):
    """The user's screen settings, screen journal and events.jsonl are the live agent screen's; a tiler on a test's X
    server keeps its own (2026-11-10: tests' tilers wrote into the user's screen journal)."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        saved = {k: os.environ.pop(k, None) for k in ("OPENCODE_AGENT_SCREEN_SETTINGS", "OPENCODE_SCREEN_JOURNAL")}
        path = screen_settings.PATH

        def restore():
            screen_settings.PATH = path
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

        self.addCleanup(restore)
        self.run_dir = Path(tempfile.mkdtemp())
        self.users = path

    def args(self, private, log=None):
        import argparse
        return argparse.Namespace(private=private, run_dir=str(self.run_dir), log=log)

    def test_another_screen_keeps_its_state_in_its_run_dir(self):
        args = self.args(":530")
        a.keep_apart(args, ":418")
        self.assertEqual(screen_settings.PATH, self.run_dir / "screen.json")
        self.assertEqual(os.environ["OPENCODE_AGENT_SCREEN_SETTINGS"], str(self.run_dir / "screen.json"))   # its bars
        self.assertEqual(os.environ["OPENCODE_SCREEN_JOURNAL"], str(self.run_dir / "journal"))
        self.assertEqual(args.log, str(self.run_dir / "events.jsonl"))

    def test_the_live_screen_keeps_the_users_state(self):
        from pathlib import Path
        args = self.args(":418")
        a.keep_apart(args, ":418")
        self.assertEqual(screen_settings.PATH, self.users)
        self.assertNotIn("OPENCODE_SCREEN_JOURNAL", os.environ)
        self.assertEqual(args.log, str(Path.home() / ".local/state/opencode-agent-screens/events.jsonl"))

    def test_state_named_by_the_caller_is_kept(self):
        os.environ["OPENCODE_AGENT_SCREEN_SETTINGS"] = str(self.run_dir / "named.json")
        args = self.args(":530", log="/elsewhere/events.jsonl")
        a.keep_apart(args, ":418")
        self.assertEqual(screen_settings.PATH, self.run_dir / "named.json")
        self.assertEqual(args.log, "/elsewhere/events.jsonl")


class OnTop(unittest.TestCase):
    """A changed rectangle is the change of the window on top where it changed; what our bars draw is nobody's
    (2026-11-10: a bar's 「上一步：…（N 秒前）」 was journaled once a second as an app change of every window under it).
    The layers are the live agent screen's at 13:41Z that day, top first."""
    BAR, LOWER, CHROME, UPPER, LEFT = (964, 571, 1600, 41), (964, 612, 1600, 1000), (0, 571, 956, 509), \
        (964, 54, 1602, 1025), (0, 54, 1602, 1025)

    def setUp(self):
        import agent_recorder
        self.on_top = agent_recorder.on_top
        self.layers = [(self.BAR, None), (self.LOWER, "lower"), (self.CHROME, "chrome"), (self.UPPER, "upper"),
                       (self.LEFT, "left"), ((0, 0, 1920, 46), None)]

    def test_the_bars_ticking_text_is_nobodys_change(self):
        self.assertEqual(self.on_top((1003, 573, 917, 32), self.layers), [])

    def test_a_change_where_windows_overlap_is_the_top_ones(self):
        self.assertEqual(self.on_top((1000, 700, 100, 100), self.layers), [("lower", (1000, 700, 100, 100))])
        self.assertEqual(self.on_top((100, 100, 50, 50), self.layers), [("left", (100, 100, 50, 50))])

    def test_a_change_across_windows_is_split_between_them(self):
        found = self.on_top((900, 560, 200, 100), self.layers)
        self.assertEqual(sorted(found), [("chrome", (900, 571, 56, 41)), ("chrome", (900, 612, 56, 48)),
                                         ("left", (900, 560, 64, 11)), ("left", (956, 571, 8, 41)),
                                         ("left", (956, 612, 8, 48)), ("lower", (964, 612, 136, 48)),
                                         ("upper", (964, 560, 136, 11))])
        self.assertEqual(sum(p[2] * p[3] for _, p in found), 200 * 100 - 136 * 41)   # the bar's part is nobody's

    def test_what_lies_under_no_layer_is_nobodys(self):
        self.assertEqual(self.on_top((1900, 1079, 20, 1), [(self.CHROME, "chrome")]), [])

    def test_subtract_leaves_the_parts_outside(self):
        import agent_recorder
        parts = agent_recorder.subtract((0, 0, 10, 10), (2, 3, 4, 5))
        self.assertEqual(sum(w * h for _, _, w, h in parts), 100 - 20)
        self.assertEqual(agent_recorder.subtract((0, 0, 10, 10), (20, 20, 5, 5)), [(0, 0, 10, 10)])
        self.assertEqual(agent_recorder.subtract((2, 2, 3, 3), (0, 0, 10, 10)), [])


class WholeWindow(unittest.TestCase):
    """A window that says all of it changed (it was just uncovered, or its app repaints everything): the change is
    where its image differs from the last recorded one (2026-11-10: putting a window with a ticking clock on the stage
    was journaled as a change of the whole card)."""

    def test_only_the_squares_that_differ_are_the_change(self):
        import agent_recorder as r
        from PIL import Image
        before = Image.new("RGB", (300, 200), (0, 0, 0))
        after = before.copy()
        after.paste((255, 255, 255), (70, 70, 120, 100))            # in the squares of column 1, row 1
        after.paste((255, 255, 255), (290, 195, 300, 200))          # in the last, cut-off square
        found = r.differing(r.squares(before), r.squares(after), after.size)
        self.assertEqual(found, [(64, 64, 64, 64), (256, 192, 44, 8)])
        self.assertEqual(r.differing(r.squares(before), r.squares(before), before.size), [])

    def test_a_run_of_squares_is_one_rectangle(self):
        import agent_recorder as r
        from PIL import Image
        before = Image.new("RGB", (300, 200), (0, 0, 0))
        after = before.copy()
        after.paste((9, 9, 9), (10, 10, 190, 20))
        self.assertEqual(r.differing(r.squares(before), r.squares(after), after.size), [(0, 0, 192, 64)])

    def test_what_a_cards_own_window_drew_is_known_and_not_counted_again_from_the_screen(self):
        import agent_recorder as r
        self.assertTrue(r.within((10, 10, 5, 5), (0, 0, 100, 100)))
        self.assertFalse(r.within((90, 90, 20, 5), (0, 0, 100, 100)))
        self.assertFalse(r.within((10, 10, 5, 5), None))



class WindowLifetime(unittest.TestCase):
    def test_pending_actions_belong_to_the_original_window(self):
        from unittest import mock
        s = a.Screens.__new__(a.Screens)
        s.stage = {"selected": 8, "handled": 0, "follow_new": False}
        s.young, s.replacing, s.order, s.staged, s.cards_seen = set(), {}, [7, 8], [], {7, 8}
        s.titles, s.published = {}, None
        s.wanted = lambda *args: []
        s.close, s.put_on_stage = mock.Mock(), mock.Mock()
        current = a.Win(7, "dashes", 0, 0, 800, 600, (0, 0, 0, 0), frame=42)
        apps = {7: current, 8: win(8, "other")}
        requests = [dict(action=act, seq=n, wid=7, stale=False, **fields)
                    for n, (act, fields) in enumerate([
                        ("close", {"window_frame": 41}), ("select", {"window_frame": 41}),
                        ("close", {}), ("close", {"window_frame": 42.0})], 1)]
        with mock.patch.object(stage, "pending", return_value=requests), mock.patch.object(stage, "write_json"):
            s.choose({}, apps, 1000)
            s.close.assert_not_called()
            s.put_on_stage.assert_not_called()
            self.assertEqual(s.stage["handled"], 4)
            self.assertEqual(s.published["cards"][0]["window_frame"], 42)
            requests[:] = [dict(action=act, seq=n, wid=7, stale=False, window_frame=42)
                           for n, act in enumerate(("select", "close"), 5)]
            s.choose({}, apps, 1001)
            s.close.assert_called_once_with(current, 1001, None, None)
            self.assertEqual(s.put_on_stage.call_args.args[0], 7)

    def test_a_refused_bar_is_not_a_running_process_on_the_next_pass(self):
        from unittest import mock
        s = a.Screens.__new__(a.Screens)
        s.spawned, s.event = {}, mock.Mock()
        app = a.Win(7, "app", 0, 0, 800, 600, (0, 0, 0, 0), card="blocked", control="/not-a-session")
        with mock.patch.object(a, "allowed_control_dir", return_value=None):
            for _ in range(2):
                s.start_bars({7: app}, {})
        s.event.assert_called_once_with("bar_refused", card="blocked", control="/not-a-session")

    def test_the_feed_does_not_retarget_a_recycled_window(self):
        from unittest import mock
        listing = {"cards": [{"xid": 7, "window_frame": 42, "id": "new"}]}
        with mock.patch.object(side_panel, "feed_ask", side_effect=[listing, listing, {"ok": True}]) as ask:
            self.assertFalse(side_panel.feed_close(7, 41))
            self.assertEqual(ask.call_count, 1)
            self.assertTrue(side_panel.feed_close(7, 42))
            self.assertEqual(ask.call_args.args[0], {"op": "close", "card": "new", "xid": 7, "window_frame": 42})

    def test_missing_feed_reply_never_replays_a_dispatched_close(self):
        from unittest import mock
        listing = {"cards": [{"xid": 7, "window_frame": 42, "id": "new"}]}
        with mock.patch.object(side_panel, "feed_ask", side_effect=[listing, None]) as ask:
            self.assertTrue(side_panel.feed_close(7, 42))
            self.assertEqual(ask.call_count, 2)

    def test_feed_rechecks_the_identity_even_if_a_card_id_was_reused(self):
        from unittest import mock
        from cards import Refused
        from card_open import Opener
        op = Opener.__new__(Opener)
        op.deck, op.close_agent = mock.Mock(), mock.Mock()
        op.deck.find.return_value = mock.Mock(wid=7, window_frame=43, id="same")
        with self.assertRaises(Refused) as err:
            op.close({"card": "same", "xid": 7, "window_frame": 42})
        self.assertEqual(err.exception.code, "WINDOW_CHANGED")
        op.close_agent.assert_not_called()

    def test_replacement_after_stage_snapshot_does_not_reach_the_wm(self):
        from unittest import mock
        s = a.Screens.__new__(a.Screens)
        s.connect, s.ask_wm, s.record = mock.Mock(), mock.Mock(), mock.Mock()
        d = s.x = s.connect.return_value
        d.screen.return_value.root.id = 1
        tree = d.create_resource_object.return_value.query_tree.return_value
        app = a.Win(7, "app", 0, 0, 800, 600, (0, 0, 0, 0), frame=42)
        tree.parent.id = 43
        s.close(app, 1000)
        s.ask_wm.assert_not_called()
        s.record.assert_not_called()
        tree.parent.id = 42
        s.close(app, 1001)
        s.ask_wm.assert_called_once()
        s.record.assert_called_once()

    def test_what_is_behind_a_closed_window_can_read_that_it_was_the_user_before_it_goes(self):
        """2026-12-22: a sandbox whose tab the user had closed took it for a crash, told its agent how to open it again, and it came back."""
        import json
        import shutil
        import tempfile
        from pathlib import Path
        from unittest import mock
        from types import SimpleNamespace as N
        from card_open import Opener
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        note = lambda *_a, **_k: seen.append(json.loads((folder / "closed.json").read_text()))
        s = a.Screens.__new__(a.Screens)
        s.connect, s.record, s.x, s.card_dir = mock.Mock(), mock.Mock(), mock.Mock(), {7: folder}.get
        s.ask_wm = mock.Mock(side_effect=note)
        seen = []
        with mock.patch.object(stage, "still_managed", return_value=True):
            s.close(a.Win(5, "2048", 0, 0, 800, 600, (0, 0, 0, 0), frame=42), 1001, "closed in OpenCode's side panel", 7)
            self.assertEqual(seen, [{"by": "user", "ts": 1001, "how": "closed in OpenCode's side panel"}])
            s.ask_wm.side_effect = None
            s.close(a.Win(6, "no bar", 0, 0, 800, 600, (0, 0, 0, 0), frame=43), 1002)       # nobody's folder: nothing to say
            self.assertEqual(s.ask_wm.call_count, 2)
            early = Path(tempfile.mkdtemp(prefix="visual-sandbox-sbx_0c105ed0-"))                # a sandbox closed while it starts: its bar is not up yet
            self.addCleanup(shutil.rmtree, early, True)
            s.close(a.Win(8, "2048 · sbx_0c105ed0", 0, 0, 800, 600, (0, 0, 0, 0), frame=44), 1003, "closed in OpenCode's side panel")
            self.assertEqual(json.loads((early / "closed.json").read_text())["by"], "user")
            other = Path(tempfile.mkdtemp(prefix="visual-sandbox-sbx_0c105ed1-"))                # what the agent called it names another one
            self.addCleanup(shutil.rmtree, other, True)
            s.close(a.Win(9, "like sbx_0c105ed0 · sbx_0c105ed1", 0, 0, 800, 600, (0, 0, 0, 0), frame=45), 1004, "closed in OpenCode's side panel")
            self.assertEqual([json.loads((f / "closed.json").read_text())["ts"] for f in (early, other)], [1003, 1004])
        (folder / "closed.json").unlink()
        op = Opener.__new__(Opener)
        op.close_window = mock.Mock(side_effect=note)
        with mock.patch.object(stage, "state_path") as state:                                # no tiler runs: the feed asks by itself
            state.return_value.exists.return_value = False
            op.request_close(N(wid=5, window_frame=42, dir=str(folder)))
        self.assertEqual(seen[-1]["by"], "user")
        shutil.rmtree(folder)
        stage.tell_closed(folder, "gone already")
        self.assertFalse(folder.exists())

    def test_direct_close_does_not_also_enqueue_a_second_close(self):
        from unittest import mock
        from types import SimpleNamespace
        from card_open import Opener
        card = SimpleNamespace(wid=7, window_frame=42, dir=None)
        op = Opener.__new__(Opener)
        op.close_window = mock.Mock()
        op.until_gone = mock.Mock(return_value=True)
        with mock.patch.object(stage, "state_path") as state, mock.patch.object(stage, "request") as queue:
            state.return_value.exists.return_value = False
            self.assertTrue(op.close_and_wait(card))
            queue.assert_not_called()
            op.close_window.assert_called_once_with(7, 42)
            state.return_value.exists.return_value = True
            self.assertTrue(op.close_and_wait(card))
            self.assertEqual(queue.call_args.kwargs["window_frame"], 42)
            self.assertEqual(op.close_window.call_count, 1)


    def test_confirmation_does_not_follow_a_replacement_with_the_same_card_id(self):
        from unittest import mock
        from types import SimpleNamespace as N
        import card_open
        deck = mock.Mock(lock=mock.MagicMock(), cards={})
        op = card_open.Opener(deck, None, None, None)
        op.close_and_wait, op.until_gone = mock.Mock(return_value=False), mock.Mock(return_value=True)
        first = N(id="same", wid=7, window_frame=41, pid=100)
        second = N(id="same", wid=7, window_frame=42, pid=101)
        with mock.patch.object(card_open.card_end, "process_start", return_value=10), \
                mock.patch.object(card_open.card_end, "endable", return_value=True), \
                mock.patch.object(card_open.card_end, "end_process") as end:
            for card in (first, second):
                deck.find.return_value = card
                self.assertTrue(op.close_program(card, False).get("asks"))
                end.assert_not_called()
            op.close_program(second, False)
            end.assert_called_once_with(101, 10, wait=0, before_signal=mock.ANY)

    def test_wait_for_close_does_not_clear_or_end_a_replacement(self):
        from unittest import mock
        from types import SimpleNamespace as N
        from card_open import Opener, Refused
        card = N(id="panel-deadbeef", wid=7, window_frame=41, kind="web", owner="user", dir="/tmp/panel-deadbeef")
        op = Opener(mock.Mock(), None, None, None)
        op.deck.find.return_value = card
        op.deck.fresh.return_value = N(wid=7, window_frame=42)
        op.clear, op.request_close = mock.Mock(), mock.Mock()
        for close in [lambda: op.until_gone(card, 0), lambda: op.close({"card": card.id})]:
            with self.assertRaises(Refused) as e:
                close()
            self.assertEqual(e.exception.code, "WINDOW_CHANGED")
            op.clear.assert_not_called()

    def test_a_window_that_the_window_manager_lets_go_of_is_going_and_no_other_one(self):
        from unittest import mock
        from types import SimpleNamespace as N
        from card_open import Opener, Refused
        card = N(id="panel-deadbeef", wid=7, window_frame=41, kind="web", owner="user", dir=None)
        op = Opener(mock.Mock(), None, None, None)
        op.deck.root.id = 1
        op.deck.fresh.side_effect = [card, N(wid=7, window_frame=1), Refused("NO_CARD", "gone")]
        self.assertTrue(op.until_gone(card, 5))

    def test_unresponsive_application_confirmation_expires_on_replacement(self):
        import tempfile
        from unittest import mock
        from pathlib import Path
        from types import SimpleNamespace as N
        import card_open
        with tempfile.TemporaryDirectory() as parent:
            folder = Path(parent) / "panel-deadbeef"
            folder.mkdir()
            op = card_open.Opener(mock.Mock(), None, None, None)
            op.close_inside = mock.Mock(side_effect=card_open.nested.Silent)
            op.end_host = mock.Mock(side_effect=AssertionError("unexpected forced close"))
            for frame in (41, 42):
                card = N(wid=7, window_frame=frame, id=folder.name, owner="user", dir=str(folder),
                         kind="app", display=":99")
                op.deck.find.return_value = op.deck.fresh.return_value = card
                with self.assertRaises(card_open.Refused) as e:
                    op.close({"card": card.id})
                self.assertEqual(e.exception.code, "NOT_RESPONDING")
                self.assertFalse((folder / "closing").exists())
            op.end_host.assert_not_called()

    def test_new_host_cannot_be_ended_or_removed_during_close(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        import card_open
        op = card_open.Opener(mock.Mock(), None, None, None)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            host = directory / "host.json"
            host.write_text('{"pid":1,"start":10}')
            before = op.host_key(directory)
            host.write_text('{"pid":1,"start":20}')
            with mock.patch.object(card_open.os, "kill") as kill, mock.patch.object(card_open, "alive", return_value=False):
                with self.assertRaises(card_open.Refused):
                    op.end_host(directory, before)
                kill.assert_not_called()
                with self.assertRaises(card_open.Refused):
                    op.clear(directory, before)
                self.assertTrue(host.exists())

    def test_stale_stage_is_not_an_input_grant(self):
        from unittest import mock
        from types import SimpleNamespace as N
        import card_input
        state = {"selected": 7, "cards": [{"wid": 7, "window_frame": 41, "session": "old"}]}
        with mock.patch.object(stage, "state_path") as path, mock.patch.object(stage, "read_state", return_value=state):
            path.return_value.exists.return_value = True
            self.assertFalse(card_input.Inputs.staged_now(N(wid=7, window_frame=42)))
            self.assertTrue(card_input.Inputs.staged_now(N(wid=7, window_frame=41)))

    def test_frame_destroyed_during_shield_geometry_does_not_disconnect_screen(self):
        from unittest import mock
        from Xlib import error
        s = a.Screens.__new__(a.Screens)
        s.connect, s.frame_of = mock.Mock(), mock.Mock()
        s.held, s.shields, s.stage, s.moving = {}, {}, {"selected": 7}, None
        s.card_state = lambda bar: {"mode": "agent"}
        gone = error.BadDrawable.__new__(error.BadDrawable)
        s.frame_of.return_value.get_geometry.side_effect = gone
        s.shield({7: win(7, "gone")}, {7: 10})
        s.connect.return_value.flush.assert_called_once()
        s.frame_of.return_value.get_geometry.side_effect = RuntimeError("other problem")
        with self.assertRaisesRegex(RuntimeError, "other problem"):
            s.shield({7: win(7, "gone")}, {7: 10})


class UnsettledPrivacy(unittest.TestCase):
    def test_unclaimed_window_is_classified_even_when_layout_returns_early(self):
        from unittest import mock

        class Screens(a.Screens):
            screen = (1920, 1080)
            decorate = lambda self, wid, on: False
            place_panel = lambda self, windows, height: None

        s = Screens.__new__(Screens)
        s.mask, s.came, s.young, s.unsettled = a.CLIENT_MASK, {}, set(), 0
        popup = a.Win(7, "private statement", 0, 0, 800, 600, (0, 0, 0, 0), kind="Google-chrome")
        with mock.patch.object(a.time, "time", return_value=1000):
            s.place({7: popup})
        self.assertIn(7, s.young)

    def test_missing_window_class_is_held_while_its_owner_is_unknown(self):
        s = a.Screens.__new__(a.Screens)
        s.came = {}
        popup = a.Win(7, "private statement", 0, 0, 800, 600, (0, 0, 0, 0), kind=None)
        self.assertIn(7, s.unclaimed({7: popup}, {}, 1000))

    def test_explicitly_unsure_window_stays_private_after_the_initial_grace(self):
        s = a.Screens.__new__(a.Screens)
        s.came = {7: 1000}
        s.unsure = lambda wid: True
        popup = a.Win(7, "private statement", 0, 0, 800, 600, (0, 0, 0, 0), kind="Google-chrome")
        self.assertIn(7, s.unclaimed({7: popup}, {}, 1002))

    def test_an_unreadable_unsure_marker_is_treated_as_private(self):
        import agent_recorder

        class Window:
            def get_full_property(self, *args):
                raise OSError("property read failed")

        class Display:
            def create_resource_object(self, *args):
                return Window()

            def intern_atom(self, *args):
                return 7

        s = a.Screens.__new__(a.Screens)
        s.x = Display()
        recorder = agent_recorder.Recorder.__new__(agent_recorder.Recorder)
        recorder.d = Display()
        self.assertTrue(s.unsure(7))
        self.assertTrue(recorder.marked_unsure(7))
        Window.get_full_property = lambda self, *args: None
        self.assertFalse(s.unsure(7))
        self.assertFalse(recorder.marked_unsure(7))
        Window.get_full_property = lambda self, *args: object()
        self.assertTrue(s.unsure(7))
        self.assertTrue(recorder.marked_unsure(7))

    def test_unclaimed_window_is_not_selected_or_published_to_the_stage(self):
        from unittest import mock
        s = a.Screens.__new__(a.Screens)
        s.stage = {"selected": None, "handled": 0, "follow_new": True}
        s.young, s.replacing, s.order, s.staged, s.cards_seen = {7}, {}, [], [], set()
        s.titles, s.published = {}, None
        s.wanted = lambda *args: []
        s.put_on_stage = mock.Mock()
        popup = a.Win(7, "private statement", 0, 0, 800, 600, (0, 0, 0, 0), kind="Google-chrome")
        with mock.patch.object(stage, "pending", return_value=[]), mock.patch.object(stage, "write_json") as publish:
            s.choose({}, {7: popup}, 1000)
        s.put_on_stage.assert_not_called()
        self.assertEqual(publish.call_args.args[1]["cards"], [])

    def test_unclaimed_window_is_not_laid_out_or_named_while_its_owner_is_unknown(self):
        from unittest import mock

        class Screens(a.Screens):
            screen = (1920, 1080)
            decorate = lambda self, wid, on: False
            place_panel = lambda self, windows, height: 288

        s = Screens.__new__(Screens)
        s.mask, s.came, s.young, s.unsettled = a.CLIENT_MASK, {}, set(), 0
        s.arranged, s.stage = None, {"selected": None}
        s.choose, s.curtain, s.layers, s.frame, s.event = (mock.Mock() for _ in range(5))
        popup = a.Win(7, "private statement", 0, 0, 2000, 1500, (0, 0, 0, 0), kind="Google-chrome")
        with mock.patch.object(a.time, "time", return_value=1000):
            s.place({7: popup})
        self.assertEqual(s.choose.call_args.args[1], {})
        s.frame.assert_not_called()
        self.assertNotIn("private statement", str(s.event.call_args_list))

    def test_unclaimed_window_is_not_raised_as_an_unowned_overlay(self):
        from unittest import mock
        s = a.Screens.__new__(a.Screens)
        s.stage, s.young, s.mask, s.cover = {"selected": None}, {7}, a.CLIENT_MASK, None
        root = mock.Mock()
        root.get_full_property.return_value = None
        s.x = mock.Mock()
        s.x.screen.return_value.root = root
        s.atoms = {"_NET_WM_STATE_ABOVE": 1, "_NET_CLIENT_LIST_STACKING": 2}
        s.ask_wm = mock.Mock()
        popup = a.Win(7, "private statement", 0, 0, 800, 600, (0, 0, 0, 0), kind="Google-chrome")
        s.layers({7: popup}, {}, {})
        s.ask_wm.assert_not_called()


class StageGeometry(unittest.TestCase):
    def test_launch_does_not_claim_the_panel_size(self):
        screen = a.Screens.__new__(a.Screens)
        screen.view_was, screen.view_confirmed = True, False
        screen.terminal_view_size = lambda now: None
        self.assertFalse(screen.stage_viewed(100))
        screen.view_confirmed = True
        self.assertTrue(screen.stage_viewed(101))
        screen.view_confirmed = False
        screen.terminal_view_size = lambda now: (1800, 900)
        self.assertTrue(screen.stage_viewed(102))


class ViewSilence(unittest.TestCase):
    """Screens.step() without an X server: what happens to agent windows that come while the Agent 屏幕 view is not to be
    opened. Audit 2026-12-03: a window that came within REOPEN_AFTER of the user closing the view was "known" at once and
    never shown or looked at again; a view that did not come up in STARTING seconds counted as closed by the user."""

    def setUp(self):
        import json, tempfile, types
        from pathlib import Path
        from unittest import mock
        import panel_watchers
        self.json, self.pw = json, panel_watchers
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = [1000.0]
        self.watching = set()
        for patcher in (mock.patch.object(a, "time", types.SimpleNamespace(time=lambda: self.clock[0], monotonic=lambda: self.clock[0])),
                        mock.patch.object(panel_watchers, "watched", lambda path=None, now=None: set(self.watching))):
            patcher.start()
            self.addCleanup(patcher.stop)
        run_dir = Path(self.tmp.name)

        class Screens(a.Screens):
            def __init__(self):             # no X, no files but unseen.json: only what step() reads
                self.known, self.in_panel_told, self.waiting = set(), frozenset(), panel_watchers.Waiting()
                self.shown_in_view = set()
                self.young, self.panel_seen, self.replacing = set(), set(), {}
                self.view_checked, self.view_was, self.opened_at, self.closed_at, self.was_open = 0.0, False, 0.0, 0.0, False
                self.view_confirmed = False
                self.failed_starts, self.retry_at, self.unseen_told, self.unseen_at = 0, 0.0, None, 0.0
                self.decor, self.sessions, self.helped, self.held, self.too_large = {}, {}, {}, {}, set()
                self.mask, self.run_dir = a.CLIENT_MASK, run_dir
                self.fake, self.view_is_open, self.view_comes, self.shown, self.said, self.session_by_wid = {}, False, True, 0, [], {}

            paint_backdrop = settings = follow = hints = lambda self: None
            forget_reused = lambda self, windows: None                      # noqa: E731
            start_bars = shield = lambda self, windows, pairs: None         # noqa: E731
            windows = lambda self: dict(self.fake)                          # noqa: E731
            place = lambda self, windows: {}                                # noqa: E731
            view_open = lambda self: self.view_is_open                      # noqa: E731
            terminal_view_size = lambda self, now: None                     # noqa: E731
            session_of_window = lambda self, wid, win=None, bar=None: self.session_by_wid.get(wid)   # noqa: E731
            unsure = lambda self, wid: False                                # noqa: E731
            card_state = lambda self, bar: {}                               # noqa: E731

            def show(self):
                self.shown += 1
                self.view_is_open = self.view_comes

            def event(self, name, **fields):
                self.said.append(name)

            def record(self, name, entry):
                self.said.append(name)
        self.screens = Screens()

    def at(self, seconds):
        self.clock[0] = seconds
        before = len(self.screens.said)
        self.screens.step()
        return self.screens.said[before:]

    def unseen(self):
        try:
            return self.json.loads((self.screens.run_dir / "unseen.json").read_text())
        except OSError:
            return None

    def test_a_window_that_comes_after_the_user_closed_the_view_is_shown_when_the_silence_ends(self):
        s = self.screens
        s.fake = {1: win(1, "agent window 1", w=1200, h=800)}
        s.session_by_wid = {1: "ses_aaaaaaaaaaaa", 2: "ses_bbbbbbbbbbbb"}
        s.view_is_open = True
        self.at(1000)
        s.view_is_open = False
        self.assertIn("view_closed_by_user", self.at(1010))
        s.fake[2] = win(2, "agent window 2", w=1200, h=800)
        said = self.at(1020)                                        # 10 s after the user closed the view
        self.assertEqual(s.shown, 0, "the user closed it: not opened again now")
        self.assertIn(2, s.waiting, "kept, not forgotten")
        self.assertIn("agent_windows_unseen", said)
        told = self.unseen()
        # window 1 was in sight in the view and is unseen the moment it closes; window 2 came after
        self.assertEqual((told["why"], told["sessions"]),
                         ("view_closed_by_user", {"ses_aaaaaaaaaaaa": {"windows": 1}, "ses_bbbbbbbbbbbb": {"windows": 1}}))
        self.assertEqual(round(told["again"]), 1010 + a.REOPEN_AFTER)
        self.assertNotIn("agent_windows_unseen", self.at(1021), "said once")
        self.at(1010 + a.REOPEN_AFTER - 5)
        self.assertEqual(s.shown, 0)
        self.at(1010 + a.REOPEN_AFTER + 1)                           # the silence is over: looked at again, and shown
        self.assertEqual(s.shown, 1)
        self.at(1010 + a.REOPEN_AFTER + 2)
        self.assertIsNone(self.unseen(), "in sight in the view: nothing left to tell")

    def test_a_window_already_open_when_the_user_closes_the_view_is_told_as_unseen(self):
        """Codex on #76, round 15: it was in sight in the view, so it was "known"; closing the view left it a window
        nobody sees, and keeping only the new ones told the session nothing about it."""
        s = self.screens
        s.fake = {1: win(1, "agent window 1", w=1200, h=800)}
        s.session_by_wid = {1: "ses_aaaaaaaaaaaa"}
        s.view_is_open = True
        self.at(1000)
        self.assertIsNone(self.unseen(), "in sight in the view")
        s.view_is_open = False
        said = self.at(1010)
        self.assertIn("view_closed_by_user", said)
        self.assertIn("agent_windows_unseen", said)
        self.assertEqual(self.unseen()["sessions"], {"ses_aaaaaaaaaaaa": {"windows": 1}})

    def test_during_the_silence_a_window_its_sessions_panel_shows_is_in_sight_and_one_that_closed_is_dropped(self):
        s = self.screens
        s.fake = {1: win(1, "agent window 1", w=1200, h=800)}
        s.session_by_wid = {2: "ses_bbbbbbbbbbbb", 3: None}
        s.view_is_open = True
        self.at(1000)
        s.view_is_open = False
        self.at(1010)
        self.watching = {"ses_bbbbbbbbbbbb", ""}                     # a side panel shows that session
        s.fake[2] = win(2, "agent window 2", w=1200, h=800)
        self.assertNotIn("agent_windows_unseen", self.at(1020))      # window 2 is in sight in that panel
        first = self.unseen()["sessions"]                            # window 1, which the view used to show
        self.assertEqual(first, {"": {"windows": 1}})
        self.watching = set()                                        # the panel quit: nobody sees it now
        self.assertIn("agent_windows_unseen", self.at(1030))
        self.assertEqual(self.unseen()["sessions"], {"": {"windows": 1}, "ses_bbbbbbbbbbbb": {"windows": 1}})
        s.fake[3] = win(3, "a window of no known session", w=1200, h=800)
        self.at(1040)
        self.assertEqual(self.unseen()["sessions"], {"ses_bbbbbbbbbbbb": {"windows": 1}, "": {"windows": 2}})
        del s.fake[2], s.fake[3]                                      # they closed meanwhile: nothing to show later
        self.at(1050)
        self.assertEqual(self.unseen()["sessions"], {"": {"windows": 1}})
        self.at(1010 + a.REOPEN_AFTER + 1)
        self.assertEqual(s.shown, 0)

    def test_a_view_that_does_not_come_up_is_no_close_by_the_user_and_is_tried_again(self):
        s = self.screens
        s.view_comes = False                                         # opening it fails (no desktop session, a crash)
        s.fake = {1: win(1, "agent window 1", w=1200, h=800)}
        s.session_by_wid = {1: "ses_aaaaaaaaaaaa"}
        self.at(1000)
        self.assertEqual(s.shown, 1)
        said = self.at(1000 + a.STARTING + 1)
        self.assertIn("view_did_not_open", said)
        self.assertNotIn("view_closed_by_user", said)
        self.assertEqual(s.closed_at, 0.0)
        self.assertIn(1, s.waiting, "the window it was opened for is looked at again")
        self.assertEqual(self.unseen()["why"], "view_did_not_open")
        self.at(1000 + a.STARTING + 10)
        self.assertEqual(s.shown, 1, "not hammered: tried again after a while")
        self.at(1000 + a.STARTING + 1 + a.RETRY_FIRST + 1)
        self.assertEqual(s.shown, 2)
        # the second failure waits twice as long; then it comes up, and all is as if it had at first
        self.at(1000 + 2 * (a.STARTING + 1) + a.RETRY_FIRST + 2)
        self.assertEqual((s.failed_starts, s.shown), (2, 2))
        s.view_comes = True
        self.at(s.retry_at + 1)
        self.assertEqual(s.shown, 3)
        self.at(s.retry_at + 3)
        self.assertEqual((s.failed_starts, s.retry_at), (0, 0.0))
        self.assertIsNone(self.unseen())

    def test_a_view_that_never_comes_up_is_tried_again_at_the_longest_wait_for_ever(self):
        # Codex on #76, round 8: after some 1,000 failed starts the backoff's 2 ** n overflowed a float and ended the tiler.
        s = self.screens
        s.view_comes = False
        s.fake = {1: win(1, "agent window 1", w=1200, h=800)}
        s.failed_starts = 5000
        s.opened_at = 1000.0
        self.at(1000 + a.STARTING + 1)
        self.assertEqual(s.failed_starts, 5001)
        self.assertEqual(s.retry_at, 1000 + a.STARTING + 1 + a.RETRY_MOST)

    def test_a_view_that_does_not_come_up_is_found_out_at_the_tilers_own_pace(self):
        # Codex on #76, round 3: with passes every 0.35 s and the view's status asked every 2 s, the pass after the launch
        # took the launch's own word for "open", and the next status check's "not open" counted as the user closing it.
        s = self.screens
        s.view_comes = False
        s.fake = {1: win(1, "agent window 1", w=1200, h=800)}
        s.session_by_wid = {1: "ses_aaaaaaaaaaaa"}
        said = []
        t = 1000.0
        while t < 1000 + a.STARTING + 3:
            said += self.at(round(t, 2))
            t += a.POLL
        self.assertEqual(s.shown, 1)
        self.assertNotIn("view_closed_by_user", said)
        self.assertEqual(said.count("view_did_not_open"), 1)
        self.assertEqual((s.closed_at, s.failed_starts), (0.0, 1))
        self.assertGreater(s.retry_at, 1000 + a.STARTING)
        self.assertIn(1, s.waiting, "the window it was opened for is kept")
        self.assertEqual(self.unseen()["why"], "view_did_not_open")
        while t < s.retry_at + 3:                                    # tried again, at the same pace
            said += self.at(round(t, 2))
            t += a.POLL
        self.assertEqual(s.shown, 2)
        # this time it comes up: confirmed by a status check, and then a close is the user's
        s.view_is_open = True
        for _ in range(8):
            said += self.at(round(t, 2))
            t += a.POLL
        self.assertEqual((s.failed_starts, s.retry_at, s.opened_at), (0, 0.0, 0.0))
        self.assertIsNone(self.unseen())
        s.view_is_open = False
        for _ in range(8):
            said += self.at(round(t, 2))
            t += a.POLL
        self.assertEqual(said.count("view_closed_by_user"), 1)
        self.assertEqual(said.count("view_did_not_open"), 1, "the second start came up in time")

    def test_a_view_that_comes_up_a_few_seconds_after_it_was_opened_is_no_failed_start(self):
        s = self.screens
        s.fake = {1: win(1, "agent window 1", w=1200, h=800)}
        s.session_by_wid = {1: "ses_aaaaaaaaaaaa"}
        s.view_comes = False
        said = []
        t = 1000.0
        while t < 1000 + a.STARTING + 5:
            if t > 1006:
                s.view_is_open = True                               # its window is there six seconds after the launch
            said += self.at(round(t, 2))
            t += a.POLL
        self.assertEqual(s.shown, 1)
        self.assertEqual([e for e in said if e in ("view_did_not_open", "view_closed_by_user")], [])
        self.assertEqual((s.failed_starts, s.opened_at), (0, 0.0))

    def asking(self, session, state):
        """An agent window with its bar, and the user is asked for a step in it; what was said to the user is in `told`."""
        s, told = self.screens, []
        s.fake = {1: win(1, "Sign in", w=1200, h=800), 2: win(2, "控制 · Sign in", w=1200, h=40)}
        s.session_by_wid, s.place = {1: session}, lambda windows: {1: 2}
        s.card_state, s.ask_user = lambda bar: state, lambda title, reason, is_open: told.append((title, reason, is_open))
        return s, told

    def test_what_is_asked_in_a_window_the_side_panel_shows_opens_nothing_on_the_desktop(self):
        """2026-12-24: the page was a tab in the panel, and the desktop view came up over it with a notice of its own."""
        state = {"mode": "human", "by": "agent", "ts": 1000.0, "reason": "请登录"}
        s, told = self.asking("ses_aaaaaaaaaaaa", state)
        self.watching = {"ses_aaaaaaaaaaaa", ""}
        self.assertIn("help_requested", self.at(1000.1))
        self.assertNotIn("help_requested", self.at(1010), "once for each asking")
        state["ts"] = 1020.0
        self.assertIn("help_requested", self.at(1020.1), "asked again")
        self.assertEqual((told, s.shown), ([], 0))

    def test_a_closed_panel_gets_a_moment_to_open_for_what_is_asked_and_then_the_desktop_shows_it(self):
        state = {"mode": "human", "by": "agent", "ts": 1000.0, "reason": "请登录"}
        s, told = self.asking("ses_aaaaaaaaaaaa", state)
        self.watching = {""}                                         # an OpenCode window is open; its panel shows nothing
        self.at(1000.1)
        self.at(1002.0)
        self.assertEqual(told, [])
        self.watching = {"ses_aaaaaaaaaaaa", ""}                     # it opened with the page in front
        self.at(1002.3)
        self.assertEqual((told, s.shown), ([], 0))
        state["ts"], self.watching = 1100.0, {"ses_bbbbbbbbbbbb", ""}    # it shows another session and stays there
        self.at(1101)
        self.assertEqual(told, [])
        self.at(1103)
        self.assertEqual([t[:2] for t in told], [("Sign in", "请登录")])
        state["ts"], self.watching = 1200.0, set()                   # no OpenCode window at all: at once
        self.at(1200.1)
        self.assertEqual(len(told), 2)

    def test_a_prompt_that_stands_alone_counts_as_an_agent_window_and_a_small_window_of_a_card_does_not(self):
        s = self.screens
        s.session_by_wid = {}
        prompt = a.Win(0x400001, "Passphrase", 300, 0, 180, 120, (0, 0, 0, 0), transient=True)
        s.fake = {prompt.wid: prompt}
        self.assertIn("agent_window", self.at(1000))
        self.assertEqual(s.shown, 1, "nobody shows its session: the view comes up for it")
        s.fake = {0x600001: win(0x600001, "main", w=1200, h=800), 0x600002: win(0x600002, "palette", w=150, h=100)}
        s.known = set()
        self.assertEqual(self.at(1001).count("agent_window"), 1)


class ShieldLayout(unittest.TestCase):
    def test_cover_is_on_the_server_before_the_frame_grows(self):
        from unittest.mock import patch
        page = win(7, "moving", 20, 30, 800, 600)
        s = a.Screens.__new__(a.Screens)
        s.private, s.stage = {}, {"selected": 7}
        seen = []
        s.shield = lambda windows, pairs: seen.append(("cover", s.moving))
        with patch.object(a, "run", lambda *args: seen.append(("move", 7))):
            s.frame(page, 192, 35, 3648, 2125, ({7: page}, {7: 9}))
        self.assertEqual(seen, [("cover", (7, (192, 35, 3648, 2125))), ("move", 7)])

    def test_moving_waits_for_the_x_server_to_map_the_shield(self):
        from unittest.mock import MagicMock, patch
        from types import SimpleNamespace
        page = win(7, "moving", 20, 30, 800, 600)
        s = a.Screens.__new__(a.Screens)
        s.private, s.stage, s.shields, s.held, s.refocus = {}, {"selected": 7}, {}, {}, False
        s.atoms = {"_NET_WM_NAME": 12, "UTF8_STRING": 20}
        s.card_state = lambda bar: {"mode": "agent"}
        frame = MagicMock()
        frame.id = 7
        frame.get_geometry.return_value = SimpleNamespace(x=20, y=30, width=800, height=600)
        s.frame_of = lambda wid: frame
        d, seen = MagicMock(), []
        s.connect = lambda: d
        d.screen().root.get_geometry.return_value = SimpleNamespace(width=3840, height=2160)
        frame.create_window.return_value.map.side_effect = lambda **kw: seen.append("map")
        d.sync.side_effect = lambda: seen.append("acknowledged")
        with patch.object(a, "run", lambda *args: seen.append("move")):
            s.frame(page, 192, 35, 3648, 2125, ({7: page}, {7: 9}))
        self.assertEqual(seen, ["map", "acknowledged", "move"])

    def test_cover_is_frame_relative_and_parks_fully_at_the_signed_x_limit(self):
        from unittest.mock import patch
        s = a.Screens.__new__(a.Screens)
        with patch.object(a.Screens, "screen", (1200, 800)):
            s.moving = (7, (192, 35, 3648, 2125))
            self.assertEqual(s.shield_box(7, (10, 20, 800, 600)), (0, 0, 3648, 2125))
            self.assertEqual(s.shield_box(8, (10, 20, 800, 600)), (0, 0, 1200, 800))
            s.moving = None
            self.assertEqual(s.shield_box(7, (192, 35, 3648, 2125)), (0, 0, 3648, 2125))
            self.assertEqual(s.shield_box(7, (0, 0, 65535, 65535)), (0, 0, 32767, 32767))


if __name__ == "__main__":
    unittest.main()
