"""A program that keeps one copy, mirrored from the desktop into a card (run with sealed.sh): a desktop X server with a window
manager and a window standing in for WeChat, an agent screen, and mirror_host.py between them. The card shows the desktop
window's pixels; a click and typed text (Chinese too) in the card reach the desktop window at the same place; the pointer is
put back at once, the window that was in front before when the user is done (MirrorStaysInFront); closing the card leaves the program open (2026-11-28: the user wants a
second open of a one-copy program to be the open one, operated from the panel)."""
import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
OPENBOX_RC = os.path.expanduser("~/.config/opencode-browser-private-display/openbox-rc.xml")
sys.path.insert(0, str(HERE))
from test_view_host import grab, start_xvfb, windows  # noqa: E402


def until(check, seconds=10, what="", dump=None):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    if dump:
        dump()
    raise AssertionError(f"not within {seconds} s: {what}")


class MirrorHost(unittest.TestCase):
    EXTRA = ()                                       # more words for the WeChat stand-in

    def setUp(self):
        self.procs, self.tmp = [], Path(tempfile.mkdtemp())
        p, self.desk = start_xvfb("1280x800x24")
        q, self.agent = start_xvfb("1600x1000x24")
        self.procs += [p, q]
        for display in (self.desk, self.agent):
            self.procs.append(subprocess.Popen(["openbox", *(["--config-file", OPENBOX_RC] if os.path.isfile(OPENBOX_RC) else [])],
                                               env={**os.environ, "DISPLAY": display}, stderr=subprocess.DEVNULL))
        time.sleep(0.6)
        self.log = self.tmp / "wechat.jsonl"
        self.procs.append(subprocess.Popen([sys.executable, "-B", str(HERE / "testkit_window.py"), "微信", "2266cc", str(self.log),
                                            "700x500", "--class=wechat", *self.EXTRA], env={**os.environ, "DISPLAY": self.desk}))
        self.other_log = self.tmp / "terminal.jsonl"
        self.procs.append(subprocess.Popen([sys.executable, "-B", str(HERE / "testkit_window.py"), "terminal", "333333",
                                            str(self.other_log), "900x700"], env={**os.environ, "DISPLAY": self.desk}))
        more = sum(1 for word in self.EXTRA if word.startswith("--second="))      # (the other words add no window)
        found = until(lambda: windows(self.desk) if len(windows(self.desk)) == 2 + more else None, what="the desktop windows")
        self.wechat, self.terminal = found["微信"]["id"], found["terminal"]["id"]
        self.dir = self.tmp / "panel-mirror1"
        self.dir.mkdir(mode=0o700)  # same private control directory as card_open
        # Someone looks at the card (card_watch.py), as the panel or the Watch would: these tests are about what it draws
        # then. A host nobody watches draws only now and then (test_mirror_cards ...only_while_someone_watches).
        import card_watch
        import threading
        watching = threading.Event()

        def look():
            while not watching.wait(0.5):
                card_watch.mark(self.dir)
        card_watch.mark(self.dir)
        threading.Thread(target=look, daemon=True).start()
        self.addCleanup(watching.set)

    def tearDown(self):
        for p in reversed(self.procs):
            p.terminate()
        for p in self.procs:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()

    def events(self, path, what):
        if not path.exists():
            return []
        return [r for r in map(json.loads, path.read_text().splitlines()) if r.get("what") == what]

    def active(self):
        from Xlib import X, display
        d = display.Display(self.desk)
        try:
            v = d.screen().root.get_full_property(d.intern_atom("_NET_ACTIVE_WINDOW"), X.AnyPropertyType)
            return int(v.value[0]) if v else 0
        finally:
            d.close()

    def xdotool(self, display, *words):
        subprocess.run(["xdotool", *map(str, words)], env={**os.environ, "DISPLAY": display, "LC_ALL": "C.UTF-8"}, check=True)

    def host(self, *more, env=None):
        proc = subprocess.Popen([sys.executable, "-B", str(HERE / "mirror_host.py"), "--dir", str(self.dir), "--title", "微信 · panel-mirror1",
                                 "--host-display", self.agent, "--source-display", self.desk, "--window", str(self.wechat),
                                 "--width", "700", "--height", "500", *more], env={**os.environ, **(env or {})}, stdout=open(os.environ.get("OUT", str(self.tmp)) + "/host.out", "w"),
                                stderr=subprocess.STDOUT, text=True)
        self.procs.append(proc)
        record = until(lambda: json.loads((self.dir / "host.json").read_text()) if (self.dir / "host.json").exists() else None, what="host.json")
        card = record["windows"][0]
        until(lambda: windows(self.agent).get("微信 · panel-mirror1"), what="the card's window")
        self.xdotool(self.agent, "windowmove", "--sync", card, 0, 0)
        time.sleep(0.5)
        placed = windows(self.agent)["微信 · panel-mirror1"]
        return proc, card, placed["x"], placed["y"]

    def pointer(self):
        from Xlib import display
        d = display.Display(self.desk)
        try:
            p = d.screen().root.query_pointer()
            return p.root_x, p.root_y
        finally:
            d.close()

    def test_mirror(self):
        # The terminal is in front on the desktop, as the OpenCode terminal is while the user works in the panel.
        self.xdotool(self.desk, "windowactivate", "--sync", self.terminal)
        self.xdotool(self.desk, "mousemove", 1200, 780)
        host = subprocess.Popen([sys.executable, "-B", str(HERE / "mirror_host.py"), "--dir", str(self.dir), "--title", "微信 · panel-mirror1",
                                 "--host-display", self.agent, "--source-display", self.desk, "--window", str(self.wechat),
                                 "--width", "700", "--height", "500"], env=os.environ, stdout=subprocess.PIPE, text=True)
        self.procs.append(host)
        record = until(lambda: json.loads((self.dir / "host.json").read_text()) if (self.dir / "host.json").exists() else None,
                       what="host.json")
        self.assertEqual(record["mirror"], {"display": self.desk, "window": self.wechat})
        card = record["windows"][0]
        shown = until(lambda: windows(self.agent).get("微信 · panel-mirror1"), what="the card's window on the agent screen")
        self.assertEqual(shown["id"], card)
        # Its pixels are the desktop window's, also while the terminal covers that window on the desktop.
        self.xdotool(self.agent, "windowmove", "--sync", card, 0, 0)
        time.sleep(0.6)
        placed = windows(self.agent)["微信 · panel-mirror1"]
        cx, cy = placed["x"], placed["y"]            # the card's own area, under the window manager's title bar
        picture = grab(self.agent, (cx + 10, cy + 10, 600, 400))
        self.assertEqual(picture.getpixel((300, 200)), (0x22, 0x66, 0xCC))

        # A click in the card is a click at the same place of the desktop window.
        self.xdotool(self.agent, "mousemove", cx + 120, cy + 90)
        self.xdotool(self.agent, "click", 1)
        press = until(lambda: self.events(self.log, "press"), what="the press on the desktop window")[-1]
        self.assertEqual((press["x"], press["y"], press["button"]), (120, 90, 1))
        self.assertEqual(self.events(self.other_log, "press"), [], "nothing reached the terminal")
        # Text typed in the card is typed into it, Chinese too.
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        # (Characters no key has, Chinese and €, are typed as the panel types them in test_mirror_cards: xdotool gives its
        # lent key back within microseconds, before any reader on that screen can read it.)
        self.xdotool(self.agent, "type", "--delay", "30", "aB")
        until(lambda: "".join(k["char"] for k in self.events(self.log, "key") if len(k["char"]) == 1).endswith("aB"),
              what="aB typed into the desktop window")
        # A moment later the pointer is where the user left it; WeChat stays in front while they are at it (its keyboard
        # focus is where they put it: MirrorStaysInFront).
        until(lambda: self.pointer() == (1200, 780), seconds=4, what="the pointer back where the user left it")
        time.sleep(0.5)
        self.assertEqual(self.active(), self.wechat)

        # Closing the card ends the mirror only: the program is still open on the desktop, and the terminal is in front again.
        self.xdotool(self.agent, "windowclose", card)
        self.assertEqual(host.wait(10), 0)
        self.assertEqual(self.active(), self.terminal)
        end = json.loads((self.dir / "app-exit.json").read_text())
        self.assertEqual((end["why"], end["mirror"]), ("closed", True))
        self.assertEqual(windows(self.desk)["微信"]["id"], self.wechat)

    def test_program_closed_ends_the_mirror(self):
        host = subprocess.Popen([sys.executable, "-B", str(HERE / "mirror_host.py"), "--dir", str(self.dir), "--title", "微信 · panel-mirror1",
                                 "--host-display", self.agent, "--source-display", self.desk, "--window", str(self.wechat)],
                                env=os.environ, stdout=subprocess.PIPE, text=True)
        self.procs.append(host)
        until(lambda: (self.dir / "host.json").exists(), what="host.json")
        self.xdotool(self.desk, "windowclose", self.wechat)
        self.assertEqual(host.wait(10), 0)
        self.assertEqual(json.loads((self.dir / "app-exit.json").read_text())["why"], "gone")


if __name__ == "__main__":
    unittest.main()


