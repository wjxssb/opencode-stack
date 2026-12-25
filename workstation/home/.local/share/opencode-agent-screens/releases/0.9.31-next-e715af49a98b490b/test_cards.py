"""Single windows of the agent screen (cards), without an X server: who holds one, what Chrome's own record says is open,
places, pictures over pictures, what may be opened, what goes with a hand-over, the stage's requests from two writers."""
import contextlib
import math
import json, os, re, struct, sys, tempfile, threading, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agent_screens  # noqa: E402
import card_about  # noqa: E402
import card_input  # noqa: E402
import card_open  # noqa: E402
import card_view  # noqa: E402
import cards  # noqa: E402
import chrome_tabs  # noqa: E402
import screen_feed  # noqa: E402
import screen_settings  # noqa: E402
import stage  # noqa: E402


class UserScopes(unittest.TestCase):
    """Whether hosts get scopes of their own (user_scopes.py; 2026-11-30: a manager still starting after a reboot)."""

    def fake(self, state, systemd_run=True):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, True))
        (folder / "systemctl").write_text(f"#!/bin/sh\necho {state}\n")
        (folder / "systemctl").chmod(0o755)
        if systemd_run:
            (folder / "systemd-run").write_text("#!/bin/sh\nexit 0\n")
            (folder / "systemd-run").chmod(0o755)
        return {"PATH": str(folder)}

    def test_a_manager_running_degraded_or_starting_up_starts_scopes(self):
        import user_scopes
        for state, usable in (("running", True), ("degraded", True), ("starting", True), ("initializing", True),
                              ("offline", False), ("stopping", False), ("", False)):
            env = self.fake(state)
            old = os.environ["PATH"]
            os.environ["PATH"] = env["PATH"]
            try:
                self.assertEqual(user_scopes.usable(env), usable, state)
            finally:
                os.environ["PATH"] = old

    def test_without_systemd_run_no_scopes(self):
        import user_scopes
        env = self.fake("running", systemd_run=False)
        old = os.environ["PATH"]
        os.environ["PATH"] = env["PATH"]
        try:
            self.assertFalse(user_scopes.usable(env))
        finally:
            os.environ["PATH"] = old

    def test_the_opener_asks_again_after_a_no_and_keeps_a_yes(self):
        import user_scopes
        answers = iter([False, True])
        asked = []
        original = user_scopes.usable

        def usable(env=None):
            asked.append(1)
            return next(answers)
        user_scopes.usable = usable
        try:
            opener = card_open.Opener.__new__(card_open.Opener)
            opener.scoped = None
            self.assertFalse(opener.uses_scopes())
            self.assertTrue(opener.uses_scopes())
            self.assertTrue(opener.uses_scopes())
            self.assertEqual(len(asked), 2, "a yes is kept, a no asked again")
        finally:
            user_scopes.usable = original


class Watched(unittest.TestCase):
    """Whether someone looks at a card (card_watch.py)."""

    def test_marked_is_watched_for_a_while_and_then_not(self):
        import card_watch
        with tempfile.TemporaryDirectory() as folder:
            self.assertFalse(card_watch.watched(folder))
            card_watch.mark(folder)
            self.assertTrue(card_watch.watched(folder))
            path = Path(folder) / card_watch.NAME
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            past = time.time() - card_watch.WATCHED_FOR - 1
            os.utime(path, (past, past))
            self.assertFalse(card_watch.watched(folder))
            card_watch.mark(folder)
            self.assertTrue(card_watch.watched(folder))

    def test_marks_are_written_at_most_once_a_second(self):
        import card_watch
        with tempfile.TemporaryDirectory() as folder:
            card_watch.mark(folder)
            path = Path(folder) / card_watch.NAME
            first = path.stat().st_mtime_ns
            card_watch.mark(folder)
            self.assertEqual(path.stat().st_mtime_ns, first)

    def test_a_picture_waits_only_for_a_stale_one_and_for_the_hosts_next(self):
        import card_watch
        with tempfile.TemporaryDirectory() as folder:
            card_watch.stamp_refresh(folder, time.time())
            slept = []
            self.assertTrue(card_watch.await_fresh(folder, time.time(), sleep=slept.append))
            self.assertEqual(slept, [], "a fresh picture is given out at once")
            path = Path(folder) / card_watch.REFRESHED
            old = time.time() - card_watch.STALE - 5
            os.utime(path, (old, old))
            asked = time.time()

            def host_draws(seconds):             # the host stamps its fresh picture during the wait
                slept.append(seconds)
                if len(slept) == 3:
                    card_watch.stamp_refresh(folder, time.time())
            self.assertTrue(card_watch.await_fresh(folder, asked, sleep=host_draws))
            self.assertEqual(len(slept), 3)

    def test_a_capture_begun_before_the_request_is_not_taken_for_fresh(self):
        import card_watch
        with tempfile.TemporaryDirectory() as folder:
            asked = time.time()
            # A capture begun before the request (its stamp written after): never taken for a fresh one; the request
            # waits its whole FIRST_MAX for a capture begun after it.
            card_watch.stamp_refresh(folder, asked - card_watch.STALE - 1)
            started = time.monotonic()
            self.assertFalse(card_watch.await_fresh(folder, asked))
            self.assertGreaterEqual(time.monotonic() - started, card_watch.FIRST_MAX - 0.1)
            card_watch.stamp_refresh(folder, asked + 0.01)                     # one begun after it
            self.assertTrue(card_watch.await_fresh(folder, asked))

    def test_strict_waits_for_a_capture_after_the_request_even_after_a_recent_one(self):
        import card_watch
        with tempfile.TemporaryDirectory() as folder:
            asked = time.time()
            card_watch.stamp_refresh(folder, asked - 1)                  # recent, but begun before the request
            self.assertTrue(card_watch.await_fresh(folder, asked, sleep=lambda s: None))
            drawn = []

            def host(seconds):
                drawn.append(seconds)
                if len(drawn) == 2:
                    card_watch.stamp_refresh(folder, asked + 0.1)
            self.assertTrue(card_watch.await_fresh(folder, asked, sleep=host, strict=True))
            self.assertEqual(len(drawn), 2, "strict waited for the capture begun after the request")

    def test_a_host_that_never_draws_holds_a_picture_back_at_most_first_max(self):
        import card_watch
        with tempfile.TemporaryDirectory() as folder:
            started = time.time()
            self.assertFalse(card_watch.await_fresh(folder, started))
            self.assertLess(time.time() - started, card_watch.FIRST_MAX + 0.5)

    def test_a_folder_that_is_gone_is_neither_watched_nor_an_error(self):
        import card_watch
        card_watch.mark("/nonexistent/card")
        self.assertFalse(card_watch.watched("/nonexistent/card"))


class DesktopLaunch(unittest.TestCase):
    """How a program the user opens is started on the desktop (card_open.desktop_launch / app_scope, 2026-11-29)."""

    def entry(self, folder, name, extra=""):
        path = Path(folder) / name
        path.write_text(f"[Desktop Entry]\nType=Application\nName=X\nExec=/usr/bin/x %U\n{extra}")
        return str(path)

    def test_a_desktop_file_is_opened_by_gio_and_one_the_bus_starts_by_its_own_command(self):
        import shutil as sh
        import tempfile
        import card_open
        if not sh.which("gio"):
            self.skipTest("no gio")
        with tempfile.TemporaryDirectory() as folder:
            plain = self.entry(folder, "plain.desktop")
            self.assertEqual(card_open.desktop_launch(plain, ["/usr/bin/x", "a.txt"], ["a.txt"]), ["gio", "launch", plain, "a.txt"])
            bus = self.entry(folder, "bus.desktop", "DBusActivatable=true\n")
            self.assertEqual(card_open.desktop_launch(bus, ["/usr/bin/x", "a.txt"], ["a.txt"]), ["/usr/bin/x", "a.txt"])
            self.assertEqual(card_open.desktop_launch(self.entry(folder, "bus2.desktop", "DBusActivatable = True \n"), ["/usr/bin/x"], []), ["/usr/bin/x"])
            broken = Path(folder) / "broken.desktop"
            broken.write_bytes(b"\xff\xfe not a desktop file")
            self.assertEqual(card_open.desktop_launch(str(broken), ["/usr/bin/x"], []), ["/usr/bin/x"])
        self.assertEqual(card_open.desktop_launch(None, ["/usr/bin/x", "b"], ["b"]), ["/usr/bin/x", "b"])

    def test_its_scope_is_named_as_the_desktop_names_one_and_the_watch_finds_it(self):
        import subprocess
        import card_open
        for app, argv, ident in (("wechat.desktop", ["/usr/bin/wechat"], "wechat"), (None, ["/opt/my-app/run"], "run"),
                                 ("org.gnome.Nautilus.desktop", ["nautilus"], "org.gnome.Nautilus"), (None, ["/x/my-app"], "my-app")):
            name = card_open.app_scope(app, argv)
            escaped = subprocess.run(["systemd-escape", "--", ident], capture_output=True, text=True).stdout.strip()
            self.assertRegex(name, r"^app-opencode-" + re.escape(escaped) + r"-[0-9]+\.scope$")


