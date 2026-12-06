"""Paste in one step (card_paste.py, the feed's "paste"): the card's clipboard becomes exactly the text and its program's
paste key goes in, with nothing changing the clipboard in between. Through the feed as the OpenCode Watch speaks it, on
real X servers. Run it with ./sealed.sh."""
import json, subprocess, sys, threading, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from testkit import sealed_only  # noqa: E402
from test_cards_host import WithLab  # noqa: E402

TEXT = "第一行 one\n\tsecond\tline € é\n三"


def records(log, what):
    return [r for r in map(json.loads, log.read_text().splitlines()) if r.get("what") == what] if log.exists() else []


@sealed_only
class Paste(WithLab):
    def program(self, *more, title="粘贴"):
        """A program of the user's on its own screen that reads the clipboard on Ctrl+V: (card id, its log)."""
        log = self.lab.tmp / f"paste-{time.monotonic_ns()}.jsonl"
        argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), title, "336699", str(log), "500x300", "--paste", *more]
        # again: the stand-ins are one program (python3), and one of them may be open already in this test
        answer = self.lab.ask(op="open_app", argv=argv, title=title, size=[500, 300], again=True)
        self.assertTrue(answer["ok"], answer)
        card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=card, force=True)
        self.until(lambda: records(log, "start"), 10, "the program")
        return card, log

    def display(self, card):
        return json.loads((Path(self.lab.tmp) / "cards" / card / "host.json").read_text())["display"]

    def clipboard(self, display):
        return subprocess.run(["xclip", "-selection", "clipboard", "-o"], env={**self.lab.env, "DISPLAY": display},
                              capture_output=True, text=True, timeout=5).stdout

    def paste(self, card, text=TEXT, **more):
        self.last = self.lab.ask(op="paste", card=card, text=text, **more)
        return self.last

    def with_shell(self, card, text=TEXT):
        """The first answer that names what runs in the terminal (its shell may take a moment to start)."""
        self.last = None
        try:
            return self.until(lambda: (lambda a: a if a.get("shell") else None)(self.paste(card, text)), 5, "what runs in it")
        except AssertionError:
            raise AssertionError(f"no shell in {self.last}") from None

    def test_text_with_newlines_and_tabs_arrives_as_text(self):
        card, log = self.program()
        answer = self.paste(card)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual((answer["key"], answer["terminal"], answer["read"], answer["target"]),
                         ("ctrl+v", False, True, "UTF8_STRING"), answer)
        pasted = self.until(lambda: records(log, "pasted"), 5, "the paste")
        self.assertEqual(len(pasted), 1)
        self.assertEqual((pasted[0]["text"], pasted[0]["shift"], pasted[0]["type"]), (TEXT, False, "UTF8_STRING"))
        self.assertIn("UTF8_STRING", pasted[0]["offered"])
        # Not one character of it arrived as a key press: only Control and v
        self.assertEqual({k["char"] for k in records(log, "key")} - {"v", "Control_L"}, set())
        # Afterwards the clipboard still holds it, as a "set" leaves it
        self.until(lambda: self.clipboard(self.display(card)) == TEXT, 5, "the text kept on the clipboard")
        # and the program can paste it again by itself
        self.assertTrue(self.lab.ask(op="key", card=card, key="ctrl+v")["ok"])
        self.until(lambda: len(records(log, "pasted")) == 2, 5, "a second paste")
        self.assertEqual(records(log, "pasted")[1]["text"], TEXT)

    def test_a_long_text_goes_in_pieces(self):
        card, log = self.program()
        text = "".join(f"{n:06d} 行\t€\n" for n in range(30_000))       # about 400 KB: more than one property holds
        self.assertGreater(len(text.encode()), 300_000)
        answer = self.paste(card, text)
        self.assertTrue(answer["ok"] and answer["read"], {k: v for k, v in answer.items() if k != "text"})
        pasted = self.until(lambda: records(log, "pasted"), 10, "the paste")
        self.assertEqual(pasted[0]["text"], text)

    def test_primary_is_left_alone_unless_asked_for(self):
        card, log = self.program()
        primary = lambda: subprocess.run(["xclip", "-selection", "primary", "-o"], env={**self.lab.env, "DISPLAY": self.display(card)},   # noqa: E731
                                         capture_output=True, text=True, timeout=5).stdout
        subprocess.run(["xclip", "-selection", "primary", "-i"], input="selected", text=True, timeout=5,
                       env={**self.lab.env, "DISPLAY": self.display(card)})
        self.assertTrue(self.paste(card)["ok"])
        self.assertEqual(primary(), "selected")
        self.assertTrue(self.paste(card, "both", primary=True)["ok"])
        self.until(lambda: primary() == "both", 5, "PRIMARY too")

    def test_requests_that_make_no_sense_are_refused(self):
        card, log = self.program()
        self.refused(self.paste(card, key="alt+v"), "BAD_REQUEST")
        self.refused(self.paste(card, ""), "BAD_REQUEST")
        self.refused(self.lab.ask(op="paste", card=card), "BAD_REQUEST")
        self.refused(self.paste("no-such-card"), "NO_CARD")
        self.assertEqual(records(log, "pasted"), [])

    def test_whose_it_is_counts(self):
        card, log = self.program()
        self.assertTrue(self.lab.ask(op="hand_over", card=card, session="ses_agent")["ok"])
        self.refused(self.paste(card), "AGENT_HOLDS")
        answer = self.paste(card, "the agent's", by="agent")
        self.assertTrue(answer["ok"], answer)
        self.until(lambda: [r["text"] for r in records(log, "pasted")] == ["the agent's"], 5, "the agent's paste")

    # ---- terminals ----------------------------------------------------------------------------------------------------
    def test_a_terminal_gets_ctrl_shift_v_and_its_shell_brackets_the_paste(self):
        card, log = self.program("--class=XTerm", "--pty=bash --norc --noprofile -i")
        answer = self.with_shell(card)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual((answer["key"], answer["terminal"], answer["bracketed"], answer["shell"]),
                         ("ctrl+shift+v", True, True, ["bash"]), answer)
        pasted = self.until(lambda: records(log, "pasted"), 5, "the paste")
        self.assertEqual((pasted[0]["text"], pasted[0]["shift"]), (TEXT, True))

    def test_lines_into_a_shell_without_bracketed_paste_are_refused(self):
        inputrc = self.lab.tmp / "inputrc-off"
        inputrc.write_text("# the user's\nset enable-bracketed-paste off\n")
        for shell in (f"env INPUTRC={inputrc} bash --norc --noprofile -i", "sh -i"):
            with self.subTest(shell=shell):
                card, log = self.program("--class=XTerm", f"--pty={shell}", title="bash" if "bash" in shell else "sh")
                answer = self.with_shell(card)
                self.refused(answer, "NO_BRACKETED_PASTE")
                self.assertEqual((answer["bracketed"], answer["terminal"]), (False, True))
                time.sleep(0.5)
                self.assertEqual((records(log, "pasted"), records(log, "key")), ([], []), "nothing was pressed")
                # One line is fine, and so are lines when the user says so
                self.assertTrue(self.paste(card, "echo one line")["ok"])
                self.assertTrue(self.paste(card, "a\nb", force=True)["ok"])
                self.until(lambda: [r["text"] for r in records(log, "pasted")] == ["echo one line", "a\nb"], 5, "both pastes")

    def test_a_program_in_the_terminals_foreground_that_is_not_known_is_not_refused(self):
        card, log = self.program("--class=XTerm", "--pty=sleep 300")
        answer = self.with_shell(card)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual((answer["bracketed"], answer["shell"]), ("unknown", ["sleep"]))

    # ---- nothing changes the clipboard in between ---------------------------------------------------------------------
    def test_another_clients_clipboard_set_waits_for_the_paste(self):
        # Another client sets the clipboard while a paste is on its way, at moments spread over the paste: it waits until
        # the program has read the paste's text (without the lock, some of these land between the paste's clipboard and
        # its key, and the paste is refused or pastes the other text).
        card, log = self.program()
        other = self.lab.client()
        for n in range(16):
            sets = []

            def set_later(n=n):
                time.sleep(0.01 * n)
                sets.append(other.ask(op="clipboard", card=card, action="set", text=f"set {n}")[0])
            thread = threading.Thread(target=set_later)
            thread.start()
            answer = self.paste(card, f"paste {n}")
            thread.join(10)
            self.assertTrue(answer["ok"] and answer["read"], (n, answer))
            self.assertTrue(sets and sets[0]["ok"], sets)
            self.until(lambda: len(records(log, "pasted")) == n + 1, 5, f"paste {n}")
            self.assertEqual(records(log, "pasted")[-1]["text"], f"paste {n}")

    def grabber(self, card, *how):
        said = self.lab.tmp / f"grab-{time.monotonic_ns()}.jsonl"
        proc = self.lab.start([sys.executable, "-B", str(HERE / "testkit_clipgrab.py"), *how, str(said)],
                              env={"DISPLAY": self.display(card)})
        self.ended.append(proc)
        self.until(lambda: records(said, "ready"), 5, "the program that takes the clipboard")
        return said

    def test_a_clipboard_taken_with_other_text_is_never_pasted_as_the_text(self):
        card, log = self.program()
        took = self.grabber(card, "other", "NOT THE TEXT")
        pressed = 0
        for _ in range(3):
            answer = self.paste(card)
            self.refused(answer, "CLIPBOARD_CHANGED")       # never ok: the program did not get the text from the feed
            pressed += bool(answer.get("pressed"))
        time.sleep(0.5)
        self.assertTrue(records(took, "took"))
        # A key went in only where the answer says so (and then it says the text may not be what arrived)
        self.assertLessEqual(len(records(log, "pasted")), pressed)

    def test_a_manager_that_keeps_the_same_text_does_not_stop_it(self):
        card, log = self.program()
        took = self.grabber(card, "same")
        answer = self.paste(card)
        self.assertTrue(answer["ok"], answer)
        self.until(lambda: records(log, "pasted"), 5, "the paste")
        self.assertEqual(records(log, "pasted")[0]["text"], TEXT)
        self.assertEqual([r["text"] for r in records(took, "took")][:1], [TEXT])