class MirrorGuards(MirrorHost):
    """What Codex found on pull request 58: input when the window did not come to the front, the user's own moves during the
    settle time, dialogs, a held button, all on real X servers."""

    def test_mirror(self):
        pass                                        # (the inherited walk-through runs once, in MirrorHost)

    def test_program_closed_ends_the_mirror(self):
        pass

    def test_nothing_is_passed_on_when_the_window_does_not_come_to_the_front(self):
        self.xdotool(self.desk, "windowactivate", "--sync", self.terminal)
        proc, card, cx, cy = self.host()
        # The desktop's window manager goes away: nothing brings WeChat to the front any more, the terminal stays in front.
        self.procs[2].terminate()
        self.procs[2].wait(5)
        time.sleep(0.3)
        self.xdotool(self.agent, "mousemove", cx + 120, cy + 90)
        self.xdotool(self.agent, "click", 1)
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "type", "x")
        time.sleep(1.0)
        self.assertEqual(self.events(self.log, "press"), [])
        self.assertEqual([k for k in self.events(self.other_log, "key")], [], "no key reached the program in front")
        self.assertEqual(self.events(self.other_log, "press"), [], "no click reached the program in front")

    def test_a_window_the_user_went_to_meanwhile_stays_in_front(self):
        self.xdotool(self.desk, "windowactivate", "--sync", self.terminal)
        self.xdotool(self.desk, "mousemove", 1200, 780)
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "mousemove", cx + 120, cy + 90)
        self.xdotool(self.agent, "click", 1)
        until(lambda: self.events(self.log, "press"), what="the click")
        # Within the settle time the user goes to another window and moves the pointer themselves.
        other = self.tmp / "other.jsonl"
        self.procs.append(subprocess.Popen([sys.executable, "-B", str(HERE / "testkit_window.py"), "browser", "885522", str(other), "300x200"],
                                           env={**os.environ, "DISPLAY": self.desk}))
        browser = until(lambda: windows(self.desk).get("browser"), what="another window")["id"]
        self.xdotool(self.desk, "windowactivate", "--sync", browser)
        self.xdotool(self.desk, "mousemove", 50, 60)
        time.sleep(1.6)
        self.assertEqual(self.active(), browser, "the window the user went to stays in front")
        self.assertEqual(self.pointer(), (50, 60), "the pointer stays where the user put it")

    def test_a_dialog_of_the_program_is_in_the_card(self):
        proc, card, cx, cy = self.host()
        # A middle press opens a dialog of the program (magenta, transient for its window) on the desktop.
        self.xdotool(self.agent, "mousemove", cx + 200, cy + 150)
        self.xdotool(self.agent, "click", 2)
        until(lambda: any(t != "微信" and t != "terminal" for t in windows(self.desk)), what="the dialog on the desktop")
        dialog = next(v for t, v in windows(self.desk).items() if t not in ("微信", "terminal"))
        wechat = windows(self.desk)["微信"]
        at = (dialog["x"] - wechat["x"] + 20, dialog["y"] - wechat["y"] + 20)
        if 0 <= at[0] < 700 and 0 <= at[1] < 500:
            until(lambda: grab(self.agent, (cx + at[0], cy + at[1], 1, 1)).getpixel((0, 0)) == (0xAA, 0x22, 0xAA), 5,
                  what="the dialog's colour where it lies over the window")

    def test_a_dialog_is_in_the_card_where_the_window_manager_does_not_reparent(self):
        # Windows stay children of the root; the window manager only lists them (Codex on pull request 58, sixth review).
        from Xlib import X, Xatom, display
        self.procs[2].terminate()                        # the desktop's openbox: its windows go back to the root
        self.procs[2].wait(5)
        time.sleep(0.4)
        d = display.Display(self.desk)
        try:
            root = d.screen().root
            listing = lambda wids: (root.change_property(d.intern_atom("_NET_CLIENT_LIST_STACKING"), Xatom.WINDOW, 32, wids),   # noqa: E731
                                    root.change_property(d.intern_atom("_NET_CLIENT_LIST"), Xatom.WINDOW, 32, wids), d.sync())
            listing([self.terminal, self.wechat])
            w = d.create_resource_object("window", self.wechat)
            w.configure(stack_mode=X.Above)
            d.sync()
            at = w.translate_coords(root, 0, 0)
            ox, oy = -at.x, -at.y
            proc, card, cx, cy = self.host()
            # Its dialog, opened on the desktop by a middle press there, 200,150 into the window.
            self.xdotool(self.desk, "mousemove", ox + 200, oy + 150)
            self.xdotool(self.desk, "click", 2)
            dialog = until(lambda: next((c for c in root.query_tree().children if c.get_wm_transient_for() and c.get_wm_transient_for().id == self.wechat), None),
                           what="the dialog on the desktop")
            listing([self.terminal, self.wechat, dialog.id])
            until(lambda: grab(self.agent, (cx + 220, cy + 170, 1, 1)).getpixel((0, 0)) == (0xAA, 0x22, 0xAA), 5,
                  what="the dialog's colour in the card")
        finally:
            d.close()

    def test_two_mirrors_never_share_or_clear_a_lent_key(self):
        # Two mirrors on one desktop lend keys at the same moment: different keys, and one giving its keys back leaves the
        # other's (Codex on pull request 58, seventh review). Each runs Mirror.lend/forget in a process of its own.
        script = """
import os, sys, time, json
sys.path.insert(0, sys.argv[1])
import mirror_host
from Xlib import display
m = mirror_host.Mirror.__new__(mirror_host.Mirror)
m.src, m.lent, m.released, m.book = display.Display(sys.argv[2]), {}, {}, mirror_host.Book(sys.argv[2])
go = float(sys.argv[4])
while time.time() < go:
    time.sleep(0.001)
code = m.lend(0x01000000 + ord(sys.argv[3]))
print(json.dumps({"code": code}), flush=True)
time.sleep(float(sys.argv[5]))
m.forget(everything=True)
print(json.dumps({"done": True}), flush=True)
time.sleep(0.5)
"""
        go = time.time() + 1.0
        a = subprocess.Popen([sys.executable, "-B", "-c", script, str(HERE), self.desk, "中", str(go), "0.3"], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "XDG_RUNTIME_DIR": str(self.tmp)})
        b = subprocess.Popen([sys.executable, "-B", "-c", script, str(HERE), self.desk, "文", str(go), "2.0"], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "XDG_RUNTIME_DIR": str(self.tmp)})
        self.procs += [a, b]
        ca, cb = json.loads(a.stdout.readline())["code"], json.loads(b.stdout.readline())["code"]
        self.assertTrue(ca and cb and ca != cb, (ca, cb))
        json.loads(a.stdout.readline())                     # the first has given its key back
        from Xlib import display
        d = display.Display(self.desk)
        try:
            self.assertEqual(d.get_keyboard_mapping(cb, 1)[0][0], 0x01000000 + ord("文"), "the other's key still holds its character")
            self.assertEqual(d.get_keyboard_mapping(ca, 1)[0][0], 0, "its own key was given back")
        finally:
            d.close()
        json.loads(b.stdout.readline())

    def test_a_click_beside_the_picture_reaches_nothing(self):
        # A 700x500 window in a 1200x900 card: the picture lies in the middle with backdrop round it. A click in the
        # backdrop is not moved onto the window's nearest edge (Codex on pull request 58, eighth review).
        proc = subprocess.Popen([sys.executable, "-B", str(HERE / "mirror_host.py"), "--dir", str(self.dir), "--title", "微信 · panel-mirror1",
                                 "--host-display", self.agent, "--source-display", self.desk, "--window", str(self.wechat),
                                 "--width", "1200", "--height", "900"], env=os.environ, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        until(lambda: windows(self.agent).get("微信 · panel-mirror1"), what="the card's window")
        card = windows(self.agent)["微信 · panel-mirror1"]
        cx, cy = card["x"], card["y"]
        self.xdotool(self.agent, "mousemove", cx + 1150, cy + 450)           # right of the picture (it ends at 950)
        self.xdotool(self.agent, "click", 1)
        time.sleep(1.0)
        self.assertEqual(self.events(self.log, "press"), [])
        self.xdotool(self.agent, "mousemove", cx + 260, cy + 210)            # on it: 10,10 of the window
        self.xdotool(self.agent, "click", 1)
        press = until(lambda: self.events(self.log, "press"), what="a press on the picture")[-1]
        self.assertEqual((press["x"], press["y"]), (10, 10))

    def test_lending_with_the_server_grabbed_never_deadlocks_with_a_key_given_back(self):
        # One mirror holds the book and the desktop's server (its input pass) and lends a key inside; another gives a
        # key back meanwhile. With one lock order both finish (Codex on pull request 58, ninth review: the other order
        # froze the desktop).
        script = """
import os, sys, time, json
sys.path.insert(0, sys.argv[1])
import mirror_host
from Xlib import display
m = mirror_host.Mirror.__new__(mirror_host.Mirror)
m.src, m.lent, m.released, m.book = display.Display(sys.argv[2]), {}, {}, mirror_host.Book(sys.argv[2])
if sys.argv[3] == "grabber":
    time.sleep(0.3)
    with m.book:
        m.src.grab_server()
        code = m.lend(0x01000000 + ord("中"))
        time.sleep(1.0)
        m.src.ungrab_server()
        m.src.sync()
else:
    code = m.lend(0x01000000 + ord("文"))
    m.released[code] = 0.0
    time.sleep(0.5)
    m.forget()
print(json.dumps({"done": sys.argv[3], "code": code}), flush=True)
"""
        env = {**os.environ, "XDG_RUNTIME_DIR": str(self.tmp)}
        a = subprocess.Popen([sys.executable, "-B", "-c", script, str(HERE), self.desk, "grabber"], stdout=subprocess.PIPE, text=True, env=env)
        b = subprocess.Popen([sys.executable, "-B", "-c", script, str(HERE), self.desk, "giver"], stdout=subprocess.PIPE, text=True, env=env)
        self.procs += [a, b]
        for proc in (a, b):
            try:
                out, _ = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                self.fail("deadlocked: a mirror waits on the other for ever")
            self.assertIn('"done"', out)

    def test_a_key_held_when_the_card_loses_the_keyboard_is_let_go_of(self):
        # Shift goes down in the card; the keyboard goes to another window of the agent screen before it comes up: the
        # desktop does not keep it down (audit).
        proc, card, cx, cy = self.host()
        other_log = self.tmp / "other-agent.jsonl"
        self.procs.append(subprocess.Popen([sys.executable, "-B", str(HERE / "testkit_window.py"), "elsewhere", "444444", str(other_log), "200x150"],
                                           env={**os.environ, "DISPLAY": self.agent}))
        other = until(lambda: windows(self.agent).get("elsewhere"), what="another window")["id"]
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "keydown", "shift")
        until(lambda: [k for k in self.events(self.log, "key") if k["char"] == "Shift_L"], what="Shift down on the desktop")
        self.xdotool(self.agent, "windowfocus", "--sync", other)
        until(lambda: [k for k in self.events(self.log, "keyup") if k["char"] == "Shift_L"], what="Shift let go of on the desktop")
        self.xdotool(self.agent, "keyup", "shift")

    def test_super_never_reaches_the_desktop(self):
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "key", "super")
        self.xdotool(self.agent, "type", "x")
        until(lambda: [k for k in self.events(self.log, "key") if k["char"] == "x"], what="x typed")
        self.assertEqual([k for k in self.events(self.log, "key") if k["char"].startswith("Super")], [])

    def test_a_click_where_something_else_lies_over_the_program_reaches_nothing(self):
        # A notification over the program's window on the desktop: the click there is not passed on (audit).
        from Xlib import X, display
        proc, card, cx, cy = self.host()
        d = display.Display(self.desk)
        try:
            w = d.create_resource_object("window", self.wechat)
            at = w.translate_coords(d.screen().root, 0, 0)
            note = d.screen().root.create_window(-at.x + 50, -at.y + 50, 200, 100, 0, d.screen().root_depth, X.InputOutput,
                                                 X.CopyFromParent, background_pixel=0xFFFF00, override_redirect=1)
            note.map()
            d.sync()
            time.sleep(0.3)
            self.xdotool(self.agent, "mousemove", cx + 100, cy + 80)                  # under the notification
            self.xdotool(self.agent, "click", 1)
            time.sleep(1.0)
            self.assertEqual(self.events(self.log, "press"), [])
            self.xdotool(self.agent, "mousemove", cx + 400, cy + 300)                 # beside it, on the program
            self.xdotool(self.agent, "click", 1)
            press = until(lambda: self.events(self.log, "press"), what="the click beside it")[-1]
            self.assertEqual((press["x"], press["y"]), (400, 300))
        finally:
            d.close()

    def test_a_held_button_does_not_keep_the_host_busy(self):
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "mousemove", cx + 120, cy + 90)
        self.xdotool(self.agent, "mousedown", 1)
        until(lambda: self.events(self.log, "press"), what="the press")
        time.sleep(1.2)                              # past the settle time, the button still held

        def cpu():
            fields = Path(f"/proc/{proc.pid}/stat").read_text().rsplit(")", 1)[1].split()
            return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
        before = cpu()
        time.sleep(2.0)
        used = cpu() - before
        self.xdotool(self.agent, "mouseup", 1)
        self.assertLess(used, 0.5, f"{used:.2f} s of CPU in 2 s while a button was held")


