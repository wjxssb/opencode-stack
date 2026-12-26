"""A program that keeps one copy, opened from the side panel while it runs on the desktop: the card is that window, mirrored
(2026-11-28). Through the feed as the panel speaks it, on real X servers. Run it with ./sealed.sh."""
import json, os, shutil, subprocess, sys, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from testkit import sealed_only  # noqa: E402
from test_cards_host import WithLab  # noqa: E402


@sealed_only
class MirroredPrograms(WithLab):
    # Three keys lent at once at most on the desktop: a text of more characters than that has to wait for keys given back.
    OPTIONS = {"desktop": True, "env": {"OPENCODE_MIRROR_LEND_MOST": "3"}}

    def setUp(self):
        super().setUp()
        self.log = self.lab.tmp / f"wechat-{time.monotonic_ns()}.jsonl"
        self.argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), "微信", "2266cc", str(self.log), "500x400", "--class=wechat", "--single",
                     "--focus-reset"]
        self.ended.append(self.lab.start(self.argv, env={"DISPLAY": self.lab.desk}))
        self.lab.until(lambda: self.log.exists() and "start" in self.log.read_text(), 10, "WeChat on the desktop")

    def events(self, what):
        return [r for r in map(json.loads, self.log.read_text().splitlines()) if r.get("what") == what]

    def another_program(self, name, title, colour):
        """A program of its own beside WeChat (the stand-ins are one script, so they would count as one program: a copy of
        it is another), started on the desktop: (argv, its start records)."""
        script = self.lab.tmp / f"{name}_window.py"
        if not script.exists():
            script.write_bytes((HERE / "testkit_window.py").read_bytes())
        log = self.lab.tmp / f"{name}-{time.monotonic_ns()}.jsonl"
        argv = [sys.executable, "-B", str(script), title, colour, str(log), "400x300", f"--class={name}"]
        self.ended.append(self.lab.start(argv, env={"DISPLAY": self.lab.desk}))
        starts = lambda: [r for r in map(json.loads, log.read_text().splitlines()) if r["what"] == "start"] if log.exists() else []   # noqa: E731
        self.lab.until(starts, 10, f"{name}'s window")
        return argv, starts

    def test_the_running_copy_is_shown_and_operated_not_started_twice(self):
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400], session="ses_me")
        self.assertTrue(answer["ok"], answer)
        self.assertTrue(answer.get("mirror"))
        card = answer["card"]
        self.addCleanup(self.lab.ask, op="close", card=card["id"], force=True)
        self.assertEqual((card["kind"], card["source"], card["owner"], card["holder"]["who"]), ("app", "panel", "user", "user"))
        self.assertEqual(len(self.events("start")), 1, "no second copy was started")
        # Not started again at all: its window is taken as it is (Codex on the OpenCode Watch side, 2026-11-29).
        self.assertEqual(self.events("handed"), [], "the program was not started a second time")
        # Its picture is the desktop window's.
        self.lab.until(lambda: self.lab.still(card["id"])[1].getpixel((250, 200)) == (0x22, 0x66, 0xCC), 10, "its pixels")
        # A click in the card is a click in the window on the desktop, at the same place.
        self.lab.until(lambda: self.lab.ask(op="pointer", card=card["id"], x=100, y=80, action="click")["ok"], 10, "a click")
        press = self.lab.until(lambda: self.events("press"), 10, "the press on the desktop")[-1]
        self.assertEqual((press["x"], press["y"]), (100, 80))
        # Closing the card closes the mirror, never the program.
        self.assertTrue(self.lab.ask(op="close", card=card["id"])["closed"])
        time.sleep(0.5)
        self.assertEqual(self.events("close"), [])

    def keymap_has(self, char):
        from Xlib import display
        d = display.Display(self.lab.desk)
        try:
            low, high = d.display.info.min_keycode, d.display.info.max_keycode
            return any(0x01000000 + ord(char) in row or ord(char) in row for row in d.get_keyboard_mapping(low, high - low + 1))
        finally:
            d.close()

    def test_text_the_panel_types_arrives_whole(self):
        # Typed as the panel types (card_input): characters no key of either keyboard has (Chinese, €) are lent a key on
        # the desktop, which keeps it a moment after it is let go of (a program reads the map when it handles the key).
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        # Eight characters no key has, three keys to lend: none is lost, they wait for keys given back (Codex on PR 58).
        text = "aB 中文€你好世界再"
        self.lab.until(lambda: self.lab.ask(op="text", card=card, text=text)["ok"], 10, "typed")
        typed = lambda: "".join(k["char"] if len(k["char"]) == 1 else (" " if k["char"] == "space" else "") for k in self.events("key"))   # noqa: E731
        self.lab.until(lambda: typed().endswith(text), 20, f"{text} in the window on the desktop")
        self.assertTrue(self.keymap_has("再"), "the last lent key still holds its character right after")
        self.lab.until(lambda: not any(self.keymap_has(c) for c in "中文你好世界再"), 6, "the lent keys given back a moment later")

    def test_it_is_opened_from_the_folder_asked_for(self):
        # With a file it is opened the way the desktop opens it (the running copy is handed the file), from the folder asked
        # for: a file named relative to it is found there.
        folder = self.lab.tmp / "project"
        folder.mkdir(exist_ok=True)
        # Another program in front: the hand-over brings WeChat's window to the front, which is how it is known.
        _, other = self.another_program("notes", "笔记", "885522")
        self.lab.until(lambda: self.desktop_active() == other()[0]["wid"], 10, "the other program in front")
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400], cwd=str(folder),
                              files=["note.txt"])
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        self.assertEqual(self.events("handed")[-1]["cwd"], str(folder))

    def test_a_splash_before_the_window_is_not_taken_for_it(self):
        # The open brings a splash first, then the window: the card is the window, and stays (Codex on PR 58, fifth review).
        log = self.lab.tmp / f"splashy-{time.monotonic_ns()}.jsonl"
        argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), "启动画面", "338844", str(log), "400x300", "--class=splashy", "--splash"]
        self.ended.append(self.lab.start(argv, env={"DISPLAY": self.lab.desk}))
        self.lab.until(lambda: log.exists() and '"start"' in log.read_text(), 10, "the first copy")
        # With a file: it is opened again (a program that opens a window per file).
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="启动画面", size=[400, 300], files=["a.txt"])
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        starts = [r for r in map(json.loads, log.read_text().splitlines()) if r["what"] == "start"]
        splashes = [r["wid"] for r in map(json.loads, log.read_text().splitlines()) if r["what"] == "splash"]
        shown = json.loads(next(Path(self.lab.tmp).rglob(f"{answer['card']['id']}/host.json")).read_text())["mirror"]["window"]
        self.assertNotIn(shown, splashes)
        self.assertEqual(shown, starts[-1]["wid"])
        time.sleep(1.5)
        self.assertTrue(any(c["id"] == answer["card"]["id"] for c in self.lab.cards().values()), "the card is still there")

    def test_its_clipboard_is_the_desktops(self):
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        self.assertTrue(self.lab.ask(op="clipboard", card=card, action="set", text="你好 mirror")["ok"])
        import subprocess
        got = subprocess.run(["xclip", "-selection", "clipboard", "-o"], env={**self.lab.env, "DISPLAY": self.lab.desk},
                             capture_output=True, text=True, timeout=5).stdout
        self.assertEqual(got, "你好 mirror")

    def test_a_new_window_the_open_brings_is_the_one_shown(self):
        # A program that opens a window per start, asked to open a file (a file opened in a running LibreOffice): the card
        # is the new window, not the one that was in front before.
        log = self.lab.tmp / f"writer-{time.monotonic_ns()}.jsonl"
        argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), "文档", "aa8822", str(log), "400x300", "--class=writer"]
        self.ended.append(self.lab.start(argv, env={"DISPLAY": self.lab.desk}))
        first = self.lab.until(lambda: [r for r in map(json.loads, log.read_text().splitlines()) if r["what"] == "start"] if log.exists() else None,
                               10, "the first window")[0]["wid"]
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="文档", size=[400, 300], files=["report.txt"])
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        starts = [r for r in map(json.loads, log.read_text().splitlines()) if r["what"] == "start"]
        self.assertEqual(len(starts), 2)
        shown = json.loads(next(Path(self.lab.tmp).rglob(f"{answer['card']['id']}/host.json")).read_text())["mirror"]["window"]
        self.assertNotEqual(shown, first)
        self.assertEqual(shown, starts[1]["wid"])

    def desktop_active(self):
        from Xlib import X, display
        d = display.Display(self.lab.desk)
        try:
            value = d.screen().root.get_full_property(d.intern_atom("_NET_ACTIVE_WINDOW"), X.AnyPropertyType)
            return int(value.value[0]) if value and len(value.value) else 0
        finally:
            d.close()

    def shown(self, card):
        return json.loads(next(Path(self.lab.tmp).rglob(f"{card}/host.json")).read_text())["mirror"]["window"]

    def test_a_program_that_takes_a_second_start_is_shown_not_started_again(self):
        # A program that opens a second copy when it is started again (Blender, an editor): opened from the panel without
        # a file while its window is on the desktop, that window is the card and nothing is started; it comes to the front
        # (Codex on the OpenCode Watch side, 2026-11-29: P1).
        argv, starts = self.another_program("editor", "编辑器", "aa8822")
        first = starts()[0]["wid"]
        wechat = self.events("start")[0]["wid"]
        self.lab.until(lambda: self.desktop_active() == first, 10, "the editor in front (it came last)")
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="编辑器", size=[400, 300])
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        self.assertEqual(self.shown(answer["card"]["id"]), first)
        time.sleep(1.0)
        self.assertEqual(len(starts()), 1, "no second copy")
        # WeChat, behind it, opened from the panel: its window comes to the front on the desktop, still started once.
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        self.assertEqual(self.shown(answer["card"]["id"]), wechat)
        self.lab.until(lambda: self.desktop_active() == wechat, 10, "WeChat brought to the front")
        self.assertEqual((len(self.events("start")), self.events("handed")), (1, []))

    def test_two_opens_at_once_are_one_card(self):
        # The panel and the watch open the same running program at the same moment: one card, given to both (Codex on the
        # OpenCode Watch side, 2026-11-29: P2, open or attach in one step).
        one, two = self.lab.client(), self.lab.client()
        for client in (one, two):
            client.send(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        first, second = one.take()[0], two.take()[0]
        self.assertTrue(first["ok"] and second["ok"], (first, second))
        self.addCleanup(self.lab.ask, op="close", card=first["card"]["id"], force=True)
        self.assertEqual(first["card"]["id"], second["card"]["id"], (first, second))
        self.assertEqual(sorted(bool(a.get("attached")) for a in (first, second)), [False, True])
        self.assertTrue(first.get("mirror") and second.get("mirror"))
        mirrors = [c for c in self.lab.cards().values() if c["title"] == "微信" and c["owner"] == "user"]
        self.assertEqual(len(mirrors), 1, mirrors)
        # Opened again afterwards: the same card, still one host.
        again = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertEqual((again.get("card") or {}).get("id"), first["card"]["id"], again)
        self.assertTrue(again.get("attached"))
        wechat = self.events("start")[0]["wid"]
        shown = [f for f in Path(self.lab.tmp).rglob("*/card.json")
                 if json.loads(f.read_text()).get("mirror") and json.loads(f.read_text()).get("desktop_window") == wechat]
        self.assertEqual(len(shown), 1, "one mirror of the window")
        self.assertEqual(len(self.events("start")), 1)

    def viewable(self, wid):
        from Xlib import X, display
        d = display.Display(self.lab.desk)
        try:
            return d.create_resource_object("window", wid).get_attributes().map_state == X.IsViewable
        except Exception:  # noqa: BLE001
            return False
        finally:
            d.close()

    def minimize(self, wid):
        from Xlib import X, display, protocol
        d = display.Display(self.lab.desk)
        try:
            d.screen().root.send_event(protocol.event.ClientMessage(window=d.create_resource_object("window", wid),
                                                                    client_type=d.intern_atom("WM_CHANGE_STATE"),
                                                                    data=(32, [3, 0, 0, 0, 0])),    # 3: IconicState
                                       event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            d.sync()
        finally:
            d.close()

    def test_a_card_given_back_brings_its_minimized_window_back(self):
        # Minimized on the desktop after its card came, opened from the panel again: the same card, and the window is shown
        # again and in front, so the card is live, not its last picture (Codex on PR 61).
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        wechat = self.events("start")[0]["wid"]
        self.lab.until(lambda: self.lab.still(card)[1].getpixel((250, 200)) == (0x22, 0x66, 0xCC), 10, "its pixels")
        self.minimize(wechat)
        self.lab.until(lambda: not self.viewable(wechat), 10, "WeChat minimized on the desktop")
        again = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertEqual(((again.get("card") or {}).get("id"), again.get("attached")), (card, True), again)
        self.lab.until(lambda: self.viewable(wechat), 10, "WeChat shown again on the desktop")
        self.lab.until(lambda: self.desktop_active() == wechat, 10, "WeChat in front")
        self.assertEqual((len(self.events("start")), self.events("handed")), (1, []))

    def test_a_copy_through_the_key_pad_copies_what_the_drag_selected(self):
        # The OpenCode Watch on the user's WeChat (2026-11-29): a drag selects a bubble, the key pad opens, 复制 sends Ctrl+C,
        # always more than a second later. WeChat brought to the front again in between moves its focus to the empty message
        # box (the stand-in does: --focus-reset), so it stays in front while the user is at it.
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        wechat = self.events("start")[0]["wid"]
        _, other = self.another_program("notes", "笔记", "885522")       # the user's own window in front meanwhile
        self.lab.until(lambda: self.desktop_active() == other()[0]["wid"], 10, "the other program in front")
        self.lab.until(lambda: self.lab.ask(op="pointer", card=card, x=100, y=80, action="drag", to=[[160, 85], [220, 90]])["ok"],
                       10, "a drag")
        released = self.lab.until(lambda: self.events("release"), 10, "the drag on the desktop")[-1]["t"]
        time.sleep(1.6)
        self.assertEqual(self.desktop_active(), wechat, "WeChat stays in front between the inputs")
        self.lab.until(lambda: self.lab.ask(op="key", card=card, key="ctrl+c")["ok"], 10, "Ctrl+C from the key pad")
        copied = self.lab.until(lambda: self.events("copied"), 10, "Ctrl+C in WeChat")[-1]
        self.assertEqual(copied["text_focus"], "bubble", "Ctrl+C reached what the drag selected, not the message box")
        self.assertEqual([r for r in self.events("focus_reset") if r["t"] > released], [])
        # Closing the card puts the user's own window back in front.
        self.assertTrue(self.lab.ask(op="close", card=card)["closed"])
        self.lab.until(lambda: self.desktop_active() == other()[0]["wid"], 5, "the user's window in front again")

    def test_an_open_that_does_not_say_whose_it_is_is_not_mirrored(self):
        # Fail closed: only an open the panel says is the user's reaches the user's running program (audit).
        answer = self.lab.ask(op="open_app", argv=self.argv, title="微信", size=[500, 400])
        self.assertFalse(answer.get("mirror"), answer)
        if answer.get("ok"):
            self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)

    def test_the_agent_never_reads_the_desktops_clipboard_through_a_mirror(self):
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        self.assertTrue(self.lab.ask(op="hand_over", card=card, session="ses_agent")["ok"])
        got = self.lab.ask(op="clipboard", card=card, action="get", by="agent")
        self.assertEqual((got.get("ok"), got.get("code")), (False, "NOT_FOR_AGENT"), got)

    def test_a_program_not_running_is_started_on_the_desktop_and_shown_there(self):
        # 2026-11-29, the user: a program the Watch or the panel opens is the desktop's one copy, also when it is not
        # running yet: started on the desktop (seen on the PC, ended like any of the user's programs), its window the card.
        log = self.lab.tmp / f"notes-{time.monotonic_ns()}.jsonl"
        script = self.lab.tmp / "notes_window.py"
        script.write_bytes((HERE / "testkit_window.py").read_bytes())
        argv = [sys.executable, "-B", str(script), "便签", "aa3377", str(log), "400x300", "--class=notes"]
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="便签", size=[400, 300])
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        self.assertTrue(answer.get("mirror"), answer)
        starts = [r for r in map(json.loads, log.read_text().splitlines()) if r["what"] == "start"]
        self.assertEqual(len(starts), 1)
        # Its window is on the desktop, and that window is the card.
        from Xlib import display
        d = display.Display(self.lab.desk)
        try:
            self.assertIsNotNone(d.create_resource_object("window", starts[0]["wid"]).get_geometry())
        finally:
            d.close()
        shown = json.loads(next(Path(self.lab.tmp).rglob(f"{answer['card']['id']}/host.json")).read_text())["mirror"]["window"]
        self.assertEqual(shown, starts[0]["wid"])
        self.lab.until(lambda: self.lab.still(answer["card"]["id"])[1].getpixel((200, 150)) == (0xAA, 0x33, 0x77), 10, "its pixels")
        # Closing the card leaves the program on the desktop.
        self.assertTrue(self.lab.ask(op="close", card=answer["card"]["id"])["closed"])
        time.sleep(0.5)
        self.assertEqual([r for r in map(json.loads, log.read_text().splitlines()) if r["what"] == "close"], [])

    def test_its_host_copies_the_window_only_while_someone_watches(self):
        # 2026-11-29, the user: a mirror card's host draws the desktop window only while the card is watched
        # (card_watch.py); unwatched, the window's changes wait until someone looks. Read straight from the agent screen.
        import card_watch
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        directory = next(Path(self.lab.tmp).rglob(f"{card}/card.json")).parent

        def colour():
            image = self.lab.window_image(self.lab.card(card)["xid"])
            return image.getpixel((image.width // 2, image.height // 2))
        self.lab.until(lambda: colour() == (0x22, 0x66, 0xCC), 10, "its pixels")
        (directory / card_watch.NAME).unlink(missing_ok=True)
        time.sleep(card_watch.WATCHED_FOR + 1)
        # The window changes on the desktop (a press there changes its colour), not through the card.
        from Xlib import X, display
        from Xlib.ext import xtest
        start = [r for r in self.events("start")][-1]
        d = display.Display(self.lab.desk)
        try:
            w = d.create_resource_object("window", start["wid"])
            at = w.translate_coords(d.screen().root, 0, 0)
            xtest.fake_input(d, X.MotionNotify, x=-at.x + 250, y=-at.y + 200)
            xtest.fake_input(d, X.ButtonPress, 1)
            xtest.fake_input(d, X.ButtonRelease, 1)
            d.sync()
        finally:
            d.close()
        self.lab.until(lambda: self.events("press"), 5, "the press on the desktop")
        time.sleep(2.5)
        self.assertEqual(colour(), (0x22, 0x66, 0xCC), "unwatched, the card keeps its last picture")
        self.assertEqual(self.lab.ask(op="watching", card=card).get("ok"), True)
        self.lab.until(lambda: colour() != (0x22, 0x66, 0xCC), 2.0, "the window as it is now, once watched")

    def test_a_click_on_an_old_still_of_an_unwatched_card_is_checked_against_the_window_now(self):
        # Codex on pull request 68: a click tied to a still is refused when the window changed there (CHANGED); for a card
        # nobody watched, that check must see the window as it is now, not the host's picture from before.
        import card_watch
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        directory = next(Path(self.lab.tmp).rglob(f"{card}/card.json")).parent
        self.lab.until(lambda: self.lab.window_image(self.lab.card(card)["xid"]).getpixel((250, 200)) == (0x22, 0x66, 0xCC), 10,
                       "its pixels")
        still = self.lab.ask(op="still", card=card)
        self.assertTrue(still.get("ok"), still)
        (directory / card_watch.NAME).unlink(missing_ok=True)
        time.sleep(card_watch.WATCHED_FOR + 1)
        from Xlib import X, display
        from Xlib.ext import xtest
        start = self.events("start")[-1]
        d = display.Display(self.lab.desk)
        try:
            w = d.create_resource_object("window", start["wid"])
            at = w.translate_coords(d.screen().root, 0, 0)
            xtest.fake_input(d, X.MotionNotify, x=-at.x + 250, y=-at.y + 200)
            xtest.fake_input(d, X.ButtonPress, 1)
            xtest.fake_input(d, X.ButtonRelease, 1)
            d.sync()
        finally:
            d.close()
        self.lab.until(lambda: len(self.events("press")) == 1, 5, "the press on the desktop")
        # (Codex on CARDWATCH-9: 'watching' just before the click is no proof the host drew the change.)
        self.assertTrue(self.lab.ask(op="watching", card=card).get("ok"))
        clicked = self.lab.ask(op="pointer", card=card, still=still["still"], x=250, y=200, action="click")
        self.assertEqual(clicked.get("code"), "CHANGED", clicked)
        time.sleep(0.5)
        self.assertEqual(len(self.events("press")), 1, "nothing reached the window")

    def test_what_an_agent_opens_never_reaches_the_users_running_program(self):
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="agent")
        self.assertFalse(answer.get("mirror"))
        if answer.get("ok"):
            self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        else:
            self.assertEqual(answer["error"]["code"] if isinstance(answer.get("error"), dict) else answer.get("code"), "RUNNING", answer)



@sealed_only
class MirroredWithOneKey(MirroredPrograms):
    """One key lent at a time on the desktop: a character typed again after its key was given to another is that
    character, not the other (Codex on pull request 58, fourth review)."""
    OPTIONS = {"desktop": True, "env": {"OPENCODE_MIRROR_LEND_MOST": "1"}}

    test_the_running_copy_is_shown_and_operated_not_started_twice = None
    test_text_the_panel_types_arrives_whole = None
    test_it_is_opened_from_the_folder_asked_for = None
    test_its_clipboard_is_the_desktops = None
    test_a_new_window_the_open_brings_is_the_one_shown = None
    test_a_splash_before_the_window_is_not_taken_for_it = None
    test_what_an_agent_opens_never_reaches_the_users_running_program = None
    test_a_program_that_takes_a_second_start_is_shown_not_started_again = None
    test_two_opens_at_once_are_one_card = None
    test_a_card_given_back_brings_its_minimized_window_back = None
    test_a_copy_through_the_key_pad_copies_what_the_drag_selected = None

    def test_characters_waiting_for_a_key_do_not_keep_the_host_busy(self):
        # Six characters no key has, one key to lend: each waits about 1.5 s for the one before to be given back; the host
        # sleeps meanwhile (Codex on pull request 58, fifth review).
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        host = json.loads(next(Path(self.lab.tmp).rglob(f"{card}/host.json")).read_text())["pid"]

        def cpu():
            fields = Path(f"/proc/{host}/stat").read_text().rsplit(")", 1)[1].split()
            return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
        before, began = cpu(), time.monotonic()
        self.lab.until(lambda: self.lab.ask(op="text", card=card, text="山水花鸟鱼虫")["ok"], 10, "typed")
        typed = lambda: "".join(k["char"] for k in self.events("key") if len(k["char"]) == 1)   # noqa: E731
        self.lab.until(lambda: typed().endswith("山水花鸟鱼虫"), 30, "all six on the desktop")
        used, took = cpu() - before, time.monotonic() - began
        self.assertLess(used, 0.25 * took, f"{used:.2f} s of CPU in {took:.1f} s")

    def test_what_waits_is_not_typed_once_control_changes_hands(self):
        # Characters waiting for a lent key belong to whoever held the card when they were typed: handed to an agent
        # meanwhile, the rest is dropped (Codex on pull request 58, eighth review).
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        typed = lambda: "".join(k["char"] for k in self.events("key") if len(k["char"]) == 1)   # noqa: E731
        self.lab.until(lambda: self.lab.ask(op="text", card=card, text="山水花鸟鱼虫")["ok"], 10, "typed")
        self.lab.until(lambda: len(typed()) >= 1, 10, "the first character")
        self.assertTrue(self.lab.ask(op="hand_over", card=card, session="ses_other")["ok"])
        time.sleep(6.0)
        self.assertLess(len(typed()), 6, typed())

    def test_a_character_again_after_its_key_went_to_another(self):
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        self.lab.until(lambda: self.lab.ask(op="text", card=card, text="中文中")["ok"], 10, "typed")
        typed = lambda: "".join(k["char"] for k in self.events("key") if len(k["char"]) == 1)   # noqa: E731
        self.lab.until(lambda: len(typed()) >= 3, 20, "three characters on the desktop")
        self.assertEqual(typed()[-3:], "中文中")


@sealed_only
class TrayPrograms(WithLab):
    """A program that runs only in the tray: no window on the desktop (Codex on the OpenCode Watch side, 2026-11-29: P2)."""
    OPTIONS = {"desktop": True, "desktop_bus": True}

    def program(self, title, *more):
        log = self.lab.tmp / f"{title}-{time.monotonic_ns()}.jsonl"
        argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), title, "2288aa", str(log), "400x300", f"--class={title}", *more]
        self.ended.append(self.lab.start(argv, env={"DISPLAY": self.lab.desk, "DBUS_SESSION_BUS_ADDRESS": self.lab.desk_bus}))
        rows = lambda what: [r for r in map(json.loads, log.read_text().splitlines()) if r["what"] == what] if log.exists() else []   # noqa: E731
        self.lab.until(lambda: rows("start"), 10, f"{title} running")
        return argv, rows

    def test_its_tray_icon_shows_its_window_and_that_is_the_card(self):
        argv, rows = self.program("tray", "--tray")
        self.lab.until(lambda: rows("tray"), 10, "its icon in the tray")
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="托盘程序", size=[400, 300])
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        self.assertTrue(answer.get("mirror"))
        self.assertEqual(len(rows("activated")), 1, "asked by its tray icon")
        self.assertEqual(len(rows("start")), 1, "not started again")
        shown = json.loads(next(Path(self.lab.tmp).rglob(f"{answer['card']['id']}/host.json")).read_text())["mirror"]["window"]
        self.assertEqual(shown, rows("start")[0]["wid"])
        self.lab.until(lambda: self.lab.still(answer["card"]["id"])[1].getpixel((200, 150)) == (0x22, 0x88, 0xAA), 10, "its pixels")

    def test_without_an_icon_that_answers_it_says_what_to_do(self):
        argv, rows = self.program("hidden", "--hidden")
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="隐藏程序", size=[400, 300])
        if answer.get("ok"):
            self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        self.assertEqual((answer.get("ok"), answer.get("code"), answer.get("desktop_window")), (False, "RUNNING", False), answer)
        # In words the user can act on: where its window is not, and what to do.
        for words in ("桌面上没有它的窗口", "托盘", "再从侧栏打开它", "先退出它"):
            self.assertIn(words, answer["error"])
        self.assertEqual(len(rows("start")), 1)

    def test_an_agents_open_never_activates_its_icon(self):
        argv, rows = self.program("tray", "--tray")
        self.lab.until(lambda: rows("tray"), 10, "its icon in the tray")
        answer = self.lab.ask(op="open_app", argv=argv, opener="agent")
        if answer.get("ok"):
            self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        self.assertFalse(answer.get("mirror"))
        time.sleep(0.5)
        self.assertEqual(rows("activated"), [])


    # ---- a window put away in the tray after its card came (2026-11-29, the user on the OpenCode Watch: select, 复制,
    # "没有复制到" again and again; WeChat had closed to the tray and the card showed its last picture) ---------------------
    def put_away(self, wid):
        """The program closes its window to the tray: unmapped, withdrawn (the window manager forgets it)."""
        subprocess.run(["xdotool", "windowunmap", "--sync", str(wid)], env={**os.environ, "DISPLAY": self.lab.desk}, check=True)
        self.lab.until(lambda: self.state(wid) == "withdrawn", 10, "the window withdrawn")

    def state(self, wid):
        from Xlib import display
        import desktop_tray
        d = display.Display(self.lab.desk)
        try:
            return desktop_tray.window_state(d, wid)
        finally:
            d.close()

    def opened_tray_program(self, title="tray"):
        argv, rows = self.program(title, "--tray")
        self.lab.until(lambda: rows("tray"), 10, "its icon in the tray")
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="托盘程序", size=[400, 300])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        wid = rows("start")[0]["wid"]
        self.lab.until(lambda: self.lab.still(card)[1].getpixel((200, 150)) == (0x22, 0x88, 0xAA), 10, "its pixels")
        return card, wid, rows

    def test_a_key_for_a_window_put_away_in_the_tray_shows_it_and_says_so(self):
        card, wid, rows = self.opened_tray_program()
        self.assertEqual(len(rows("activated")), 1)
        self.put_away(wid)
        # The card shows its last picture dimmed: what is seen is not on the desktop now.
        self.lab.until(lambda: max(self.lab.still(card)[1].getpixel((200, 150))) < 0x60, 10, "the last picture dimmed")
        keys_before = len(rows("key"))
        answer = self.lab.ask(op="key", card=card, key="ctrl+c")
        # Refused in words the user reads on the Watch (they are shown as they are), and the window is back.
        self.assertEqual((answer.get("ok"), answer.get("code")), (False, "WINDOW_WAS_HIDDEN"), answer)
        for words in ("托盘", "已经把它打开了", "没有送进去"):
            self.assertIn(words, answer["error"])
        self.assertEqual(len(rows("activated")), 2, "asked once by its tray icon")
        self.assertEqual(self.state(wid), "shown")
        time.sleep(0.5)
        self.assertEqual(len(rows("key")), keys_before, "the key went nowhere")
        # Its picture is live again, and the next key goes in.
        self.lab.until(lambda: self.lab.still(card)[1].getpixel((200, 150)) == (0x22, 0x88, 0xAA), 10, "its pixels again")
        self.lab.until(lambda: self.lab.ask(op="key", card=card, key="x")["ok"], 10, "a key")
        self.lab.until(lambda: any(k.get("char") == "x" for k in rows("key")), 10, "x reached it")
        self.assertEqual(len(rows("activated")), 2, "its icon is not asked while the window is there")

    def test_a_click_in_the_card_itself_shows_a_window_put_away_and_does_not_reach_it(self):
        # Input that reaches the card window directly (the side panel's own viewer), not through the feed: mirror_host.
        card, wid, rows = self.opened_tray_program()
        self.put_away(wid)
        xid = next(c for c in self.lab.ask(op="cards")["cards"] if c["id"] == card)["xid"]
        presses = len(rows("press"))
        env = {**os.environ, "DISPLAY": self.lab.host}
        subprocess.run(["xdotool", "mousemove", "--window", str(xid), "200", "150", "click", "1"], env=env, check=True)
        self.lab.until(lambda: len(rows("activated")) == 2, 15, "its tray icon asked by the mirror")
        self.lab.until(lambda: self.state(wid) == "shown", 10, "the window back")
        time.sleep(0.8)
        self.assertEqual(len(rows("press")), presses, "the click aimed at the last picture went nowhere")
        host = next(Path(self.lab.tmp).rglob(f"{card}/host.log")).read_text()
        self.assertIn('"hidden_in_tray"', host)
        self.assertIn('"shown_now"', host)

    def test_a_window_put_away_with_no_icon_that_answers_says_what_to_do(self):
        # A program with a window on the desktop and no tray icon: opened as a mirror, then its window goes.
        argv, rows = self.program("plain")
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="普通程序", size=[400, 300])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        self.assertTrue(answer.get("mirror"))
        self.put_away(rows("start")[0]["wid"])
        answer = self.lab.ask(op="pointer", card=card, x=100, y=80, action="click")
        self.assertEqual((answer.get("ok"), answer.get("code"), answer.get("outcome")), (False, "WINDOW_HIDDEN", "no_icon"), answer)
        self.assertIn("点托盘里它的图标", answer["error"])
        self.assertEqual(rows("press"), [])

    def test_without_a_fresh_picture_a_click_on_a_still_is_refused_and_a_release_never(self):
        # Codex on CARDWATCH-9/10: input checked against a still needs a picture drawn after it; a window put away cannot
        # be drawn, so such a click is refused (NOT_FRESH) and nothing reaches it, but letting go is never held back.
        argv, rows = self.program("plain")
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="普通程序", size=[400, 300])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        still = self.lab.ask(op="still", card=card)
        self.assertTrue(still.get("ok"), still)
        self.put_away(rows("start")[0]["wid"])
        clicked = self.lab.ask(op="pointer", card=card, still=still["still"], x=100, y=80, action="click")
        self.assertEqual(clicked.get("code"), "NOT_FRESH", clicked)
        released = self.lab.ask(op="pointer", card=card, still=still["still"], x=100, y=80, action="up")
        self.assertNotEqual(released.get("code"), "NOT_FRESH", released)
        key_up = self.lab.ask(op="key", card=card, still=still["still"], key="a", action="release")
        self.assertNotEqual(key_up.get("code"), "NOT_FRESH", key_up)
        self.assertEqual(rows("press"), [])

    def test_a_drag_on_a_still_that_cannot_be_checked_is_refused_and_its_button_comes_up(self):
        # Codex on CARDWATCH-11: a move with a button down is a drag, checked like a click; refused for want of a fresh
        # picture, what was pressed comes up (nothing stays down on the desktop).
        from Xlib import X, display
        argv, rows = self.program("plain")
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="普通程序", size=[400, 300])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        still = self.lab.ask(op="still", card=card)
        self.assertTrue(still.get("ok"), still)
        down = self.lab.ask(op="pointer", card=card, still=still["still"], x=100, y=80, action="down")
        self.assertTrue(down.get("ok"), down)
        self.lab.until(lambda: rows("press"), 5, "the press on the desktop")

        def held():
            d = display.Display(self.lab.desk)
            try:
                return bool(d.screen().root.query_pointer().mask & X.Button1Mask)
            finally:
                d.close()
        self.assertTrue(held())
        self.put_away(rows("start")[0]["wid"])
        moved = self.lab.ask(op="pointer", card=card, still=still["still"], x=150, y=120, action="move")
        self.assertEqual(moved.get("code"), "NOT_FRESH", moved)
        self.lab.until(lambda: not held(), 5, "the button up again on the desktop")

    def test_a_move_after_the_button_came_up_is_no_drag(self):
        # Codex on CARDWATCH-12: pressed and let go, a later move is a move (not checked, never refused for freshness).
        argv, rows = self.program("plain")
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="普通程序", size=[400, 300])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        still = self.lab.ask(op="still", card=card)
        down = self.lab.ask(op="pointer", card=card, still=still["still"], x=100, y=80, action="down")
        self.assertTrue(down.get("ok"), down)
        up = self.lab.ask(op="pointer", card=card, still=still["still"], x=100, y=80, action="up")
        self.assertTrue(up.get("ok"), up)
        self.put_away(rows("start")[0]["wid"])
        moved = self.lab.ask(op="pointer", card=card, still=still["still"], x=150, y=120, action="move")
        self.assertNotEqual(moved.get("code"), "NOT_FRESH", moved)

    def test_a_minimized_window_is_never_asked_of_its_icon(self):
        # Minimized is the window manager's to bring back: its icon is not asked (a second Activate may put it away).
        card, wid, rows = self.opened_tray_program()
        subprocess.run(["xdotool", "windowminimize", "--sync", str(wid)], env={**os.environ, "DISPLAY": self.lab.desk}, check=True)
        self.lab.until(lambda: self.state(wid) == "minimized", 10, "minimized")
        self.lab.until(lambda: self.lab.ask(op="key", card=card, key="x")["ok"], 10, "a key")
        self.lab.until(lambda: any(k.get("char") == "x" for k in rows("key")), 10, "x reached it")
        self.assertEqual(len(rows("activated")), 1)

    def test_a_release_still_goes_while_the_window_is_away(self):
        # Letting go of a key never waits on the tray: nothing is left held down, and the icon is not asked for it.
        card, wid, rows = self.opened_tray_program()
        self.put_away(wid)
        answer = self.lab.ask(op="key", card=card, key="shift", action="release")
        self.assertTrue(answer.get("ok"), answer)
        self.assertEqual(len(rows("activated")), 1)

    def test_an_agents_key_for_a_window_put_away_is_refused_and_never_asks_the_icon(self):
        # Codex on pull request 64: only the user's input asks the user's tray icon.
        card, wid, rows = self.opened_tray_program()
        self.assertTrue(self.lab.ask(op="hand_over", card=card, session="ses_agent")["ok"])
        self.put_away(wid)
        answer = self.lab.ask(op="key", card=card, key="x", by="agent", session="ses_agent")
        self.assertEqual((answer.get("ok"), answer.get("code"), answer.get("outcome")), (False, "WINDOW_HIDDEN", "not_the_users"), answer)
        time.sleep(0.5)
        self.assertEqual(len(rows("activated")), 1)
        self.assertEqual(self.state(wid), "withdrawn")

    def test_a_shortcut_split_by_the_window_coming_back_never_reaches_it_in_part(self):
        # Codex on pull request 64: Ctrl dropped while the window was away, c pressed after it came back: no plain c.
        card, wid, rows = self.opened_tray_program()
        self.put_away(wid)
        xid = next(c for c in self.lab.ask(op="cards")["cards"] if c["id"] == card)["xid"]
        env = {**os.environ, "DISPLAY": self.lab.host}
        subprocess.run(["xdotool", "windowfocus", "--sync", str(xid)], env=env, check=True)
        subprocess.run(["xdotool", "keydown", "ctrl"], env=env, check=True)
        self.lab.until(lambda: self.state(wid) == "shown", 15, "the window back")
        time.sleep(0.3)
        subprocess.run(["xdotool", "key", "c"], env=env, check=True)
        subprocess.run(["xdotool", "keyup", "ctrl"], env=env, check=True)
        time.sleep(0.8)
        self.assertEqual([k for k in rows("key") if k.get("char") in ("c", "C", "\x03")], [], "no part of Ctrl+C reached it")
        # Once everything of the dropped gesture is let go of, keys go in again.
        subprocess.run(["xdotool", "key", "x"], env=env, check=True)
        self.lab.until(lambda: any(k.get("char") == "x" for k in rows("key")), 10, "x reached it")


