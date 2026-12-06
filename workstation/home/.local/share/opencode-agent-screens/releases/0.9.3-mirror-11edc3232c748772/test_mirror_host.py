"""A program that keeps one copy, mirrored from the desktop into a card (run with sealed.sh): a desktop X server with a window
manager and a window standing in for WeChat, an agent screen, and mirror_host.py between them. The card shows the desktop
window's pixels; a click and typed text (Chinese too) in the card reach the desktop window at the same place; the window that
was in front before and the pointer are put back; closing the card leaves the program open (2026-11-28: the user wants a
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
        found = until(lambda: windows(self.desk) if len(windows(self.desk)) == 2 + len(self.EXTRA) else None, what="the desktop windows")
        self.wechat, self.terminal = found["微信"]["id"], found["terminal"]["id"]
        self.dir = self.tmp / "panel-mirror1"
        self.dir.mkdir()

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

    def host(self, *more):
        proc = subprocess.Popen([sys.executable, "-B", str(HERE / "mirror_host.py"), "--dir", str(self.dir), "--title", "微信 · panel-mirror1",
                                 "--host-display", self.agent, "--source-display", self.desk, "--window", str(self.wechat),
                                 "--width", "700", "--height", "500", *more], env=os.environ, stdout=open(os.environ.get("OUT", str(self.tmp)) + "/host.out", "w"),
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
        # A moment later the terminal is in front again and the pointer is where the user left it.
        until(lambda: self.active() == self.terminal, seconds=4, what="the terminal in front again")
        from Xlib import display
        d = display.Display(self.desk)
        p = d.screen().root.query_pointer()
        d.close()
        self.assertEqual((p.root_x, p.root_y), (1200, 780))

        # Closing the card ends the mirror only: the program is still open on the desktop.
        self.xdotool(self.agent, "windowclose", card)
        self.assertEqual(host.wait(10), 0)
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