class MirrorTwoDocuments(MirrorHost):
    """The program has another window of its own (a second document): keys and the picture are the mirrored window's only
    (Codex on pull request 58, second review)."""
    EXTRA = ("--second=文档2",)

    def test_mirror(self):
        pass

    def test_program_closed_ends_the_mirror(self):
        pass

    def caps(self):
        from Xlib import X, display
        d = display.Display(self.desk)
        try:
            return bool(d.screen().root.query_pointer().mask & X.LockMask)
        finally:
            d.close()

    def dump(self):
        print("KEYS", [(k["char"], k["state"], k["where"]) for k in self.events(self.log, "key")], flush=True)
        print("HOST", Path(os.environ.get("OUT", str(self.tmp)), "host.out").read_text()[-1500:], "ACTIVE", self.active(), windows(self.desk), flush=True)
        return True

    def test_shift_is_as_the_desktops_keyboard_needs_it(self):
        # On the desktop, "!" is on the plain level of the key that has "1" here (another layout): Shift+1 typed on the agent
        # screen must arrive as "!", not as what that key has with Shift (Codex on pull request 58).
        from Xlib import XK, display
        d = display.Display(self.desk)
        try:
            code = d.keysym_to_keycode(XK.XK_1)
            d.change_keyboard_mapping(code, [(XK.XK_exclam, XK.XK_section)])
            d.sync()
        finally:
            d.close()
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "key", "shift+1")
        until(lambda: [k for k in self.events(self.log, "key") if k["where"] == "window" and k["char"] in ("!", "§")],
              what="the character on the desktop", dump=self.dump)
        typed = [k["char"] for k in self.events(self.log, "key") if k["where"] == "window" and k["char"] in ("!", "§")]
        self.assertEqual(typed, ["!"])

    def test_shift_with_a_key_that_types_nothing_stays_held(self):
        # Shift+Left selects: the Shift is the user's, not a character's (Codex on pull request 58, fifth review).
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "key", "shift+Left")
        left = until(lambda: [k for k in self.events(self.log, "key") if k["where"] == "window" and k["char"] == "Left"],
                     what="Left on the desktop", dump=self.dump)[-1]
        self.assertTrue(left["state"] & 1, f"Shift was held with it: {left}")

    def test_caps_lock_on_the_desktop_neither_changes_the_text_nor_is_lost(self):
        self.xdotool(self.desk, "key", "Caps_Lock")
        self.assertTrue(self.caps())
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "type", "--delay", "30", "aB")
        until(lambda: "".join(k["char"] for k in self.events(self.log, "key") if k["where"] == "window" and len(k["char"]) == 1).endswith("aB"),
              what="aB typed as it was, with Caps Lock on at the desktop", dump=self.dump)
        until(lambda: self.caps(), seconds=4, what="Caps Lock on again at the desktop")


class Layout(unittest.TestCase):
    """Where the program's window and its dialogs and menus go in the card, and how a place in the card is found on the
    desktop again (no X server needed)."""

    def test_the_window_alone_lies_in_the_middle_and_is_never_enlarged(self):
        import mirror_host
        self.assertEqual(mirror_host.place((700, 500), (0, 0, 700, 500), (1000, 800)), (1.0, 150, 150, 700, 500))
        self.assertEqual(mirror_host.place((2000, 1000), (0, 0, 2000, 1000), (1000, 800)), (0.5, 0, 150, 1000, 500))

    def test_a_dialog_beyond_the_window_keeps_the_window_where_it_was_while_there_is_room(self):
        # The dialog reaches 100 px right of and 60 px below the window: the window stays at 150,150 and the canvas
        # grows round it (Codex on pull request 59: a dialog was clipped to the window's rectangle).
        import mirror_host
        self.assertEqual(mirror_host.place((700, 500), (0, 0, 800, 560), (1000, 800)), (1.0, 150, 150, 800, 560))
        # Up and to the left of the window: the canvas starts there, the window still lies where it was.
        self.assertEqual(mirror_host.place((700, 500), (-100, -80, 800, 580), (1000, 800)), (1.0, 50, 70, 800, 580))

    def test_a_dialog_with_no_room_beside_the_window_moves_it_as_little_as_needed(self):
        import mirror_host
        # 300 px beyond the right edge, the card has 150 beside the window: the window moves 150 to the left.
        self.assertEqual(mirror_host.place((700, 500), (0, 0, 1000, 500), (1000, 800)), (1.0, 0, 150, 1000, 500))

    def test_a_dialog_larger_than_the_card_makes_everything_smaller(self):
        import mirror_host
        scale, x, y, w, h = mirror_host.place((700, 500), (-200, -100, 1600, 1000), (1000, 800))
        self.assertEqual((scale, w, h), (0.625, 1000, 625))
        self.assertEqual((x, y), (0, 87))

    def test_a_place_in_the_card_is_the_same_place_on_the_desktop(self):
        import mirror_host
        view = mirror_host.place((700, 500), (-100, -80, 800, 580), (1000, 800))
        # The canvas starts 100 px left of and 80 above the window; the card shows it from 50,70.
        self.assertEqual(mirror_host.canvas_point(view, (-100, -80, 800, 580), 50, 70), (-100, -80))
        self.assertEqual(mirror_host.canvas_point(view, (-100, -80, 800, 580), 150 + 10, 150 + 10), (10, 10))
        small = mirror_host.place((700, 500), (-200, -100, 1600, 1000), (1000, 800))
        self.assertEqual(mirror_host.canvas_point(small, (-200, -100, 1600, 1000), 0, 87), (-200, -100))
        self.assertEqual(mirror_host.canvas_point(small, (-200, -100, 1600, 1000), 999, 711), (1398, 898))
        self.assertEqual(mirror_host.canvas_point(small, (-200, -100, 1600, 1000), 2000, 2000), (1399, 899))   # kept on it