class TrayAsk(unittest.TestCase):
    """desktop_tray.show_hidden and Mirror.from_tray with stand-ins: no X server, no bus."""

    def setUp(self):
        import tempfile
        self.run_dir = tempfile.mkdtemp()
        self.saved = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = self.run_dir

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = self.saved
        shutil.rmtree(self.run_dir, ignore_errors=True)

    def test_a_window_shown_while_its_icon_was_looked_up_is_not_activated_again(self):
        # Codex on pull request 64: the user clicked the icon during the lookup; a second Activate would hide it again.
        import desktop_tray
        asked, states = [], iter(["withdrawn", "shown", "shown"])

        class Item:
            def activate(self):
                asked.append(1)
        saved = desktop_tray.tray_item
        desktop_tray.tray_item = lambda desktop, pids: Item()
        try:
            outcome = desktop_tray.show_hidden(lambda: next(states), 1234, "unix:path=/nowhere", "test-1")
        finally:
            desktop_tray.tray_item = saved
        self.assertEqual((outcome, asked), ("shown", []))

    def test_still_withdrawn_after_the_lookup_is_activated(self):
        import desktop_tray
        asked, states = [], iter(["withdrawn", "withdrawn", "shown"])

        class Item:
            def activate(self):
                asked.append(1)
        saved = desktop_tray.tray_item
        desktop_tray.tray_item = lambda desktop, pids: Item()
        try:
            outcome = desktop_tray.show_hidden(lambda: next(states), 1234, "unix:path=/nowhere", "test-2")
        finally:
            desktop_tray.tray_item = saved
        self.assertEqual((outcome, asked), ("shown_now", [1]))

    def test_input_of_a_card_an_agent_holds_never_asks_the_icon(self):
        # Codex on pull request 64: mirror_host drops it and says so; show_hidden is never called.
        import types, tempfile
        import desktop_tray, mirror_host
        folder = Path(tempfile.mkdtemp(dir=self.run_dir))
        (folder / "control.json").write_text(json.dumps({"mode": "agent", "by": "ses_agent"}))
        called = []
        saved = desktop_tray.show_hidden
        desktop_tray.show_hidden = lambda *a, **k: called.append(a) or "shown_now"
        mirror = types.SimpleNamespace(queue=[{"kind": "key", "type": 2, "detail": 37}], activating=None, swallow=set(),
                                       hidden_asked=0.0, dir=folder, let_go_of_all=lambda why: None)
        mirror.holder = lambda: mirror_host.Mirror.holder(mirror)
        mirror.drop_queue = lambda: mirror_host.Mirror.drop_queue(mirror)
        try:
            from io import StringIO
            import contextlib
            out = StringIO()
            with contextlib.redirect_stdout(out):
                mirror_host.Mirror.from_tray(mirror)
        finally:
            desktop_tray.show_hidden = saved
        self.assertEqual(called, [])
        self.assertIn('"not_the_users"', out.getvalue())
        self.assertEqual(mirror.swallow, {("key", 37)}, "the rest of the held key's gesture is dropped too")


