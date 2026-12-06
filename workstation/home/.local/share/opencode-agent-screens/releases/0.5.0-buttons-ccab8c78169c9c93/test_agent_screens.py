"""Cards on the agent screen: which bar heads which window, and where cards go (no X server needed)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_screens as a  # noqa: E402

import control_bar  # noqa: E402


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


class Layout(unittest.TestCase):
    def overlaps(self, spots, cards):
        boxes = [(spots[c][0], spots[c][1], w, h) for c, w, h in cards]
        return any(p[0] < q[0] + q[2] and q[0] < p[0] + p[2] and p[1] < q[1] + q[3] and q[1] < p[1] + p[3]
                   for i, p in enumerate(boxes) for q in boxes[i + 1:])

    def test_four_default_sandboxes_fit_the_4k_agent_screen_without_overlap(self):
        cards = [(i, 1600, 1040) for i in range(4)]
        spots, overflow = a.layout(cards, (3840, 2160))
        self.assertEqual(overflow, [])
        self.assertFalse(self.overlaps(spots, cards))
        self.assertEqual(spots, {0: (0, 0), 1: (1608, 0), 2: (0, 1048), 3: (1608, 1048)})

    def test_a_full_height_capkit_session_with_a_40px_bar_fits_exactly(self):
        spots, overflow = a.layout([(1, 3840, 2120 + 40)], (3840, 2160))
        self.assertEqual((spots, overflow), ({1: (0, 0)}, []))

    def test_a_narrow_card_still_uses_room_left_on_a_shelf(self):
        cards = [(1, 2000, 1500), (2, 2000, 1500), (3, 1000, 700)]
        spots, overflow = a.layout(cards, (3840, 2160))
        self.assertEqual(overflow, [2])
        self.assertEqual(spots[3], (2008, 0))

    def test_cards_that_do_not_fit_cascade_with_every_header_visible(self):
        cards = [(1, 3000, 2000), (2, 3000, 2000), (3, 3000, 2000)]
        spots, overflow = a.layout(cards, (3840, 2160))
        self.assertEqual(overflow, [2, 3])
        self.assertEqual(spots[2], (a.CASCADE, a.CASCADE))
        self.assertEqual(spots[3], (2 * a.CASCADE, 2 * a.CASCADE))
        self.assertNotEqual(spots[2][1], spots[3][1])

    def test_a_card_larger_than_the_screen_still_goes_to_the_top_left(self):
        self.assertEqual(a.layout([(1, 5000, 3000)], (3840, 2160)), ({1: (0, 0)}, []))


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


if __name__ == "__main__":
    unittest.main()