class KeyCase(unittest.TestCase):
    """Which character a key of the agent screen types, with its Shift and Caps Lock (Codex on pull request 59: Caps Lock
    of the agent screen was not read, while the desktop's is turned off for typing)."""

    def test_caps_lock_gives_capitals_of_letters_only(self):
        import mirror_host
        from Xlib import X, XK
        a, A, one, bang = XK.XK_a, XK.XK_A, XK.XK_1, XK.XK_exclam
        self.assertEqual(mirror_host.chosen(a, A, 0), a)
        self.assertEqual(mirror_host.chosen(a, A, X.ShiftMask), A)
        self.assertEqual(mirror_host.chosen(a, A, X.LockMask), A)
        self.assertEqual(mirror_host.chosen(a, A, X.LockMask | X.ShiftMask), a)      # Shift with Caps Lock: small (XKB's ALPHABETIC)
        self.assertEqual(mirror_host.chosen(one, bang, X.LockMask), one)
        self.assertEqual(mirror_host.chosen(one, bang, X.LockMask | X.ShiftMask), bang)

    def test_letters_beyond_ascii_and_keys_with_one_level(self):
        import mirror_host
        from Xlib import X, XK
        self.assertEqual(mirror_host.chosen(XK.XK_odiaeresis, XK.XK_Odiaeresis, X.LockMask), XK.XK_Odiaeresis)
        cyr_lower, cyr_upper = 0x6C1, 0x6E1                 # Cyrillic_a, Cyrillic_A
        self.assertEqual(mirror_host.chosen(cyr_lower, cyr_upper, X.LockMask), cyr_upper)
        self.assertEqual(mirror_host.chosen(XK.XK_Return, 0, X.LockMask), XK.XK_Return)
        self.assertEqual(mirror_host.chosen(XK.XK_a, 0, X.LockMask), XK.XK_A)         # one level: its capital all the same


class MirrorReview59(MirrorHost):
    """What Codex found on pull request 59 (the snapshot of 0.9.3-mirror), on real X servers: the order of what is passed
    on, dialogs beyond the window, Caps Lock of the agent screen, and a menu of the program that holds the keyboard."""
    EXTRA = ("--menu-grab",)

    def test_mirror(self):
        pass

    def test_program_closed_ends_the_mirror(self):
        pass

    def keys(self, where="window", what="key"):
        return [k for k in self.events(self.log, what) if k["where"] == where]

    def dump(self):
        print("LOG", self.log.read_text()[-3000:] if self.log.exists() else None, flush=True)
        print("HOST", Path(os.environ.get("OUT", str(self.tmp)), "host.out").read_text()[-1500:], flush=True)
        return True

    def held_back(self):
        """The desktop's window manager stops for a moment: what is read next waits in the mirror for the program to come
        to the front, as on a busy desktop. It goes on within the wait the mirror allows (ACTIVATE_WAIT)."""
        import signal
        manager = self.procs[2]
        self.xdotool(self.desk, "windowactivate", "--sync", self.terminal)
        os.kill(manager.pid, signal.SIGSTOP)
        return lambda: os.kill(manager.pid, signal.SIGCONT)

    def test_a_held_ctrl_is_still_held_for_the_key_it_was_held_for(self):
        # Ctrl goes down and is passed on; what comes next, "c down, c up, Ctrl up", waits for WeChat to come forward.
        # Ctrl is let go of after the c, not before it.
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "keydown", "ctrl")
        until(lambda: [k for k in self.keys() if k["char"] == "Control_L"], what="Ctrl down on the desktop")
        go_on = self.held_back()
        try:
            self.xdotool(self.agent, "key", "--delay", "0", "c", "keyup", "--delay", "0", "ctrl")
            time.sleep(0.15)
        finally:
            go_on()
        c = until(lambda: [k for k in self.keys() if k["char"] == "c"], what="c on the desktop", dump=self.dump)[-1]
        self.assertTrue(c["state"] & 4, f"Ctrl was held with the c: {c}")
        up = until(lambda: [k for k in self.keys(what="keyup") if k["char"] == "Control_L"], what="Ctrl let go of")[-1]
        self.assertGreater(up["t"], c["t"])

    def test_a_drag_keeps_its_moves_before_the_button_comes_up(self):
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "mousemove", cx + 120, cy + 90)
        self.xdotool(self.agent, "mousedown", 1)
        until(lambda: self.events(self.log, "press"), what="the press")
        go_on = self.held_back()
        try:
            self.xdotool(self.agent, "mousemove", cx + 200, cy + 150, "mousemove", cx + 300, cy + 200, "mouseup", 1)
            time.sleep(0.15)
        finally:
            go_on()
        release = until(lambda: self.events(self.log, "release"), what="the release", dump=self.dump)[-1]
        self.assertEqual((release["x"], release["y"]), (300, 200))
        dragged = [(m["x"], m["y"]) for m in self.events(self.log, "move") if m["state"] & 0x100 and m["t"] <= release["t"]]
        self.assertIn((200, 150), dragged, "the moves with the button held came before its release")

    def test_caps_lock_of_the_agent_screen_gives_capitals(self):
        self.xdotool(self.agent, "key", "Caps_Lock")                       # before the card is there: the agent screen's own
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "key", "--delay", "40", "a", "shift+b", "1")
        until(lambda: "".join(k["char"] for k in self.keys() if len(k["char"]) == 1).endswith("Ab1"),
              what="Ab1 with Caps Lock on at the agent screen", dump=self.dump)
        # Caps Lock pressed in the card turns the agent screen's off: small letters again, and the desktop's Caps Lock is
        # never turned on by it (the key is not passed on).
        self.xdotool(self.agent, "key", "--delay", "40", "Caps_Lock", "c", "D")
        until(lambda: "".join(k["char"] for k in self.keys() if len(k["char"]) == 1).endswith("Ab1cD"),
              what="cD with Caps Lock off again", dump=self.dump)
        self.assertEqual([k for k in self.keys() if k["char"] == "Caps_Lock"], [], "Caps Lock did not reach the desktop")
        time.sleep(1.2)                                                    # past the settle time
        from Xlib import X, display
        d = display.Display(self.desk)
        try:
            self.assertFalse(d.screen().root.query_pointer().mask & X.LockMask, "the desktop's Caps Lock is as it was: off")
        finally:
            d.close()

    def test_a_dialog_beyond_the_window_is_seen_and_clicked(self):
        # A card with room round the window; a dialog opened near the window's lower right corner reaches beyond it.
        proc, card, cx, cy = self.host("--width", "1000", "--height", "800")
        self.xdotool(self.agent, "mousemove", cx + 150 + 640, cy + 150 + 440)
        self.xdotool(self.agent, "click", 2)
        dialog = until(lambda: next((v for t, v in windows(self.desk).items() if t not in ("微信", "terminal")), None), what="the dialog")
        wechat = windows(self.desk)["微信"]
        dx, dy = dialog["x"] - wechat["x"], dialog["y"] - wechat["y"]
        inside = (150, 110)                                                # a place of the dialog right of or below the window
        self.assertTrue(dx + inside[0] >= 700 or dy + inside[1] >= 500, (dx, dy))
        x, y = cx + 150 + dx + inside[0], cy + 150 + dy + inside[1]
        until(lambda: grab(self.agent, (x, y, 1, 1)).getpixel((0, 0)) == (0xAA, 0x22, 0xAA), 5, what="the dialog beyond the window in the card")
        self.xdotool(self.agent, "mousemove", x, y)
        self.xdotool(self.agent, "click", 1)
        press = until(lambda: [p for p in self.events(self.log, "press") if p["where"] == "dialog"], what="the click on the dialog")[-1]
        self.assertEqual((press["x"], press["y"], press["button"]), (*inside, 1))

    def test_keys_reach_a_menu_of_the_program_that_holds_the_keyboard(self):
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "mousemove", cx + 200, cy + 150)
        self.xdotool(self.agent, "click", 3)
        until(lambda: self.events(self.log, "menu_grab"), what="the menu holding the keyboard")
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "key", "--delay", "40", "Down", "Return", "Escape")
        until(lambda: [k["char"] for k in self.keys("menu")] == ["Down", "\r", "\x1b"], what="the keys in the menu", dump=self.dump)

    def test_keys_never_reach_the_program_while_another_program_holds_the_keyboard(self):
        # Another client shows a popup of its own over everything and grabs the keyboard (a run dialog, the overview):
        # keys typed into the card are kept, until it lets go.
        holder = subprocess.Popen([sys.executable, "-B", "-c", """
import sys, time
from Xlib import X, display
d = display.Display(sys.argv[1]); root = d.screen().root
w = root.create_window(0, 0, 200, 100, 0, d.screen().root_depth, X.InputOutput, X.CopyFromParent, background_pixel=0xFFFF00, override_redirect=1)
w.map(); d.sync()
while w.grab_keyboard(False, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime) != X.GrabSuccess:
    time.sleep(0.02)
print("grabbed", flush=True)
sys.stdin.readline()
d.ungrab_keyboard(X.CurrentTime); w.destroy(); d.sync()
print("let go", flush=True)
time.sleep(30)
""", self.desk], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env={**os.environ, "DISPLAY": self.desk})
        self.procs.append(holder)
        proc, card, cx, cy = self.host()
        self.assertEqual(holder.stdout.readline().strip(), "grabbed")
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "key", "x")
        time.sleep(1.5)
        self.assertEqual([k for k in self.keys() if k["char"] == "x"], [], "no key reached the program")
        holder.stdin.write("\n")
        holder.stdin.flush()
        self.assertEqual(holder.stdout.readline().strip(), "let go")
        time.sleep(1.5)                                                    # (past the settle time: a new run of input)
        self.xdotool(self.agent, "key", "y")
        until(lambda: [k for k in self.keys() if k["char"] == "y"], what="y once the keyboard is free")


