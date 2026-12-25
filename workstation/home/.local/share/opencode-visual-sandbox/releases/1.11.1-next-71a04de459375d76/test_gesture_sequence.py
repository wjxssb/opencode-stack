import os
import shutil
import subprocess
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from Xlib import X, Xatom, XK, display
from Xlib.ext import xinput, xtest
from Xlib.protocol import rq

import gesture_sequence
from gesture_sequence import PRESS_S, CompositePointer, compile_events, spelled_out
from pointer_gesture import Changed, Elsewhere


def event(op, **args):
    return dict(op=op, **args)


class GestureGrammar(unittest.TestCase):
    def test_validation_happens_for_the_whole_sequence(self):
        start = event("move", x=47, y=61)
        for events in ([event("key_down", key="ctrl")], [event("wheel", direction="up")],
                       [start, event("button_up", button="left")], [event("wait", ms=True)],
                       [event("key_down", key="Ctrl+a")], [event("move", x=float("nan"), y=2)],
                       [start, event("wheel", direction="left", amount=0)],
                       [event("wait", ms=2900)]*4, [event("wait", ms=1)]*49,
                       [event("key_down", key="ctrl"), event("key_down", key="Control_L")]):
            with self.subTest(events=events), self.assertRaises(ValueError):
                compile_events(events)

    def test_a_press_that_names_its_place(self):
        """The natural way to write a click was answered with "Unexpected event or arguments for button_down" (2026-12-23). A quick step takes it; a gesture
        of sandbox_act says how it is written there: Core asks the person by the events it is given, and a release somewhere else is a drag."""
        there, back = event("move", x=47, y=61), event("move", x=9, y=8)
        click = [event("button_down", x=47, y=61), event("button_up", button="left", x=9, y=8), event("wheel", direction="up", x=47, y=61)]
        self.assertEqual(compile_events(spelled_out(click)),
                         [there, event("button_down", button="left"), back, event("button_up", button="left"), there, event("wheel", direction="up", amount=1)])
        for wrong, says in ((event("button_down", button="left", x=47, y=61), r'takes button, not x, y. Its place is a move before it: \{op: "move", x, y\}'),
                            (event("wheel", direction="up", x=1, y=1), "Its place is a move"), (event("button_down", ms=5), r"button_down takes button, not ms\.$"),
                            (event("click", x=1, y=1), "no event 'click': op is one of button_down, button_up, key_down")):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, says):
                compile_events([there, wrong])


