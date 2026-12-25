"""Paste in one step (card_paste.py, the feed's "paste"): the card's clipboard becomes exactly the text and its program's
paste key goes in, with nothing changing the clipboard in between. Through the feed as the OpenCode Watch speaks it, on
real X servers. Run it with ./sealed.sh."""
import json, os, pty, subprocess, sys, tempfile, threading, time, unittest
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
        self.assertEqual((answer["key"], answer["terminal"], answer["read"], answer["target"], answer["selection"],
                          answer["read_by"]), ("ctrl+v", False, True, "UTF8_STRING", "CLIPBOARD", "destination"), answer)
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

    def test_shift_insert_only_with_primary(self):
        # Shift+Insert pastes PRIMARY in many programs (xterm): without primary it would paste what is selected there
        card, log = self.program()
        self.refused(self.paste(card, key="shift+Insert"), "BAD_REQUEST")
        time.sleep(0.3)
        self.assertEqual(records(log, "pasted"), [])
        answer = self.paste(card, key="shift+Insert", primary=True)
        self.assertTrue(answer["ok"] and answer["read"], answer)
        self.assertEqual((answer["key"], answer["selection"]), ("shift+Insert", "PRIMARY"))
        pasted = self.until(lambda: records(log, "pasted"), 5, "the paste")
        self.assertEqual((pasted[0]["text"], pasted[0]["selection"]), (TEXT, "PRIMARY"))

    def test_two_long_requests_at_once_each_get_all_of_it(self):
        # One window asks for the text in pieces on two properties at once: each transfer ends on its own (Codex on PR 62)
        from Xlib import X, display
        import card_paste
        text = "".join(f"{n:06d}\n" for n in range(40_000))
        offer = card_paste.Offer(self.lab.host, "", text).own()
        self.addCleanup(offer.end)
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)
        w = d.screen().root.create_window(0, 0, 1, 1, 0, 0, X.InputOnly, X.CopyFromParent, event_mask=X.PropertyChangeMask)
        clipboard, utf8, incr = d.intern_atom("CLIPBOARD"), d.intern_atom("UTF8_STRING"), d.intern_atom("INCR")
        props = [d.intern_atom("_PIECES_A"), d.intern_atom("_PIECES_B")]
        for prop in props:
            w.convert_selection(clipboard, utf8, prop, X.CurrentTime)
        d.flush()
        got, started, done = {p: [] for p in props}, set(), set()
        deadline = time.time() + 15
        while len(done) < 2 and time.time() < deadline:
            if not d.pending_events():
                time.sleep(0.005)
                continue
            e = d.next_event()
            if e.type == X.SelectionNotify and e.property in props:
                first = w.get_full_property(e.property, X.AnyPropertyType)
                self.assertEqual(first.property_type, incr)
                started.add(e.property)
                w.delete_property(e.property)
                d.flush()
            elif e.type == X.PropertyNotify and e.atom in started and e.atom not in done and e.state == X.PropertyNewValue:
                piece = w.get_full_property(e.atom, X.AnyPropertyType)
                w.delete_property(e.atom)
                d.flush()
                if piece is None or not len(piece.value):
                    done.add(e.atom)
                else:
                    got[e.atom].append(bytes(piece.value))
        self.assertEqual(done, set(props), "both transfers ended")
        for prop in props:
            self.assertEqual(b"".join(got[prop]).decode(), text)

    def test_a_managers_read_is_not_the_programs(self):
        # A clipboard manager reads the feed's text after the key, then puts other text there before the busy program asks:
        # its read is not the paste, and the answer says the text may not be what arrived (Codex on pull request 62)
        card, log = self.program("--paste-delay=0.8")
        took = self.grabber(card, "late", "0.25", "OTHER TEXT")
        answer = self.paste(card)
        self.refused(answer, "CLIPBOARD_CHANGED")
        self.assertTrue(answer["pressed"], answer)
        self.until(lambda: [r["text"] for r in records(took, "read")] == [TEXT], 5, "the manager's read of the text")
        pasted = self.until(lambda: records(log, "pasted"), 5, "what the program got")
        self.assertEqual(pasted[0]["text"], "OTHER TEXT")

    def test_primary_taken_under_a_shift_insert_paste_is_noticed(self):
        # Shift+Insert reads PRIMARY here: another program takes PRIMARY after the key and before the busy program asks,
        # while CLIPBOARD still holds the text; the answer must not be ok (Codex on pull request 62, second review)
        card, log = self.program("--paste-delay=0.8")
        took = self.grabber(card, "late", "0.25", "OTHER SELECTION", selection="PRIMARY")
        answer = self.paste(card, key="shift+Insert", primary=True)
        self.refused(answer, "CLIPBOARD_CHANGED")
        self.assertTrue(answer["pressed"], answer)
        self.until(lambda: records(took, "took"), 5, "PRIMARY taken")
        pasted = self.until(lambda: records(log, "pasted"), 5, "what the program got")
        self.assertEqual((pasted[0]["text"], pasted[0]["selection"]), ("OTHER SELECTION", "PRIMARY"))

    def incr_client(self, offer_display):
        """A window that asks for the clipboard in pieces: (display, window, property)."""
        from Xlib import X, display
        d = display.Display(offer_display)
        self.addCleanup(d.close)
        w = d.screen().root.create_window(0, 0, 1, 1, 0, 0, X.InputOnly, X.CopyFromParent, event_mask=X.PropertyChangeMask)
        prop = d.intern_atom("_PIECES")
        w.convert_selection(d.intern_atom("CLIPBOARD"), d.intern_atom("UTF8_STRING"), prop, X.CurrentTime)
        d.flush()
        return d, w, prop

    def test_a_long_text_already_going_out_is_finished_after_the_clipboard_changes_hands(self):
        # The clipboard is taken while a program is still taking a long text in pieces: it gets all of it, and the feed's
        # owner ends once it has (Codex on pull request 62, second review)
        from Xlib import X
        import card_paste
        text = "".join(f"{n:06d}\n" for n in range(40_000))
        offer = card_paste.Offer(self.lab.host, "", text).own()
        self.addCleanup(offer.end)
        d, w, prop = self.incr_client(self.lab.host)
        pieces, began, ended, taken = [], False, False, False
        deadline = time.time() + 15
        while not ended and time.time() < deadline:
            if not d.pending_events():
                time.sleep(0.005)
                continue
            e = d.next_event()
            if e.type == X.SelectionNotify and e.property == prop:
                began = True
                w.delete_property(prop)
                d.flush()
            elif e.type == X.PropertyNotify and began and e.atom == prop and e.state == X.PropertyNewValue:
                piece = w.get_full_property(prop, X.AnyPropertyType)
                if pieces and not taken:        # after the first piece, somebody else takes the clipboard
                    subprocess.run(["xclip", "-selection", "clipboard", "-i"], input="someone else's", text=True,
                                   timeout=5, env={**self.lab.env, "DISPLAY": self.lab.host})
                    taken = True
                    self.until(lambda: not offer.owns(), 5, "the feed lost the clipboard")
                w.delete_property(prop)
                d.flush()
                if piece is None or not len(piece.value):
                    ended = True
                else:
                    pieces.append(bytes(piece.value))
        self.assertTrue(taken and ended, (taken, ended))
        self.assertEqual(b"".join(pieces).decode(), text)
        self.until(offer.gone.is_set, 5, "the feed's owner ended")

    def test_a_program_that_gives_up_on_a_long_text_is_not_waited_for_forever(self):
        import card_paste
        offer = card_paste.Offer(self.lab.host, "", "x" * 300_000).own()
        self.addCleanup(offer.end)
        from Xlib import X
        d, w, prop = self.incr_client(self.lab.host)
        self.until(lambda: offer.sending, 5, "a transfer in pieces")      # it never takes a piece
        subprocess.run(["xclip", "-selection", "clipboard", "-i"], input="someone else's", text=True, timeout=5,
                       env={**self.lab.env, "DISPLAY": self.lab.host})
        time.sleep(1.0)
        self.assertFalse(offer.gone.is_set(), "the accepted transfer is still waited for a while")
        self.until(offer.gone.is_set, card_paste.PIECES_IDLE + 3, "given up after PIECES_IDLE")

    def test_a_refused_agent_key_leaves_the_keyboard_where_it_was(self):
        # card_input.keys_to for an agent's key on the agent screen: when the check right before the key refuses (the
        # clipboard changed), the keyboard stays with the window that had it (Codex on pull request 62)
        import card_input
        from cards import Refused
        from Xlib import X, display
        first, second = self.window("has the keyboard", (0x22, 0x88, 0x22)), self.window("the card", (0x88, 0x22, 0x22))
        xid = lambda ident: self.lab.card(ident)["xid"]   # noqa: E731
        d = display.Display(self.lab.host)
        self.addCleanup(d.close)

        def focus():
            return d.get_input_focus().focus.id
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        inputs.deck = type("Deck", (), {"touch": lambda *a, **k: None, "find": lambda self, ident: card})()
        inputs.helds = set()
        inputs.staged_now = lambda card: True
        inputs.when_there = lambda hands, held, card, by, act, what, there=None: act()
        hands = card_input.Hands(self.lab.host, "", nested=False, own=False)
        hands.connect()
        self.addCleanup(hands.close)
        card = type("Card", (), {"wid": xid(second), "id": second, "extras": ()})()

        def refuse(hands):
            raise Refused("CLIPBOARD_CHANGED", "changed")

        def broken():
            raise RuntimeError("the key could not be sent")
        for before, prepare, error in ((refuse, lambda: (lambda: None), Refused), (None, lambda: broken, RuntimeError)):
            d.create_resource_object("window", xid(first)).set_input_focus(X.RevertToParent, X.CurrentTime)
            d.sync()
            self.until(lambda: focus() == xid(first), 3, "the first window has the keyboard")
            with self.assertRaises(error):
                inputs.keys_to(hands, card_input.Held(), card, "agent", False, prepare, "key", before)
            hands.d.sync()
            self.assertEqual(focus(), xid(first), f"after {error.__name__}")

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

    def grabber(self, card, *how, selection="CLIPBOARD"):
        said = self.lab.tmp / f"grab-{time.monotonic_ns()}.jsonl"
        proc = self.lab.start([sys.executable, "-B", str(HERE / "testkit_clipgrab.py"), *how, str(said)],
                              env={"DISPLAY": self.display(card), "GRAB_SELECTION": selection})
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
class ShellStartUp(unittest.TestCase):
    """Which start-up files a bash or zsh read, by how it was started (card_paste.bash_brackets): never one it did not
    read (Codex on pull request 62: `bash --norc` was taken to have read ~/.bashrc)."""

    def shell(self, argv, files=None, env=None, judge=None):
        import card_paste
        home = Path(tempfile.mkdtemp(prefix="home-"))
        for name, text in (files or {}).items():
            (home / name).write_text(text.replace("HOMEDIR", str(home)))
        child, fd = pty.fork()
        if child == 0:
            os.execvpe(argv[0].lstrip("-"), [a.replace("HOMEDIR", str(home)) for a in argv],
                       {"PATH": "/usr/bin:/bin", "HOME": str(home), "TERM": "xterm",
                        **{k: v.replace("HOMEDIR", str(home)) for k, v in (env or {}).items()}})

        def end():
            os.kill(child, 9)
            os.waitpid(child, 0)
            os.close(fd)
        self.addCleanup(end)
        deadline = time.time() + 5
        started = lambda: Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0")[0].decode()   # noqa: E731
        while time.time() < deadline and started() != argv[0].replace("HOMEDIR", str(home)):
            time.sleep(0.02)
        return (judge or card_paste.bash_brackets)(child)

    OFF_INPUTRC = {"inputrc": "set enable-bracketed-paste off\n"}
    BIND_ON = "bind 'set enable-bracketed-paste on'\n"

    def test_a_bash_without_its_rc_files_is_judged_without_them(self):
        files = {**self.OFF_INPUTRC, ".bashrc": self.BIND_ON}
        state, why = self.shell(["bash", "--norc", "--noprofile", "-i"], files, {"INPUTRC": "HOMEDIR/inputrc"})
        self.assertIs(state, False, why)
        # Read, the "on" comes after the "off": an "off" anywhere still wins (whether a later "on" runs is not for a reading
        # of the files to say)
        state, why = self.shell(["bash", "--noprofile", "-i"], files, {"INPUTRC": "HOMEDIR/inputrc"})
        self.assertIs(state, False, why)
        state, why = self.shell(["bash", "--noprofile", "-i"], {".bashrc": self.BIND_ON})
        self.assertIsNone(state, why)            # start-up commands ran: "on" is not for a reading to say
        state, why = self.shell(["bash", "--norc", "--noprofile", "-i"], {".bashrc": "set +o emacs\n"})
        self.assertIs(state, True, why)          # nothing of its own ran: bash 5.2's default

    def test_an_off_anywhere_wins_over_any_on(self):
        for bashrc in ('[ -n "$X" ] && ' + self.BIND_ON, "if true; then\n  " + self.BIND_ON + "fi\n",
                       # never run after a return or an exit (Codex on pull request 62, fifth review)
                       "return\n" + self.BIND_ON, "[ -z \"$PS1\" ] && return\n" + self.BIND_ON,
                       # on one line, never run (Codex on pull request 62, third review), in functions, beside another command
                       "if false; then " + self.BIND_ON.strip() + "; fi\n", "f() { " + self.BIND_ON.strip() + "; }\n",
                       "f()\n{\n  " + self.BIND_ON + "}\n", self.BIND_ON.strip() + "; true\n",
                       "case x in y) " + self.BIND_ON.strip() + " ;; esac\n", "for i in; do " + self.BIND_ON.strip() + "; done\n"):
            with self.subTest(bashrc=bashrc):
                state, why = self.shell(["bash", "-i"], {**self.OFF_INPUTRC, ".bashrc": bashrc}, {"INPUTRC": "HOMEDIR/inputrc"})
                self.assertIs(state, False, why)

    def test_an_on_that_may_not_have_run_is_not_taken_for_on(self):
        # bash 5.0 and older are off by default: only an "on" that surely ran says on
        import card_paste
        look = card_paste.StartUp(card_paste.BRACKET_SETTING, card_paste.re.compile("x"), {}, Path("/nonexistent"))
        look.found = [("on", True)]
        self.assertIsNone(look.state(False))
        look.found = [("on", False)]
        self.assertIs(look.state(False), True)
        look.found, look.uncertain = [("on", False)], True
        self.assertIsNone(look.state(True))

    def test_a_file_named_only_when_it_runs_makes_on_unknown(self):
        state, why = self.shell(["bash", "-i"], {".bashrc": '. "$SOMEWHERE/x.sh"\n'})
        self.assertIsNone(state, why)

    def test_a_file_sourced_by_a_relative_name_makes_on_unknown(self):
        # bash looks for it from its working directory (and a bare name through PATH): not known from outside
        for line in (". ./settings\n", "source settings\n"):
            with self.subTest(line=line):
                state, why = self.shell(["bash", "-i"], {".bashrc": line})
                self.assertIsNone(state, why)

    def test_readline_takes_any_other_value_for_off(self):
        for value in ("no", "Off", "0", "false"):
            with self.subTest(value=value):
                state, why = self.shell(["bash", "-i"], {"inputrc": f"set enable-bracketed-paste {value}\n"},
                                        {"INPUTRC": "HOMEDIR/inputrc"})
                self.assertIs(state, False, why)
        state, why = self.shell(["bash", "--norc", "-i"], {"inputrc": "set enable-bracketed-paste 1\n"},
                                {"INPUTRC": "HOMEDIR/inputrc"})
        self.assertIs(state, True, why)

    def test_text_that_only_exists_when_it_runs_makes_on_unknown(self):
        for line in ('eval "$(some-tool init bash)"\n', "source <(some-tool init)\n"):
            with self.subTest(line=line):
                state, why = self.shell(["bash", "-i"], {".bashrc": line})
                self.assertIsNone(state, why)

    def test_an_inputrc_a_start_up_file_names_counts(self):
        # Codex on pull request 62: ~/.inputrc on, the bashrc points readline at another file that says off
        files = {".inputrc": "set enable-bracketed-paste on\n", "custom-inputrc": "set enable-bracketed-paste off\n",
                 ".bashrc": 'export INPUTRC="$HOME/custom-inputrc"\n'}
        state, why = self.shell(["bash", "-i"], files)
        self.assertIs(state, False, why)
        files["custom-inputrc"] = "# nothing about it\n"            # it may be read instead of ~/.inputrc: on is not trusted
        state, why = self.shell(["bash", "-i"], files)
        self.assertIsNone(state, why)

    def test_a_path_relative_to_where_the_shell_started_makes_on_unknown(self):
        # Codex on pull request 62: INPUTRC=relative-inputrc, looked for from the shell's working directory at start
        for argv, env in ((["bash", "-i"], {"INPUTRC": "relative-inputrc"}),
                          (["bash", "--rcfile", "relative-rc", "-i"], {}),
                          (["bash", "-i"], {"HOME": "relative-home"})):
            with self.subTest(argv=argv, env=env):
                state, why = self.shell(argv, {"relative-inputrc": "set enable-bracketed-paste off\n"}, env)
                self.assertIsNone(state, why)

    def test_inputrc_named_but_missing_is_not_replaced_by_the_systems(self):
        # readline falls back to /etc/inputrc only when INPUTRC is not set: a missing named file reads nothing
        import card_paste
        state, why = self.shell(["bash", "--norc", "-i"], {}, {"INPUTRC": "HOMEDIR/no-such-file"})
        self.assertIs(state, True, why)
        self.assertIsNone(card_paste.environ(0x7FFFFFF0))       # a process that is not there: unknown, not {}

    def test_a_start_up_command_that_turns_line_editing_off_is_never_taken_for_on(self):
        # Codex on pull request 62: `set +o emacs` in .bashrc, readline's file on
        for command in ("set +o emacs\n", "set +o vi\n", "shopt -u expand_aliases\n", "PS1='$ '\n"):
            with self.subTest(command=command):
                state, why = self.shell(["bash", "-i"], {"inputrc": "set enable-bracketed-paste on\n", ".bashrc": command},
                                        {"INPUTRC": "HOMEDIR/inputrc"})
                self.assertIsNone(state, why)

    def test_options_not_judged_here_make_it_unknown(self):
        # Codex on pull request 62: `bash --norc --noprofile +o emacs -i` has no line editing
        for argv in (["bash", "--norc", "--noprofile", "+o", "emacs", "-i"], ["bash", "--norc", "-o", "vi", "-i"],
                     ["bash", "--norc", "+o", "vi", "+o", "emacs", "-i"], ["bash", "--norc", "-i", "-v"]):
            with self.subTest(argv=argv):
                state, why = self.shell(argv)
                self.assertIsNone(state, why)
        state, why = self.shell(["bash", "--norc", "-i"], env={"SHELLOPTS": "braceexpand:hashall"})
        self.assertIsNone(state, why)
        state, why = self.shell(["bash", "--norc", "--noprofile", "-i"])
        self.assertIs(state, True, why)

    def test_a_file_sourced_twice_counts_twice(self):
        # Codex on pull request 62: off, on, off again
        bashrc = ". HOMEDIR/off\n" + self.BIND_ON + ". HOMEDIR/off\n"
        state, why = self.shell(["bash", "-i"], {".bashrc": bashrc, "off": "bind 'set enable-bracketed-paste off'\n"})
        self.assertIs(state, False, why)

    def test_a_file_that_sources_itself_is_read_once(self):
        state, why = self.shell(["bash", "-i"], {".bashrc": ". HOMEDIR/.bashrc\n" + self.BIND_ON})
        self.assertIsNone(state, why)            # read once, and nothing says off

    def test_what_a_start_up_file_sources_counts(self):
        state, why = self.shell(["bash", "-i"], {".bashrc": "[ -f ~/.bash_aliases ] && . ~/.bash_aliases\n",
                                                 ".bash_aliases": "bind 'set enable-bracketed-paste off'\n"})
        self.assertIs(state, False, why)

    def test_a_login_bash_reads_its_profile_not_bashrc_directly(self):
        bashrc = "bind 'set enable-bracketed-paste off'\n"
        state, why = self.shell(["-bash", "-i"], {".profile": ". HOMEDIR/.bashrc\n", ".bashrc": bashrc})
        self.assertIs(state, False, why)
        state, why = self.shell(["-bash", "-i"], {".bashrc": bashrc})          # no profile sources it: not off
        self.assertIsNot(state, False, why)

    def test_an_rcfile_takes_the_place_of_bashrc(self):
        files = {".bashrc": "bind 'set enable-bracketed-paste off'\n", "other": "PS1='$ '\n"}
        state, why = self.shell(["bash", "--rcfile", "HOMEDIR/other", "-i"], files)
        self.assertIsNot(state, False, why)

    def test_a_bash_without_line_editing_has_none(self):
        state, why = self.shell(["bash", "--noediting", "-i"])
        self.assertIs(state, False, why)

    @unittest.skipUnless(os.path.exists("/usr/bin/zsh"), "no zsh here")
    def test_zsh_without_its_rc_files(self):
        import card_paste
        files = {".zshrc": "unset zle_bracketed_paste\n"}
        state, why = self.shell(["zsh", "-i"], files, judge=card_paste.zsh_brackets)
        self.assertIs(state, False, why)
        state, why = self.shell(["zsh", "-f", "-i"], files, judge=card_paste.zsh_brackets)
        self.assertIsNot(state, False, why)       # its .zshrc was not read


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