HOLDER = """
import select, sys, time
from Xlib import X, display
d = display.Display(sys.argv[1]); root = d.screen().root
while root.grab_keyboard(False, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime) != X.GrabSuccess:
    time.sleep(0.02)
print("grabbed", flush=True)
got = 0                                       # keys that reached this client through its grab
while True:
    while d.pending_events():
        got += d.next_event().type == X.KeyPress
    if select.select([sys.stdin, d.fileno()], [], [], 1)[0].count(sys.stdin):
        break
d.ungrab_keyboard(X.CurrentTime); d.sync()
print("let go", got, flush=True)
time.sleep(30)
"""


class MirrorReview60(MirrorHost):
    """What Codex found on pull request 60 (0.9.4's review), on real X servers: a popup of the program that is only shown
    says nothing about who holds the keyboard; a key lent for a character and held must be let go of also while the next
    character waits for a key."""

    def test_mirror(self):
        pass

    def test_program_closed_ends_the_mirror(self):
        pass

    def keys(self, where="window", what="key"):
        return [k for k in self.events(self.log, what) if k["where"] == where]

    def dump(self):
        print("LOG", self.log.read_text()[-3000:] if self.log.exists() else None, flush=True)
        print("HOST", Path(os.environ.get("OUT", str(self.tmp)), "host.out").read_text()[-1500:], flush=True)
        return True

    def test_another_clients_grab_keeps_the_keys_while_a_popup_of_the_program_is_shown(self):
        # The program's menu (one that takes no keyboard: a tooltip, a drop-down) is open on top; then another client
        # grabs the keyboard on the root window, with no window of its own. Keys typed in the card are kept.
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "mousemove", cx + 200, cy + 150)
        self.xdotool(self.agent, "click", 3)
        until(lambda: popup_shown(self.desk), what="the program's popup on the desktop")
        holder = subprocess.Popen([sys.executable, "-B", "-c", HOLDER, self.desk], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                  env={**os.environ, "DISPLAY": self.desk})
        self.procs.append(holder)
        self.assertEqual(holder.stdout.readline().strip(), "grabbed")
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "key", "x")
        time.sleep(1.5)
        self.assertEqual([k for k in self.events(self.log, "key") if k["char"] == "x"], [], "no key reached the program")
        holder.stdin.write("\n")
        holder.stdin.flush()
        self.assertEqual(holder.stdout.readline().strip(), "let go 0", "no key was sent to the holder of the grab either")
        time.sleep(1.5)
        self.xdotool(self.agent, "key", "y")
        until(lambda: [k for k in self.events(self.log, "key") if k["char"] == "y"], what="y once the keyboard is free", dump=self.dump)

    def test_a_held_lent_key_is_let_go_of_while_the_next_character_waits_for_a_key(self):
        # q and w are on no key of the desktop's keyboard: each is typed by lending a key, and only one key may be lent at
        # once. q is held, w is pressed, q is let go of: q's key comes up at once, and w comes when it is free again.
        from Xlib import XK, display
        d = display.Display(self.desk)
        try:
            d.change_keyboard_mapping(d.keysym_to_keycode(XK.XK_q), [(XK.XK_paragraph, XK.XK_paragraph)])
            d.change_keyboard_mapping(d.keysym_to_keycode(XK.XK_w), [(XK.XK_masculine, XK.XK_masculine)])
            d.sync()
        finally:
            d.close()
        proc, card, cx, cy = self.host(env={"OPENCODE_MIRROR_LEND_MOST": "1"})
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "keydown", "q")
        until(lambda: [k for k in self.keys() if k["char"] == "q"], what="q down on the desktop", dump=self.dump)
        start = time.time()
        self.xdotool(self.agent, "keydown", "w", "keyup", "q", "keyup", "w")
        up = until(lambda: [k for k in self.keys(what="keyup") if k["char"] == "q"], seconds=5, what="q let go of", dump=self.dump)[-1]
        self.assertLess(up["t"] - start, 3.0, "q came up at once, not after the 30 s safeguard")
        until(lambda: [k for k in self.keys() if k["char"] == "w"], seconds=8, what="w once a key was free", dump=self.dump)

    def test_a_focus_change_during_another_clients_grab_is_not_the_programs_grab(self):
        # Another client holds the keyboard; then the input focus is set to the program's shown popup. Its FocusIn is in
        # WhileGrabbed mode: a focus change under someone else's grab, not the program's grab (Codex on pull request 60,
        # second review). Keys stay kept.
        from Xlib import X, display
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "mousemove", cx + 200, cy + 150)
        self.xdotool(self.agent, "click", 3)
        popup = until(lambda: popups(self.desk), what="the program's popup on the desktop")[-1]
        time.sleep(0.3)                                                    # (watched by now)
        holder = subprocess.Popen([sys.executable, "-B", "-c", HOLDER, self.desk], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                  env={**os.environ, "DISPLAY": self.desk})
        self.procs.append(holder)
        self.assertEqual(holder.stdout.readline().strip(), "grabbed")
        # The desktop's window manager takes the focus back at once (openbox did): it stops meanwhile.
        import signal
        manager = self.procs[2]
        os.kill(manager.pid, signal.SIGSTOP)
        try:
            d = display.Display(self.desk)
            try:
                d.set_input_focus(d.create_resource_object("window", popup), X.RevertToParent, X.CurrentTime)
                d.sync()
            finally:
                d.close()
            time.sleep(0.3)
            self.xdotool(self.agent, "windowfocus", "--sync", card)
            self.xdotool(self.agent, "key", "x")
            time.sleep(1.5)
        finally:
            os.kill(manager.pid, signal.SIGCONT)
        holder.stdin.write("\n")
        holder.stdin.flush()
        self.assertEqual(holder.stdout.readline().strip(), "let go 0", "no key was sent to the holder of the grab")

    def test_a_lent_key_pressed_again_behind_a_waiting_character_keeps_its_release(self):
        # One lendable key; q is held. Then "w down, q up, q down, q up, w up": the first q up goes ahead of the waiting w,
        # the second stays with the second q down, and nothing is left held (Codex on pull request 60, second review).
        from Xlib import XK, display
        d = display.Display(self.desk)
        try:
            d.change_keyboard_mapping(d.keysym_to_keycode(XK.XK_q), [(XK.XK_paragraph, XK.XK_paragraph)])
            d.change_keyboard_mapping(d.keysym_to_keycode(XK.XK_w), [(XK.XK_masculine, XK.XK_masculine)])
            d.sync()
        finally:
            d.close()
        proc, card, cx, cy = self.host(env={"OPENCODE_MIRROR_LEND_MOST": "1"})
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "keydown", "q")
        until(lambda: [k for k in self.keys() if k["char"] == "q"], what="q down on the desktop", dump=self.dump)
        self.xdotool(self.agent, "keydown", "--delay", "0", "w", "keyup", "--delay", "0", "q", "keydown", "--delay", "0", "q",
                     "keyup", "--delay", "0", "q", "keyup", "--delay", "0", "w")
        count = lambda what, char: len([k for k in self.keys(what=what) if k["char"] == char])   # noqa: E731
        until(lambda: (count("key", "q"), count("keyup", "q"), count("key", "w"), count("keyup", "w")) == (2, 2, 1, 1), seconds=10,
              what="q twice down and twice up, w once, nothing held", dump=self.dump)



