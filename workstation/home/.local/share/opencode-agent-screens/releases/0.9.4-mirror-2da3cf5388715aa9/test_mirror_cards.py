"""A program that keeps one copy, opened from the side panel while it runs on the desktop: the card is that window, mirrored
(2026-11-28). Through the feed as the panel speaks it, on real X servers. Run it with ./sealed.sh."""
import json, os, sys, time, unittest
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
        self.argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), "微信", "2266cc", str(self.log), "500x400", "--class=wechat", "--single"]
        self.ended.append(self.lab.start(self.argv, env={"DISPLAY": self.lab.desk}))
        self.lab.until(lambda: self.log.exists() and "start" in self.log.read_text(), 10, "WeChat on the desktop")

    def events(self, what):
        return [r for r in map(json.loads, self.log.read_text().splitlines()) if r.get("what") == what]

    def test_the_running_copy_is_shown_and_operated_not_started_twice(self):
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400], session="ses_me")
        self.assertTrue(answer["ok"], answer)
        self.assertTrue(answer.get("mirror"))
        card = answer["card"]
        self.addCleanup(self.lab.ask, op="close", card=card["id"], force=True)
        self.assertEqual((card["kind"], card["source"], card["owner"], card["holder"]["who"]), ("app", "panel", "user", "user"))
        self.assertEqual(len(self.events("start")), 1, "no second copy was started")
        self.assertEqual(len(self.events("handed")), 1, "opened as the desktop opens it: the running copy came to the front")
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
        folder = self.lab.tmp / "project"
        folder.mkdir(exist_ok=True)
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400], cwd=str(folder))
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        self.assertEqual(self.events("handed")[-1]["cwd"], str(folder))

    def test_a_splash_before_the_window_is_not_taken_for_it(self):
        # The open brings a splash first, then the window: the card is the window, and stays (Codex on PR 58, fifth review).
        log = self.lab.tmp / f"splashy-{time.monotonic_ns()}.jsonl"
        argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), "启动画面", "338844", str(log), "400x300", "--class=splashy", "--splash"]
        self.ended.append(self.lab.start(argv, env={"DISPLAY": self.lab.desk}))
        self.lab.until(lambda: log.exists() and '"start"' in log.read_text(), 10, "the first copy")
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="启动画面", size=[400, 300])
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
        # A program that opens a window per start (a file opened in a running LibreOffice): the card is the new window,
        # not the one that was in front before.
        log = self.lab.tmp / f"writer-{time.monotonic_ns()}.jsonl"
        argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), "文档", "aa8822", str(log), "400x300", "--class=writer"]
        self.ended.append(self.lab.start(argv, env={"DISPLAY": self.lab.desk}))
        first = self.lab.until(lambda: [r for r in map(json.loads, log.read_text().splitlines()) if r["what"] == "start"] if log.exists() else None,
                               10, "the first window")[0]["wid"]
        answer = self.lab.ask(op="open_app", argv=argv, opener="user", title="文档", size=[400, 300])
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        starts = [r for r in map(json.loads, log.read_text().splitlines()) if r["what"] == "start"]
        self.assertEqual(len(starts), 2)
        shown = json.loads(next(Path(self.lab.tmp).rglob(f"{answer['card']['id']}/host.json")).read_text())["mirror"]["window"]
        self.assertNotEqual(shown, first)
        self.assertEqual(shown, starts[1]["wid"])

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


if __name__ == "__main__":
    unittest.main()