class ClipboardOwnership(unittest.TestCase):
    def test_a_queued_clipboard_write_rechecks_the_display_before_publish(self):
        import card_input
        from unittest.mock import MagicMock, patch
        from types import SimpleNamespace as N
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        first = N(info={}, wid=7, display=":3", id="one")
        second = N(info={}, wid=8, display=":4", id="one")
        inputs.deck = MagicMock()
        inputs.deck.find.side_effect = [first, second]
        inputs.allow = inputs.clip_lock = MagicMock()
        with patch.object(card_input.card_paste, "keep") as keep:
            with self.assertRaises(card_input.Refused) as refused:
                inputs.clipboard(dict(card="one", by="agent", action="set", text="example"))
        self.assertEqual(refused.exception.code, "CHANGED")
        keep.assert_not_called()

    def test_waits_for_the_new_selection_owner_before_returning(self):
        import card_paste
        from unittest.mock import MagicMock, patch
        look = MagicMock()
        look.owner.side_effect = [17, 17, 22]
        look.pid_of.return_value = 71
        proc = MagicMock(pid=71)
        proc.poll.return_value = None
        with patch.object(card_paste, "Look", return_value=look), patch.object(card_paste.subprocess, "Popen", return_value=proc):
            self.assertTrue(card_paste.keep(":5", None, "one"))
        self.assertEqual(look.owner.call_count, 3)
        look.close.assert_called_once()

    def test_a_failed_owner_is_not_a_successful_set(self):
        import card_paste
        from unittest.mock import MagicMock, patch
        proc = MagicMock()
        proc.poll.return_value = proc.wait.return_value = 1
        with patch.object(card_paste, "Look"), patch.object(card_paste.subprocess, "Popen", return_value=proc):
            self.assertFalse(card_paste.keep(":5", None, "one"))


    def test_no_new_owner_without_proof_and_no_late_writer(self):
        import card_paste
        from unittest.mock import MagicMock, patch
        for pid in (None, 9999):
            look, proc = MagicMock(), MagicMock(pid=71)
            look.owner.side_effect = [17, 22]
            look.pid_of.return_value = pid
            proc.poll.return_value = None
            with patch.object(card_paste, "Look", return_value=look), patch.object(card_paste.subprocess, "Popen", return_value=proc):
                self.assertFalse(card_paste.keep(":5", None, "one"))
            proc.kill.assert_called_once()
            proc.wait.assert_called_once()

    def test_keep_never_writes_to_a_possibly_stalled_child_pipe(self):
        import card_paste
        from unittest.mock import MagicMock, patch
        look, proc = MagicMock(), MagicMock(pid=71)
        look.owner.side_effect = [17, 22]
        look.pid_of.return_value = 71
        proc.poll.return_value = None
        with patch.object(card_paste, "Look", return_value=look), patch.object(card_paste.subprocess, "Popen", return_value=proc):
            self.assertTrue(card_paste.keep(":5", None, "字"*100000))
        proc.stdin.write.assert_not_called()

    def test_no_xres_keeps_the_existing_verified_offer(self):
        import card_paste
        from unittest.mock import MagicMock, patch
        look = MagicMock()
        look.d.has_extension.return_value = False
        look.owner.return_value = 17
        with patch.object(card_paste, "Look", return_value=look), patch.object(card_paste.subprocess, "Popen") as start:
            self.assertFalse(card_paste.keep(":5", None, "one", expected=17))
            start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