class MirrorGrabEnds(MirrorHost):
    """A grab of the program's menu that ends with no focus event of its own (Codex on pull request 60, third review): the
    menu takes the focus, lets go of the keyboard while it has it, stays open, and the focus goes back to the window. A
    grab of another client afterwards keeps the keys. (Xvfb sends an ungrab FocusOut/FocusIn pair also when the grab's
    window has the focus, so 5ae64ef passes this too; the normal-mode focus events that clear the record are the guard for
    a server that sends none.)"""
    EXTRA = ("--menu-grab",)

    def test_mirror(self):
        pass

    def test_program_closed_ends_the_mirror(self):
        pass

    def test_a_grab_that_ended_without_its_own_focus_event_is_not_taken_for_a_later_one(self):
        proc, card, cx, cy = self.host()
        self.xdotool(self.agent, "mousemove", cx + 200, cy + 150)
        self.xdotool(self.agent, "click", 3)
        until(lambda: self.events(self.log, "menu_grab"), what="the menu holding the keyboard")
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "key", "u")
        until(lambda: self.events(self.log, "menu_let_go"), what="the menu letting go of the keyboard, still open")
        self.assertTrue(popup_shown(self.desk))
        holder = subprocess.Popen([sys.executable, "-B", "-c", HOLDER, self.desk], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                  env={**os.environ, "DISPLAY": self.desk})
        self.procs.append(holder)
        self.assertEqual(holder.stdout.readline().strip(), "grabbed")
        time.sleep(1.2)                                                    # (past the settle time: a new run of input)
        self.xdotool(self.agent, "key", "x")
        time.sleep(1.5)
        holder.stdin.write("\n")
        holder.stdin.flush()
        self.assertEqual(holder.stdout.readline().strip(), "let go 0", "no key was sent to the holder of the grab")

class Owned(unittest.TestCase):
    """A window is the program's only when the program's process is known (Codex on pull request 60, second review: an
    unknown owner and an unknown window are not the same process)."""

    def test_an_unknown_process_owns_nothing(self):
        import mirror_host
        m = mirror_host.Mirror.__new__(mirror_host.Mirror)
        m.pid_of = lambda wid: None
        m.owner = None
        self.assertFalse(m.owned(5))
        m.owner, m.pid_of = 42, (lambda wid: 42)
        self.assertTrue(m.owned(5))
        m.pid_of = lambda wid: None
        self.assertFalse(m.owned(5))


def popups(display_name):
    """The shown override-redirect windows on the root (menus, popups), bottom to top."""
    from Xlib import X, display
    d = display.Display(display_name)
    try:
        return [c.id for c in d.screen().root.query_tree().children
                if (lambda a: a.override_redirect and a.map_state == X.IsViewable)(c.get_attributes())]
    finally:
        d.close()


def popup_shown(display_name):
    """Whether an override-redirect window (a menu, a popup) is shown on the root."""
    from Xlib import X, display
    d = display.Display(display_name)
    try:
        return any(a.override_redirect and a.map_state == X.IsViewable
                   for a in (c.get_attributes() for c in d.screen().root.query_tree().children))
    finally:
        d.close()


class MirrorStaysInFront(MirrorHost):
    """The program stays in front while the user works in its card (the OpenCode Watch on the user's WeChat, 2026-11-29):
    WeChat brought to the front again puts its keyboard focus on the empty message box, so a select, the key pad, 复制
    copied nothing when what was in front before came back 0.9 s after every input. The stand-in does the same
    (testkit_window --focus-reset). What was in front comes back after a long pause, when the card loses the keyboard,
    leaves the stage or closes."""
    EXTRA = ("--focus-reset",)

    def test_mirror(self):
        pass

    def test_program_closed_ends_the_mirror(self):
        pass

    def start(self, **env):
        self.xdotool(self.desk, "windowactivate", "--sync", self.terminal)
        self.xdotool(self.desk, "mousemove", 1200, 780)
        proc, card, cx, cy = self.host(env=env)
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        return proc, card, cx, cy

    def drag(self, cx, cy):
        """A drag over a message bubble, in the card."""
        self.xdotool(self.agent, "mousemove", cx + 100, cy + 80)
        self.xdotool(self.agent, "mousedown", 1)
        self.xdotool(self.agent, "mousemove", cx + 160, cy + 85)
        self.xdotool(self.agent, "mousemove", cx + 220, cy + 90)
        self.xdotool(self.agent, "mouseup", 1)
        return until(lambda: self.events(self.log, "release"), what="the drag on the desktop window")[-1]

    def resets_since(self, t):
        return [r for r in self.events(self.log, "focus_reset") if r["t"] > t]

    def test_a_copy_after_a_pause_copies_what_the_drag_selected(self):
        proc, card, cx, cy = self.start()
        end = self.drag(cx, cy)
        time.sleep(1.6)                         # the key pad opened, 复制 found: always longer than the old 0.9 s
        self.assertEqual(self.active(), self.wechat, "WeChat stays in front between the inputs")
        self.assertEqual(self.pointer(), (1200, 780), "the pointer is back where the user left it meanwhile")
        self.xdotool(self.agent, "key", "ctrl+c")
        copied = until(lambda: self.events(self.log, "copied"), what="Ctrl+C in WeChat")[-1]
        self.assertEqual(copied["text_focus"], "bubble", "Ctrl+C reached what the drag selected, not the message box")
        self.assertEqual(self.resets_since(end["t"]), [], "WeChat was never brought to the front again")

    def test_keys_with_pauses_between_them_never_bring_it_to_the_front_again(self):
        proc, card, cx, cy = self.start()
        end = self.drag(cx, cy)
        for key in ("ctrl+a", "ctrl+c", "ctrl+v"):
            time.sleep(1.3)
            self.xdotool(self.agent, "key", key)
        until(lambda: any(k["char"] == "v" for k in self.events(self.log, "key")), what="the last key")
        keys = [k for k in self.events(self.log, "key") if k["char"] in "acv"]
        self.assertEqual([k["text_focus"] for k in keys], ["bubble"] * 3, keys)
        self.assertEqual(self.resets_since(end["t"]), [])

    def test_what_was_in_front_comes_back_after_a_long_pause(self):
        proc, card, cx, cy = self.start(OPENCODE_MIRROR_IDLE="3")
        clicked = self.drag(cx, cy)["t"]
        time.sleep(1.5)
        self.assertEqual(self.active(), self.wechat, "not yet: the user may be about to go on")
        until(lambda: self.active() == self.terminal, seconds=4, what="the terminal in front again after the pause")
        self.assertGreaterEqual(time.time() - clicked, 2.8)
        self.assertEqual(self.pointer(), (1200, 780))

    def test_what_was_in_front_comes_back_when_the_card_loses_the_keyboard(self):
        proc, card, cx, cy = self.start()
        self.drag(cx, cy)
        time.sleep(1.2)
        self.assertEqual(self.active(), self.wechat)
        other = self.tmp / "agent-window.jsonl"
        self.procs.append(subprocess.Popen([sys.executable, "-B", str(HERE / "testkit_window.py"), "agent page", "885522", str(other),
                                            "300x200"], env={**os.environ, "DISPLAY": self.agent}))
        page = until(lambda: windows(self.agent).get("agent page"), what="another window on the agent screen")["id"]
        self.xdotool(self.agent, "windowactivate", "--sync", page)
        self.xdotool(self.agent, "windowfocus", "--sync", page)
        until(lambda: self.active() == self.terminal, seconds=4, what="the terminal in front once the card lost the keyboard")

    def test_a_moment_without_the_keyboard_keeps_it_in_front(self):
        # An agent's keys into another card take the keyboard for a moment and give it back (card_input.keys_to).
        proc, card, cx, cy = self.start()
        end = self.drag(cx, cy)
        other = self.tmp / "agent-window.jsonl"
        self.procs.append(subprocess.Popen([sys.executable, "-B", str(HERE / "testkit_window.py"), "agent page", "885522", str(other),
                                            "300x200"], env={**os.environ, "DISPLAY": self.agent}))
        page = until(lambda: windows(self.agent).get("agent page"), what="another window on the agent screen")["id"]
        self.xdotool(self.agent, "windowfocus", "--sync", page)
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        time.sleep(1.5)
        self.assertEqual(self.active(), self.wechat)
        self.xdotool(self.agent, "key", "ctrl+c")
        self.assertEqual(until(lambda: self.events(self.log, "copied"), what="Ctrl+C")[-1]["text_focus"], "bubble")
        self.assertEqual(self.resets_since(end["t"]), [])

    def test_what_was_in_front_comes_back_when_the_card_leaves_the_stage(self):
        settings = self.tmp / "screen" / "settings.json"
        settings.parent.mkdir()
        stage_file = settings.with_name("stage.json")
        self.xdotool(self.desk, "windowactivate", "--sync", self.terminal)
        proc, card, cx, cy = self.host(env={"OPENCODE_AGENT_SCREEN_SETTINGS": str(settings)})
        stage_file.write_text(json.dumps({"selected": card, "cards": [{"wid": card}, {"wid": 0x7777}]}))
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.drag(cx, cy)
        time.sleep(1.2)
        self.assertEqual(self.active(), self.wechat)
        stage_file.write_text(json.dumps({"selected": 0x7777, "cards": [{"wid": card}, {"wid": 0x7777}]}))
        until(lambda: self.active() == self.terminal, seconds=3, what="the terminal in front once another card is on the stage")

    def test_closing_the_card_puts_back_what_was_in_front(self):
        proc, card, cx, cy = self.start()
        self.drag(cx, cy)
        time.sleep(1.2)
        self.assertEqual(self.active(), self.wechat)
        self.xdotool(self.agent, "windowclose", card)
        self.assertEqual(proc.wait(10), 0)
        self.assertEqual(self.active(), self.terminal)

    def test_a_window_the_user_goes_to_while_it_is_held_is_what_comes_back(self):
        proc, card, cx, cy = self.start(OPENCODE_MIRROR_IDLE="3")
        self.drag(cx, cy)
        other = self.tmp / "other.jsonl"
        self.procs.append(subprocess.Popen([sys.executable, "-B", str(HERE / "testkit_window.py"), "browser", "885522", str(other), "300x200"],
                                           env={**os.environ, "DISPLAY": self.desk}))
        browser = until(lambda: windows(self.desk).get("browser"), what="another window")["id"]
        self.xdotool(self.desk, "windowactivate", "--sync", browser)
        time.sleep(0.5)
        self.xdotool(self.agent, "mousemove", cx + 300, cy + 200)
        self.xdotool(self.agent, "click", 1)
        until(lambda: self.active() == self.wechat, seconds=3, what="WeChat in front for the click")
        until(lambda: self.active() == browser, seconds=6, what="the browser the user went to comes back, not the terminal")