@sealed_only
class PasteIntoMirror(WithLab):
    """A program on the user's desktop shown in a card (mirror_host.py): its clipboard is the desktop's."""
    OPTIONS = {"desktop": True}

    def setUp(self):
        super().setUp()
        self.log = self.lab.tmp / f"desk-{time.monotonic_ns()}.jsonl"
        self.argv = [sys.executable, "-B", str(HERE / "testkit_window.py"), "微信", "2266cc", str(self.log), "500x400",
                     "--class=wechat", "--single", "--paste"]
        self.ended.append(self.lab.start(self.argv, env={"DISPLAY": self.lab.desk}))
        self.lab.until(lambda: records(self.log, "start"), 10, "WeChat on the desktop")
        answer = self.lab.ask(op="open_app", argv=self.argv, opener="user", title="微信", size=[500, 400])
        self.assertTrue(answer["ok"] and answer.get("mirror"), answer)
        self.card = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=self.card, force=True)

    def desktop_clipboard(self):
        return subprocess.run(["xclip", "-selection", "clipboard", "-o"], env={**self.lab.env, "DISPLAY": self.lab.desk},
                              capture_output=True, text=True, timeout=5).stdout

    def test_the_users_paste_reaches_the_program_on_the_desktop(self):
        answer = self.until(lambda: (lambda a: a if a.get("ok") else None)(self.lab.ask(op="paste", card=self.card, text=TEXT)),
                            10, "the paste")
        self.assertEqual((answer["key"], answer["read"]), ("ctrl+v", True), answer)
        pasted = self.until(lambda: records(self.log, "pasted"), 5, "the paste on the desktop")
        self.assertEqual(pasted[0]["text"], TEXT)
        self.until(lambda: self.desktop_clipboard() == TEXT, 5, "the desktop's clipboard holds it")

    def test_an_agent_never_writes_the_desktops_clipboard(self):
        subprocess.run(["xclip", "-selection", "clipboard", "-i"], input="the user's secret", text=True, timeout=5,
                       env={**self.lab.env, "DISPLAY": self.lab.desk})
        self.assertTrue(self.lab.ask(op="hand_over", card=self.card, session="ses_agent")["ok"])
        answer = self.lab.ask(op="paste", card=self.card, text="from the agent", by="agent")
        self.refused(answer, "NOT_FOR_AGENT")
        time.sleep(0.5)
        self.assertEqual(self.desktop_clipboard(), "the user's secret")
        self.assertEqual((records(self.log, "pasted"), records(self.log, "key")), ([], []))


if __name__ == "__main__":
    unittest.main()