@unittest.skipUnless(shutil.which("Xvfb"), "requires a private X server")
class NativeTransitions(unittest.TestCase):
    def setUp(self):
        self.proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", "480x320x24",
                                      "-nolisten", "tcp", "-noreset"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_server)
        number = int(self.proc.stdout.readline().strip())
        self.app = display.Display(f":{number}")
        self.addCleanup(self.app.close)
        root = self.app.screen().root
        self.window = root.create_window(0,0,480,320,0,X.CopyFromParent,X.InputOutput,X.CopyFromParent,
            event_mask=X.KeyPressMask|X.KeyReleaseMask|X.ButtonPressMask|X.ButtonReleaseMask)
        self.window.map()
        root.change_property(self.app.intern_atom("_NET_ACTIVE_WINDOW"), Xatom.WINDOW, 32, [self.window.id])
        self.window.set_input_focus(X.RevertToParent, X.CurrentTime)
        self.app.sync()
        self.hand = CompositePointer(number)
        self.addCleanup(self.hand.display.close)
        self.addCleanup(self.hand.cleanup)
        with self.hand.locked():
            self.hand.initialize()

    def stop_server(self):
        self.proc.terminate()
        self.proc.wait(timeout=4)
        self.proc.stdout.close()

    def perform(self, events, after=lambda *_: None, before=lambda *_: None, **how):
        steps = compile_events(events, **how)
        with self.hand.locked():
            self.hand.prepare(steps)
        self.hand.execute(steps, lambda: None, before, after)

    def code(self, name):
        return self.app.keysym_to_keycode(XK.string_to_keysym(name))

    def test_one_ctrl_down_surrounds_two_scroll_directions(self):
        self.perform([event("move", x=40,y=70), event("key_down", key="ctrl"),
                      event("wheel", direction="up", amount=2), event("wheel", direction="down"),
                      event("key_up", key="ctrl")])
        self.app.sync()
        observed = [self.app.next_event() for _ in range(self.app.pending_events())]
        observed = [e for e in observed if e.type in (X.KeyPress,X.ButtonPress,X.ButtonRelease,X.KeyRelease)]
        self.assertEqual([(e.type,e.detail) for e in observed],
                         [(X.KeyPress,self.code("Control_L")), (X.ButtonPress,4),(X.ButtonRelease,4),
                          (X.ButtonPress,4),(X.ButtonRelease,4),(X.ButtonPress,5),(X.ButtonRelease,5),
                          (X.KeyRelease,self.code("Control_L"))])
        self.assertTrue(all(e.state & X.ControlMask for e in observed[1:]))
        self.assertEqual(self.hand.receipt["wheel_ticks"], 3)
        self.assertFalse(any(self.app.query_keymap()))

    def test_a_wheel_pushed_sideways(self):
        # (X tells which of the first five buttons are down, and these two are 6 and 7: the gesture took its own tick for somebody else's)
        self.perform([event("move", x=40, y=70), event("wheel", direction="right", amount=3), event("wheel", direction="left")])
        self.app.sync()
        observed = [self.app.next_event() for _ in range(self.app.pending_events())]
        self.assertEqual([e.detail for e in observed if e.type == X.ButtonPress], [7, 7, 7, 6])
        self.assertEqual(self.hand.receipt["wheel_ticks"], 4)

    def test_short_and_long_keys_and_a_modifier_changed_mid_drag(self):
        self.perform([event("key_down",key="Left"), event("wait",ms=30), event("key_up",key="Left"),
                      event("key_down",key="Right"), event("wait",ms=860), event("key_up",key="Right"),
                      event("move",x=40,y=40), event("button_down",button="left"),
                      event("move",x=70,y=45), event("key_down",key="shift"),
                      event("move",x=80,y=65), event("button_up",button="left"), event("key_up",key="shift")])
        self.assertEqual(self.hand.receipt["events_completed"], 13)
        self.assertFalse(any(self.app.query_keymap()))
        self.assertFalse(self.app.screen().root.query_pointer().mask & X.Button1Mask)

    def test_what_a_press_brings_up_does_not_keep_it_down(self):
        """A key that opened a dialog, a click into a game that took the pointer to its middle: 40 ms after the press what it had done was taken for
        somebody's interference, it was told as such, and nothing after it was sent (review, 2026-12-24)."""
        root = self.app.screen().root
        dialog = root.create_window(40, 40, 100, 80, 0, X.CopyFromParent, X.InputOutput, X.CopyFromParent)
        dialog.map()
        def focus(window):
            root.change_property(self.app.intern_atom("_NET_ACTIVE_WINDOW"), Xatom.WINDOW, 32, [window.id])
            window.set_input_focus(X.RevertToParent, X.CurrentTime)
            self.app.sync()
        def comes_up(step, _):
            if step["op"] in ("key_down", "button_down") and step.get("key") != "Control_L":
                focus(dialog)
                self.window.warp_pointer(240, 160)
                self.app.sync()
        o, w = ([event("key_down", key=k), event("key_up", key=k)] for k in "ow")
        click = [event("move", x=300, y=200), event("button_down", button="left"), event("button_up", button="left")]
        for steps in (o, [event("key_down", key="ctrl"), *o, event("key_up", key="ctrl")], click):
            began = time.monotonic()
            self.perform(steps, comes_up)
            self.assertGreaterEqual(time.monotonic() - began, PRESS_S, steps)
            self.assertEqual((self.hand.receipt["events_completed"], self.hand.receipt["cleanup_releases"], self.hand.held), (len(steps), 0, {}), steps)
            focus(self.window)
            self.hand.position = None
        # What comes after it was meant for the window that was there, and a button that is let go elsewhere drops what it holds.
        for steps, went in (([*o, *w], 2), ([event("move", x=100, y=100), event("button_down", button="left"), event("move", x=140, y=100), event("button_up", button="left")], 2)):
            with self.assertRaises(Changed):
                self.perform(steps, comes_up)
            self.assertEqual(self.hand.receipt["events_completed"], went)
            self.hand.cleanup()
            focus(self.window)
            self.hand.position = None

    def test_where_a_program_puts_the_pointer_matters_to_what_is_aimed(self):
        """A game takes the mouse to its middle at the click: the button that was to stay down for 800 ms, and the key pressed meanwhile, were let go of
        after 40, and it was answered as done (review, 2026-12-24)."""
        def takes(step, _):
            if step["op"] == "button_down":
                self.window.warp_pointer(240, 160)
                self.app.sync()
        down, up = [event("move", x=100, y=100), event("button_down", button="left")], event("button_up", button="left")
        w = [event("key_down", key="w"), event("wait", ms=200), event("key_up", key="w")]
        began = time.monotonic()
        self.perform([*down, event("wait", ms=100), *w, up, *w], takes)
        self.assertGreaterEqual(time.monotonic() - began, .5)
        self.assertEqual((self.hand.receipt["cleanup_releases"], self.hand.held), (0, {}))
        for more, went in (([event("button_down", button="left"), up], 3), ([event("wheel", direction="up")], 3)):         # these would go to another place
            self.hand.position = None
            with self.assertRaises(Elsewhere):
                self.perform([*down, up, *more], takes)
            self.assertEqual(self.hand.receipt["events_completed"], went)
            self.hand.cleanup()
        self.hand.position = None
        self.perform([*down, up, *down, up], takes)                 # (a place of its own: it goes there first, from wherever it is)

        def mouse(step, _):
            if step["op"] == "key_down":
                xtest.fake_input(self.app, X.MotionNotify, x=400, y=300)
                self.app.sync()
        with self.assertRaises(Changed) as raised:                  # somebody's hand on a mouse still ends all of it
            self.perform([event("move", x=100, y=100), *w], mouse)
        self.assertNotIsInstance(raised.exception, Elsewhere)

    def test_the_time_that_taps_take_is_not_taken_from_the_gesture(self):
        with mock.patch.object(gesture_sequence, "LIMIT_S", .3):
            self.perform([event("key_down", key="a"), event("key_up", key="a")] * 4)
            with self.assertRaisesRegex(Changed, "interval expired"):
                self.perform([event("key_down", key="a"), event("wait", ms=600), event("key_up", key="a")])

    def test_a_key_that_types_with_shift_says_so(self):
        """It pressed the key without it: / for ?."""
        with self.assertRaisesRegex(ValueError, "question is typed with Shift"):
            self.perform([event("key_down", key="question"), event("key_up", key="question")])
        self.perform([event("key_down", key="shift"), event("key_down", key="question"), event("key_up", key="question"), event("key_up", key="shift")])
        self.perform([event("key_down", key="W"), event("key_up", key="W")])              # (a letter is the key of that name)

    def test_replaced_press_is_left_with_the_new_owner(self):
        code = self.code("Control_L")
        def replace(_, index):
            if index == 0:
                xtest.fake_input(self.app, X.KeyRelease, code)
                xtest.fake_input(self.app, X.KeyPress, code)
                self.app.sync()
        with self.assertRaises(Changed):
            self.perform([event("key_down",key="ctrl"), event("wait",ms=100), event("key_up",key="ctrl")], replace)
        self.hand.cleanup()
        self.assertTrue(self.app.query_keymap()[code//8] & (1 << (code%8)))
        self.assertEqual(self.hand.receipt["externally_changed"],1)
        xtest.fake_input(self.app,X.KeyRelease,code)
        self.app.sync()

    def test_failure_releases_only_our_pressed_input(self):
        def cancel(_, index):
            if index == 2:
                raise Changed("test cancellation")
        with self.assertRaises(Changed):
            self.perform([event("move",x=12,y=25), event("key_down",key="ctrl"),
                          event("button_down",button="left"), event("wait",ms=100),
                          event("button_up",button="left"), event("key_up",key="ctrl")], cancel)
        self.hand.cleanup()
        self.assertFalse(any(self.app.query_keymap()))
        self.assertFalse(self.app.screen().root.query_pointer().mask & X.Button1Mask)
        self.assertEqual(self.hand.receipt["cleanup_releases"],2)

    def mouse(self):
        """The mouse's own motion since this was last asked, as a program that holds the pointer reads it (SDL, Godot)."""
        import struct
        if not hasattr(self, "reader"):
            self.reader = display.Display(self.app.get_display_name())
            self.addCleanup(self.reader.close)
            self.opcode = self.reader.query_extension("XInputExtension").major_opcode
            xinput.XIQueryVersion(display=self.reader.display, opcode=self.opcode, major_version=2, minor_version=2)
            self.reader.ge_add_event_data(self.opcode, xinput.RawMotion, rq.Struct(
                rq.Card16("deviceid"), rq.Card32("time"), rq.Card32("detail"), rq.Card16("sourceid"), rq.Card16("words"), rq.Card32("flags"),
                rq.Pad(4), rq.Binary("rest", 0)))
            self.reader.screen().root.xinput_select_events([(xinput.AllMasterDevices, 1 << xinput.RawMotion)])
        self.reader.sync()
        ways = []
        while self.reader.pending_events():
            told = self.reader.next_event()
            if getattr(told, "extension", None) != self.opcode:
                continue
            data = told.data
            mask, rest = int.from_bytes(data.rest[:4], "little"), data.rest[data.words * 4:]
            raw = rest[8 * mask.bit_count():]           # (first the values an accelerated pointer would show)
            ways.append(tuple(struct.unpack_from("<i", raw, 8 * i)[0] if mask & 1 << i else 0 for i in (0, 1)))
        return ways

    def take(self, inside=X.NONE):
        """The program takes the pointer, as a game steered with the mouse does."""
        self.window.grab_pointer(True, X.PointerMotionMask, X.GrabModeAsync, X.GrabModeAsync, inside, X.NONE, X.CurrentTime)
        self.app.sync()

    def test_a_program_that_holds_the_pointer_reads_the_way_of_each_move(self):
        # 2026-12-23: it was handed the place itself each time, as a way: neverball's floor tilted by 641 and 420 pixels more at every move.
        self.perform([event("move", x=240, y=160)])
        self.take()
        self.mouse()
        self.perform([event("move", x=290, y=160), event("move", x=290, y=160), event("move", x=240, y=100, ms=60)])
        ways = self.mouse()
        self.assertEqual(ways[0], (50, 0))
        self.assertEqual(tuple(map(sum, zip(*ways[1:]))), (-50, -60))
        self.assertEqual(self.hand.pointer(), (240, 100))

    def test_a_press_where_the_pointer_is_and_then_a_move(self):
        """Nobody has asked yet who holds the pointer, and with the button down everybody does."""
        self.app.screen().root.warp_pointer(240, 160)
        self.take()
        self.mouse()
        self.hand.position = self.hand.pointer()                    # (as fast control does, which may press where the pointer is)
        self.perform([event("button_down", button="left"), event("move", x=300, y=150), event("button_up", button="left")], positioned=True)     # (fast control)
        self.assertEqual(tuple(map(sum, zip(*self.mouse()))), (60, -10))

    def test_the_pointer_of_a_program_that_keeps_it_in_its_window(self):
        """It is asked who holds the pointer before every move: that lets it out of no window. And taking it there moved the pointer, not the mouse."""
        inside = self.window.create_window(100, 80, 200, 150, 0, X.CopyFromParent, X.InputOutput, X.CopyFromParent)
        inside.map()
        self.perform([event("move", x=400, y=300)])
        self.take(inside)
        self.hand.position = None                                   # (another gesture)
        self.perform([event("move", x=200, y=120)])
        self.assertEqual(self.hand.pointer(), (200, 120))
        xtest.fake_input(self.app, X.MotionNotify, x=400, y=300)
        self.app.sync()
        self.assertEqual(self.hand.pointer(), (299, 229))

    def test_a_click_a_hover_or_a_drag_goes_there_and_turns_nothing(self):
        """With xdotool (server.move_to_root): it puts the pointer there, whoever holds it, and no mouse has moved."""
        import server
        number = int(self.app.get_display_name().split(":")[1].split(".")[0])
        box = SimpleNamespace(gui=True, display=number, env={**os.environ, "DISPLAY": f":{number}"}, geometry=lambda: (480, 320))
        def go(x, y, pressed=False):
            server.move_to_root(box, x, y, {}, pressed=pressed)
            self.assertEqual(self.hand.pointer(), (x, y))
        with mock.patch.object(server, "require_agent", lambda *_: None):
            for held in (False, True):
                with self.subTest("a program holds it" if held else "nobody does"):
                    if held:
                        self.take()
                    go(100, 100)
                    self.mouse()
                    go(150, 90)
                    xtest.fake_input(self.app, X.ButtonPress, 1)
                    self.app.sync()
                    go(160, 95, pressed=True)
                    self.assertEqual(self.mouse(), [])
                    xtest.fake_input(self.app, X.ButtonRelease, 1)
                    self.app.sync()
            # one that puts it back: said as what it is, and what to do instead
            put_back = threading.Event()
            other = display.Display(self.app.get_display_name())
            def around():
                while not put_back.is_set():
                    at = other.screen().root.query_pointer()
                    if (at.root_x, at.root_y) != (240, 160):
                        other.screen().root.warp_pointer(240, 160)
                        other.sync()
            thread = threading.Thread(target=around)
            thread.start()
            try:
                with self.assertRaises(server.ToolError) as refused:
                    for _ in range(20):         # (the readback may win the race once)
                        server.move_to_root(box, 100, 100, {})
                # in a drag: a button that is down holds the pointer in every program, that says nothing about this one
                self.app.ungrab_pointer(X.CurrentTime)
                xtest.fake_input(self.app, X.ButtonPress, 1)
                self.app.sync()
                with self.assertRaises(server.ToolError) as dragged:
                    for _ in range(20):
                        server.move_to_root(box, 100, 100, {}, pressed=True)
                xtest.fake_input(self.app, X.ButtonRelease, 1)
                self.app.sync()
            finally:
                put_back.set()
                thread.join()
                other.close()
            self.assertEqual(refused.exception.code, "POINTER_NOT_AT_TARGET")
            self.assertIn("The program keeps the pointer at 240,160", refused.exception.action)
            self.assertEqual(dragged.exception.action, "Inspect a fresh observation and the pointer readback.")

    def looks_around(self, step, _):
        """A program that looks around with the mouse: it puts the pointer back to the middle after each move."""
        if step["op"] == "move":
            self.window.warp_pointer(240, 160)
            self.app.sync()

    def test_a_program_that_puts_the_pointer_back_gets_the_way_of_each_move_and_the_press(self):
        self.hand.follows = True
        self.take()
        self.perform([event("move", x=240, y=160)], self.looks_around)
        self.mouse()
        self.perform([event("key_down", key="w"), event("move", x=290, y=160), event("move", x=340, y=170), event("button_down", button="left"),
                      event("move", x=345, y=170), event("button_up", button="left"), event("key_up", key="w")], self.looks_around)
        self.assertEqual(self.mouse(), [(50, 0), (50, 10), (5, 0)])
        self.assertEqual(self.hand.receipt["events_completed"], 7)
        self.perform([event("move", x=100, y=160), event("move", x=450, y=160), event("move", x=440, y=160)], self.looks_around)     # (further than the edge)
        self.assertEqual(self.mouse()[1:], [(350, 0), (-10, 0)])

    def test_a_level_that_ends_lets_go_of_the_pointer(self):
        """The game puts it back to where it had it from, and no mouse has moved: a program that only holds keys is not interrupted by that. (One had
        just rolled its ball into the goal, after 62 steps: neverball, 2026-12-23.)"""
        self.hand.follows = True
        self.perform([event("move", x=100, y=100)])
        self.take()
        keys = [event("key_down", key="Up"), event("wait", ms=80), event("key_up", key="Up")]
        def put(x, y):
            self.app.ungrab_pointer(X.CurrentTime)
            self.window.warp_pointer(x, y)
            self.app.sync()
        self.perform(keys, lambda step, _: put(240, 160) if step["op"] == "key_down" else None)     # in the middle of a step
        put(300, 200)                                                                               # and between two
        self.perform(keys)
        places = []
        put(200, 120)                                               # a press where the pointer is: that place is looked at before, not the one it had
        self.perform([event("button_down", button="left"), event("button_up", button="left")], before=lambda *_: places.append(self.hand.position), positioned=True)
        self.assertEqual((places[0], self.hand.pointer()), ((200, 120), (200, 120)))
        self.assertEqual(self.hand.receipt["events_completed"], 2)

        def mouse(step, _):                                         # a mouse is somebody's hand, whatever the step holds
            if step["op"] == "key_down":
                xtest.fake_input(self.app, X.MotionNotify, x=50, y=60)
                self.app.sync()
        with self.assertRaisesRegex(Changed, "moved independently"):
            self.perform(keys, mouse)

    def test_a_place_that_was_checked_before_the_press_is_where_the_press_goes(self):
        self.take()                                                 # (sandbox_act; fast control looks where the pointer is)
        with self.assertRaisesRegex(Changed, "moved independently"):
            self.perform([event("move", x=100, y=100), event("button_down", button="left"), event("button_up", button="left")], self.looks_around)
        self.assertEqual(self.hand.receipt["button_downs"], 0)

    def test_a_pointer_that_something_else_moved_ends_the_gesture(self):
        self.hand.follows = True
        steps = [event("move", x=100, y=100), event("button_down", button="left"), event("button_up", button="left")]
        def mouse(step, _):
            if step["op"] == "move":
                xtest.fake_input(self.app, X.MotionNotify, x=240, y=160)
                self.app.sync()
        def mouse_and_back(step, _):
            if step["op"] == "move":
                mouse(step, _)
                self.window.warp_pointer(100, 100)
                self.app.sync()
        def put_while_pressed(step, _):
            if step["op"] == "button_down":
                self.window.warp_pointer(240, 160)
                self.app.sync()
        for what, holds, other in (("put there, and no program holds it", False, self.looks_around), ("a mouse, and a program holds it", True, mouse),
                                   ("a mouse, and the program has put the pointer back since", True, mouse_and_back),
                                   ("put there in a drag", False, put_while_pressed)):
            with self.subTest(what):
                if holds:
                    self.take()
                with self.assertRaisesRegex(Changed, "moved independently"):
                    self.perform([*steps[:2], event("move", x=120, y=100), steps[2]] if "drag" in what else steps, other)
                self.hand.cleanup()
                self.app.ungrab_pointer(X.CurrentTime)
                self.app.sync()
                self.hand.position = None

    def inner(self, x=0):
        """A window of the client's own that takes the keyboard for it, as GTK has one."""
        child = self.window.create_window(x, 0, 1, 1, 0, X.CopyFromParent, X.InputOutput, X.CopyFromParent)
        child.map()
        return child

    def test_the_keyboard_may_move_between_the_clients_own_windows(self):
        child = self.inner()
        child.set_input_focus(X.RevertToParent, X.CurrentTime)
        self.app.sync()
        with self.hand.locked():
            self.hand.initialize()
        # 2026-12-22: on every click the window manager gives it to the outer window, and the program to its inner one again.
        def click_to_focus(step, _):
            if step["op"] == "button_down":
                self.window.set_input_focus(X.RevertToParent, X.CurrentTime)
                self.app.sync()
        self.perform([event("move", x=40, y=40), event("button_down", button="left"), event("button_up", button="left")], click_to_focus)
        self.assertEqual(self.hand.receipt["button_downs"], 1)

        other = self.app.screen().root.create_window(0, 0, 4, 4, 0, X.CopyFromParent, X.InputOutput, X.CopyFromParent)
        other.map()
        def steal(step, _):
            if step["op"] == "move":
                other.set_input_focus(X.RevertToParent, X.CurrentTime)
                self.app.sync()
        with self.assertRaises(Changed):
            self.perform([event("move", x=40, y=40), event("key_down", key="a"), event("key_up", key="a")], steal)
        self.assertFalse(any(self.app.query_keymap()))

    def test_a_window_manager_that_holds_every_click_back_first(self):
        # Openbox does: click to focus. It needs the server to let the click go on, and a click of ours has the server grabbed.
        manager = display.Display(self.app.get_display_name())
        window = manager.create_resource_object("window", self.window.id)
        window.grab_button(1, X.AnyModifier, True, X.ButtonPressMask, X.GrabModeSync, X.GrabModeAsync, X.NONE, X.NONE)
        manager.sync()
        done = threading.Event()

        def manage():
            while not done.is_set():
                if manager.pending_events():
                    manager.next_event()
                    time.sleep(.02)
                    manager.allow_events(X.ReplayPointer, X.CurrentTime)
                    manager.flush()
                time.sleep(.002)
        thread = threading.Thread(target=manage)
        thread.start()
        self.addCleanup(manager.close)
        self.addCleanup(thread.join)
        self.addCleanup(done.set)
        for _ in range(5):
            self.perform([event("move", x=40, y=40), event("button_down", button="left"), event("button_up", button="left")])
        self.assertEqual(self.hand.receipt["button_downs"], 5)
        self.app.sync()
        seen = [self.app.next_event().type for _ in range(self.app.pending_events())]
        self.assertEqual([t for t in seen if t in (X.ButtonPress, X.ButtonRelease)], [X.ButtonPress, X.ButtonRelease] * 5)

        def cancel(step, _):
            if step["op"] == "button_down":
                raise Changed("test cancellation")
        with self.assertRaises(Changed):
            self.perform([event("move", x=40, y=40), event("button_down", button="left"), event("button_up", button="left")], cancel)
        self.hand.cleanup()     # the release is kept back like the press: waited for, not reported as lost
        self.assertEqual(self.hand.receipt["cleanup_releases"], 1)
        self.assertFalse(self.app.screen().root.query_pointer().mask & X.Button1Mask)
