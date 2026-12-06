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


if __name__ == "__main__":
    unittest.main()