class MirrorTakeOver(MirrorHost):
    """A host of a new release takes over from the one running (mirror_relaunch.py at a go-live): the card window comes
    back on the same desktop window, where it was, and with --handover the program stays in front with what the user had
    selected in it."""
    EXTRA = ("--focus-reset",)

    def test_mirror(self):
        pass

    def test_program_closed_ends_the_mirror(self):
        pass

    def card_window(self, wid):
        return next((w for w in windows(self.agent).values() if w["id"] == wid), None)

    def prop(self, wid, name):
        from Xlib import X, display
        d = display.Display(self.agent)
        try:
            value = d.create_resource_object("window", wid).get_full_property(d.intern_atom(name), X.AnyPropertyType)
            return list(value.value) if value else None
        finally:
            d.close()

    def second(self, old, card, *more, env=None):
        from mirror_host import start_of
        proc = subprocess.Popen([sys.executable, "-B", str(HERE / "mirror_host.py"), "--dir", str(self.dir), "--title", "微信 · panel-mirror1",
                                 "--host-display", self.agent, "--source-display", self.desk, "--window", str(self.wechat),
                                 "--width", "300", "--height", "200", "--replaces", f"{old.pid}:{start_of(old.pid)}:{card}", *more],
                                env={**os.environ, **(env or {})}, stdout=open(self.out(), "w"), stderr=subprocess.STDOUT)
        self.procs.append(proc)
        return proc

    def out(self):
        return Path(os.environ.get("OUT", str(self.tmp))) / f"second-{self._testMethodName}.out"

    def took_over(self, proc):
        record = until(lambda: (lambda r: r if r.get("pid") == proc.pid else None)(
            json.loads((self.dir / "host.json").read_text())), what="host.json names the new host",
            dump=lambda: print(self.out().read_text(), flush=True))
        return record["windows"][0]

    def test_with_handover_the_program_stays_in_front_with_what_was_selected(self):
        (self.dir / "card.json").write_text(json.dumps({"kind": "app", "mirror": True}))
        self.xdotool(self.desk, "windowactivate", "--sync", self.terminal)
        old, card, cx, cy = self.host()
        self.xdotool(self.agent, "windowfocus", "--sync", card)
        self.xdotool(self.agent, "mousemove", cx + 100, cy + 80)
        self.xdotool(self.agent, "click", 1)
        pressed = until(lambda: self.events(self.log, "press"), what="the press")[-1]["t"]
        before = self.card_window(card)
        new = self.second(old, card, "--handover")
        wid = self.took_over(new)
        self.assertEqual(old.wait(10), 0, "the old host went")
        self.assertNotEqual(wid, card)
        self.assertFalse((self.dir / "app-exit.json").exists(), "the card did not end")
        self.assertFalse((self.dir / "handover.json").exists())
        self.assertEqual(json.loads((self.dir / "card.json").read_text())["xid"], wid)
        after = self.card_window(wid)
        self.assertEqual((after["x"], after["y"], after["w"], after["h"]), (before["x"], before["y"], before["w"], before["h"]),
                         "where the old card window was, as large (not the size on its command line)")
        self.assertEqual(self.prop(wid, "_OPENCODE_CARD"), list(b"panel-mirror1"))
        self.assertEqual(self.active(), self.wechat, "the program stays in front")
        self.xdotool(self.agent, "windowfocus", "--sync", wid)
        self.xdotool(self.agent, "key", "ctrl+c")
        copied = until(lambda: self.events(self.log, "copied"), what="Ctrl+C through the new host")[-1]
        self.assertEqual(copied["text_focus"], "bubble")
        self.assertEqual([r for r in self.events(self.log, "focus_reset") if r["t"] > pressed], [])
        until(lambda: self.prop(wid, "_OPENCODE_REPLACES") is None, seconds=8, what="the replaces tag taken off")
        # It holds what was in front before: closing the card puts the terminal back.
        self.xdotool(self.agent, "windowclose", wid)
        self.assertEqual(new.wait(10), 0)
        self.assertEqual(self.active(), self.terminal)
        self.assertEqual(json.loads((self.dir / "app-exit.json").read_text())["why"], "closed")

    def test_a_host_that_cannot_hand_over_is_ended_and_taken_over(self):
        self.xdotool(self.desk, "windowactivate", "--sync", self.terminal)
        old, card, cx, cy = self.host()
        new = self.second(old, card)                  # (no --handover: SIGTERM, as a release before 0.9.7 needs)
        wid = self.took_over(new)
        self.assertEqual(old.wait(10), 0)
        self.assertFalse((self.dir / "app-exit.json").exists())
        self.xdotool(self.agent, "windowfocus", "--sync", wid)
        placed = self.card_window(wid)
        self.xdotool(self.agent, "mousemove", placed["x"] + 120, placed["y"] + 90)
        self.xdotool(self.agent, "click", 1)
        press = until(lambda: self.events(self.log, "press"), what="a click through the new host")[-1]
        self.assertEqual(press["button"], 1)

    def test_a_host_that_goes_late_is_still_taken_over(self):
        # Stopped, it takes the signal only when it runs again: the new host waits for it however long, never ends first
        # and leaves the card with no host (Codex on pull request 63).
        old, card, cx, cy = self.host()
        os.kill(old.pid, 19)                          # SIGSTOP
        try:
            new = self.second(old, card, env={"OPENCODE_MIRROR_TAKEOVER_WAIT": "1"})
            until(lambda: "takeover_waiting" in self.out().read_text(), seconds=5, what="the new host says it waits")
            time.sleep(1.0)
            self.assertIsNone(new.poll(), "the new host still waits")
            self.assertEqual(json.loads((self.dir / "host.json").read_text())["pid"], old.pid, "the old host is the card meanwhile")
        finally:
            os.kill(old.pid, 18)                      # SIGCONT: it takes the SIGTERM now and goes
        self.assertEqual(old.wait(10), 0)
        wid = self.took_over(new)
        self.assertFalse((self.dir / "app-exit.json").exists())
        self.assertIsNone(new.poll())
        self.assertEqual(self.prop(wid, "_OPENCODE_CARD"), list(b"panel-mirror1"))

    def test_a_new_host_stopped_while_it_waits_leaves_the_card_to_the_old_one(self):
        old, card, cx, cy = self.host()
        os.kill(old.pid, 19)
        try:
            new = self.second(old, card, "--handover")
            time.sleep(1.0)
            new.terminate()
            self.assertEqual(new.wait(10), 0)
            self.assertIn("replace_failed", self.out().read_text())
            self.assertFalse((self.dir / "app-exit.json").exists(), "nothing of the new host is written")
            self.assertEqual(json.loads((self.dir / "host.json").read_text())["pid"], old.pid)
        finally:
            os.kill(old.pid, 18)

    def test_two_hosts_waiting_to_take_over_never_both_do(self):
        # (Codex on pull request 63: two replacements of one stopped host both took over once it went)
        old, card, cx, cy = self.host()
        os.kill(old.pid, 19)
        try:
            first = self.second(old, card, "--handover")
            time.sleep(0.5)
            from mirror_host import start_of
            other = subprocess.Popen([sys.executable, "-B", str(HERE / "mirror_host.py"), "--dir", str(self.dir), "--title",
                                      "微信 · panel-mirror1", "--host-display", self.agent, "--source-display", self.desk, "--window",
                                      str(self.wechat), "--replaces", f"{old.pid}:{start_of(old.pid)}:{card}", "--handover"],
                                     stdout=open(Path(os.environ.get("OUT", str(self.tmp))) / "third.out", "w"), stderr=subprocess.STDOUT)
            self.procs.append(other)
            time.sleep(1.0)
        finally:
            os.kill(old.pid, 18)
        self.assertEqual(old.wait(10), 0)
        until(lambda: (first.poll() is None) != (other.poll() is None), seconds=10, what="one of the two ended")
        winner = first if first.poll() is None else other
        time.sleep(1.0)
        self.assertIsNone(winner.poll())
        self.assertEqual(json.loads((self.dir / "host.json").read_text())["pid"], winner.pid)
        tagged = [w for w in windows(self.agent).values() if self.prop(w["id"], "_OPENCODE_CARD") == list(b"panel-mirror1")]
        self.assertEqual(len(tagged), 1, tagged)
        self.assertFalse((self.dir / "app-exit.json").exists())

    def test_a_relaunch_again_reuses_the_host_that_waits(self):
        import shutil
        release = self.tmp / "release-new"
        release.mkdir()
        for f in HERE.glob("*.py"):
            shutil.copy2(f, release / f.name)
        old, card, cx, cy = self.host()
        os.kill(old.pid, 19)

        def relaunch():
            out = subprocess.run([sys.executable, "-B", str(release / "mirror_relaunch.py"), "--to", str(release), "--cards",
                                  str(self.dir.parent), "--unscoped", "--wait", "5"], capture_output=True, text=True, timeout=60,
                                 env={**os.environ, "OPENCODE_MIRROR_RELAUNCH_TAKEN": "2"})
            return json.loads(out.stdout)
        try:
            first = relaunch()
            self.assertEqual([(r["card"], r.get("pending")) for r in first["brought"]], [("panel-mirror1", True)], first)
            again = relaunch()
            self.assertEqual([(r["card"], r.get("pending"), r["new"]["pid"]) for r in again["brought"]],
                             [("panel-mirror1", True, first["brought"][0]["new"]["pid"])], again)
            from mirror_relaunch import hosts
            self.assertEqual(len([h for h in hosts(self.dir.parent) if "--replaces" in h["argv"]]), 1, "no second new host")
        finally:
            os.kill(old.pid, 18)
        self.assertEqual(old.wait(10), 0)
        new = first["brought"][0]["new"]["pid"]
        until(lambda: json.loads((self.dir / "host.json").read_text())["pid"] == new, what="the waiting host took over")

    def test_a_card_closed_while_it_is_taken_over_ends(self):
        old, card, cx, cy = self.host()
        os.kill(old.pid, 19)
        new = self.second(old, card, "--handover")
        time.sleep(0.5)
        self.xdotool(self.agent, "windowclose", card)   # the user's × reaches the window shown: the old one
        time.sleep(0.3)
        os.kill(old.pid, 18)
        self.assertEqual(old.wait(10), 0)
        self.assertEqual(new.wait(20), 0)
        self.assertIn('"why": "closed"', self.out().read_text())
        self.assertEqual(json.loads((self.dir / "app-exit.json").read_text())["why"], "closed")


