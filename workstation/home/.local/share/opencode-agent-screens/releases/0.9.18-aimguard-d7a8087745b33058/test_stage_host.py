"""The stage and the side panel on real X servers (run under unshare --user --pid): a 1920x1080 Xvfb agent screen (the
user's own choice) with its window manager, the tiler with its recorder and side panel, two sandbox-like cards (one-size
Xephyr screens of visual-sandbox's 1600x1000 with this release's control bar, a clock ticking in each) and plain
windows. Takes the user's side: what is on the screen, what the panel shows, and clicks on it.

2026-11-10, the user: windows "一直在重叠 覆盖 压缩，要求能无限并发多任务，都不影响。然后旁边有侧栏，能显示各个窗口的缩小
画面，然后能手动点叉关闭 … 能滚动浏览，然后点击切换放大到这个观察"."""
import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import stage  # noqa: E402
from agent_screens import CURTAIN_TITLE, PANEL_TITLE, open_display, read_windows  # noqa: E402
from screen_journal import Journal  # noqa: E402
from test_recorder_host import OPENBOX_RC, free_display, start_xvfb  # noqa: E402

A, B = "甲 · sbx_0000000a", "乙 · sbx_0000000b"
PANEL = 288                         # at the monitor's 150%
STAGE = (PANEL, 0, 1920 - PANEL, 1080)