class Home(unittest.TestCase):
    """The screen settings (and what lies beside them) in a throwaway place."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(setattr, screen_settings, "PATH", screen_settings.PATH)
        screen_settings.PATH = self.tmp / "screen.json"


class Holder(unittest.TestCase):
    def test_who_holds_a_card_and_since_when(self):
        of = lambda state, info={}: cards.holder_of(state, info, False, 100.0)          # noqa: E731
        self.assertEqual(of({"mode": "agent", "by": "start", "ts": 5.0, "epoch": 0}, {"session": "ses_1"}),
                         {"who": "agent", "state": "agent", "since": 5.0, "by": "start", "epoch": 0, "session": "ses_1"})
        self.assertEqual((of({"mode": "human", "by": "human-panel", "ts": 5.0})["who"],
                          of({"mode": "human", "by": "human-panel", "ts": 5.0})["state"]), ("user", "user"))
        waiting = of({"mode": "human", "by": "agent", "reason": "请扫码登录", "ts": 5.0})
        self.assertEqual((waiting["who"], waiting["state"], waiting["reason"]), ("user", "waiting", "请扫码登录"))
        self.assertEqual(of({"mode": "paused", "by": "x", "ts": 1})["state"], "paused")
        self.assertEqual(of({})["state"], "free")                          # no hand-over there: anyone may act
        self.assertEqual(of(None)["state"], "unknown")                     # unreadable: no one is said to hold it
        self.assertEqual(of({"mode": "agent", "session": "ses_2"}, {"session": "ses_1"})["session"], "ses_2")


class Record(unittest.TestCase):
    """Chrome's own record of its windows (SNSS), as Chrome 158 writes it."""

    def setUp(self):
        self.profile = Path(tempfile.mkdtemp())
        (self.profile / "Sessions").mkdir()
        self.path = self.profile / "Sessions" / "Session_1"
        self.path.write_bytes(b"SNSS" + struct.pack("<i", 3))

    def put(self, command, body):
        with open(self.path, "ab") as f:
            f.write(struct.pack("<H", len(body) + 1) + bytes([command]) + body)

    def page(self, tab, index, url, title):
        raw = url.encode()
        pad = lambda b: b + b"\0" * (-len(b) % 4)                             # noqa: E731
        text = title.encode("utf-16-le")
        body = struct.pack("<ii", tab, index) + struct.pack("<i", len(raw)) + pad(raw) + struct.pack("<i", len(text) // 2) + pad(text)
        self.put(6, struct.pack("<i", len(body)) + body)

    def window(self, window, tab, url, title, size=(1000, 800), place=0):
        self.put(0, struct.pack("<ii", window, tab))
        self.put(2, struct.pack("<ii", tab, place))
        self.page(tab, 0, url, title)
        self.put(7, struct.pack("<ii", tab, 0))
        self.put(14, struct.pack("<iiiiii", window, 0, 0, *size, 1))

    def test_windows_tabs_and_the_page_shown(self):
        pages = chrome_tabs.Pages(self.profile)
        self.window(1, 10, "http://a/", "甲")
        self.window(1, 11, "http://b/", "乙", place=1)
        self.put(8, struct.pack("<ii", 1, 1))
        self.assertEqual([(t["url"], t["shown"]) for t in pages.windows()[0]["tabs"]], [("http://a/", False), ("http://b/", True)])
        self.assertEqual(chrome_tabs.shown_page(pages.windows(), "乙")["url"], "http://b/")
        self.assertIsNone(chrome_tabs.shown_page(pages.windows(), "甲"))      # not the page that window shows
        # It goes on in the same file: another page in the tab, a step back, a tab and a window closed.
        self.page(11, 1, "http://c/", "丙")
        self.put(7, struct.pack("<ii", 11, 1))
        self.assertEqual(chrome_tabs.shown_page(pages.windows(), "丙")["url"], "http://c/")
        self.put(7, struct.pack("<ii", 11, 0))
        self.assertEqual(chrome_tabs.shown_page(pages.windows(), "乙")["url"], "http://b/")
        self.put(16, struct.pack("<i", 11))
        self.assertEqual(len(pages.windows()[0]["tabs"]), 1)
        self.put(17, struct.pack("<i", 1))
        self.assertEqual(pages.windows(), [])

    def test_which_of_two_windows_with_the_same_title_it_is(self):
        pages = chrome_tabs.Pages(self.profile)
        self.window(1, 10, "http://a/one", "Same", (1000, 800))
        self.window(2, 20, "http://a/two", "Same", (640, 480))
        windows = pages.windows()
        self.assertEqual(chrome_tabs.shown_page(windows, "Same", (640, 480))["url"], "http://a/two")
        self.assertIsNone(chrome_tabs.shown_page(windows, "Same", (1, 1)))     # it stays open which one: not guessed
        self.assertEqual(chrome_tabs.shown_page(windows, "Same", (1, 1), asked="http://a/one")["url"], "http://a/one")

    def test_of_two_windows_that_look_the_same_none_is_guessed(self):
        # 2026-11-24, the review: two pages with the same title and size were taken for each other
        pages = chrome_tabs.Pages(self.profile)
        self.window(1, 10, "http://bank/", "Same", (900, 700))
        self.window(2, 20, "http://harmless/", "Same", (900, 700))
        windows, here, other = pages.windows(), (300, 0, 900, 700), [("Same", (300, 0, 900, 700))]
        found = chrome_tabs.shown_page(windows, "Same", (900, 700), "http://harmless/", here, other)
        self.assertEqual((found["url"], found["by"], found["only"]), ("http://harmless/", "title", True))
        self.assertIsNone(chrome_tabs.shown_page(windows, "Same", (900, 700), None, here, other))
        self.assertIsNone(chrome_tabs.shown_page(windows, "Same", (900, 700), "http://elsewhere/", here, other))
        # Chrome has written down one window called so and there are two: it may be the other one's page
        self.put(17, struct.pack("<i", 1))
        self.assertIsNone(chrome_tabs.shown_page(pages.windows(), "Same", (900, 700), "http://bank/", here, other))
        self.assertEqual(chrome_tabs.shown_page(pages.windows(), "Same", (900, 700), "http://harmless/", here, other)["url"],
                         "http://harmless/")
        self.assertEqual(chrome_tabs.shown_page(pages.windows(), "Same", (900, 700), None, here)["url"], "http://harmless/")

    def test_a_record_half_written_or_of_another_kind_gives_what_it_can(self):
        pages = chrome_tabs.Pages(self.profile)
        self.window(1, 10, "http://a/", "甲")
        whole = self.path.read_bytes()
        self.path.write_bytes(whole[:-5])
        self.assertEqual(len(pages.windows()), 1)
        self.path.write_bytes(whole)
        self.assertEqual(pages.windows()[0]["bounds"], (0, 0, 1000, 800))
        self.put(6, b"\xff\xff\xff\x7f" * 3)
        self.assertEqual(len(pages.windows()), 1)
        self.path.write_bytes(b"nonsense")
        self.assertEqual(chrome_tabs.Pages(self.profile).windows(), [])
        self.assertEqual(chrome_tabs.Pages(self.profile / "nowhere").windows(), [])

    def test_a_window_title_without_the_browsers_name(self):
        self.assertEqual(chrome_tabs.page_title("甲 - Google Chrome"), "甲")
        self.assertEqual(chrome_tabs.page_title("甲 - 乙"), "甲 - 乙")

    def test_a_tab_is_called_what_a_person_calls_it(self):
        """Its window is found by the sandbox's id; on the tab of the side panel that id said nothing to anybody (2026-12-23)."""
        self.assertEqual([cards.base_name(t) for t in ("gnome-2048 · sbx_c05eb307", "甲 · 乙 · sbx_0123abcd", "GIMP · poster [1600x900 @1.0x]", "sbx_0123abcd", "notes · sbx_x")],
                         ["gnome-2048", "甲 · 乙", "GIMP · poster", "sbx_0123abcd", "notes · sbx_x"])
        self.assertEqual(cards.program_name("gnome-2048 · sbx_c05eb307", {}), "gnome-2048")


class Places(unittest.TestCase):
    def test_a_window_larger_than_the_stage_moves_only_for_a_point_that_is_not_visible(self):
        shifted = card_input.shifted                             # a window 1900 long, a room from 24 to 1080
        self.assertEqual(shifted(24, 500, 1900, 24, 1080), 24)
        self.assertEqual(shifted(24, 10, 1900, 24, 1080), 24)                     # at its own top edge
        self.assertEqual(shifted(24, 1500, 1900, 24, 1080), 1080 - 1900)          # near its end: its end is shown
        self.assertEqual(shifted(1080 - 1900, 1500, 1900, 24, 1080), 1080 - 1900)
        self.assertEqual(shifted(1080 - 1900, 100, 1900, 24, 1080), 24)
        long = shifted(24, 2500, 5000, 24, 1080)                                   # in the middle of a very long one
        self.assertTrue(24 + 40 <= long + 2500 < 1080 - 40)
        self.assertEqual(shifted(400, 10, 300, 24, 1080), 400)                     # it fits: it never moves

    def test_where_the_tiler_puts_a_window_the_user_opened(self):
        fill = agent_screens.fill
        self.assertEqual(fill(0, 900, 288, 1632), 288 + 1632 - 900)        # shorter: at the far end, where menus turn
        self.assertEqual(fill(-300, 2500, 288, 1632), -300)                 # longer: where it is...
        self.assertEqual(fill(400, 2500, 288, 1632), 288)                   # ...as long as nothing of the room is empty
        self.assertEqual(fill(-5000, 2500, 288, 1632), 288 + 1632 - 2500)

    def test_a_panel_window_is_known_by_its_tag_its_startup_id_or_its_title(self):
        win = lambda **k: agent_screens.Win(1, k.pop("title", "x"), 0, 0, 500, 500, (0, 0, 0, 0), **k)    # noqa: E731
        self.assertEqual(agent_screens.panel_of(win(card="panel-0123abcd")), "panel-0123abcd")
        self.assertEqual(agent_screens.panel_of(win(startup="opencode-panel-0123abcd_TIME5")), "panel-0123abcd")
        self.assertEqual(agent_screens.panel_of(win(title="GIMP · panel-0123abcd")), "panel-0123abcd")
        self.assertIsNone(agent_screens.panel_of(win(card="lease-0123abcd", title="panel talk")))
        self.assertIsNone(agent_screens.panel_of(win(card="panel-0123abcd", title="控制 · GIMP")))         # its bar

    def test_our_own_windows_are_known_by_what_they_are_and_a_dialog_by_the_window_it_belongs_to(self):
        # 2026-11-24, the review: a page titled "控制 · …" counted as a control bar; the user's file dialogs were journaled
        win = lambda wid, title, **k: agent_screens.Win(wid, title, 0, 0, 500, 500, (0, 0, 0, 0), **k)       # noqa: E731
        page = win(1, "控制 · 我的银行", kind="Google-chrome", card="panel-0123abcd")
        bar = win(2, "控制 · 我的银行", kind="OpenCodeControlBar", card="panel-0123abcd")
        self.assertEqual([agent_screens.ours(w) for w in (page, bar, win(3, "控制 · x"), win(4, "控制 · x", kind="Control_bar.py"))],
                         [False, True, True, True])
        self.assertEqual(agent_screens.panel_of(page), "panel-0123abcd")
        self.assertEqual(agent_screens.pair({1: page, 2: bar}), {1: 2})
        for title in (agent_screens.PANEL_TITLE, agent_screens.CURTAIN_TITLE):
            self.assertFalse(agent_screens.ours(win(5, title, kind="Google-chrome")))
        self.assertTrue(agent_screens.ours(win(5, agent_screens.CURTAIN_TITLE, kind="OpenCodeCurtain")))
        self.assertTrue(agent_screens.ours(win(5, agent_screens.PANEL_TITLE, kind="OpenCodeSidePanel")))
        # a page may call itself as a program's own screen is called: that makes it nobody's
        self.assertIsNone(agent_screens.panel_of(win(6, "x · panel-0123abcd", kind="Google-chrome")))
        self.assertEqual(agent_screens.panel_of(win(6, "x · panel-0123abcd", kind="Xephyr")), "panel-0123abcd")
        # a bar that is called after a window is not that of a window of the user's that is called the same
        named = win(7, "控制 · GIMP", kind="OpenCodeControlBar")
        self.assertEqual(agent_screens.pair({7: named, 8: win(8, "GIMP", startup="opencode-panel-0123abcd_T1"), 9: win(9, "GIMP")}), {9: 7})
        # a dialog, and a dialog's dialog, belong to the card of the window they are transient for
        windows = {1: page, 10: win(10, "打开文件", leader=1), 11: win(11, "新建文件夹", leader=10), 12: win(12, "打开文件", leader=99)}
        self.assertEqual([agent_screens.panel_of(windows[n], windows) for n in (10, 11, 12)], ["panel-0123abcd", "panel-0123abcd", None])
        self.assertIsNone(agent_screens.panel_of(windows[10]))

    def test_keys_by_name(self):
        self.assertEqual(card_input.keysym("Return"), 0xFF0D)
        self.assertEqual(card_input.keysym("enter"), 0xFF0D)
        self.assertEqual(card_input.keysym("a"), ord("a"))
        self.assertEqual(card_input.keysym("你"), 0x01000000 + ord("你"))
        self.assertEqual(card_input.keysym("f5"), card_input.keysym("F5"))
        self.assertIsNone(card_input.keysym("no-such-key"))
        self.assertEqual(card_input.char_keysym("\n"), 0xFF0D)
        self.assertIsNone(card_input.char_keysym("\x01"))


class Pictures(unittest.TestCase):
    def test_a_menu_with_a_shadow_lets_the_window_under_it_through(self):
        from PIL import Image
        base = Image.new("RGB", (40, 30), (200, 100, 50))
        menu = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
        menu.paste((10, 20, 30, 255), (2, 2, 8, 8))
        menu.paste((0, 0, 0, 128), (0, 0, 1, 10))                              # premultiplied: half black
        card_view.over(base, menu, (5, 5))
        self.assertEqual(base.getpixel((8, 8)), (10, 20, 30))
        self.assertEqual(base.getpixel((6, 6)), (200, 100, 50))
        self.assertTrue(abs(base.getpixel((5, 8))[0] - 100) <= 2)
        card_view.over(base, Image.new("RGBA", (10, 10), (1, 2, 3, 0)), (20, 10))        # draws no alpha: opaque
        self.assertEqual(base.getpixel((25, 15)), (1, 2, 3))
        card_view.over(base, menu, (35, 25))                                    # over the edge: cut off

    def test_what_counts_as_something_else_at_a_place(self):
        from PIL import Image, ImageDraw, ImageFont
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 15)

        def page(label="Button 13", fill="#efefef", caret=False, ring=False):
            image = Image.new("RGB", (400, 300), "white")
            draw = ImageDraw.Draw(image)
            if label is not None:
                draw.rectangle((80, 90, 230, 150), fill=fill, outline="#767676")
                draw.text((112, 111), label, fill="black", font=font)
            if caret:
                draw.line((150, 108, 150, 130), fill="black")
            if ring:
                draw.rectangle((77, 87, 233, 153), outline="#1a73e8", width=3)
            return card_view.patch(image, 155, 120)
        self.assertFalse(card_view.differs(page(), page()))
        self.assertFalse(card_view.differs(page(), page(fill="#d0d0d0")))             # the pointer rests on it
        self.assertFalse(card_view.differs(page(), page(caret=True)))
        self.assertFalse(card_view.differs(page(), page(ring=True)))
        self.assertTrue(card_view.differs(page(), page(label=None)))                    # it is gone
        self.assertTrue(card_view.differs(page(), page("Delete it")))                   # another one is there
        blank = lambda colour: card_view.patch(Image.new("RGB", (90, 90), colour), 45, 45)        # noqa: E731
        self.assertFalse(card_view.differs(blank("#ffffff"), blank("#fafafa")))
        self.assertTrue(card_view.differs(blank("#ffffff"), blank("#3366cc")))
        self.assertTrue(card_view.differs(page(), None))
        self.assertEqual(card_view.patch(Image.new("RGB", (400, 300)), 2, 2).size, (30, 30))

    def test_a_still_is_found_by_its_id_only_for_its_card_and_old_ones_go(self):
        from PIL import Image
        stills = card_view.Stills()
        card = cards.Card(id="a", wid=5, box=(0, 0, 10, 10))
        kept = [stills.keep(card, Image.new("RGB", (4, 3), (n % 256, n // 256, 7))) for n in range(card_view.STILLS + 2)]
        for n in (2, 100, card_view.STILLS + 1):                  # packed or not, every pixel is as it was
            self.assertEqual(stills.find(kept[n].id, "a").image.getpixel((0, 0)), (n % 256, n // 256, 7))
        self.assertEqual([s.pixels is not None for s in kept[-5:]], [False, False, True, True, True])
        self.addCleanup(setattr, card_view, "STILL_BYTES", card_view.STILL_BYTES)
        card_view.STILL_BYTES = 200_000                           # too much in all: the oldest go
        noise = [stills.keep(card, Image.frombytes("RGB", (100, 100), os.urandom(30000))) for _ in range(12)]
        self.assertLess(sum(len(s.png or b"") for s in stills.kept.values()), 200_000)
        self.assertEqual(stills.find(noise[-1].id).size, (100, 100))
        kept = noise
        for ident, owner in ((kept[0].id, "a"), (kept[-1].id, "b"), ("still-no", "a")):
            with self.assertRaises(cards.Refused) as refused:
                stills.find(ident, owner)
            self.assertEqual(refused.exception.code, "NO_STILL")

    def test_what_is_on_a_frozen_page_counts_as_kept_and_only_the_latest_are_held_unpacked(self):
        # 2026-11-24, the review: 4.2 MB of elements with every frozen page, counted nowhere: about a gigabyte for 240
        from PIL import Image
        stills = card_view.Stills()
        card = cards.Card(id="a", wid=5, box=(0, 0, 10, 10))
        self.addCleanup(setattr, card_view, "STILL_BYTES", card_view.STILL_BYTES)
        card_view.STILL_BYTES = 2_000_000
        page = lambda n: {"accessible": True, "words": [], "elements": [{"name": os.urandom(60).hex(), "n": n}        # noqa: E731
                                                                         for _ in range(3000)]}
        kept = [stills.keep(card, Image.new("RGB", (4, 3)), None, page(n)) for n in range(12)]
        there = list(stills.kept.values())
        self.assertLess(len(there), 12)
        self.assertLessEqual(sum(s.bytes for s in there), 2_000_000)
        self.assertLessEqual(sum(1 for s in there if s.told is not None), card_view.UNPACKED)
        self.assertEqual([s.page["elements"][0]["n"] for s in there], list(range(12 - len(there), 12)))    # packed, and as it was
        late = stills.keep(card, Image.new("RGB", (4, 3)))
        self.assertIsNone(late.page)
        stills.describe(late, page(99))                   # told later (a mark on a still that was taken without its page)
        self.assertEqual(stills.find(late.id).page["elements"][0]["n"], 99)
        self.assertLessEqual(sum(s.bytes for s in stills.kept.values()), 2_000_000)
        # pictures of large windows: only as many unpacked as fit
        self.addCleanup(setattr, card_view, "UNPACKED_BYTES", card_view.UNPACKED_BYTES)
        card_view.UNPACKED_BYTES = 3 * 1000 * 1000 * 2
        large = [stills.keep(card, Image.new("RGB", (1000, 1000))) for _ in range(3)]
        self.assertEqual([s.pixels is not None for s in large], [False, True, True])

    def test_a_window_larger_than_any_picture_is_refused_and_not_read(self):
        # 2026-11-24, the review: the live picture of a window of 10000 x 10000 cost 869 MB, a still 1.3 GB
        from types import SimpleNamespace
        from Xlib import X
        asked = []

        class Window:
            def get_attributes(self):
                return SimpleNamespace(map_state=X.IsViewable)

            def get_geometry(self):
                return SimpleNamespace(width=10000, height=10000)

            def get_image(self, *box):
                asked.append(box)
                raise AssertionError("read")
        watch = card_view.Watch.__new__(card_view.Watch)
        watch.view = SimpleNamespace(d=SimpleNamespace(damage_subtract=lambda damage: None))
        watch.window, watch.damage, watch.image, watch.dirty, watch.alpha = Window(), None, None, None, False
        with self.assertRaises(cards.Refused) as refused:
            watch.picture()
        self.assertEqual((refused.exception.code, refused.exception.facts["size"], asked), ("TOO_LARGE", [10000, 10000], []))

    def test_pictures_that_differ_by_a_caret_are_the_same(self):
        from PIL import Image
        a = Image.new("RGB", (400, 300), (255, 255, 255))
        caret, other = a.copy(), a.copy()
        caret.paste((0, 0, 0), (100, 100, 101, 118))
        other.paste((0, 0, 0), (0, 0, 400, 40))
        self.assertEqual([card_view.alike(a, b) for b in (a.copy(), caret, other, a.crop((0, 0, 399, 300)))], [True, True, False, False])

    def test_lossless_is_every_pixel(self):
        import io
        from PIL import Image
        image = Image.frombytes("RGB", (64, 48), os.urandom(64 * 48 * 3))
        self.assertEqual(Image.open(io.BytesIO(card_view.lossless(image))).convert("RGB").tobytes(), image.tobytes())
        self.assertEqual(card_view.lossless(image, "raw"), image.tobytes())


class Opening(Home):
    def test_addresses(self):
        for given, opened in (("example.com", "https://example.com"), ("localhost:3000/x", "http://localhost:3000/x"),
                              ("http://a.b/c?d=e", "http://a.b/c?d=e"), ("file:///tmp/a.html", "file:///tmp/a.html"),
                              ("about:blank", "about:blank"), ("127.0.0.1:80", "http://127.0.0.1:80")):
            self.assertEqual(card_open.clean_url(given), opened)
        for bad in ("javascript:alert(1)", "data:text/html,x", "chrome://settings", "", "http://", "x" * 9000, "a\nb"):
            with self.assertRaises(cards.Refused, msg=bad) as refused:
                card_open.clean_url(bad)
            self.assertEqual(refused.exception.code, "BAD_URL")
        with self.assertRaises(cards.Refused):
            card_open.clean_url("file:///etc/passwd", ("http", "https"))       # an agent's: never a file

    def test_the_browser_is_the_one_opencode_is_set_to_use(self):
        config = self.tmp / "config"
        config.mkdir()
        (config / "opencode.jsonc").write_text('''{ // a comment "with words"
          "mcp": { "servers": { "other": {"command": ["x"]},
            "web": { "command": ["lazy", "--", "/usr/bin/python3", "-I", "/r/opencode-browser-agent/releases/1/server.py"],
                     "environment": {"BROWSER_AGENT_PROFILE_DIR": "Default", "DISPLAY": ":418", "URL": "http://x//y",}, /* trailing */ },
          } } }''')
        self.addCleanup(os.environ.pop, "OPENCODE_CONFIG_DIR", None)
        os.environ["OPENCODE_CONFIG_DIR"] = str(config)
        os.environ.pop("OPENCODE_AGENT_WEB", None)
        found = card_open.browser_settings()
        self.assertEqual(found["server"], "/r/opencode-browser-agent/releases/1/server.py")
        self.assertEqual(found["environment"]["URL"], "http://x//y")
        (config / "opencode.jsonc").write_text('{"mcp": {"web": {"command": ["something", "else"]}}}')
        with self.assertRaises(cards.Refused) as refused:
            card_open.browser_settings()
        self.assertEqual(refused.exception.code, "NO_BROWSER")

    def test_a_program_by_its_desktop_id(self):
        apps = self.tmp / "share" / "applications"
        apps.mkdir(parents=True)
        self.addCleanup(lambda was=os.environ.get("XDG_DATA_HOME"): os.environ.__setitem__("XDG_DATA_HOME", was) if was
                        else os.environ.pop("XDG_DATA_HOME", None))
        os.environ["XDG_DATA_HOME"] = str(self.tmp / "share")
        write = lambda name, **k: (apps / name).write_text("[Desktop Entry]\n" + "\n".join(f"{a}={b}" for a, b in k.items()))   # noqa: E731
        write("good.desktop", Type="Application", Name="Good", Exec='prog --new "a b" %U %i')
        write("hidden.desktop", Type="Application", Name="H", Exec="x", Hidden="true")
        write("term.desktop", Type="Application", Name="T", Exec="htop", Terminal="true")
        entry = card_open.desktop_entry("good")
        self.assertEqual((entry["id"], entry["name"]), ("good.desktop", "Good"))
        self.assertEqual(card_open.command_of(entry["exec"], ["/tmp/x y"]), ["prog", "--new", "a b", "/tmp/x y"])
        self.assertEqual(card_open.command_of("prog -f %f --p=100%%", ["/a", "/b"]), ["prog", "-f", "/a", "--p=100%"])
        self.assertEqual(card_open.command_of("prog", ["/a"]), ["prog", "/a"])
        for name, code in (("hidden.desktop", "NO_APP"), ("term.desktop", "TERMINAL_APP"), ("nope.desktop", "NO_APP"),
                           ("../etc/passwd", "NO_APP")):
            with self.assertRaises(cards.Refused) as refused:
                card_open.desktop_entry(name)
            self.assertEqual(refused.exception.code, code)

        # By what it is called: an agent knows the command, a person the name (2026-12-22: "quadrapassel" was "no such program").
        write("org.gnome.Quadra.desktop", Type="Application", Name="Falling blocks", Exec="env LC_ALL=C /usr/games/quadrapass %U", **{"Name[zh_CN]": "方块"})
        write("suite-writer.desktop", Type="Application", Name="Writer", Exec="suite --writer")
        write("suite-start.desktop", Type="Application", Name="Suite", Exec="suite %U")
        write("suite-filter.desktop", Type="Application", Name="Filter", Exec="suite %U", NoDisplay="true")
        for name, found in (("quadra", "org.gnome.Quadra"), ("quadrapass", "org.gnome.Quadra"), ("falling Blocks", "org.gnome.Quadra"), ("方块", "org.gnome.Quadra"),
                            ("suite", "suite-start"), ("writer", "suite-writer")):
            self.assertEqual(card_open.desktop_entry(name)["id"], found + ".desktop", name)
        write("other.desktop", Type="Application", Name="Writer", Exec="other")
        with self.assertRaises(cards.Refused) as refused:
            card_open.desktop_entry("writer")
        self.assertEqual((refused.exception.code, refused.exception.facts["several"]), ("SEVERAL_APPS", ["other.desktop", "suite-writer.desktop"]))

        # By what the menu calls it: Ubuntu takes the names of its programs out of their entries and into its language packs (2026-12-24: "时钟" was "no such program").
        packs = self.tmp / "packs" / "zh_CN" / "LC_MESSAGES"
        packs.mkdir(parents=True)
        said = [(b"", "Content-Type: text/plain; charset=UTF-8\n".encode()), (b"Clocks", "时钟".encode())]
        texts, places = b"", []
        for column in (0, 1):
            for row in said:
                places.append(struct.pack("<II", len(row[column]), 28 + 32 + len(texts)))
                texts += row[column] + b"\0"
        (packs / "clocks.mo").write_bytes(struct.pack("<7I", 0x950412de, 0, 2, 28, 44, 0, 0) + b"".join(places) + texts)
        write("org.gnome.clocks.desktop", Type="Application", Name="Clocks", Exec="gnome-clocks", **{"X-Ubuntu-Gettext-Domain": "clocks"})
        with patch.dict(os.environ, LC_ALL="zh_CN.UTF-8"), patch.object(card_open, "CATALOGUES", (str(self.tmp / "none"), str(self.tmp / "packs"))):
            for name in ("时钟", "clocks", "Clocks", "gnome-clocks", "org.gnome.clocks"):
                self.assertEqual([card_open.desktop_entry(name)[k] for k in ("id", "name")], ["org.gnome.clocks.desktop", "时钟"], name)
            self.assertEqual(card_open.desktop_entry("quadra")["name"], "方块")
            write("broken.desktop", Type="Application", Name="Broken", Exec="broken", **{"X-Ubuntu-Gettext-Domain": "broken"})
            (packs / "broken.mo").write_bytes(b"\xde\x12\x04\x95nothing")
            self.assertEqual(card_open.desktop_entry("broken")["name"], "Broken")

    def test_a_program_that_runs_is_seen_by_its_file_its_name_or_its_own_directory(self):
        import shutil, subprocess
        own = self.tmp / "opt" / "thing"
        own.mkdir(parents=True)
        shutil.copy("/usr/bin/sleep", own / "thing-bin")
        (own / "thing").write_text("#!/bin/sh\n")
        (own / "thing").chmod(0o755)
        self.assertEqual(card_open.running([str(own / "thing")]), [])
        proc = subprocess.Popen([str(own / "thing-bin"), "30"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        time.sleep(0.2)
        self.assertEqual(card_open.running([str(own / "thing")]), [proc.pid])          # another file of its directory
        self.assertEqual(card_open.running(["nothing-of-the-sort"], ["thing-bin"]), [proc.pid])
        self.assertEqual(card_open.running(["nothing-of-the-sort"]), [])

    def test_a_program_that_is_a_script_is_seen_by_its_script_and_an_interpreter_alone_is_not_a_program(self):
        import subprocess
        script = self.tmp / "tool"
        script.write_text("#!/usr/bin/python3\nimport time\ntime.sleep(30)\n")
        script.chmod(0o755)
        other = self.tmp / "other.py"
        other.write_text("import time\ntime.sleep(30)\n")
        self.assertEqual(card_open.running([str(script)]), [])
        self.assertEqual(card_open.running(["python3", str(other)]), [])
        proc = subprocess.Popen([str(script)])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        time.sleep(0.3)
        self.assertEqual(card_open.running([str(script)]), [proc.pid])
        self.assertEqual(card_open.running(["/usr/bin/env", "A=b", "python3", "-u", str(script)]), [proc.pid])
        self.assertEqual(card_open.running(["python3", str(other)]), [])
        self.assertEqual(card_open.running(["python3", "-m", "http.server"]), [])
        self.assertEqual(card_open.program_of(["env", "-u", "A=1", "B=2", "gedit", "x"]), ["gedit", "x"])

    def test_a_program_of_one_copy_per_profile_gets_a_profile_of_the_cards_own(self):
        # 2026-11-28: with Chrome open (the user's, or the agent's) the side panel refused Chrome: 「已经开着了，同一个程序不能
        # 同时开两份」. Such a program now gets a profile of the card's own, the same each time, so the two copies never meet.
        def program(name, *beside):
            folder = self.tmp / "opt" / name
            folder.mkdir(parents=True)
            (folder / name).write_text("#!/bin/sh\n")
            (folder / name).chmod(0o755)
            for item in beside:
                (folder / item).write_text("")
            return str(folder / name)
        profiles = screen_settings.PATH.with_name("profiles")
        chrome = program("chrome", "chrome_100_percent.pak", "icudtl.dat")
        argv, profile = card_open.own_profile([chrome, "/tmp/a.html"], "google-chrome.desktop")
        self.assertEqual(profile, profiles / "google-chrome.desktop")
        self.assertEqual(argv, [chrome, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "/tmp/a.html"])
        self.assertTrue(profile.is_dir() and (profile.stat().st_mode & 0o777) == 0o700)
        # Picked, it is held while its copy starts: an open at the same time gets the next one.
        self.assertEqual(card_open.own_profile([chrome], "google-chrome.desktop")[1], profiles / "google-chrome.desktop-2")
        card_open.release_profile(profiles / "google-chrome.desktop-2")
        card_open.release_profile(profile)                                  # both opens ended
        self.assertEqual(card_open.own_profile([chrome], "google-chrome.desktop")[1], profile)          # kept between opens
        card_open.release_profile(profile)
        # While a running copy holds it, the next card gets the next profile.
        import subprocess
        holder = subprocess.Popen(["sh", "-c", "sleep 30", "chrome", f"--user-data-dir={profile}"])      # names it on its command line
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        time.sleep(0.2)
        self.assertEqual(card_open.own_profile([chrome], "google-chrome.desktop")[1], profiles / "google-chrome.desktop-2")
        electron = program("code", "icudtl.dat", "resources.pak")
        self.assertTrue(card_open.own_profile(["env", "A=1", electron, "x"], "code")[0][3].startswith("--user-data-dir="))
        firefox = program("firefox", "omni.ja")
        argv, profile = card_open.own_profile([firefox], "firefox")
        self.assertEqual(argv, [firefox, "--no-remote", "--profile", str(profiles / "firefox")])
        office = program("soffice", "soffice.bin")
        self.assertEqual(card_open.own_profile([office, "--writer"], "libreoffice-writer.desktop")[0],
                         [office, f"-env:UserInstallation={(profiles / 'libreoffice-writer.desktop').as_uri()}", "--writer"])
        # A launcher in a bin folder of its own (/usr/share/code/bin/code) and one that execs the program elsewhere.
        code_home = self.tmp / "share" / "code"
        (code_home / "bin").mkdir(parents=True)
        (code_home / "chrome_100_percent.pak").write_text("")
        (code_home / "bin" / "code").write_text("#!/bin/sh\nexec electron-thing \"$@\"\n")
        (code_home / "bin" / "code").chmod(0o755)
        self.assertIsNotNone(card_open.own_profile([str(code_home / "bin" / "code")], "code.desktop")[1])
        elsewhere = program("browser-real", "icudtl.dat")
        wrapper = self.tmp / "wrap" / "browser"
        wrapper.parent.mkdir()
        wrapper.write_text(f"#!/bin/sh\nexport A=1\nexec -a browser {elsewhere} --flag \"$@\"\n")
        wrapper.chmod(0o755)
        self.assertIsNotNone(card_open.own_profile([str(wrapper), "x"], "browser")[1])
        # Two opens at the same moment: two profiles, never one; a failed open gives its pick back.
        import threading
        picks, barrier = [], threading.Barrier(4)
        def pick():
            barrier.wait()
            picks.append(card_open.own_profile([chrome], "racing")[1])
        threads = [threading.Thread(target=pick) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(set(picks)), 4)
        for p in picks:
            card_open.release_profile(p)
        self.assertEqual(card_open.own_profile([chrome], "racing")[1], profiles / "racing")
        # A profile the command names already is replaced, not left after ours (the program takes the last one).
        argv, profile = card_open.own_profile([chrome, "--user-data-dir=/home/x/.config/chrome", "--foo", "u"], "switched")
        self.assertEqual(argv, [chrome, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "--foo", "u"])
        card_open.release_profile(profile)
        argv, profile = card_open.own_profile(["env", "A=1", firefox, "-P", "default", "--no-remote", "--profile=/p", "page"], "fx")
        self.assertEqual(argv, ["env", "A=1", firefox, "--no-remote", "--profile", str(profile), "page"])
        card_open.release_profile(profile)
        argv, profile = card_open.own_profile([office, "-env:UserInstallation=file:///home/x/lo", "--calc"], "lo")
        self.assertEqual(argv, [office, f"-env:UserInstallation={profile.as_uri()}", "--calc"])
        card_open.release_profile(profile)
        # Only that family's switches go: LibreOffice's -p prints the files after it, it picks no profile.
        argv, profile = card_open.own_profile([office, "-p", "/tmp/report.odt"], "lo-print")
        self.assertEqual(argv, [office, f"-env:UserInstallation={profile.as_uri()}", "-p", "/tmp/report.odt"])
        card_open.release_profile(profile)
        argv, profile = card_open.own_profile([chrome, "-P", "x", "--profile-directory=Default"], "chrome-p")
        self.assertEqual(argv, [chrome, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "-P", "x", "--profile-directory=Default"])
        # A running copy given its profile as a percent-encoded URI (a path with a space) holds it too.
        spaced = screen_settings.PATH.with_name("profiles") / "with space"
        holder2 = subprocess.Popen(["sh", "-c", "sleep 30", "soffice", f"-env:UserInstallation={spaced.as_uri()}"])
        self.addCleanup(holder2.wait)
        self.addCleanup(holder2.kill)
        time.sleep(0.2)
        self.assertIn(str(spaced), card_open.profiles_in_use())
        # Anything else runs as asked: its own message bus keeps it apart.
        plain = program("gedit")
        self.assertEqual(card_open.own_profile([plain, "f"], "gedit"), ([plain, "f"], None))
        self.assertEqual(card_open.own_profile(["sleep", "1"], "sleep"), (["sleep", "1"], None))

    def test_sizes(self):
        self.assertEqual(card_open.clamp_size(100, 9000), (320, 4096))
        self.assertEqual(agent_screens.size_of(card_open.view_size((800, 600))), (800, 600))


class Lending(unittest.TestCase):
    """Characters without a key get one that nothing else is meant by."""

    def hands(self, **left):
        """A keyboard as evdev has it, with the characters an earlier feed `left` on some keys (code_181="满")."""
        low, high = 8, 255
        rows = [[0x1008FF00 + code, 0] if code >= 120 else [0, 0] if code < 24 else [0x61 + code % 26, 0x41 + code % 26]
                for code in range(low, high + 1)]
        for name, char in left.items():
            rows[int(name[5:]) - low] = [0x01000000 + ord(char)] * 2

        class Display:
            display = SimpleNamespace(info=SimpleNamespace(min_keycode=low, max_keycode=high))
            get_keyboard_mapping = staticmethod(lambda code, count: [list(row) for row in rows[code - low:code - low + count]])
            get_modifier_mapping = staticmethod(lambda: [[50, 62], [66], [37, 105], [64, 204], [77], [203], [133, 206], [92]])
            pending_events = staticmethod(lambda: 0)
            sync = staticmethod(lambda: None)

            @staticmethod
            def change_keyboard_mapping(code, symbols):
                rows[code - low:code - low + len(symbols)] = [list(row) for row in symbols]

        hands = card_input.Hands(":test", "", own=False)
        hands.d, hands.stale, hands.symbols, hands.lent, hands.pool, hands.turn = Display(), True, {}, {}, [], 0
        return hands

    def test_no_character_goes_on_a_key_that_browsers_take_by_its_place(self):
        # "Reload" emptied the form that was being filled in; "Home" left the page (2026-12-23).
        hands, used = self.hands(), set()
        with patch.object(card_input.time, "sleep"):
            for start in range(0x4E00, 0x4E00 + 400, hands.room()):
                batch = range(0x01000000 + start, 0x01000000 + start + hands.room())
                hands.lend(batch)
                used |= {hands.symbols[symbol][0] for symbol in batch}
        self.assertFalse(used & card_input.PLACES)
        self.assertFalse(used & card_input.HOLES)
        self.assertGreater(len(used), 50)

    def test_a_character_an_earlier_feed_left_on_such_a_key_gets_another(self):
        hands = self.hands(code_181="满", code_190="小")
        with patch.object(card_input.time, "sleep"):
            code, shifted = hands.code(0x01000000 + ord("满"))
        self.assertNotIn(code, card_input.PLACES)
        self.assertFalse(shifted)
        self.assertEqual(hands.code(0x01000000 + ord("小")), (190, False))

    def test_the_function_keys_themselves_stay_where_they_are(self):
        self.assertEqual(self.hands().code(0x1008FF00 + 181), (181, False))


class Letting(unittest.TestCase):
    """What a client holds down does not stay down for ever."""

    class Hands:
        def __init__(self):
            self.lock, self.holder, self.up, self.d, self.presser = threading.RLock(), None, [], self, {}

        def sync(self):
            pass

        def button(self, number, down):
            self.up.append(("button", number, down))

        def key(self, code, down):
            self.up.append(("key", code, down))

    def test_keys_come_up_after_a_while_and_buttons_once_their_owner_fell_silent(self):
        held, hands, now = card_input.Held(), self.Hands(), time.monotonic()
        held.buttons[hands], held.keys[hands], hands.holder = {1}, {97: (38, now), 98: (56, now - 4)}, held
        held.tire()
        self.assertEqual((hands.up, held.keys[hands]), ([("key", 56, False)], {97: (38, now)}))
        held.heard = now - card_input.HELD_BUTTON - 1
        held.tire()
        self.assertEqual((hands.up[1:], held.buttons[hands], hands.holder), ([("button", 1, False)], set(), held))
        held.let_go(symbol=97)
        self.assertEqual((hands.up[2:], hands.holder), ([("key", 38, False)], None))


class Chords(unittest.TestCase):
    def test_a_modifier_comes_up_although_its_screen_fell_silent_with_it_down(self):
        # Ctrl stayed down there, and made a shortcut of all that was typed after it.
        hands, sent = card_input.Hands(":test", "", nested=True, own=False), []

        def sync():
            if sent[-1:] == [(3, 38)]:                    # the key of the chord is up; the answer to that never comes
                raise card_input.nested.Silent
        hands.d = SimpleNamespace(sync=sync, close=lambda: None)
        with patch("Xlib.ext.xtest.fake_input", lambda d, what, code: sent.append((what, code))), patch.object(card_input, "down_now", lambda d: set()):
            with self.assertRaises(card_input.nested.Silent), hands.chord([37]):
                hands.key(38, True)
                hands.key(38, False)
            self.assertEqual((sent, hands.owed, hands.d), ([(2, 37), (2, 38), (3, 38)], {("key", 37)}, None))


class Menus(unittest.TestCase):
    """Whose a menu is that says nothing about it (2026-11-24, the review: an agent's menu went to the user's page, and a
    pointer that only moved over a page counted as acting in it)."""

    def setUp(self):
        self.deck = cards.Deck(":0", "")                 # (never started: nothing is asked of any screen)
        self.deck.mask = 0x1FFFFF
        self.user = cards.Card(id="panel-00000001", wid=0x200001, box=(300, 0, 900, 700), on_stage=True, control={"mode": "human"},
                               acting=False)
        self.agent = cards.Card(id="panel-00000002", wid=0x200002, box=(300, 0, 900, 700), on_stage=False,
                                control={"mode": "agent"}, acting=False)
        self.deck.cards = {c.id: c for c in (self.user, self.agent)}
        self.client, self.now = 0x200000, time.monotonic()

    def owner(self, box, after=0.1):
        return self.deck.popup_owner(self.client, box, time.monotonic() + after)

    def test_a_pointer_that_only_moves_over_a_window_owns_no_menu_and_adopts_no_window(self):
        self.deck.acted(self.user, "user", moved=True)
        self.assertEqual((self.deck.hands, self.deck.inputs, self.owner((400, 100, 200, 300))), ({}, {}, None))
        # the agent presses in its page, the user's pointer moves over theirs: the menu is the agent's page's
        self.deck.touch(self.agent, "agent", (500, 300))
        self.deck.acted(self.user, "user", moved=True)
        self.assertEqual(self.owner((500, 300, 200, 300)), self.agent.wid)
        self.assertNotIn(self.user.id, self.deck.inputs)

    def test_what_is_selected_is_whose_hand_was_in_the_window_last(self):
        """2026-12-24: the agent double-clicked a cell, and was told that the user had selected "92" there."""
        from types import SimpleNamespace as N
        from Xlib import X
        self.deck.d, self.deck.atoms, self.deck.active = object(), {"_NET_ACTIVE_WINDOW": -1}, self.user.wid
        told = N(type=99, selection=1, owner=N(id=self.user.wid + 5))
        by = []
        for who in ("agent", "user", "agent"):
            self.deck.acted(self.user, who)
            self.deck.handle(told, X, {})
            by.append((self.deck.selected["card"], self.deck.selected["by"]))
        self.assertEqual(by, [(self.user.id, "agent"), (self.user.id, "user"), (self.user.id, "agent")])

    def test_a_small_window_belongs_to_the_page_whoever_acted_in_it(self):
        """2026-12-24: the agent pressed "print preview" in the user's page, and the window that came was nobody's: no tab, not a word of it."""
        from types import SimpleNamespace as N
        from unittest.mock import patch
        page = cards.Card(id="panel-00000003", wid=0x200003, owner="user", kind="web", pid=9, session="ses_a", dir="/x")
        small = lambda: cards.Card(id="win-200009", wid=0x200009, owner="agent", kind="web", pid=9, title="通知全文", dir=None)  # noqa: E731
        windows = {0x200003: N(control="/x", card=page.id), 0x200009: N(control=None, card=None)}
        self.deck.about_window, self.deck.atoms = lambda wid: {"role": "pop-up"}, {"_OPENCODE_UNSURE": 1}
        made, unsure = [], []
        with patch.object(cards, "make_card_dir", lambda ident, info, d, wid: made.append(info)), \
                patch.object(cards, "mark_unsure", lambda *a: unsure.append(a)):
            def comes(by=None, other=None):
                made.clear(), unsure.clear(), self.deck.hands.clear(), self.deck.inputs.clear(), self.deck.steps.clear()
                if by:
                    self.deck.touch(page, by)
                there = {c.id: c for c in (page, small(), *([other] if other else []))}
                self.deck.adopt(there, windows if not other else {**windows, other.wid: N(control="/y", card=other.id)}, time.time(), time.monotonic())
                return [(m["opener"], m["session"]) for m in made]
            self.assertEqual(comes("agent"), [(page.id, "ses_a")])
            self.assertEqual(comes("user"), [(page.id, "ses_a")])
            self.assertEqual(comes(), [])                                               # nobody pressed anything: nobody's
            # An agent's own page in that browser was at work just then: it may be that one's.
            other = cards.Card(id="lease-1", wid=0x200007, owner="agent", kind="web", pid=9, dir="/y")
            step = lambda: self.deck.steps.__setitem__(other.id, [time.time()])  # noqa: E731
            touch = self.deck.touch
            self.deck.touch = lambda *a: (touch(*a), step())
            self.assertEqual((comes("agent", other), len(unsure)), ([], 1))

    def test_while_another_window_of_the_program_is_at_work_a_menu_is_theirs_only_where_they_pressed_a_moment_ago(self):
        self.deck.touch(self.agent, "agent", (500, 300))                   # the agent acted in its page just now
        self.deck.touch(self.user, "user", (700, 200))                     # the user presses in theirs
        self.assertEqual(self.owner((705, 205, 200, 300)), self.user.wid)              # where they pressed
        self.assertIsNone(self.owner((320, 400, 200, 300)))                            # elsewhere: it may be the agent's
        self.assertIsNone(self.owner((705, 205, 200, 300), after=cards.POPUP_PRESS + 0.2))     # later: as well
        self.deck.presses.clear()
        self.deck.touch(self.user, "user")                                 # they only type: no press, and the agent is at work
        self.assertIsNone(self.owner((705, 205, 200, 300)))
        # nobody else is at work: what opens after they acted is theirs
        self.deck.agents.clear()
        self.assertEqual(self.owner((320, 400, 200, 300)), self.user.wid)
        self.agent.acting = True                                           # (as its step says)
        self.assertIsNone(self.owner((320, 400, 200, 300)))


class Writing(unittest.TestCase):
    def test_many_threads_write_one_file_and_every_reader_finds_a_whole_one(self):
        # 2026-11-24, the review: the feed writes control.json and activity.json from many threads under one temporary
        # name: 899 failed writes and 547 unreadable files in a run
        from control_bar import read_json, write_json
        path = Path(tempfile.mkdtemp()) / "control.json"
        write_json(path, {"n": -1})
        failed, bad, done = [], [], threading.Event()

        def write(n):
            for m in range(250):
                try:
                    write_json(path, {"n": n, "m": m, "pad": "x" * 3000})
                except Exception as error:  # noqa: BLE001
                    failed.append(error)

        def read():
            while not done.is_set():
                if not read_json(path):
                    bad.append(1)
        readers = [threading.Thread(target=read) for _ in range(2)]
        writers = [threading.Thread(target=write, args=(n,)) for n in range(8)]
        for t in readers + writers:
            t.start()
        for t in writers:
            t.join()
        done.set()
        for t in readers:
            t.join()
        self.assertEqual((failed[:2], len(bad)), ([], 0))
        self.assertEqual([p.name for p in path.parent.iterdir()], ["control.json"])


class Launcher(unittest.TestCase):
    """A page's window is opened by the browser agent's own launcher (card_web.py)."""
    AGENT = """
import json, os
CHROME_BIN, ROLES = "/usr/bin/google-chrome", {"managed": {"dir": "Profile 1"}}
told = []
class Refused(Exception):
    code = "PROFILE_SIGNED_IN"
class PairingLock:
    def __enter__(self): told.append("lock")
    def __exit__(self, *a): told.append("unlock")
def require_audio_boundary(role): told.append(["audio", role])
def profile_identity(role):
    if os.environ.get("SIGNED_IN"): raise Refused("the profile is signed in")
    told.append(["profile", role])
def spawn_chrome(argv, role):
    told.append([argv, role, json.loads(os.environ["BROWSER_AGENT_CHROME_ENV"])])
    open(os.environ["TOLD"], "w").write(json.dumps(told))
"""

    def launch(self, **env):
        import subprocess
        tmp = Path(tempfile.mkdtemp())
        (tmp / "server.py").write_text(self.AGENT)
        task = {"server": str(tmp / "server.py"), "url": "https://example.org/?a=b", "startup": "opencode-panel-00000001_TIME0"}
        done = subprocess.run([sys.executable, "-I", "-B", str(HERE / "card_web.py")], input=json.dumps(task).encode(), timeout=20,
                              capture_output=True, env={"PATH": os.environ["PATH"], "TOLD": str(tmp / "told"),
                                                        "BROWSER_AGENT_CHROME_ENV": '{"VK_ICD_FILENAMES": "x"}', **env})
        return json.loads(done.stdout), json.loads((tmp / "told").read_text()) if (tmp / "told").exists() else None

    def test_it_keeps_the_browser_agents_checks_and_marks_the_window(self):
        answer, told = self.launch()
        self.assertEqual(answer, {"ok": True})
        self.assertEqual(told[:3], ["lock", ["audio", "managed"], ["profile", "managed"]])
        argv, role, env = told[3]
        self.assertEqual((argv[0], argv[-3:], role), ("/usr/bin/google-chrome", ["--new-window", "--", "https://example.org/?a=b"], "managed"))
        self.assertEqual(env, {"VK_ICD_FILENAMES": "x", "DESKTOP_STARTUP_ID": "opencode-panel-00000001_TIME0"})

    def test_what_it_refuses_is_said_in_its_words(self):
        answer, told = self.launch(SIGNED_IN="1")
        self.assertEqual((answer, told), ({"ok": False, "error": "PROFILE_SIGNED_IN: the profile is signed in"}, None))

    def test_the_installed_browser_agent_has_what_it_uses(self):
        import ast, pwd
        releases = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/share/opencode-browser-agent/releases"
        found = sorted(releases.glob("*/server.py"), key=lambda p: p.stat().st_mtime) if releases.is_dir() else []
        if not found:
            self.skipTest("no browser agent on this machine")
        tree = ast.parse(found[-1].read_text())
        defined = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
        names = {t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
        self.assertLessEqual({"PairingLock", "require_audio_boundary", "profile_identity", "spawn_chrome"}, set(defined))
        self.assertLessEqual({"CHROME_BIN", "ROLES", "CHROME_EXTRA_ENV"}, names)
        self.assertEqual([a.arg for a in defined["spawn_chrome"].args.args], ["argv", "role"])


class BarWords(unittest.TestCase):
    def test_how_the_program_is_until_the_agents_next_step_is_said_for_as_long_as_it_is_so(self):
        import control_bar
        agent, now = {"mode": "agent", "by": "start", "ts": 0}, 5000.0
        waits = {"op": "程序停着，等 Agent 的下一步", "ts": now - 900, "lasts": True}
        self.assertEqual(control_bar.describe(agent, waits, now), ("agent", waits["op"], "", False))
        self.assertEqual(control_bar.headline(agent, waits, now), waits["op"])
        self.assertEqual(control_bar.headline(agent, {**waits, "lasts": None}, now), "")            # a step of long ago is not
        self.assertEqual(control_bar.headline({"mode": "human"}, waits, now), "")                    # nor while the user has it


class Stage(Home):
    def test_the_user_keeps_the_stage_while_they_are_at_it(self):
        hand = lambda **k: stage.write_json(stage.user_path(), k)                # noqa: E731
        self.assertFalse(stage.at_it(7, 100.0))
        hand(wid=7, ts=99.0, down=False)
        self.assertEqual((stage.at_it(7, 100.0), stage.at_it(8, 100.0), stage.at_it(7, 101.0)), (True, False, False))
        hand(wid=7, ts=99.0, down=True)
        self.assertEqual((stage.at_it(7, 130.0), stage.at_it(7, 160.0)), (True, False))

    def test_a_changed_target_does_not_become_a_stage_timeout_after_the_last_retry(self):
        from types import SimpleNamespace as N
        from unittest.mock import MagicMock, patch
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        card = N(id="one", wid=5, display=":9")
        inputs.deck = N(find=lambda ident: card)
        inputs.allow = inputs.note = lambda *args: None
        hands = MagicMock(holder=None)
        act = MagicMock(side_effect=card_input.Away(cards.Refused("CHANGED", "changed")))
        there = MagicMock()
        with patch.object(card_input, "time") as clock:
            clock.monotonic.return_value = 100
            clock.sleep.side_effect = lambda delay: setattr(clock.monotonic, "return_value", 101)
            with self.assertRaises(cards.Refused) as refused:
                inputs.when_there(hands, card_input.Held(), card, "agent", act, "click", there, expires=101)
        self.assertEqual(refused.exception.code, "CHANGED")
        act.assert_called_once()
        there.assert_called_once()

    def test_expired_agent_request_neither_selects_nor_clicks_after_lookup(self):
        from types import SimpleNamespace as N
        from unittest.mock import MagicMock, patch
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        card = N(id="one", info={}, display=None, size=(100, 100), wid=5)
        hands = MagicMock(holder=None)
        inputs.deck = N(find=lambda ident: card)
        inputs.way = lambda *args: (hands, False)
        inputs.allow = inputs.mirror_shown = inputs.goes_on = inputs.note = lambda *a, **kw: None
        inputs.staged_now = lambda target: False
        inputs.ask_stage = MagicMock()
        inputs.strike = MagicMock()
        inputs.on_top_there = lambda h, c, by, x, y, end, page: inputs.on_stage(c, by, lambda: False, end)
        with patch.object(card_input, "time") as clock:
            clock.monotonic.return_value = 100
            def slow_lookup(*args):
                clock.monotonic.return_value += card_input.STAGE_WAIT + 0.1
                return (5, 5), True
            inputs.about = N(spot=slow_lookup)
            clock.sleep.side_effect = lambda delay: setattr(clock.monotonic, "return_value", 110)
            with self.assertRaises(card_input.Refused) as refused:
                inputs.act({"card": "one", "selector": "#b"}, N(buttons={}, proxies={}), "agent", "click", 1)
        self.assertEqual(refused.exception.code, "NOT_ON_STAGE")
        inputs.ask_stage.assert_not_called()
        clock.sleep.assert_not_called()
        inputs.strike.assert_not_called()

    def test_a_cover_that_comes_up_over_the_agents_own_window_is_put_aside_with_the_next_try(self):
        """2026-12-24, a busy computer: the window came on the stage between the look and the press; the agent was told, in the
        words for the person, to press 「我来操作」 first."""
        import contextlib
        from types import SimpleNamespace as N
        from unittest.mock import MagicMock, patch
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        inputs.parted = {}
        card = N(id="one", wid=5, frame=6, size=(100, 100), dir="", extras=(), holder={})
        inputs.deck, inputs.reach = N(find=lambda ident: card), lambda hands, card, x, y: (x, y)
        inputs.staged_now, inputs.mode, inputs.hint, inputs.acting = lambda card: True, lambda card: "agent", MagicMock(), lambda card: True
        for by, raised in (("agent", card_input.Away), ("user", card_input.Refused)):
            hands = MagicMock()
            hands.origin.return_value, hands.top_at.side_effect = (0, 0), [6, 77]
            hands.is_shield.side_effect = lambda wid: wid == 77
            run = MagicMock()
            with self.subTest(by=by), patch.object(card_input, "held_server", lambda hands: contextlib.nullcontext()), self.assertRaises(raised) as got:
                inputs.on_screen(hands, card, by, 3, 4, run, True, lambda: False, MagicMock(), False, True)
            self.assertEqual((getattr(got.exception, "refusal", got.exception)).code, "NOT_ON_STAGE" if by == "agent" else "AGENT_HOLDS")
            run.assert_not_called()

    def test_a_text_that_stops_midway_says_how_much_of_it_is_there(self):
        from unittest.mock import MagicMock
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        hands = self.keyboard()
        for most, typed in ((1, 16), (0, None)):
            pieces = []

            def keys_to(hands, held, card, by, nested, prepare, what, before=None):
                if len(pieces) == most:
                    raise card_input.Refused("NOT_ON_STAGE", "gone")
                pieces.append(prepare())
            inputs.keys_to = keys_to
            with self.subTest(typed=typed), self.assertRaises(card_input.Refused) as refused:
                inputs.type(hands, MagicMock(), None, "agent", False, "二十个字" * 5)
            self.assertEqual(refused.exception.facts.get("typed"), typed)

    @staticmethod
    def keyboard():
        """Hands with a keyboard of plain letters; other characters are lent a key."""
        from unittest.mock import MagicMock
        hands = MagicMock(lent={}, borrowed_at=-1e9, symbols={n: (n, False) for n in range(0x20, 0x7F)})
        hands.room.return_value = 30

        def lend(batch):
            hands.lent.update({symbol: 200 for symbol in batch if symbol not in hands.symbols})
            hands.symbols.update({symbol: (200, False) for symbol in hands.lent})
        hands.lend.side_effect = lend
        return hands

    def test_a_line_of_plain_letters_goes_in_in_one_piece(self):
        """2026-12-24: between two pieces of a path the keyboard was back where it was, and a file dialog that had just completed the name of a
        folder took the next piece for more of it: "opencodeode", four times of four."""
        hands = self.keyboard()

        def pieces(text):
            found = []
            for prepare, part in card_input.Inputs.text_batches(hands, text):
                prepare(), prepare()                                                # (asked again after a refusal that may pass)
                found.append(len(part))
            return found
        self.assertEqual(pieces("/home/ann/opencode/work/2026-12-22/photo of a passport (1).png"), [62])
        self.assertEqual(pieces("x" * 400), [160, 160, 80])
        self.assertEqual(pieces("/home/ann/文档/" + "x" * 60 + "\n" + "y" * 20), [16, 57, 16, 5])
        hands.symbols.pop(ord("q"))                                                  # a keyboard without this letter: it is lent as ever
        self.assertEqual(pieces("abcq" + "z" * 40), [16, 28])

    def test_a_part_of_a_page_is_not_pressed_through_the_list_that_lies_open_over_it(self):
        """2026-12-24: the list of a field reached over the field itself; a press on the field chose an entry and was told as done."""
        from types import SimpleNamespace as N
        from unittest.mock import MagicMock, patch
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        card = N(id="one", wid=5, frame=6, extras=(N(wid=9, what="menu"),))
        inputs.deck, inputs.reach = N(find=lambda ident: card), lambda hands, card, x, y: (x, y)
        inputs.staged_now, inputs.on_top, inputs.allow = lambda card: True, lambda hands, wid: {"xid": wid}, lambda *a, **k: None
        hands = MagicMock()
        hands.is_shield.return_value = False
        there = lambda page: inputs.on_top_there(hands, card, "user", 3, 4, card_input.time.monotonic() + 5, page)   # noqa: E731
        hands.top_at.side_effect = lambda x, y: 9
        there(False)                                                          # a place in the picture: the list's entry there
        with patch.object(card_input, "STILL_WAIT", 0.05), self.assertRaises(card_input.Refused) as refused:
            there(True)
        self.assertEqual((refused.exception.code, refused.exception.facts["menu"], refused.exception.facts["on_top"]), ("COVERED", True, {"xid": 9}))
        tops = iter((9, 9, 6))                                                # one that is just being shut
        hands.top_at.side_effect = lambda x, y: next(tops)
        there(True)

    def test_behind_a_dialog_that_is_to_be_answered_first_nothing_is_pressed(self):
        """2026-12-24: beside a page's file dialog a drag, a double click and what was typed next were told as done; the page got none of it."""
        from types import SimpleNamespace as N
        from unittest.mock import MagicMock, patch
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        card = N(id="one", wid=5, frame=6, extras=(N(wid=9, what="dialog", title="打开文件", modal=8), N(wid=7, what="menu", title=None, modal=None)))
        inputs.deck, inputs.reach = N(find=lambda ident: card), lambda hands, card, x, y: (x, y)
        inputs.staged_now, inputs.on_top, inputs.allow = lambda card: True, lambda hands, wid: {"xid": wid}, lambda *a, **k: None
        hands = MagicMock()
        hands.is_shield.return_value = False
        there = lambda by, page=False: inputs.on_top_there(hands, card, by, 3, 4, card_input.time.monotonic() + 5, page)   # noqa: E731
        for wid in (5, 6):
            hands.top_at.side_effect = lambda x, y: wid
            for page in (False, True):
                with patch.object(card_input, "STILL_WAIT", 0.05), self.assertRaises(card_input.Refused) as refused:
                    there("agent", page)
                self.assertEqual((refused.exception.code, refused.exception.facts), ("COVERED", {"dialog": "打开文件"}))
            there("user")
        hands.is_shield.side_effect = lambda wid: wid == 3                    # what keeps a person's hand off while an agent acts lies over the window
        hands.top_at.side_effect = lambda x, y: 3
        with patch.object(card_input, "STILL_WAIT", 0.05), self.assertRaises(card_input.Refused):
            there("agent")
        for wid in (9, 7):                                                    # in the dialog, or in a list of it
            hands.top_at.side_effect = lambda x, y: wid
            there("agent")
        hands.top_at.side_effect = lambda x, y: 5                             # shut meanwhile, or no more than a window beside it
        card.extras = (N(wid=9, what="dialog", title="Find", modal=None),)
        there("agent")

    def test_words_of_a_page_that_were_named_are_not_pressed_through_what_lies_over_them(self):
        """They have a place and no selector: under a page's file dialog the dialog got the press, the drag and the wheel (2026-12-24)."""
        from types import SimpleNamespace as N
        inputs, asked = card_input.Inputs.__new__(card_input.Inputs), []
        card = N(id="one", wid=5, frame=6, size=(100, 100), dir="", extras=(), info={}, kind="web")
        hands = type("Hands", (), {"root": None, "carries": lambda self: None})()
        inputs.deck, inputs.about = N(find=lambda ident: card), None
        inputs.allow = inputs.mirror_shown = inputs.did = inputs.goes_on = lambda *a, **k: None
        inputs.way, inputs.clamp = lambda card, by: (hands, False), lambda card, x, y, size: (x, y)
        inputs.place, inputs.inside = lambda card, request, size: (request["x"], request["y"]), lambda *a: None
        inputs.on_top_there = lambda hands, card, by, x, y, deadline, page: asked.append(page) or (_ for _ in ()).throw(card_input.Refused("COVERED", ""))
        inputs.when_there = lambda hands, held, card, by, strike, action, there, expires=None: there(0)
        held = N(buttons={}, proxies={}, let_go=lambda *a, **k: None)
        inputs.lock, inputs.working = __import__("threading").Lock(), {}
        for more in ({"action": "click"}, {"action": "drag", "to": [[50, 50]]}, {"action": "scroll", "amount": 1}, {"action": "scroll", "amount": 30}):
            for page in (True, False):
                with self.assertRaises(card_input.Refused):
                    inputs.pointer({"op": "pointer", "card": "one", "by": "agent", "x": 5, "y": 5, "page": page, **more}, held)
        self.assertEqual(asked, [True, False] * 4)
        with self.assertRaises(card_input.Refused):                           # a person presses what they see
            inputs.pointer({"op": "pointer", "card": "one", "by": "user", "x": 5, "y": 5, "page": True, "action": "click"}, held)
        self.assertEqual(asked[-1], False)

    def test_delayed_tiler_skips_an_expired_agent_select_but_keeps_the_user_request(self):
        stage.request("select", now=90, wid=1, by="agent", expires=91)
        stage.request("select", now=90, wid=2, by="user")
        self.assertEqual([r["stale"] for r in stage.pending(0, 90.5)], [False, False])
        self.assertEqual([r["stale"] for r in stage.pending(0, 91)], [True, False])

    def test_an_exposed_window_does_not_override_a_person_typing_elsewhere(self):
        from types import SimpleNamespace as N
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        stage.write_json(stage.user_path(), dict(wid=4, ts=time.time(), down=True))
        with self.assertRaises(card_input.Refused) as refused:
            inputs.on_stage(N(wid=5), "agent", lambda: True, time.monotonic() - 1)
        self.assertEqual((refused.exception.code, refused.exception.facts), ("NOT_ON_STAGE", {"user": True}))
        inputs.on_stage(N(wid=5), "user", lambda: True, time.monotonic() + 1)

    def test_the_stage_is_asked_for_again_once_the_last_request_was_answered(self):
        from types import SimpleNamespace as N
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        inputs.staged = {}
        asked = lambda: (stage.read_json(stage.requests_path()).get("seq") or 0)           # noqa: E731
        card = N(wid=5)
        inputs.ask_stage(card, "user", needed=True)
        inputs.ask_stage(card, "user", needed=True)
        self.assertEqual(asked(), 1)                                            # not answered yet
        stage.write_json(stage.state_path(), {"selected": 9, "handled": 1})
        inputs.staged[5] = (time.monotonic() - 0.2, 1)
        inputs.ask_stage(card, "user")                                          # a wish waits its second
        self.assertEqual(asked(), 1)
        inputs.ask_stage(card, "agent", needed=True)                            # as an agent's does
        self.assertEqual(asked(), 1)
        inputs.ask_stage(card, "user", needed=True)                             # answered, and something else is there since
        self.assertEqual(asked(), 2)


class Spelling(unittest.TestCase):
    def test_how_many_tabs_a_window_has_is_known_only_of_a_window_that_is_known(self):
        tab = lambda url, title, shown, of: {"url": url, "title": title, "shown": shown, "of": of}           # noqa: E731
        windows = [{"window": 1, "bounds": (0, 0, 9, 9), "tabs": [tab("u:a", "A", True, 2), tab("u:b", "B", False, 2)]},
                   {"window": 2, "bounds": (0, 0, 9, 9), "tabs": [tab("u:c", "C", True, 1)]},
                   {"window": 3, "bounds": (0, 0, 9, 9), "tabs": [tab("u:c", "C", True, 3)]}]
        for n, part in enumerate(("A", "C")):
            page = chrome_tabs.shown_page(windows, part)
            self.assertEqual((page["url"], page["only"], page["of"] if page["only"] else None),
                             ("u:" + part.lower(), n == 0, 2 if n == 0 else None))

    def test_a_word_is_cut_where_a_script_without_blanks_begins_and_ends(self):
        cut = lambda text: [text[a:z] for a, z in card_about.pieces(text)]             # noqa: E731
        self.assertEqual(cut("word"), ["word"])
        self.assertEqual(cut("第3.5版的说明书（草稿）v2"), ["第", "3.5", "版的说明", "书（草稿", "）", "v2"])

    def test_the_line_and_the_word_under_a_point(self):
        words = [{"text": t, "box": b, "line": n, **more} for t, b, n, more in (
            ("Some", [10, 10, 40, 18], 0, {}), ("words", [55, 10, 45, 18], 0, {}), ("你好", [10, 40, 32, 18], 1, {}),
            ("世界", [42, 40, 32, 18], 1, {"joined": True}), ("again", [80, 40, 40, 18], 1, {}))]
        self.assertEqual(card_about.line_at(words, 60, 15), ("Some words", "words"))
        self.assertEqual(card_about.line_at(words, 52, 15), ("Some words", "Some"))       # between the two
        self.assertEqual(card_about.line_at(words, 50, 45), ("你好世界 again", "世界"))
        self.assertEqual(card_about.line_at(words, 300, 15), (None, None))

    def test_the_first_of_which_something_holds(self):
        self.assertEqual([card_about.first_after(0, 10, lambda i: i >= n) for n in (0, 3, 9, 10, 50)], [0, 3, 9, 10, 10])


class Words(unittest.TestCase):
    def test_words_report_an_incomplete_last_leaf_and_refuse_unknown_privacy(self):
        from unittest.mock import Mock, patch
        tree = card_about.Tree.__new__(card_about.Tree)
        node = Mock()
        node.get_child_count.return_value = 0
        node.get_attributes.side_effect = RuntimeError("no attributes")
        tree.box = lambda n: (0, 0, 40, 40)
        tree.role = lambda n: ("entry", "textbox")
        tree.state = lambda *args: True
        tree.spell_out = Mock()
        self.assertTrue(tree.spell(node, (0, 0), None, (60, 60), float("inf")).get("truncated"))
        tree.spell_out.assert_not_called()
        node.get_attributes.side_effect = None
        node.get_attributes.return_value = {}
        with patch.object(card_about.time, "monotonic", side_effect=[1, 3]):
            self.assertTrue(tree.spell(node, (0, 0), None, (60, 60), 2).get("truncated"))

    def test_a_long_web_scroll_gives_the_compositor_a_turn_without_replaying_input(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        sent = []
        inputs.pointer = lambda part, held, aim: sent.append(part["amount"]) or {"ok": True}
        with patch.object(card_input.time, "sleep") as delay:
            inputs.scroll(SimpleNamespace(id="p", kind="web"), {"amount": 12}, Mock(), "user", 15, 40)
        self.assertEqual(sent, [3, 3, 3, 3])
        self.assertEqual(len(delay.call_args_list), 4)  # including the last batch
        self.assertTrue(all(call.args[0] >= card_input.SETTLE for call in delay.call_args_list))

    ROWS = [{"role": "document", "name": "P", "box": [0, 80, 1000, 700], "depth": 1},
            {"role": "paragraph", "name": "", "text": "Some words and the link", "box": [0, 100, 600, 20], "depth": 2},
            {"role": "link", "name": "the link", "box": [300, 100, 80, 20], "depth": 3, "selector": "role=link"},
            {"role": "text", "name": "the link", "text": "the link", "box": [300, 100, 80, 20], "depth": 4},
            {"role": "textbox", "name": "Password", "password": True, "box": [0, 140, 200, 24], "depth": 2}]

    def test_the_element_a_person_means_and_the_text_under_the_point(self):
        element, text = card_about.element_at(self.ROWS, 320, 110)
        self.assertEqual((element["role"], text), ("link", "the link"))
        self.assertNotIn("depth", element)
        element, text = card_about.element_at(self.ROWS, 100, 110)
        self.assertEqual((element["role"], text), ("paragraph", "Some words and the link"))
        element, text = card_about.element_at(self.ROWS, 100, 150)
        self.assertEqual((element["password"], text), (True, None))
        self.assertEqual(card_about.element_at(self.ROWS, 5000, 5), (None, None))

    def test_boxes_as_fractions(self):
        self.assertEqual(card_about.fraction([100, 50, 200, 100], (1000, 500)), [0.1, 0.1, 0.2, 0.2])


class Deeds(unittest.TestCase):
    def setUp(self):
        self.deck = type("Deck", (), {"cards": {}})()
        self.inputs = card_input.Inputs(self.deck, ":0", "", card_view.Stills())
        self.card = cards.Card(id="panel-1", box=(0, 0, 1000, 800), kind="web", owner="user", url="http://x/", title="X",
                               program={"name": "Google Chrome"}, control={})

    def test_what_the_user_did_is_told_in_order_and_what_they_typed_is_only_counted(self):
        did, typed = self.inputs.did, self.inputs.typed
        did(self.card, "down", 100, 80, 1, {})
        did(self.card, "move", 120, 80, 1, {})
        typed(self.card, {"op": "text", "text": "geheim"})
        typed(self.card, {"op": "key", "key": "a"})
        typed(self.card, {"op": "key", "key": "Return"})
        typed(self.card, {"op": "key", "key": "ctrl+v"})
        typed(self.card, {"op": "key", "key": "shift"})
        typed(self.card, {"op": "key", "key": "a", "action": "release"})
        did(self.card, "scroll", 500, 400, 1, {"amount": 2})
        did(self.card, "scroll", 500, 400, 1, {"amount": 3})
        did(self.card, "scroll", 500, 400, 1, {"amount": -1, "dx": 2})
        rows = self.inputs.deeds_of(self.card)
        self.assertEqual([(r["what"], r.get("characters") or r.get("key") or r.get("ticks")) for r in rows],
                         [("click", None), ("typed", 7), ("key", "Return"), ("shortcut", "ctrl+v"), ("scroll", 5),
                          ("scroll", 1), ("scroll", 2)])
        self.assertEqual((rows[0]["x"], rows[0]["y"], rows[0]["button"]), (0.1, 0.1, "left"))
        self.assertNotIn("geheim", json.dumps(rows))

    def test_a_character_typed_with_shift_or_from_the_number_pad_is_counted_and_never_named(self):
        # 2026-11-24, the review: "shift+a" as a key was told by name to whoever got the window next
        for key in ("shift+a", "shift+S", "altgr+q", "KP_5", "space", "shift+semicolon", "dead_acute", "é"):
            self.inputs.typed(self.card, {"op": "key", "key": key})
        self.inputs.typed(self.card, {"op": "key", "key": "shift+Tab"})
        self.inputs.typed(self.card, {"op": "key", "key": "alt+a"})
        rows = self.inputs.deeds_of(self.card)
        self.assertEqual([(r["what"], r.get("characters") or r.get("key")) for r in rows],
                         [("typed", 8), ("key", "shift+Tab"), ("shortcut", "alt+a")])

    def test_only_the_last_deeds_are_kept(self):
        for n in range(200):
            self.inputs.did(self.card, "click", n, n, 1, {})
        self.assertEqual(len(self.inputs.deeds_of(self.card)), card_input.MOST_DEEDS)

    def test_a_hand_over_tells_what_was_done_since_the_user_had_it(self):
        opener = card_open.Opener(self.deck, self.inputs, ":0", "")
        self.inputs.did(self.card, "click", 100, 80, 1, {})
        time.sleep(0.02)
        taken = time.time()
        time.sleep(0.02)
        self.inputs.did(self.card, "click", 200, 160, 1, {})
        self.inputs.typed(self.card, {"op": "text", "text": "geheim"})
        self.inputs.deeds["panel-1"][-1]["field"] = {"role": "textbox", "name": "Password", "password": True, "selector": "#pw"}
        told = opener.handover(self.card, {"mode": "human", "ts": taken, "taken_at": {"url": "http://before/", "title": "B"}},
                               {"ts": taken + 5, "session": "ses_1", "note": "请登录"}, {"url": "http://x/", "title": "X"})
        self.assertEqual((told["session"], told["note"], told["from"], told["held_seconds"]), ("ses_1", "请登录", "user", 5.0))
        self.assertEqual(told["before"], {"url": "http://before/", "title": "B"})
        self.assertEqual([(a["n"], a["what"], a.get("into")) for a in told["actions"]],
                         [(1, "click", None), (2, "typed", "a password field")])
        self.assertNotIn("geheim", json.dumps(told))


class Control(Home):
    def opener(self):
        deck = type("Deck", (), {"cards": {}})()
        inputs = card_input.Inputs(deck, ":0", "", card_view.Stills())
        opener = card_open.Opener(deck, inputs, ":0", "")
        self.directory = cards.make_card_dir("panel-0000000a", {"kind": "web", "title": "T"})
        deck.find = lambda _id: cards.Card(id="panel-0000000a", box=(0, 0, 10, 10), kind="web", owner="user", dir=str(self.directory),
                                           control=json.loads((self.directory / "control.json").read_text()), title="T",
                                           holder={}, program={"name": "x"})
        deck.fresh = lambda i, *a: type("C", (), {"public": lambda s: {"id": i}})()
        return opener

    def state(self):
        return json.loads((self.directory / "control.json").read_text())

    def test_the_user_hands_over_and_takes_back_as_the_bar_does(self):
        opener = self.opener()
        self.assertEqual((self.state()["mode"], self.state()["by"]), ("human", "human-panel"))
        self.assertEqual(os.stat(self.directory).st_mode & 0o777, 0o700)
        opener.hand_over({"card": "x", "session": "ses_1", "note": "请点登录"})
        state = self.state()
        self.assertEqual((state["mode"], state["by"], state["session"], state["note"], state["epoch"]),
                         ("agent", "human-panel", "ses_1", "请点登录", 1))
        self.assertTrue(Path(state["handover"]["file"]).is_file())
        opener.take_over({"card": "x", "reason": "我来"})
        state = self.state()
        self.assertEqual((state["mode"], state["by"], state["reason"], state["epoch"], state["session"]),
                         ("human", "human-panel", "我来", 2, "ses_1"))
        self.assertEqual(state["taken_at"]["title"], "T")
        with self.assertRaises(cards.Refused):
            opener.hand_over({"card": "x"})                                  # to whom?

    def test_an_agent_takes_nothing_it_was_not_given(self):
        opener = self.opener()
        with self.assertRaises(cards.Refused) as refused:
            opener.control({"card": "x", "mode": "agent", "by": "agent"})
        self.assertEqual(refused.exception.code, "USER_HOLDS")
        opener.hand_over({"card": "x", "session": "ses_1"})
        opener.control({"card": "x", "mode": "human", "by": "agent", "reason": "请扫码"})
        self.assertEqual((self.state()["mode"], self.state()["by"], self.state()["reason"]), ("human", "agent", "请扫码"))
        opener.control({"card": "x", "mode": "agent", "by": "agent"})             # what it gave away itself it may take back
        self.assertEqual(self.state()["mode"], "agent")

    def test_only_the_users_own_directory_counts_as_a_card_of_theirs(self):
        self.opener()
        self.assertTrue(cards.is_panel_dir(self.directory))
        self.assertFalse(cards.is_panel_dir(self.tmp))
        self.assertFalse(cards.is_panel_dir(self.directory.with_name("lease-1")))
        self.assertIsNotNone(agent_screens.allowed_control_dir(str(self.directory)))


class Requests(Home):
    def test_two_writers_lose_nothing_of_each_other(self):
        def ask(n):
            for k in range(20):
                stage.request("select", wid=n * 100 + k)
        threads = [threading.Thread(target=ask, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        record = stage.read_json(stage.requests_path())
        self.assertEqual(record["seq"], 80)
        self.assertEqual([r["seq"] for r in record["requests"]], list(range(80 - stage.KEEP + 1, 81)))
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.endswith(".tmp")], [])


    def test_two_writers_of_a_cards_record_lose_nothing_of_each_other(self):
        # 2026-11-24, the review: the feed and a program's host both rewrite card.json when a program opens
        directory = self.tmp / "panel-00000009"
        directory.mkdir()
        failed = []

        def write(name):
            for n in range(120):
                try:
                    cards.update_card(directory, **{f"{name}{n}": n})
                except Exception as error:  # noqa: BLE001
                    failed.append(error)
        threads = [threading.Thread(target=write, args=(name,)) for name in "abc"]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((failed[:1], len(json.loads((directory / "card.json").read_text()))), ([], 360))


class Protocol(unittest.TestCase):
    def test_a_wait_ends_when_the_client_asks_again_or_goes_away(self):
        import socket
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        lines = screen_feed.Lines(a)
        self.assertFalse(lines.interrupted())
        b.sendall(b'{"op":"x"}\n{"op":"y"')
        self.assertEqual(lines.line(), b'{"op":"x"}\n')
        b.sendall(b'}\n')
        self.assertEqual(lines.line(), b'{"op":"y"}\n')
        b.sendall(b'{"op":"z"}\n')
        self.assertTrue(lines.interrupted())
        self.assertEqual(lines.line(), b'{"op":"z"}\n')
        b.close()
        self.assertFalse(lines.there())
        with self.assertRaises(ConnectionError):
            lines.interrupted()


if __name__ == "__main__":
    unittest.main()


class DesktopSession(unittest.TestCase):
    """Mirroring drives X11 windows: on a Wayland session it is not offered, and the card opens as before (Codex on PR 58)."""

    def session(self, shown):
        class Ran:
            stdout = "\n".join(f"{k}={v}" for k, v in shown.items())
        saved = (card_open.run, agent_screens.desktop_from_manager, os.environ.pop("OPENCODE_AGENT_DESKTOP", None))
        card_open.run = lambda *a, **k: Ran()
        agent_screens.desktop_from_manager = lambda: {"DISPLAY": shown.get("DISPLAY", "")} if shown.get("DISPLAY") else {}
        try:
            return card_open.desktop_session()
        finally:
            card_open.run, agent_screens.desktop_from_manager = saved[0], saved[1]
            if saved[2] is not None:
                os.environ["OPENCODE_AGENT_DESKTOP"] = saved[2]

    def test_x11_is_mirrored_wayland_is_not(self):
        self.assertEqual(self.session({"DISPLAY": ":1", "XDG_SESSION_TYPE": "x11"})["DISPLAY"], ":1")
        self.assertEqual(self.session({"DISPLAY": ":0", "XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"}), {})
        self.assertEqual(self.session({"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"}), {})
        self.assertEqual(self.session({"XDG_SESSION_TYPE": "x11"}), {})


class DialogsAndSmallWindows(unittest.TestCase):
    """Audit 2026-12-03: a dialog that names no window (zenity --question, an askpass prompt, a Qt program whose main
    window is a QDialog) and a small top-level were in no tab and in no card's picture, yet counted as in sight: the
    program waited on a window nobody saw. agent_screens.cards_of, used by the tiler and the feed."""
    A, B = 0x400000, 0x600000                   # two X clients (the part of a window's id above the mask)

    @staticmethod
    def win(wid, title, w=1200, h=800, **more):
        return agent_screens.Win(wid, title, 300, 0, w, h, (0, 0, 0, 0), **more)

    def extras(self, windows, apps):
        class StubDeck:
            popups, mask = {}, agent_screens.CLIENT_MASK
            frame_of = staticmethod(lambda wid: wid)
        made = {wid: cards.Card(id=f"c{wid:x}", wid=wid, box=(300, 0, 1200, 800), extras=()) for wid in apps}
        cards.Deck.give_extras(StubDeck(), {c.id: c for c in made.values()}, windows, apps)
        return {wid: {e.wid for e in card.extras} for wid, card in made.items()}

    def test_a_dialog_that_names_no_window_is_a_card_of_its_own(self):
        win, A = self.win, self.A
        windows = {
            A + 1: win(A + 1, "Main window"),
            A + 2: win(A + 2, "zenity --question: type DIALOG, no WM_TRANSIENT_FOR", 640, 400, transient=True, leader=None),
            A + 3: win(A + 3, "QDialog: WM_TRANSIENT_FOR = its unmapped client-leader window", 640, 400, transient=True,
                       leader=0x999999),
            A + 5: win(A + 5, "dialog of the main window", 500, 200, transient=True, leader=A + 1),
            A + 6: win(A + 6, "dialog of that dialog", 300, 200, transient=True, leader=A + 5),
            A + 7: win(A + 7, "dialog of the question", 300, 200, transient=True, leader=A + 2),
        }
        apps = agent_screens.cards_of(windows, agent_screens.pair(windows))
        self.assertEqual(set(apps), {A + 1, A + 2, A + 3})
        # the dialogs of a card are in its picture, as before: also those of a dialog that is a card
        self.assertEqual(self.extras(windows, apps), {A + 1: {A + 5, A + 6}, A + 2: {A + 7}, A + 3: set()})
        # alone on the screen (the program has no other window): a card
        only = {A + 2: windows[A + 2]}
        self.assertEqual(set(agent_screens.cards_of(only, {})), {A + 2})
        # a small one too: an askpass prompt
        prompt = {A + 9: win(A + 9, "OpenSSH Authentication Passphrase request", 180, 120, transient=True)}
        self.assertEqual(set(agent_screens.cards_of(prompt, {})), {A + 9})
        # two dialogs that name each other are no endless walk, and each is seen
        loop = {A + 1: win(A + 1, "a", 400, 300, transient=True, leader=A + 2), A + 2: win(A + 2, "b", 400, 300, transient=True, leader=A + 1)}
        apps = agent_screens.cards_of(loop, {})
        self.assertEqual(len(apps), 1, "one is the card")
        self.assertEqual(set(apps) | set().union(*self.extras(loop, apps).values()), {A + 1, A + 2}, "the other is in its picture")

    def test_a_small_window_joins_its_programs_one_card_or_is_a_card(self):
        win, A, B = self.win, self.A, self.B
        windows = {A + 1: win(A + 1, "Main window"), A + 4: win(A + 4, "tool palette", 160, 120),
                   B + 1: win(B + 1, "a small program of its own", 160, 120)}
        apps = agent_screens.cards_of(windows, {})
        self.assertEqual(set(apps), {A + 1, B + 1}, "the palette joins its program's card; the lone small window is one")
        self.assertEqual(agent_screens.joins(A + 4, windows, apps), A + 1)
        self.assertIsNone(agent_screens.joins(B + 1, windows, apps))
        self.assertEqual(self.extras(windows, apps), {A + 1: {A + 4}, B + 1: set()})
        # a program with several cards (the pages of one Chrome): nothing says which the small window belongs to: a card
        several = {A + 1: win(A + 1, "page one"), A + 2: win(A + 2, "page two"), A + 4: win(A + 4, "popup", 160, 120)}
        self.assertEqual(set(agent_screens.cards_of(several, {})), {A + 1, A + 2, A + 4})
        # Codex on #76: a dialog of the palette opens. The palette stays in its program's card, and its dialog (and that
        # dialog's dialog) is in that picture with it: what is a card and what joins one are one calculation.
        nested = {**windows, A + 8: win(A + 8, "dialog of the palette", 300, 200, transient=True, leader=A + 4),
                  A + 9: win(A + 9, "dialog of that dialog", 300, 200, transient=True, leader=A + 8)}
        apps = agent_screens.cards_of(nested, {})
        self.assertEqual(set(apps), {A + 1, B + 1})
        self.assertEqual(agent_screens.joins(A + 4, nested, apps), A + 1, "the palette did not leave its card")
        self.assertEqual(self.extras(nested, apps), {A + 1: {A + 4, A + 8, A + 9}, B + 1: set()})
        cards_, joined = agent_screens.membership(nested, {})
        self.assertEqual((set(cards_), joined), ({A + 1, B + 1}, {A + 4: A + 1}))
        # every window is a card or in exactly one card's picture, whatever opens beside it
        for extra in ({}, {A + 10: win(A + 10, "a second palette", 150, 100)},
                      {A + 11: win(A + 11, "a dialog that stands alone", 400, 300, transient=True)},
                      {A + 12: win(A + 12, "a second main window")}):
            scene = {**nested, **extra}
            apps = agent_screens.cards_of(scene, {})
            pictured = [wid for wids in self.extras(scene, apps).values() for wid in wids]
            self.assertEqual(sorted([*apps, *pictured]), sorted(scene), extra)
        # the card it joined is being closed (not among the cards given): it joins nothing meanwhile
        self.assertIsNone(agent_screens.joins(A + 4, nested, {B + 1: nested[B + 1]}))

    def test_what_is_ours_or_belongs_to_ours_is_still_no_card(self):
        win, A, B = self.win, self.A, self.B
        page = win(A + 1, "page")
        bar = win(B + 2, agent_screens.BAR_PREFIX + "page", 800, 40, kind="OpenCodeControlBar")
        panel = win(B + 3, agent_screens.PANEL_TITLE, 288, 1080, kind="OpenCodeSidePanel")
        menu = win(B + 4, "a dialog of the side panel", 300, 200, transient=True, leader=B + 3)
        small_bar = win(B + 5, agent_screens.BAR_PREFIX + "x", 120, 40, kind="OpenCodeControlBar")
        windows = {w.wid: w for w in (page, bar, panel, menu, small_bar)}
        apps = agent_screens.cards_of(windows, agent_screens.pair(windows))
        self.assertEqual(set(apps), {A + 1})
        self.assertEqual(self.extras(windows, apps), {A + 1: set()})

    def test_every_window_of_the_audits_repro_is_in_sight_somewhere(self):
        # fork-d/repro_dialogs.py: card, in a card's picture, or neither (the fault)
        win = self.win
        windows = {1: win(1, "Main window (normal)"),
                   2: win(2, "GtkDialog / zenity: type DIALOG, no WM_TRANSIENT_FOR", 640, 400, transient=True, leader=None),
                   3: win(3, "QDialog / JDialog without parent", 640, 400, transient=True, leader=0x999999),
                   4: win(4, "small normal window (160x120)", 160, 120),
                   5: win(5, "dialog of window 1", 500, 200, transient=True, leader=1)}
        apps = agent_screens.cards_of(windows, agent_screens.pair(windows))
        pictured = set().union(*self.extras(windows, apps).values())
        # (the repro's five ids are one X client's: with three cards of it, nothing says which the small window belongs to)
        self.assertEqual((set(apps), pictured), ({1, 2, 3, 4}, {5}))
        self.assertEqual(set(windows) - set(apps) - pictured, set(), "none is left in no card and no card's picture")
        # beside the program's one main window, the small one is in that card's picture
        one = {1: windows[1], 4: windows[4]}
        self.assertEqual(self.extras(one, agent_screens.cards_of(one, {})), {1: {4}})


class Viewers(unittest.TestCase):
    """Side-panel audit 2026-12-04 B1, B8: our own viewer windows say so, and a Blender card names the picture it shows."""

    def test_a_viewer_says_so_and_a_program_does_not(self):
        import cards as cards_
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "host.json").write_text(json.dumps({"windows": [111]}))     # our host's own window is 111
            base = dict(id="x", source="window", owner="agent", title="t", box=(0, 0, 10, 10), on_stage=False, holder={},
                        acting=False, program={"name": "p"}, dir=str(folder))
            def made(**fields):
                card = cards_.Card(window_title="t", **base, **fields)
                card.viewer = cards_.viewer(card)          # as the deck finds it at each pass
                return card
            for kind, info in (("app", {"kind": "blender"}), ("app", {"kind": "device", "serial": "emulator-5554"}), ("desktop", {})):
                self.assertTrue(made(kind=kind, info=info, wid=111).public().get("viewer"), info)
                # Another window of the same card folder (not the one our host made) is not ours to size.
                self.assertNotIn("viewer", made(kind=kind, info=info, wid=222).public(), info)
            self.assertNotIn("viewer", made(kind="app", info={}, wid=111).public())

    def test_a_card_whose_server_says_the_user_asked_to_see_it_says_so(self):
        """2026-12-24: "open it in the side panel" to the agent's own browser left the page a quiet tab behind."""
        import cards as cards_
        base = dict(id="x", kind="chrome", source="window", owner="lease:x", title="t", window_title="t", wid=1, box=(0, 0, 10, 10),
                    on_stage=False, holder={}, acting=False, program={"name": "p"}, dir="/nowhere")
        for info, said in (({"front": True}, True), ({"front": "yes"}, None), ({}, None), (None, None)):
            self.assertEqual(cards_.Card(info=info, **base).public().get("front"), said, info)

    def test_a_card_that_becomes_a_viewer_is_another_card(self):
        """Reviewer of PR 88: a pass that saw the window before its host said it is ours published viewer: false; the next
        pass must see the change (same() compares it) and publish it."""
        import cards as cards_
        fields = dict(id="x", kind="app", source="window", owner="agent", title="t", window_title="t", wid=111, box=(0, 0, 10, 10),
                      on_stage=False, holder={}, acting=False, program={"name": "p"}, info={"kind": "blender"})
        before, after = cards_.Card(viewer=False, **fields), cards_.Card(viewer=True, **fields)
        self.assertFalse(before.same(after))
        self.assertTrue(after.same(cards_.Card(viewer=True, **fields)))

    def test_a_viewer_picture_waits_for_its_host_to_draw_it_at_its_size(self):
        """Reviewer of PR 88: between a resize and its host's next drawing the window holds the old picture in a corner; the
        feed gives no picture of it until host.json says it was drawn at the size it has (card_view.drawn_whole)."""
        import cards as cards_
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            card = cards_.Card(id="v", kind="app", wid=111, box=(0, 0, 720, 540), info={"kind": "blender"}, dir=str(folder), viewer=True)

            class Deck:
                def fresh(self, ident, timeout):
                    return card
            view = type("View", (), {"deck": Deck()})()
            (folder / "host.json").write_text(json.dumps({"windows": [111], "drawn": [900, 760]}))
            self.assertFalse(card_view.View.drawn_whole(view, card, wait=0.1), "drawn at the old size: no picture yet")
            (folder / "host.json").write_text(json.dumps({"windows": [111], "drawn": [720, 540]}))
            self.assertTrue(card_view.View.drawn_whole(view, card, wait=0.1))
            (folder / "host.json").write_text(json.dumps({"windows": [111]}))       # a host before 0.9.17 says nothing
            self.assertTrue(card_view.View.drawn_whole(view, card, wait=0.1))
            card.viewer = False
            (folder / "host.json").write_text(json.dumps({"windows": [111], "drawn": [1, 1]}))
            self.assertTrue(card_view.View.drawn_whole(view, card, wait=0.1), "any other card: as before")

    def test_an_emulators_own_window_is_no_viewer(self):
        """Reviewer of PR 88: the emulator's window maps to its device's card folder by its title (serial_of_window), and is a
        program the agent operates: the panel must not size it. Neither may a title any program can set make a viewer."""
        import cards as cards_
        import device_card
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "host.json").write_text(json.dumps({"windows": [111]}))
            self.assertEqual(device_card.serial_of_window("Android Emulator - Pixel:5554"), "emulator-5554")
            emulator = cards_.Card(id="emulator-5554", kind="app", source="window", owner="agent", title="t",
                                   window_title="Android Emulator - Pixel:5554", wid=222, box=(0, 0, 10, 10), on_stage=False,
                                   holder={"who": "agent"}, acting=False, program={"name": "qemu"}, dir=str(folder),
                                   info={"kind": "device", "serial": "emulator-5554"})
            self.assertFalse(cards_.viewer(emulator))
            emulator.viewer = cards_.viewer(emulator)
            self.assertNotIn("viewer", emulator.public())
            # Without a card folder (a window that only calls itself so): nothing.
            self.assertFalse(cards_.viewer(cards_.Card(kind="app", info={"kind": "blender"}, wid=111, dir=None)))

    def test_the_picture_a_blender_card_shows(self):
        import hashlib
        import tempfile
        import cards as cards_
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "out.png").write_bytes(b"picture")
            (folder / "work.json").write_text(json.dumps({"picture": str(folder / "out.png")}))
            self.assertEqual(cards_.shown_picture(folder), {"path": str(folder / "out.png"), "sha256": hashlib.sha256(b"picture").hexdigest()})
            (folder / "work.json").write_text(json.dumps({"picture": None}))
            self.assertIsNone(cards_.shown_picture(folder))


class StillDragFreshness(unittest.TestCase):
    def _inputs(self, size=(200, 120)):
        from PIL import Image, ImageDraw
        stills = card_view.Stills()
        img = Image.new("RGB", size, (250, 250, 250))
        d = ImageDraw.Draw(img)
        d.rectangle([10, 10, 40, 40], fill=(20, 20, 20))
        d.rectangle([150, 70, 185, 105], fill=(20, 120, 20))
        card = cards.Card(id="panel-1", kind="app", owner="agent", holder={"who": "agent"}, size=size, box=(0, 0, *size), dir=None)
        deck = type("Deck", (), {"find": lambda _s, cid: card})()
        inputs = card_input.Inputs(deck, ":0", "", stills)
        inputs.allow = lambda *a, **kw: None
        inputs.mirror_shown = lambda *a, **kw: None
        inputs._cur = img
        inputs.look = lambda c: inputs._cur
        return card, stills, inputs, img

    def test_drag_checks_end_freshness_and_expired_still_refuses(self):
        from PIL import ImageDraw
        card, stills, inputs, base = self._inputs()
        s_start = stills.keep(card, base.copy(), page=None)
        s_end = stills.keep(card, base.copy(), page=None)
        called = []
        inputs.pointer = lambda req, held, aim=None: (called.append(req), {"ok": True, "at": [req["x"], req["y"]], "size": list(card.size)})[1]
        held = type("Held", (), {"buttons": {}})()

        # Expired/unknown still must refuse NO_STILL rather than clicking blind.
        with self.assertRaises(cards.Refused) as ref_exp:
            inputs.act({"card": "panel-1", "x": 25, "y": 25, "still": "still-gone"}, held, "agent", "click", 1)
        self.assertEqual(ref_exp.exception.code, "NO_STILL")

        # Unchanged drag from start still to end still succeeds and strips still/to_still/unit from pointer().
        ans = inputs.act({"card": "panel-1", "x": 0.125, "y": 0.2, "unit": "fraction", "still": s_start.id,
                          "to": [[0.82, 0.72]], "to_still": s_end.id}, held, "agent", "drag", 1)
        self.assertTrue(ans["ok"])
        self.assertEqual(len(called), 1)
        self.assertNotIn("still", called[0])
        self.assertNotIn("to_still", called[0])
        self.assertNotIn("unit", called[0])

        # Mutate ONLY the drag-end patch while keeping drag-start unchanged -> must refuse CHANGED!
        called.clear()
        mutated = base.copy()
        ImageDraw.Draw(mutated).rectangle([145, 65, 195, 115], fill=(220, 30, 30))
        inputs._cur = mutated
        with self.assertRaises(cards.Refused) as ref_end:
            inputs.act({"card": "panel-1", "x": 25, "y": 25, "still": s_start.id,
                        "to": [[165, 88]], "to_still": s_end.id}, held, "agent", "drag", 1)
        self.assertEqual(ref_end.exception.code, "CHANGED")
        self.assertEqual(called, [])

        # Drag from selector (no start still) with to_still end -> still verifies drag-end and refuses CHANGED!
        inputs.about = type("About", (), {"spot": lambda _s, c, sel: (25, 25)})()
        with self.assertRaises(cards.Refused) as ref_sel:
            inputs.act({"card": "panel-1", "selector": "#src", "to": [[165, 88]], "to_still": s_end.id},
                       held, "agent", "drag", 1)
        self.assertEqual(ref_sel.exception.code, "CHANGED")
        self.assertEqual(called, [])


class FakeHands:
    """The hands of a screen, in memory: what reaches it, in order (`sent`), and when (`log`: also the X server held and let
    go, and the pixels read off the screen). `screen()`: the picture the screen shows now, point for point the card's."""

    def watch_menu(self, card):
        self.watched_card = card.wid

    def __init__(self, pressed_now=None, screen=None, released_now=None, nested=True, wheel=None):
        self.lock, self.holder, self.nested, self.sent, self.log = threading.RLock(), None, nested, [], []
        self.pressed_now, self.released_now, self.screen, self.wheel = pressed_now, released_now, screen, wheel
        hands = self
        self.d = type("D", (), {"sync": lambda _s: None,
                                "grab_server": lambda _s: hands.log.append(("grab", time.monotonic())),
                                "ungrab_server": lambda _s: hands.log.append(("ungrab", time.monotonic())),
                                "intern_atom": lambda _s, name: abs(hash(name)) % 1000,
                                "send_event": lambda _s, wid, event, event_mask=0: hands.sent.append(("message", wid))})()

        class Root:
            id = 1

            def get_geometry(self):
                width, height = hands.screen().size
                return type("G", (), {"width": width, "height": height})()

            def get_image(self, x, y, w, h, form, mask):
                hands.log.append(("read", time.monotonic()))
                return type("I", (), {"data": hands.screen().crop((x, y, x + w, y + h)).tobytes("raw", "BGRX")})()
        self.root = Root()

    carrying = staticmethod(lambda: 0)       # which window says that something is dragged out of it

    def carries(self):
        return self.carrying()

    def ready(self):
        pass

    def modifiers(self, names):
        return []

    def chord(self, codes):
        return contextlib.nullcontext()

    def code(self, symbol):
        return (9 if symbol == 0xFF1B else 38), False

    def move(self, x, y):
        self.sent.append(("move", int(x), int(y)))

    def button(self, number, down):
        self.sent.append(("press" if down else "release", number))
        self.log.append(("press" if down else "release", time.monotonic()))
        if number in (4, 5, 6, 7) and down and self.wheel:
            self.wheel(number)
        if number == 1 and down and self.pressed_now:
            self.pressed_now()
        if number == 1 and not down and self.released_now:
            self.released_now()

    def key(self, code, down):
        self.sent.append(("key" if down else "keyup", code))

    def passed_on(self, button, action):
        pass

    def top_at(self, x, y):
        return 7

    def is_shield(self, wid):
        return False

    def origin(self, wid):
        return 0, 0

    def focus_top(self):
        return 7, 7


class StillsUntilTheEnd(unittest.TestCase):
    """Codex reviews screens1 and screens2 (2026-12-18): what a still shows at a place is asked again right before each step
    that commits (a press, each batch of the wheel, a drag's release), once the window is where it will be, the pixels with
    the X server held up to the step; a name tells what a place is in, never what is there; a drag that is called off says
    only what is known of it."""

    def setUp(self):
        from PIL import Image, ImageDraw
        self.stills = card_view.Stills()
        self.base = Image.new("RGB", (300, 200), (250, 250, 250))
        draw = ImageDraw.Draw(self.base)
        draw.rectangle([20, 20, 60, 60], fill=(20, 20, 20))                 # what is dragged
        draw.rectangle([200, 120, 260, 180], outline=(20, 120, 20), width=4)  # where it goes: a folder
        draw.text((210, 140), "ok", fill=(0, 0, 0))
        self.card = cards.Card(id="panel-1", kind="app", owner="user", holder={"who": "agent"}, size=(300, 200),
                               box=(0, 0, 300, 200), dir=None, extras=(), display=":9", wid=7, frame=8)
        deck = type("Deck", (), {"find": lambda _s, cid: self.card, "acted": lambda *a, **k: None,
                                 "touch": lambda *a, **k: None})()
        self.inputs = card_input.Inputs(deck, ":0", "", self.stills)
        self.inputs.allow = lambda *a, **kw: None
        self.inputs.mirror_shown = lambda *a, **kw: None
        self.inputs.note = lambda *a, **kw: None
        self.shown = self.base
        self.inputs.look = lambda c: self.shown

    def hands(self, **more):
        return FakeHands(screen=lambda: self.shown, **more)

    def changed(self):
        from PIL import ImageDraw
        other = self.base.copy()
        draw = ImageDraw.Draw(other)
        draw.rectangle([190, 110, 270, 190], fill=(250, 250, 250))
        draw.ellipse([205, 125, 255, 175], fill=(200, 30, 30))              # something else lies there now
        return other

    def drag(self, still, held=None, **more):
        return self.inputs.act({"card": "panel-1", "x": 40, "y": 40, "still": still.id, "to": [[230, 150]], "by": "agent",
                                "action": "drag", **more}, held or card_input.Held(), "agent", "drag", 1)

    def test_a_drag_goes_as_a_hand_does_and_what_is_carried_rests_where_it_is_let_go(self):
        """2026-12-24: a card of a task board, let go 40 ms after the press, was dropped nowhere four times of four and told as dragged: the page
        had only just begun to carry it."""
        hands, asked = self.hands(), []
        self.inputs.way = lambda card, by: (hands, True)
        ask = lambda **more: self.inputs.act({"card": "panel-1", "x": 40, "y": 40, "to": [[230, 150]], "by": "agent", "action": "drag", **more},  # noqa: E731
                                             card_input.Held(), "agent", "drag", 1)
        hands.carrying = lambda: (asked.append(list(hands.sent)), 77 if len(asked) > 4 else 0)[1]
        self.assertTrue(ask()["ok"])
        what = [e for e in hands.sent if e != ("move", 40, 40)]
        self.assertEqual((what[0], what[-1]), (("press", 1), ("release", 1)))
        moves = [e[1:] for e in what if e[0] == "move"]
        self.assertEqual(moves[-4:], [(230, 150), (231, 150), (230, 150), (230, 150)])   # there, said twice more, and let go
        self.assertEqual(moves[:-3], sorted(moves[:-3]))
        self.assertTrue(all(math.dist(a, b) < 40 for a, b in zip(moves, moves[1:])), moves)
        # Until the page says that it carries it, it is pulled off its place and no further.
        self.assertEqual({sum(e[0] == "move" for e in sent[sent.index(("press", 1)):]) for sent in asked[1:]}, {1})
        # A page that moves it by itself never says so: it is not waited for long, and nothing more is sent.
        hands.sent.clear()
        hands.carrying, began = lambda: 0, time.monotonic()
        ask()
        self.assertLess(time.monotonic() - began, 1.5)
        self.assertEqual([e for e in hands.sent if e[0] == "move"][-1], ("move", 230, 150))
        hands.sent.clear()
        began = time.monotonic()
        ask(to=[[46, 42]])                                                             # hardly off its place: a slider by a hair
        self.assertLess(time.monotonic() - began, card_input.TAKEN_UP)

    def test_a_drag_whose_end_changes_when_the_button_goes_down_is_called_off_and_not_dropped_there(self):
        hands = self.hands(pressed_now=lambda: setattr(self, "shown", self.changed()))
        self.inputs.way = lambda card, by: (hands, True)
        still = self.stills.keep(self.card, self.base.copy())
        held = card_input.Held()
        with self.assertRaises(cards.Refused) as refused:
            self.drag(still, held)
        self.assertEqual(refused.exception.code, "CHANGED")
        releases = [i for i, e in enumerate(hands.sent) if e == ("release", 1)]
        self.assertEqual(len(releases), 1, hands.sent)
        self.assertEqual(hands.sent[releases[0] - 1], ("move", 40, 40), hands.sent)      # let go where it began
        # Nothing else is sent to call it off (an Escape could close a dialog instead: screens2, 9), and what became of it
        # is said only as far as it is known: its end still shows something else, so whether nothing was dropped is not.
        self.assertEqual([e for e in hands.sent if e[0] in ("key", "keyup")], [])
        self.assertIsNone(refused.exception.facts["dropped"])
        self.assertFalse(held.holds(hands))
        # Even where both ends look like the still afterward, pictures alone cannot prove nothing was dropped (e.g.
        # sortable lists or custom release handlers: Codex screens3 #6). Only acknowledged CALL_OFF guarantees dropped=False.
        self.shown = self.base
        hands = self.hands(pressed_now=lambda: setattr(self, "shown", self.changed()),
                           released_now=lambda: setattr(self, "shown", self.base))
        self.inputs.way = lambda card, by: (hands, True)
        with self.assertRaises(cards.Refused) as refused:
            self.drag(still)
        self.assertIsNone(refused.exception.facts["dropped"])
        # Unchanged, it is dropped where it was asked to.
        self.shown, hands.sent, hands.pressed_now, hands.released_now = self.base, [], None, None
        answer = self.drag(still, held)
        self.assertTrue(answer["ok"])
        self.assertEqual(hands.sent[-2:], [("move", 230, 150), ("release", 1)])

    def test_a_preview_of_what_is_dragged_over_another_target_is_no_target(self):
        """screens2, 4: at the end of a drop the pointer carries a picture of what was taken up; over another target it
        proves nothing of the target."""
        def pressed():
            other = self.changed()
            other.paste(card_view.patch(self.base, 40, 40), (230 - 28, 150 - 28))   # the dragged thing's picture, at the end
            self.shown = other
        hands = self.hands(pressed_now=pressed)
        self.inputs.way = lambda card, by: (hands, True)
        still = self.stills.keep(self.card, self.base.copy())
        with self.assertRaises(cards.Refused) as refused:
            self.drag(still)
        self.assertEqual(refused.exception.code, "CHANGED")
        releases = [i for i, e in enumerate(hands.sent) if e == ("release", 1)]
        self.assertEqual(hands.sent[releases[0] - 1], ("move", 40, 40), hands.sent)
        # By the elements the same: the one at the end is another one, whatever is at the end now that was taken up.
        page = {"accessible": True, "truncated": False, "elements": [
            {"role": "button", "name": "Drag me", "id": "src", "box": [20, 20, 41, 41], "depth": 4},
            {"role": "button", "name": "Folder", "id": "dst", "box": [200, 120, 61, 61], "depth": 4}]}
        about = card_about.About.__new__(card_about.About)
        about.look = lambda card, point=None, **task: {"accessible": True, "element": {"role": "button", "name": "Drag me",
                                                                                      "id": "src"}}
        self.inputs.about = about
        still = self.stills.keep(self.card, self.base.copy(), page=page)
        hands = self.hands()
        self.inputs.way = lambda card, by: (hands, True)
        with self.assertRaises(cards.Refused):
            self.drag(still)
        self.assertNotIn(("press", 1), hands.sent)          # its end is another one already before the press

    def test_a_drawn_stroke_is_let_go_where_it_ends(self):
        """screens2, 9: a stroke changes the place it ends at; drawing is said as such (`gesture`) and is not called off."""
        hands = self.hands(pressed_now=lambda: setattr(self, "shown", self.changed()))
        self.inputs.way = lambda card, by: (hands, True)
        still = self.stills.keep(self.card, self.base.copy())
        answer = self.drag(still, gesture="draw")
        self.assertTrue(answer["ok"])
        self.assertEqual(hands.sent[-2:], [("move", 230, 150), ("release", 1)])
        with self.assertRaises(cards.Refused) as refused:
            self.drag(still, gesture="scribble")
        self.assertEqual(refused.exception.code, "BAD_REQUEST")

    def test_what_a_still_showed_is_asked_again_right_before_the_press(self):
        hands = self.hands()

        def came_on_stage(card, by):                # the window changed while it came on the stage, after the first look
            self.shown = self.changed()
            return hands, True
        self.inputs.way = came_on_stage
        still = self.stills.keep(self.card, self.base.copy())
        with self.assertRaises(cards.Refused) as refused:
            self.inputs.act({"card": "panel-1", "x": 230, "y": 150, "still": still.id, "by": "agent", "action": "click"}, card_input.Held(),
                            "agent", "click", 1)
        self.assertEqual(refused.exception.code, "CHANGED")
        self.assertEqual([e for e in hands.sent if e[0] in ("press", "release")], [])

    def on_the_agent_screen(self, hands):
        self.inputs.way = lambda card, by: (hands, False)
        self.inputs.on_top_there = lambda *a, **k: None
        self.inputs.staged_now = lambda card: True

    def test_what_is_named_is_found_again_when_the_window_grows_before_the_press(self):
        """2026-12-24: a page's window gets the size of its panel in its first second. A button that has no selector was pressed at the
        place it had had in the smaller window: the blank below it got the click, and that was told as done, three times of three."""
        hands = self.hands(nested=False)
        self.on_the_agent_screen(hands)
        self.inputs.reach = lambda hands_, card, x, y: (int(x), int(y))
        hands.origin = lambda wid: (0, 0)
        places, asked = [(100, 60), (120, 90), (120, 90)], []

        def spot(card, name):
            asked.append(name)
            place = places.pop(0) if len(places) > 1 else places[0]
            if len(asked) == 1:                     # the panel sizes the window after the place was told
                self.card = cards.Card(**{**{k: getattr(card, k) for k in ("id", "kind", "owner", "holder", "dir", "extras", "display", "wid", "frame")},
                                          "size": (300, 260), "box": (0, 0, 300, 260)})
            return place, True
        self.inputs.about = type("About", (), {"spot": staticmethod(spot)})()
        ask = {"card": "panel-1", "by": "agent", "action": "click"}
        path = ":1.3:/org/a11y/atspi/accessible/235"
        answer = self.inputs.act({**ask, "path": path}, card_input.Held(), "agent", "click", 1)
        self.assertEqual(answer["at"], [120, 90])
        self.assertEqual([e for e in hands.sent if e[0] != "message"], [("move", 120, 90), ("press", 1), ("release", 1)])
        self.assertEqual(set(asked), {path})
        # A place that was seen in a window of another size is nobody's any more: nothing is sent, and it is said.
        hands.sent.clear()
        with self.assertRaises(cards.Refused) as refused:
            self.inputs.act({**ask, "x": .4, "y": .3, "unit": "fraction", "of": [300, 200]}, card_input.Held(), "agent", "click", 1)
        self.assertEqual((refused.exception.code, refused.exception.facts["size"]), ("RESIZED", [300, 260]))
        self.assertEqual(hands.sent, [])
        self.assertTrue(self.inputs.act({**ask, "x": .4, "y": .3, "unit": "fraction", "of": [300, 260]}, card_input.Held(), "agent", "click", 1)["ok"])

    def test_the_place_is_looked_at_once_the_window_is_where_it_will_be_pressed(self):
        """screens2, 6: a window of the user's larger than the stage is moved to bring the place onto the screen (reach),
        and what is there may change meanwhile (a page reflows): it is looked at after that, right before the press."""
        hands = self.hands(nested=False)
        self.on_the_agent_screen(hands)

        def reach(hands_, card, x, y):
            self.shown = self.changed()
            return int(x), int(y)
        self.inputs.reach = reach
        still = self.stills.keep(self.card, self.base.copy())
        with self.assertRaises(cards.Refused) as refused:
            self.inputs.act({"card": "panel-1", "x": 230, "y": 150, "still": still.id, "by": "agent", "action": "click"},
                            card_input.Held(), "agent", "click", 1)
        self.assertEqual(refused.exception.code, "CHANGED")
        self.assertEqual([e for e in hands.sent if e[0] in ("press", "release")], [])

    def test_a_drags_end_is_read_off_the_screen_with_the_x_server_held_up_to_the_release(self):
        """screens2, 6: nothing can be drawn between the last look at a drag's end and its release."""
        hands = self.hands(nested=False)
        self.on_the_agent_screen(hands)
        self.inputs.reach = lambda hands_, card, x, y: (int(x), int(y))
        still = self.stills.keep(self.card, self.base.copy())
        self.assertTrue(self.drag(still)["ok"])
        what = [e[0] for e in hands.log]
        release = what.index("release")
        self.assertEqual(what[release - 2:release + 2], ["grab", "read", "release", "ungrab"], hands.log)

    def test_a_device_drag_that_is_called_off_sends_the_device_nothing(self):
        """Cancel by closing the owned gesture. No XTEST release or Android Back may follow."""
        from unittest.mock import patch
        import proxy_pointer
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "host.json").write_text(json.dumps({"windows": [7], "calls_off": True}))
            self.card = cards.Card(id="panel-1", kind="app", owner="agent", holder={"who": "agent"}, size=(300, 200),
                                   box=(0, 0, 300, 200), dir=tmp, extras=(), display=None, wid=7, frame=8,
                                   info={"kind": "device"})
            hands = self.hands(nested=False)
            self.on_the_agent_screen(hands)
            self.inputs.reach = lambda hands_, card, x, y: (int(x), int(y))
            still = self.stills.keep(self.card, self.base.copy())
            # Even a legacy host advertising CALL_OFF must not take a guarded press.
            with self.assertRaises(cards.Refused) as refused:
                self.drag(still)
            self.assertEqual(refused.exception.code, "PROXY_VERIFICATION_UNAVAILABLE")
            self.assertEqual(hands.sent, [])
            with patch.object(proxy_pointer, "advertised", return_value=True), patch.object(proxy_pointer, "Client") as client:
                channel = client.return_value
                channel.by, channel.directory, channel.wid, channel.control = "agent", Path(tmp), 7, None
                channel.result.return_value = {"ok": True}
                channel.submit.side_effect = lambda *args, **kwargs: setattr(self, "shown", self.changed())
                with self.assertRaises(cards.Refused) as refused:
                    self.drag(still)
                self.assertEqual(refused.exception.code, "CHANGED")
                self.assertIs(refused.exception.facts["dropped"], False)
                self.assertEqual([c.args[0] for c in channel.submit.call_args_list], ["down", "move"])
                channel.close.assert_called_once()
                self.assertEqual(hands.sent, [])
            (Path(tmp) / "host.json").write_text(json.dumps({"windows": [7]}))
            with self.assertRaises(cards.Refused) as refused:
                self.drag(still)
            self.assertEqual(refused.exception.code, "CANNOT_CALL_OFF")
            self.assertEqual(hands.sent, [])

    def test_a_drags_end_waits_for_a_fresh_picture_only_within_its_own_time(self):
        """screens2, 12: the time a drag's end is waited for (the button down meanwhile) holds every check in it, also a
        host that draws only now and then and does not draw now."""
        def renewed(card, since, within=2.0):
            time.sleep(min(within, 2.0))
            return False
        self.inputs.renewed = renewed
        hands = self.hands()
        self.inputs.way = lambda card, by: (hands, True)
        still = self.stills.keep(self.card, self.base.copy())
        with self.assertRaises(cards.Refused):
            self.drag(still)
        times = {name: at for name, at in hands.log if name in ("press", "release")}
        self.assertLess(times["release"] - times["press"], card_input.TAKEN_UP + card_input.STILL_WAIT + 0.3, hands.log)

    def scroller(self, rows=60, seed=1):
        """A long list, and what of it a window 200 high shows from `top` on."""
        from PIL import Image, ImageDraw
        import random
        rnd = random.Random(seed)
        tall = Image.new("RGB", (300, 40 * rows), (250, 250, 250))
        draw = ImageDraw.Draw(tall)
        for row in range(rows):
            draw.text((10 + rnd.randrange(80), 40 * row + 12), f"row {row} " + "".join(rnd.choice("abcdefghij") for _ in range(12)),
                      fill=(0, 0, 0))
            draw.line([(0, 40 * row), (300, 40 * row)], fill=(200, 200, 200))
        return tall

    def test_a_long_scroll_goes_on_only_in_the_scroller_it_was_aimed_at(self):
        """screens2, 7: a scroll tied to a still goes batch by batch; one that finds something else in the scroller's place
        (a list that closed, a pane that moved over) stops there."""
        lists = {"tall": self.scroller(), "top": 0}

        def wheel(number):
            lists["top"] += 40 if number == 5 else -40
            self.shown = lists["tall"].crop((0, lists["top"], 300, lists["top"] + 200))
        self.shown = lists["tall"].crop((0, 0, 300, 200))
        hands = self.hands(wheel=wheel)
        self.inputs.way = lambda card, by: (hands, True)
        self.inputs.about = self.about({})
        self.inputs.about.look = lambda *args, **kw: {"element": {"role": "button", "id": f"row-{lists['top'] // 40}"}}
        still = self.stills.keep(self.card, self.shown.copy())
        answer = self.inputs.act({"card": "panel-1", "x": 150, "y": 100, "still": still.id, "amount": 9, "by": "agent",
                                  "action": "scroll"}, card_input.Held(), "agent", "scroll", 1)
        self.assertTrue(answer["ok"])
        self.assertEqual(hands.sent.count(("press", 5)), 9)
        # The list closes after the first batch: what is under the pointer then is another one, and gets nothing.
        lists["tall"], lists["top"] = self.scroller(), 0
        self.shown = lists["tall"].crop((0, 0, 300, 200))
        still = self.stills.keep(self.card, self.shown.copy())
        other = self.scroller(seed=2)

        def closes(number):
            wheel(number)
            if hands.sent.count(("press", 5)) == card_input.TICKS_AT_ONCE:
                lists["tall"], lists["top"] = other, 0
                self.shown = other.crop((0, 0, 300, 200))
        hands = self.hands(wheel=closes)
        self.inputs.way = lambda card, by: (hands, True)
        with self.assertRaises(cards.Refused) as refused:
            self.inputs.act({"card": "panel-1", "x": 150, "y": 100, "still": still.id, "amount": 9, "by": "agent",
                             "action": "scroll"}, card_input.Held(), "agent", "scroll", 1)
        self.assertEqual(refused.exception.code, "CHANGED")
        self.assertEqual(hands.sent.count(("press", 5)), card_input.TICKS_AT_ONCE)

    def about(self, now):
        about = card_about.About.__new__(card_about.About)
        about.look = lambda card, **task: {"accessible": True, "element": now}
        return about

    def test_a_name_tells_what_a_place_is_in_and_never_what_is_there(self):
        frame = {"role": "application", "name": "the live one", "box": [0, 0, 300, 200], "depth": 3}
        page = {"accessible": True, "truncated": False, "elements": [frame]}
        within = {"role": "application", "name": "the live one", "within": True}
        # A canvas without a name in a named frame: the name says which frame, the pictures what is there.
        self.assertIsNone(self.about(within).same_at(self.card, page, 230, 150))
        # The frame itself (its canvas says nothing of itself), or another frame put in its place under the same name.
        self.assertIsNone(self.about({"role": "application", "name": "the live one"}).same_at(self.card, page, 230, 150))
        self.assertIs(self.about({"role": "application", "name": "another"}).same_at(self.card, page, 230, 150), False)
        # An id the still has is that element's: without it, it is another one, whatever it is called.
        ok = {"role": "button", "name": "OK", "id": "ok", "box": [200, 120, 60, 60], "depth": 4}
        buttons = {"accessible": True, "truncated": False, "elements": [ok]}
        self.assertIs(self.about({"role": "button", "name": "OK"}).same_at(self.card, buttons, 230, 150), False)
        self.assertIs(self.about({"role": "button", "name": "OK", "id": "ok"}).same_at(self.card, buttons, 230, 150), True)
        self.assertIs(self.about({"role": "button", "name": "Cancel", "id": "ok"}).same_at(self.card, buttons, 230, 150), False)
        # The list leaves the id of a part with parts out; the question at a point has it.
        listed = {"accessible": True, "truncated": False, "elements": [{**ok, "id": None}]}
        self.assertIs(self.about({"role": "button", "name": "OK", "id": "ok"}).same_at(self.card, listed, 230, 150), True)

    def test_a_stable_accessible_object_is_not_rejected_for_different_traversal_paths(self):
        was = {"role": "button", "name": "Button 7", "id": "w7", "atspi_path": ":1.0:/accessible/151",
               "path": "list/document[7]/button", "box": [200, 120, 60, 60]}
        page = {"accessible": True, "truncated": False, "elements": [was]}
        now = {**was, "path": "point/document/button[7]"}
        self.assertIs(self.about(now).same_at(self.card, page, 230, 150), True)
        self.assertIs(self.about({**now, "atspi_path": ":1.0:/accessible/other"}).same_at(self.card, page, 230, 150), False)

    def test_the_same_object_where_it_was_is_the_same_thing_whatever_parents_it_is_reached_by(self):
        """2026-12-24: every click by its place on 添加闹钟 of gnome-clocks, and on six of the eighteen controls of the system
        monitor, was refused as a changed window: the list and the question at a point come to them by other parents."""
        was = {"role": "button", "name": "添加闹钟(L)…", "atspi_path": ":1.0:/org/gnome/clocks/a11y/42e797d1_5f43", "path": "group[0]/group[0]/button[1]",
               "box": [200, 120, 60, 60]}
        page = {"accessible": True, "truncated": False, "elements": [was]}
        now = {**was, "path": "group[0]/group/button[1]"}
        self.assertIs(self.about(now).same_at(self.card, page, 230, 150), True)
        for other in ({"name": "删除"}, {"atspi_path": ":1.0:/org/gnome/clocks/a11y/42e797d1_5f44"}, {"box": [200, 100, 60, 60]}, {"role": "link"}):
            self.assertIs(self.about({**now, **other}).same_at(self.card, page, 230, 150), False, other)
        self.assertIsNone(self.about({**now, "role": "spinbutton"}).same_at(self.card, {**page, "elements": [{**was, "role": "spinbutton"}]}, 230, 150))

    def test_what_a_press_does_on_a_field_or_a_slider_is_for_the_pictures_to_say(self):
        """screens2, 8: a textbox under the same id and name has other text where the still showed some (a drag selects
        another range), a slider another range: their names say which one, the pictures what is at the place."""
        editor = {"role": "textbox", "name": "Body", "id": "body", "text": "Hello world", "box": [200, 120, 60, 60], "depth": 4}
        page = {"accessible": True, "truncated": False, "elements": [editor]}
        self.assertIsNone(self.about({**editor, "text": "Oh. Hello world"}).same_at(self.card, page, 230, 150))
        slider = {"role": "slider", "name": "Volume", "id": "vol", "box": [200, 120, 60, 60], "depth": 4}
        page = {"accessible": True, "truncated": False, "elements": [slider]}
        self.assertIsNone(self.about(slider).same_at(self.card, page, 230, 150))
        self.assertIs(self.about({**slider, "name": "Balance"}).same_at(self.card, page, 230, 150), False)
        words = {"accessible": True, "truncated": False,
                 "elements": [{"role": "paragraph", "text": "Hello", "box": [200, 120, 60, 60], "depth": 4}]}
        self.assertIsNone(self.about({"role": "paragraph", "text": "Hello"}).same_at(self.card, words, 230, 150))

    def test_what_lies_on_top_is_told_by_the_pictures_not_by_the_list(self):
        """2026-12-24: a click on a bubble over a button, a heading in a large link, the bullet of a list was "the window changed", with
        nothing changed: the list knows what is where, and not which of it is on top."""
        button = {"role": "button", "name": "发送", "atspi_path": ":1.0:/accessible/1", "box": [200, 100, 160, 100], "depth": 4}
        notice = {"role": "text", "name": "已保存", "atspi_path": ":1.0:/accessible/2", "box": [190, 90, 400, 200], "depth": 2}
        page = {"elements": [notice, button]}
        self.assertIsNone(self.about(notice).same_at(self.card, page, 230, 150))
        for more in ({"box": [190, 95, 400, 200]}, {"name": "未保存"}, {"atspi_path": ":1.0:/accessible/3"}):      # another one, or elsewhere
            self.assertIs(self.about({**notice, **more}).same_at(self.card, page, 230, 150), False, more)
        for bare in ({"role": "group", "name": "", "text": "提示气泡"}, {"role": "list", "name": ""}, {"role": "text", "name": ""}, {"role": "group", "name": "工具栏"}):
            self.assertIsNone(self.about({**bare, "atspi_path": ":1.0:/accessible/9", "box": [180, 80, 300, 200]}).same_at(self.card, page, 230, 150), bare)
        self.assertIs(self.about({"role": "button", "name": "", "atspi_path": ":1.0:/accessible/9"}).same_at(self.card, page, 230, 150), False)

    def test_a_web_still_must_outlast_one_paint_without_a_control(self):
        from unittest.mock import patch
        self.card.kind = "web"
        frame = {"role": "application", "name": "stream", "box": [0, 0, 300, 200]}
        self.inputs.about = self.about({**frame, "within": True})
        hands = self.hands()
        self.inputs.way = lambda card, by: (hands, True)
        for elements in ([frame], []):
            self.shown = self.base
            still = self.stills.keep(self.card, self.base.copy(), page={"accessible": True, "elements": elements})
            def paint(delay):
                if delay >= card_input.SETTLE:
                    self.shown = self.changed()
            with patch.object(card_input.time, "sleep", side_effect=paint), self.assertRaises(cards.Refused) as refusal:
                self.inputs.act({"card": "panel-1", "x": 230, "y": 150, "still": still.id, "by": "agent", "action": "click"},
                                card_input.Held(), "agent", "click", 1)
            self.assertEqual(refusal.exception.code, "CHANGED")
            self.assertEqual(hands.sent, [])

    def test_an_identified_web_control_does_not_wait_for_an_extra_paint(self):
        from unittest.mock import patch
        self.card.kind = "web"
        button = {"role": "button", "id": "ok", "box": [200, 120, 60, 60]}
        self.inputs.about = self.about(button)
        still = self.stills.keep(self.card, self.base.copy(), page={"accessible": True, "elements": [button]})
        with patch.object(card_input.time, "sleep") as delay:
            self.assertTrue(self.inputs.still_there(self.card, still, card_view.patch(self.base, 230, 150), 230, 150))
        delay.assert_not_called()

    def test_a_click_on_a_named_live_picture_that_shows_something_else_now_is_refused(self):
        hands = self.hands()
        self.inputs.way = lambda card, by: (hands, True)
        page = {"accessible": True, "truncated": False,
                "elements": [{"role": "application", "name": "the live one", "box": [0, 0, 300, 200], "depth": 3}]}
        self.inputs.about = self.about({"role": "application", "name": "the live one", "within": True})
        still = self.stills.keep(self.card, self.base.copy(), page=page)
        self.shown = self.changed()                 # the watch's screen turned a page: the frame and its name stay
        with self.assertRaises(cards.Refused) as refused:
            self.inputs.act({"card": "panel-1", "x": 230, "y": 150, "still": still.id, "by": "agent", "action": "click"}, card_input.Held(),
                            "agent", "click", 1)
        self.assertEqual(refused.exception.code, "CHANGED")
        self.assertEqual(hands.sent, [])
        self.shown = self.base                      # it shows the same: clicked
        answer = self.inputs.act({"card": "panel-1", "x": 230, "y": 150, "still": still.id, "by": "agent", "action": "click"}, card_input.Held(),
                                 "agent", "click", 1)
        self.assertTrue(answer["ok"])
        self.assertEqual(hands.sent, [("move", 230, 150), ("press", 1), ("release", 1)])

    def test_what_is_kept_under_what_came_over_it(self):
        from PIL import ImageDraw
        before = card_view.patch(self.base, 230, 150)
        lit = self.base.copy()
        ImageDraw.Draw(lit).line([(215, 125), (250, 170)], fill=(40, 40, 200), width=3)     # a stroke over it
        self.assertTrue(card_view.kept(before, card_view.patch(lit, 230, 150)))
        self.assertFalse(card_view.kept(before, card_view.patch(self.changed(), 230, 150)))