class Replacing(unittest.TestCase):
    """A new release's mirror host window (_OPENCODE_REPLACES) is no card while the window it takes over from is there,
    and the card in the same look once that one has gone (agent_screens.cards_of, used by the tiler and the feed)."""

    def test_a_replacing_window_is_a_card_only_once_the_old_one_has_gone(self):
        import agent_screens as a
        old = a.Win(0x400001, "微信 · panel-mirror1", 300, 0, 700, 500, (0, 0, 0, 0), "panel-mirror1", "/x/panel-mirror1")
        new = a.Win(0x600001, "微信 · panel-mirror1", 300, 0, 700, 500, (0, 0, 0, 0), "panel-mirror1", "/x/panel-mirror1",
                    replaces=0x400001)
        other = a.Win(0x800001, "page", 300, 0, 700, 500, (0, 0, 0, 0))
        self.assertEqual(set(a.cards_of({old.wid: old, new.wid: new, other.wid: other}, {})), {old.wid, other.wid})
        self.assertEqual(set(a.cards_of({new.wid: new, other.wid: other}, {})), {new.wid, other.wid})
        self.assertEqual(a.replacements({old.wid: old, new.wid: new, other.wid: other}), {old.wid: new.wid})
        # The new host dropped its tag after the takeover: nothing replaces anything any more, so a later window that
        # gets the old id is a card of its own (Codex on pull request 63)
        untagged = a.Win(new.wid, new.title, 300, 0, 700, 500, (0, 0, 0, 0), "panel-mirror1", "/x/panel-mirror1")
        self.assertEqual(a.replacements({untagged.wid: untagged, other.wid: other}), {})
        # A window whose replaces names no window there (an id used again later) is a card
        stray = a.Win(0x900001, "x", 300, 0, 700, 500, (0, 0, 0, 0), replaces=0x123)
        self.assertIn(stray.wid, a.cards_of({stray.wid: stray}, {}))


class RelaunchQuiet(MirrorHost):
    """mirror_relaunch.busy(): what counts as the user being at a card (Codex on pull request 63)."""

    def test_mirror(self):
        pass

    def test_program_closed_ends_the_mirror(self):
        pass

    def host_record(self, words):
        return {"dir": str(self.dir), "window": 0x123, "handover": True, "argv": words}

    def test_a_held_record_left_by_a_client_that_went_counts_only_for_a_while(self):
        import mirror_relaunch
        hand = self.tmp / "user-hand.json"
        saved = mirror_relaunch.stage.user_path
        mirror_relaunch.stage.user_path = lambda: hand
        try:
            hand.write_text(json.dumps({"wid": 0x123, "ts": time.time() - 30, "down": True}))
            self.assertIsNotNone(mirror_relaunch.busy(self.host_record([]), look=False), "held 30 s ago: still at it")
            hand.write_text(json.dumps({"wid": 0x123, "ts": time.time() - 300, "down": True}))
            self.assertIsNone(mirror_relaunch.busy(self.host_record([]), look=False), "a record of five minutes ago is stale")
        finally:
            mirror_relaunch.stage.user_path = saved

    def test_a_key_held_on_the_agent_screen_is_being_at_it(self):
        import mirror_relaunch
        words = ["python3", "mirror_host.py", "--host-display", self.agent]
        self.assertIsNone(mirror_relaunch.input_down(words))
        self.xdotool(self.agent, "keydown", "ctrl")
        try:
            self.assertEqual(mirror_relaunch.input_down(words), "a key is down on the agent screen")
        finally:
            self.xdotool(self.agent, "keyup", "ctrl")
        self.assertIsNone(mirror_relaunch.input_down(words))
        self.xdotool(self.agent, "mousedown", 1)
        try:
            self.assertEqual(mirror_relaunch.input_down(words), "a button is down on the agent screen")
        finally:
            self.xdotool(self.agent, "mouseup", 1)

    def test_input_through_the_agent_screen_counts_for_a_host_before_0_9_7(self):
        # A host before 0.9.7 writes no input.json: the agent screen's idle time stands in for it while the card is shown
        # there (Codex on pull request 63).
        import mirror_relaunch
        words = ["python3", "mirror_host.py", "--host-display", self.agent]
        state = self.tmp / "stage.json"
        saved = mirror_relaunch.stage.state_path
        mirror_relaunch.stage.state_path = lambda: state
        try:
            state.write_text(json.dumps({"selected": 0x123, "cards": [{"wid": 0x123}]}))
            self.xdotool(self.agent, "mousemove", 300, 300)
            self.assertIn("input on the agent screen", mirror_relaunch.input_down(words, 0x123, 3.0) or "")
            self.assertIsNone(mirror_relaunch.input_down(words, 0x123, None), "a host that writes input.json: not asked")
            # Another card on the stage and the keyboard elsewhere: input there is not input in this card
            state.write_text(json.dumps({"selected": 0x456, "cards": [{"wid": 0x123}, {"wid": 0x456}]}))
            self.assertIsNone(mirror_relaunch.input_down(words, 0x123, 3.0))
            state.write_text(json.dumps({"selected": 0x123, "cards": [{"wid": 0x123}]}))
            time.sleep(3.3)
            self.assertIsNone(mirror_relaunch.input_down(words, 0x123, 3.0), "quiet for 3 s")
        finally:
            mirror_relaunch.stage.state_path = saved


class RelaunchRecovery(unittest.TestCase):
    """bring_over() starts the old release again only when the new host has ended, never beside one that still runs
    (Codex on pull request 63)."""

    def test_a_new_host_that_still_runs_is_pending_and_nothing_else_is_started(self):
        import tempfile
        import mirror_relaunch
        folder = Path(tempfile.mkdtemp()) / "panel-mirror1"
        folder.mkdir()
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()                                   # the old host: it has gone
        started = []

        def start(host, script, replaces, scoped):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            started.append((script, replaces, proc))
            return proc
        saved, taken = mirror_relaunch.start, mirror_relaunch.TAKEN
        mirror_relaunch.start, mirror_relaunch.TAKEN = start, 0.5
        try:
            host = {"card": "panel-mirror1", "dir": str(folder), "release": "/old", "script": "/old/mirror_host.py",
                    "handover": True, "pid": gone.pid, "start": 1, "window": 0x123, "argv": []}
            result = mirror_relaunch.bring_over(host, Path("/new"), False)
        finally:
            mirror_relaunch.start, mirror_relaunch.TAKEN = saved, taken
            for _, _, proc in started:
                proc.kill()
                proc.wait()
        self.assertTrue(result.get("pending"), result)
        self.assertEqual(len(started), 1, "no recovery host beside the one that runs")