class StageHost(unittest.TestCase):
    def setUp(self):
        self.procs = []
        host_proc, self.host = start_xvfb("1920x1080x24")
        desk_proc, desk = start_xvfb("1280x800x24")
        self.procs += [host_proc, desk_proc]
        self.tmp = Path(tempfile.mkdtemp())
        self.evidence = Path(os.environ.get("EVIDENCE_DIR") or self.tmp)
        (self.tmp / "screen.json").write_text(json.dumps(
            {"resolution": "1920x1080", "scale": 150, "monitor_scale": 150, "seq": 1, "history": []}))
        self.layout_file, self.journal_dir = self.tmp / "layout.json", self.tmp / "journal"
        self.env = {**os.environ, "DISPLAY": self.host, "NO_AT_BRIDGE": "1", "GSETTINGS_BACKEND": "memory",
                    "XDG_RUNTIME_DIR": str(self.tmp), "OPENCODE_AGENT_SCREEN_SETTINGS": str(self.tmp / "screen.json"),
                    "OPENCODE_SCREEN_JOURNAL": str(self.journal_dir), "OPENCODE_AGENT_PANEL_LAYOUT": str(self.layout_file)}
        self.env.pop("XAUTHORITY", None)
        self.procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC], env=self.env, stderr=subprocess.DEVNULL))
        view = self.tmp / "view"
        view.write_text("#!/bin/sh\nexit 0\n")
        view.chmod(0o755)
        self.events = self.tmp / "events.jsonl"
        self.procs.append(subprocess.Popen(
            [sys.executable, "-I", "-B", str(HERE / "agent_screens.py"), "--private", self.host, "--private-auth", "",
             "--desktop", desk, "--run-dir", str(self.tmp / "screens"), "--log", str(self.events), "--view", str(view)],
            env=self.env, stdout=subprocess.DEVNULL, stderr=open(self.tmp / "tiler.err", "wb")))
        self.d, self.atoms = None, None

    def tearDown(self):
        if self.d is not None:
            self.d.close()
        for proc in reversed(self.procs):
            proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()

    # ---- what the test opens -------------------------------------------------------------------------------------
    def sandbox(self, title):
        """A card as visual-sandbox makes one: a one-size Xephyr screen titled with its sandbox id, this release's
        control bar for it, and a clock ticking inside. Returns its control directory."""
        session = Path(tempfile.mkdtemp())
        (session / "control.json").write_text(json.dumps({"mode": "agent", "by": "start", "ts": time.time(), "epoch": 0}))
        nested = f":{free_display()}"
        self.procs.append(subprocess.Popen(["Xephyr", nested, "-screen", "1600x1000", "-nolisten", "tcp", "-no-host-grab",
                                            "-title", title], env=self.env, stderr=subprocess.DEVNULL))
        time.sleep(1.5)
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(HERE / "control_bar.py"), "--session",
                                            str(session), "--title", title], env=self.env, stderr=subprocess.DEVNULL))
        self.procs.append(subprocess.Popen(["xclock", "-update", "1", "-geometry", "400x400+100+100"],
                                           env={**self.env, "DISPLAY": nested}, stderr=subprocess.DEVNULL))
        return session

    def plain(self, title):
        self.procs.append(subprocess.Popen(["xterm", "-T", title, "-e", "sleep", "600"], env=self.env,
                                           stderr=subprocess.DEVNULL))

    # ---- what the test sees --------------------------------------------------------------------------------------
    def until(self, check, timeout=20, what=""):
        deadline = time.time() + timeout
        while True:
            try:
                value = check()
            except (OSError, ValueError, KeyError, StopIteration):
                value = None
            if value:
                return value
            if time.time() > deadline:
                self.fail(f"timed out: {what}\nstage {self.state()}\nwindows {list(self.windows().values())}\n"
                          f"{(self.tmp / 'tiler.err').read_text()[-600:]}")
            time.sleep(0.3)

    def windows(self):
        if self.d is None:
            self.d, self.atoms = open_display(self.host, "")
        return read_windows(self.d, self.atoms)

    def window(self, title):
        return next((w for w in self.windows().values() if w.title == title), None)

    def state(self):
        return stage.read_state(self.tmp / "stage.json")

    def shown(self):
        """The title of the window on the stage."""
        state = self.state()
        return next((c["title"] for c in state["cards"] if c["wid"] == state["selected"]), None)

    def layout(self):
        return json.loads(self.layout_file.read_text())

    def card(self, title):
        return next(c for c in self.layout()["cards"].values() if c["title"] == title)

    def settled(self, title, part):
        """Where a part of a card is once the panel has laid it out (the same at two looks)."""
        def look():
            first = self.card(title)[part]
            time.sleep(0.5)
            return first if first and first == self.card(title)[part] else None
        return self.until(look, what=f"{part} of {title}")

    def click(self, box, button="1"):
        # As a hand does it: the pointer arrives, then the button goes down (a tooltip of where it rested is gone)
        subprocess.run(["xdotool", "mousemove", str(box[0] + box[2] // 2), str(box[1] + box[3] // 2)], env=self.env)
        time.sleep(0.3)
        subprocess.run(["xdotool", "click", button], env=self.env)
        time.sleep(0.6)

    def image(self, drawable, box):
        from Xlib import X
        return drawable.get_image(*box, X.ZPixmap, 0xFFFFFFFF).data

    def own_image(self, title, box=(100, 100, 400, 400)):
        """A part of a window's own image: what it shows, whether it is on the stage or under the curtain."""
        return self.image(self.d.create_resource_object("window", self.window(title).wid), box)

    def screen_image(self, title, box=(100, 100, 400, 400)):
        """The screen where that part of the window lies."""
        win = self.window(title)
        return self.image(self.d.screen().root, (win.x + win.extents[0] + box[0], win.y + win.extents[2] + box[1], *box[2:]))

    def rows(self, **filters):
        return Journal(str(self.journal_dir)).events(newest=False, limit=2000, **filters)

    def test_every_window_has_the_whole_stage_one_is_shown_and_the_panel_switches_scrolls_and_closes(self):
        sessions = {A: self.sandbox(A), B: self.sandbox(B)}
        self.plain("plain window")
        self.until(lambda: len(self.state()["cards"]) == 3 and self.shown() == "plain window", what="three cards")

        # The panel runs down the left edge; every card has the stage beside it to itself, whole and on the screen:
        # a one-size sandbox keeps its 1600x1000 under its bar, a plain window takes the whole stage.
        def placed():
            wins = {w.title: w for w in self.windows().values()}
            panel, plain = wins.get(PANEL_TITLE), wins.get("plain window")
            boxes = [(wins.get(t), wins.get("控制 · " + t)) for t in (A, B)]
            if not (panel and plain and all(w and bar for w, bar in boxes)):
                return None
            return wins if (panel.x, panel.y, panel.w, panel.h) == (0, 0, PANEL, 1080) and \
                (plain.x, plain.y) == STAGE[:2] and STAGE[2] - 20 <= plain.w <= STAGE[2] and \
                STAGE[3] - 30 <= plain.h <= STAGE[3] and all(             # an xterm keeps whole character cells
                    (w.w, w.h) == (1600, 1000) and w.x >= PANEL and w.x + w.w <= 1920 and w.y + w.h <= 1080
                    and (bar.x, bar.y, bar.w) == (w.x, 0, w.w) and bar.y + bar.h == w.y for w, bar in boxes) else None
        wins = self.until(placed, what="every card on the stage")
        self.assertEqual((wins[A].x, wins[A].y), (wins[B].x, wins[B].y))      # the same place: they do not share it
        curtain = wins[CURTAIN_TITLE]
        self.assertEqual((curtain.x, curtain.y, curtain.w, curtain.h), STAGE)

        # Only the window on the stage (and its bar) is in the upper layer; the screen shows it and nothing of the
        # others; a window under the curtain keeps drawing (its clock ticks) and has its picture in the panel.
        def layers(title):
            wins = {w.title: w for w in self.windows().values()}
            up = {t for t, w in wins.items() if w.above and t not in (PANEL_TITLE, CURTAIN_TITLE)}
            return up == ({title, "控制 · " + title} if title != "plain window" else {title})
        self.until(lambda: layers("plain window"), what="only the shown window is above the curtain")
        time.sleep(1.5)
        self.assertEqual(self.screen_image("plain window"), self.own_image("plain window"))
        self.assertNotEqual(self.screen_image(A), self.own_image(A))
        before = self.own_image(A)
        self.until(lambda: self.own_image(A) != before, 6, "a covered window keeps drawing")
        self.until(lambda: all(c["pictured"] for c in self.layout()["cards"].values()), what="a picture of every window")
        from test_view_host import grab
        grab(self.host).save(self.evidence / "stage-plain-shown.png")

        # A click on a picture puts that window on the stage; the journal says the user did.
        self.click(self.settled(A, "card"))
        self.until(lambda: self.shown() == A and layers(A), what="the clicked window is on the stage")
        time.sleep(1.0)
        self.assertEqual(self.screen_image(A), self.own_image(A))
        moved = [r for r in self.rows(kinds=["screen"]) if r.get("change") == "stage_changed"]
        self.assertEqual((moved[-1]["actor"], moved[-1]["by"], moved[-1]["from"], moved[-1]["to"]),
                         ("human", "user", "plain window", A))
        grab(self.host).save(self.evidence / "stage-sandbox-shown.png")

        # Switching is no change of any window: while the user goes to B and back, each sandbox's changes are its
        # clock's, recorded on the stage and under the curtain alike, never the whole card.
        time.sleep(2.5)
        since = time.time()
        time.sleep(3.0)
        self.click(self.settled(B, "card"))
        self.until(lambda: self.shown() == B and layers(B), what="B on the stage")
        time.sleep(3.5)
        self.click(self.settled(A, "card"))
        self.until(lambda: self.shown() == A and layers(A), what="A on the stage again")
        time.sleep(3.5)
        for owner in ("sbx_0000000a", "sbx_0000000b"):
            changes = [r for r in self.rows(owner=owner, kinds=["change"]) if r["t"] >= since]
            self.assertEqual({r["on_stage"] for r in changes}, {True, False}, (owner, len(changes)))
            self.assertLess(max(r["changed_share"] for r in changes), 0.2, [(r["on_stage"], r["changed_share"]) for r in changes])
            self.assertEqual({r["actor"] for r in changes}, {"app"})
        self.assertEqual([r for r in self.rows(owner="window:plain window", kinds=["change"]) if r["t"] >= since], [])

        # 新窗口自动显示 off: a window that opens stays under the curtain, with its card in the panel.
        self.click(self.layout()["follow"])
        self.until(lambda: self.state()["follow_new"] is False, what="new windows no longer shown by themselves")
        self.plain("late window")
        self.until(lambda: len(self.state()["cards"]) == 4 and self.card("late window")["pictured"], what="its card")
        time.sleep(1.0)
        self.assertEqual(self.shown(), A)
        setting = [r for r in self.rows(kinds=["screen"]) if r.get("change") == "stage_setting"]
        self.assertEqual((setting[-1]["actor"], setting[-1]["what"], setting[-1]["to"]), ("human", "follow_new", False))

        # An agent asks the user for a step in a window under the curtain: it comes on the stage, by the agent, with
        # its reason. Once the user operates the window on the stage, another request leaves it there; the panel
        # shows it.
        def ask(title, reason):
            (sessions[title] / "control.json").write_text(json.dumps(
                {"mode": "human", "by": "agent", "reason": reason, "ts": time.time(), "epoch": 1}))
        ask(B, "请扫码登录")
        self.until(lambda: self.shown() == B, what="the asking window is shown")
        moved = [r for r in self.rows(kinds=["screen"]) if r.get("change") == "stage_changed"][-1]
        self.assertEqual((moved["actor"], moved["by"]), ("agent", "agent"))
        self.assertIn("请扫码登录", moved["reason"])
        ask(A, "请输入验证码")
        self.until(lambda: self.card(A)["state"] == "请你帮忙：请输入验证码", what="the panel shows the request")
        time.sleep(1.5)
        self.assertEqual(self.shown(), B)

        # ×, then 「关闭」: the window closes and the journal says the user closed it. Closing the window on the
        # stage brings back the one that was there before.
        self.click(self.settled("late window", "close"))
        confirm = self.settled("late window", "confirm")
        self.assertIsNotNone(self.window("late window"))                    # one click closes nothing
        self.click(confirm)
        self.until(lambda: self.window("late window") is None, what="the window closed")
        closed = [r for r in self.rows(owner="window:late window", kinds=["screen"])]
        self.assertEqual([(r["change"], r["actor"], r["by"]) for r in closed], [("window_close_requested", "human", "user")])
        self.click(self.settled(B, "close"))
        self.click(self.settled(B, "confirm"))
        self.until(lambda: self.window(B) is None and self.shown() == A, what="B closed, A back on the stage")
        self.assertEqual([r["change"] for r in self.rows(owner="sbx_0000000b", kinds=["screen"])], ["window_close_requested"])

        # More windows than fit: the list scrolls (the wheel), and a card scrolled into view gets its picture.
        for n in range(4):
            self.plain(f"extra {n}")
        self.until(lambda: len(self.state()["cards"]) == 6 and len(self.layout()["cards"]) == 6, what="six cards")
        last = self.state()["cards"][-1]["title"]              # windows that open together are listed in no set order
        self.until(lambda: not self.card(last)["on_screen"], what="a card below the view")
        self.assertEqual(self.shown(), A)
        for _ in range(12):
            self.click((0, 300, PANEL, 400), "5")
        self.until(lambda: self.card(last)["on_screen"] and self.card(last)["pictured"], what="scrolled into view")
        grab(self.host).save(self.evidence / "stage-scrolled.png")
        self.assertEqual((self.tmp / "recorder.log").read_text(), "")      # the recorder met no error

    def test_the_keyboard_and_a_windows_dialog_follow_the_window_on_the_stage(self):
        # Two windows anyone may type in (no control bar), each writing what is typed into its own file.
        typed = {name: self.tmp / f"{name}.txt" for name in ("first", "second")}
        for name, path in typed.items():
            self.procs.append(subprocess.Popen(["xterm", "-T", name, "-e", "sh", "-c", f"cat > {path}"], env=self.env,
                                               stderr=subprocess.DEVNULL))
            self.until(lambda: self.shown() == name, what=f"{name} shown as it opens")
        # A dialog of the first window (transient for it), as an app opens one.
        from Xlib import X
        first = self.window("first")
        dialog = self.d.screen().root.create_window(600, 300, 320, 200, 0, X.CopyFromParent, X.InputOutput,
                                                    X.CopyFromParent, background_pixel=0xCC3333)
        dialog.set_wm_name("a dialog of first")
        dialog.set_wm_transient_for(self.d.create_resource_object("window", first.wid))
        dialog.map()
        self.d.flush()
        self.until(lambda: self.window("a dialog of first"), what="the dialog")

        def level(title):
            order = [int(w) for w in self.d.screen().root.get_full_property(
                self.atoms["_NET_CLIENT_LIST_STACKING"], X.AnyPropertyType).value]
            return order.index(self.window(title).wid)

        def type_into_the_stage(text):
            time.sleep(1.0)
            subprocess.run(["xdotool", "type", "--delay", "40", text + "\n"], env=self.env)
            time.sleep(0.8)

        # The second window is on the stage: typing goes there, and the first window's dialog stays under the
        # curtain with its window.
        time.sleep(1.0)
        self.assertLess(level("a dialog of first"), level(CURTAIN_TITLE))
        type_into_the_stage("to the second")
        self.assertEqual((typed["second"].read_text(), typed["first"].read_text()), ("to the second\n", ""))
        # The first is picked: the keyboard goes with it, and its dialog shows above it.
        self.click(self.settled("first", "card"))
        self.until(lambda: self.shown() == "first" and level("a dialog of first") > level("first") > level(CURTAIN_TITLE),
                   what="the dialog above its window on the stage")
        type_into_the_stage("to the first")
        self.assertEqual((typed["second"].read_text(), typed["first"].read_text()), ("to the second\n", "to the first\n"))
        # No window of ours is a card: the panel lists the two windows only.
        self.assertEqual([c["title"] for c in self.state()["cards"]], ["first", "second"])

        # The screen feed (the view inside the OpenCode terminal) runs beside the tiler; a click sent through it is a
        # click on the screen like any other: on the second window's picture in the panel, it shows that window.
        import socket
        feed = socket.socket(socket.AF_UNIX)
        feed.connect(str(self.tmp / "screens" / "feed.sock"))
        stream = feed.makefile("rwb")

        def ask(**request):
            stream.write(json.dumps(request).encode() + b"\n")
            stream.flush()
            return json.loads(stream.readline())
        self.assertEqual(ask(op="hello")["screen"], [1920, 1080])
        box = self.settled("second", "card")
        self.assertEqual(ask(op="pointer", x=box[0] + box[2] // 2, y=box[1] + box[3] // 2, action="click"), {"ok": True})
        self.until(lambda: self.shown() == "second", what="a click through the feed shows the window")
        self.assertEqual(ask(op="state")["stage"]["selected"], self.window("second").wid)
        feed.close()

    def test_a_dialog_that_names_no_window_and_a_small_window_are_cards_at_their_own_size(self):
        # Audit 2026-12-03: `zenity --question` (type DIALOG, transient for nothing) and a small top-level were in no tab
        # of the panel: whoever started them waited on a window nobody saw. Each is a card now, at the size its program
        # gave it; a small window of a program that has one card stays in that card's picture.
        from Xlib import X, Xatom, display
        self.plain("main")
        self.until(lambda: self.shown() == "main", what="the main window shown as it opens")
        other = display.Display(self.host)              # another X client: a program of its own
        third = display.Display(self.host)

        def close():
            for client in (other, third):
                try:
                    client.close()
                except Exception:  # noqa: BLE001 - its X server ended first
                    pass
        self.addCleanup(close)

        def make(title, width, height, dialog=False, at=(700, 300)):
            win = other.screen().root.create_window(at[0], at[1], width, height, 0, X.CopyFromParent, X.InputOutput,
                                                    X.CopyFromParent, background_pixel=0x3333CC)
            win.set_wm_name(title)
            if dialog:
                win.change_property(other.intern_atom("_NET_WM_WINDOW_TYPE"), Xatom.ATOM, 32,
                                    [other.intern_atom("_NET_WM_WINDOW_TYPE_DIALOG")])
            win.map()
            other.flush()
            return win
        make("Continue?", 420, 260, dialog=True)
        self.until(lambda: self.shown() == "Continue?", what="the question shown as a card when it opens")
        self.assertEqual([c["title"] for c in self.state()["cards"]], ["main", "Continue?"])
        question = self.until(lambda: (lambda w: w if w and w.x >= PANEL else None)(self.window("Continue?")), what="the question on the stage")
        self.assertTrue(abs(question.w - 420) <= 24 and abs(question.h - 260) <= 60, f"its own size: {question}")
        self.until(lambda: self.card("Continue?")["card"], what="a tab of it in the panel")
        # a small window of a second program that has no card: a card too
        tiny = third.screen().root.create_window(800, 400, 160, 110, 0, X.CopyFromParent, X.InputOutput, X.CopyFromParent,
                                                 background_pixel=0x33CC33)
        tiny.set_wm_name("tiny")
        tiny.map()
        third.flush()
        self.until(lambda: "tiny" in [c["title"] for c in self.state()["cards"]], what="the small window as a card")
        # a small window of the program that has the question: no card of its own (it is in that card's picture)
        palette = make("palette", 150, 100, at=(900, 500))
        self.until(lambda: self.window("palette"), what="the palette")
        time.sleep(1.5)
        self.assertEqual([c["title"] for c in self.state()["cards"]], ["main", "Continue?", "tiny"])
        # Codex on #76: a dialog of the palette opens; the palette stays in its program's card and the dialog is no card
        sub = other.screen().root.create_window(950, 520, 300, 180, 0, X.CopyFromParent, X.InputOutput, X.CopyFromParent,
                                                background_pixel=0xCC33CC)
        sub.set_wm_name("palette options")
        sub.set_wm_transient_for(palette)
        sub.map()
        other.flush()
        self.until(lambda: self.window("palette options"), what="the palette's dialog")
        time.sleep(1.5)
        self.assertEqual([c["title"] for c in self.state()["cards"]], ["main", "Continue?", "tiny"])
        import agent_screens
        windows = self.windows()
        _, joined = agent_screens.membership(windows, agent_screens.pair(windows))
        self.assertEqual(joined, {self.window("palette").wid: self.window("Continue?").wid})


if __name__ == "__main__":
    unittest.main()