FAKE_SYSTEMCTL = """#!/bin/sh
# A user manager that is up (is-system-running), and nothing else.
[ "$2" = is-system-running ] && { echo running; exit 0; }
exit 1
"""
FAKE_SYSTEMD_RUN = """#!/usr/bin/env python3
# Writes down the scope asked for (its options and what runs in it), then runs that.
import json, os, sys
args = sys.argv[1:]
cut = args.index("--")
with open(os.environ["FAKE_SCOPES"], "a") as log:
    log.write(json.dumps({"options": args[:cut], "argv": args[cut + 1:]}) + "\\n")
os.execvp(args[cut + 1], args[cut + 1:])
"""


@sealed_only
class ScopedMirrors(WithLab):
    """On a desktop with a systemd user manager, a mirror's host runs in a scope of its own with its MemoryMax, whatever the
    first open after the service starts is (Codex on PR 61: a window taken as it is skipped the check and went unscoped)."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls.bin = Path(tempfile.mkdtemp(prefix="fake-systemd-"))
        for name, text in (("systemctl", FAKE_SYSTEMCTL), ("systemd-run", FAKE_SYSTEMD_RUN)):
            (cls.bin / name).write_text(text)
            (cls.bin / name).chmod(0o755)
        cls.scopes = cls.bin / "scopes.jsonl"
        cls.OPTIONS = {"desktop": True, "env": {"PATH": f"{cls.bin}:{os.environ['PATH']}", "FAKE_SCOPES": str(cls.scopes)}}
        super().setUpClass()

    def test_the_first_open_mirroring_a_window_already_there_runs_its_host_in_a_scope(self):
        log = self.lab.tmp / f"wechat-{time.monotonic_ns()}.jsonl"
        argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), "微信", "2266cc", str(log), "500x400", "--class=wechat", "--single"]
        self.ended.append(self.lab.start(argv, env={"DISPLAY": self.lab.desk}))
        self.lab.until(lambda: log.exists() and "start" in log.read_text(), 10, "WeChat on the desktop")
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"] and answer.get("mirror"), answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        rows = [json.loads(r) for r in self.scopes.read_text().splitlines()] if self.scopes.exists() else []
        hosts = [r for r in rows if any(a.endswith("mirror_host.py") for a in r["argv"])]
        self.assertEqual(len(hosts), 1, rows)
        self.assertIn(f"--unit=opencode-{card}", hosts[0]["options"])
        self.assertTrue(any(o.startswith("MemoryMax=") for o in hosts[0]["options"]), hosts[0])
        # Nothing was started on the desktop: the window was taken as it is.
        self.assertEqual([r for r in map(json.loads, log.read_text().splitlines()) if r["what"] in ("start", "handed")][1:], [])



class PendingMirrors(unittest.TestCase):
    """A mirror the deck has not published yet is still that window's card: an open of the program meanwhile is that card,
    not a second host (Codex on PR 61: settled() waits 2 s, the lock was let go of with the card not in the list yet). No X
    server: the desktop and the deck are stand-ins, open_mirror is what runs."""

    class Deck:
        def __init__(self):
            import threading
            self.lock, self.cards, self.ending = threading.Lock(), {}, set()

        def fresh(self, ident, timeout=0.6):
            from cards import Refused
            card = self.cards.get(ident)
            if card is None:
                raise Refused("NO_CARD", "not yet")
            return card

    def setUp(self):
        import subprocess, tempfile
        from unittest import mock
        import card_open
        self.tmp = Path(tempfile.mkdtemp(prefix="pending-mirrors-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.deck = self.Deck()
        self.opener = card_open.Opener(self.deck, None, ":99", "")
        self.opener.scoped = False
        self.window = {"wid": 0x400001, "pid": 4242, "active": True, "transient": False}
        self.hosts = []

        def card_dir(ident, info):
            directory = self.tmp / ident
            directory.mkdir()
            (directory / "card.json").write_text(json.dumps(info))
            return directory

        def host(line, **_):
            self.hosts.append(line[line.index("--dir") + 1])
            return mock.Mock()
        self.patches = [mock.patch.object(t, n, v) for t, n, v in (
            (card_open, "programs_windows", lambda *a: [self.window]), (card_open, "shows_opencode", lambda pid: False),
            (card_open, "to_front", lambda *a: None), (card_open, "make_card_dir", card_dir),
            (card_open, "update_card", lambda *a, **k: None), (subprocess, "Popen", host),
            (self.opener, "await_window", lambda *a, **k: (0x600001, None)), (self.opener, "tag", lambda *a: None),
            (card_open.user_scopes, "usable", lambda env=None: False))]       # no scopes here (a no is asked again)
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def open(self):
        return self.opener.open_mirror({"opener": "user", "title": "微信"}, None, ["wechat"], None, "微信", ["wechat"],
                                       {"DISPLAY": ":98"})

    def test_an_open_while_the_deck_has_not_published_the_card_is_that_card(self):
        first = self.open()
        self.assertEqual((first["card"], len(self.hosts)), ({"id": first["card"]["id"]}, 1), first)
        again = self.open()
        self.assertEqual((again["card"]["id"], again.get("attached"), len(self.hosts)), (first["card"]["id"], True, 1), again)

    def test_once_published_the_list_has_it(self):
        from types import SimpleNamespace
        first = self.open()["card"]["id"]
        card = SimpleNamespace(id=first, source="panel", owner="user", info={"mirror": True, "desktop_window": self.window["wid"]},
                               public=lambda: {"id": first, "program": {"id": "wechat"}})
        self.deck.cards[first] = card
        again = self.open()
        self.assertEqual((again["card"], again.get("attached"), len(self.hosts)), ({"id": first, "program": {"id": "wechat"}}, True, 1))
        self.assertEqual(self.opener.pending_mirrors, {})

    def test_a_pending_mirror_that_ended_is_not_given_back(self):
        first = self.open()["card"]["id"]
        # Its host has ended (a pid above the kernel's pid_max is no process).
        (self.tmp / first / "host.json").write_text(json.dumps({"pid": 2 ** 22 + 1, "start": 1}))
        again = self.open()
        self.assertNotEqual(again["card"]["id"], first)
        self.assertFalse(again.get("attached"))
        self.assertEqual(len(self.hosts), 2)
        # A card that ended and left nothing behind is not either.
        shutil.rmtree(self.tmp / again["card"]["id"])
        third = self.open()
        self.assertFalse(third.get("attached"))
        self.assertEqual(len(self.hosts), 3)


if __name__ == "__main__":
    unittest.main()


@sealed_only
class MirrorRelaunch(WithLab):
    """A go-live brings a running mirror card onto the new release (mirror_relaunch.py): the card is in every listing the
    whole time, once, with its id; it ends up on the new release's host, on the stage as before, the program still in
    front with what the user had selected in it."""
    OPTIONS = {"desktop": True}

    def setUp(self):
        super().setUp()
        self.log = self.lab.tmp / f"wechat-{time.monotonic_ns()}.jsonl"
        self.argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), "微信", "2266cc", str(self.log), "500x400", "--class=wechat",
                     "--single", "--focus-reset"]
        self.ended.append(self.lab.start(self.argv, env={"DISPLAY": self.lab.desk}))
        self.lab.until(lambda: self.log.exists() and "start" in self.log.read_text(), 10, "WeChat on the desktop")

    def events(self, what):
        return [r for r in map(json.loads, self.log.read_text().splitlines()) if r.get("what") == what]

    def release(self, name):
        """A release folder of this tree's code (as a build is: the files, nothing else)."""
        import shutil
        folder = self.lab.tmp / name
        if not folder.exists():
            folder.mkdir()
            for f in HERE.glob("*.py"):
                shutil.copy2(f, folder / f.name)
        return folder

    def relaunch(self, release, *more):
        import subprocess
        out = subprocess.run([sys.executable, "-B", str(release / "mirror_relaunch.py"), "--to", str(release), "--cards",
                              str(self.lab.tmp / "cards"), "--unscoped", "--wait", "30", *more], env=self.lab.env,
                             capture_output=True, text=True, timeout=120)
        return json.loads(out.stdout), out.stderr

    def host_script(self, card):
        record = json.loads((self.lab.tmp / "cards" / card / "host.json").read_text())
        words = Path(f"/proc/{record['pid']}/cmdline").read_bytes().decode().split("\0")
        return next(w for w in words if w.endswith("/mirror_host.py")), record

    def test_a_go_live_brings_the_card_onto_the_new_release_and_nothing_of_it_is_lost(self):
        import threading
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        self.lab.until(lambda: self.lab.ask(op="stage", card=card)["ok"], 10, "the card on the stage")
        old = self.lab.until(lambda: (lambda c: c if c and c["on_stage"] else None)(self.lab.card(card)), 10, "on the stage")["xid"]
        self.lab.until(lambda: self.lab.ask(op="pointer", card=card, x=100, y=80, action="drag", to=[[160, 85], [220, 90]])["ok"],
                       10, "a drag")
        released = self.lab.until(lambda: self.events("release"), 10, "the drag on the desktop")[-1]["t"]
        # Another card opened after it: the order is [WeChat, other] and stays so (Codex on pull request 63).
        self.ended.append(self.lab.window("其他", "885522"))
        other = self.lab.titled("其他")["xid"]
        self.lab.until(lambda: self.lab.ask(op="stage", card=card)["ok"], 10, "the card on the stage again")
        self.lab.until(lambda: self.lab.stage().get("selected") == old, 10, "WeChat's card on the stage again")
        wechat = self.events("start")[0]["wid"]
        plan, _ = self.relaunch(self.release("release-new"), "--plan")
        self.assertEqual([w["card"] for w in plan["would"]], [card])
        seen, stop = [], threading.Event()
        watcher = self.lab.client()

        def watch():
            while not stop.is_set():
                listed = watcher.ask(op="cards")[0]["cards"]
                seen.append([(c["id"], c["xid"]) for c in listed if c["title"] == "微信"])
                time.sleep(0.01)
        thread = threading.Thread(target=watch)
        thread.start()
        try:
            result, err = self.relaunch(self.release("release-new"))
            time.sleep(1.0)
        finally:
            stop.set()
            thread.join(10)
        self.assertTrue(result["ok"], (result, err))
        self.assertEqual([(r["card"], r["handover"], r["ok"]) for r in result["brought"]], [(card, True, True)])
        script, record = self.host_script(card)
        self.assertEqual(script, str(self.lab.tmp / "release-new" / "mirror_host.py"))
        new = record["windows"][0]
        self.assertNotEqual(new, old)
        # In every listing the card was there, once, with its id: first the old window, then the new one.
        self.assertTrue(seen and all(len(s) == 1 and s[0][0] == card for s in seen), [s for s in seen if len(s) != 1][:5])
        xids = [s[0][1] for s in seen]
        self.assertEqual((xids[0], xids[-1]), (old, new))
        self.assertEqual([x for i, x in enumerate(xids) if i == 0 or xids[i - 1] != x], [old, new], "one change, never back")
        self.lab.until(lambda: self.lab.stage().get("selected") == new, 5, "the new window on the stage, as the old one was")
        self.assertEqual(self.lab.card(card)["xid"], new)
        # After the replaces tag has gone (5 s) the card keeps its place before the other one
        time.sleep(6.5)
        order = [c["wid"] for c in self.lab.stage()["cards"]]
        self.assertLess(order.index(new), order.index(other), order)
        self.assertEqual(self.lab.stage().get("selected"), new)
        # The program stayed in front with the selection: Ctrl+C now copies what the drag selected.
        self.lab.until(lambda: self.lab.ask(op="key", card=card, key="ctrl+c")["ok"], 10, "Ctrl+C from the key pad")
        copied = self.lab.until(lambda: self.events("copied"), 10, "Ctrl+C in WeChat")[-1]
        self.assertEqual(copied["text_focus"], "bubble")
        self.assertEqual([r for r in self.events("focus_reset") if r["t"] > released], [])
        self.assertEqual(self.lab.desk and wechat, wechat)
        # Run again: nothing to do.
        again, _ = self.relaunch(self.release("release-new"))
        self.assertEqual((again["brought"], again["already"]), ([], [card]))
        # Closing the card ends the new host; the program stays.
        self.assertTrue(self.lab.ask(op="close", card=card)["closed"])
        self.lab.until(lambda: not Path(f"/proc/{record['pid']}").exists() or
                       Path(f"/proc/{record['pid']}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z", 10, "the new host ended")
        self.assertEqual(self.events("close"), [])

    @unittest.skipUnless(os.environ.get("OPENCODE_TEST_OLD_RELEASE"), "names no release folder from before 0.9.7")
    def test_a_host_of_a_release_before_0_9_7_is_brought_over(self):
        # The card's host runs a release that cannot hand over (0.9.3 to 0.9.6: the live WeChat card ran 0.9.3), as the
        # service left it at earlier go-lives. It is ended (SIGTERM) once nobody is at the card, and taken over all the same.
        import subprocess
        old_release = Path(os.environ["OPENCODE_TEST_OLD_RELEASE"])
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        self.lab.until(lambda: self.lab.ask(op="stage", card=card)["ok"], 10, "the card on the stage")
        script, record = self.host_script(card)
        words = Path(f"/proc/{record['pid']}/cmdline").read_bytes().decode().split("\0")[:-1]
        os.kill(record["pid"], 15)
        self.lab.until(lambda: not Path(f"/proc/{record['pid']}").exists() or
                       Path(f"/proc/{record['pid']}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z", 10, "this tree's host ended")
        older = subprocess.Popen([old_release / "mirror_host.py" if w == script else w for w in words], env=self.lab.env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.ended.append(older)
        self.lab.until(lambda: json.loads((self.lab.tmp / "cards" / card / "host.json").read_text())["pid"] == older.pid, 10,
                       "the older release's host")
        self.lab.until(lambda: self.lab.ask(op="stage", card=card)["ok"], 10, "the card on the stage again")
        old = self.lab.until(lambda: (lambda c: c if c and c["on_stage"] else None)(self.lab.card(card)), 10, "on the stage")["xid"]
        self.lab.until(lambda: self.lab.ask(op="pointer", card=card, x=100, y=80, action="click")["ok"], 10, "a click")
        result, err = self.relaunch(self.release("release-new"))
        self.assertTrue(result["ok"], (result, err))
        self.assertEqual([(r["card"], r["handover"], r["from"]) for r in result["brought"]], [(card, False, str(old_release))])
        script, record = self.host_script(card)
        self.assertEqual(script, str(self.lab.tmp / "release-new" / "mirror_host.py"))
        self.assertEqual(older.wait(5), 0)
        self.lab.until(lambda: self.lab.stage().get("selected") == record["windows"][0], 5, "the new window on the stage")
        self.assertEqual(self.lab.card(card)["xid"], record["windows"][0])
        self.assertNotEqual(record["windows"][0], old)
        n = len(self.events("press"))
        self.lab.until(lambda: self.lab.ask(op="pointer", card=card, x=120, y=90, action="click")["ok"], 10, "a click")
        self.lab.until(lambda: len(self.events("press")) > n, 10, "the click through the new host")
