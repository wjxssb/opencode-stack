"""Regression tests for the feed, native viewer and desktop proxy as one input path."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from Xlib import X

import card_about
import card_input
import mirror_host
import view_rfb_gate


class GuardedInput(unittest.TestCase):
    def test_explicit_handover_stops_late_focus_reclamation_despite_a_stale_card(self):
        import cards
        inputs = card_input.Inputs.__new__(card_input.Inputs)
        with tempfile.TemporaryDirectory() as d:
            card = cards.Card(id="page", dir=d, control={"mode": "agent"}, holder={"who": "agent"})
            inputs.deck = Mock()
            inputs.deck.find.return_value = card
            path = Path(d) / "control.json"
            for mode, stop in (("agent", False), ("human", True), ("paused", True)):
                path.write_text(json.dumps({"mode": mode}))
                self.assertEqual(inputs._human_took_over(card.id, 0), stop)

    def test_element_indexes_are_shared_by_list_and_point_queries(self):
        class Node:
            def __init__(self, role, *children):
                self.role = role
                self.children = children
                for child in children:
                    child.parent = self

            def get_child_count(self):
                return len(self.children)

            def get_child_at_index(self, idx):
                return self.children[idx]

            def get_parent(self):
                return self.parent

        button = Node("button")
        window = Node("window", Node("group"), Node("group", Node("button"), button))
        tree = card_about.Tree.__new__(card_about.Tree)
        tree.frame = lambda _: (window, (0, 0))
        tree.role = lambda n: (n.role, n.role)
        tree.box = lambda n: (0, 0, 10, 10)
        tree.describe = lambda n, off, deep, path, **_: dict(name="same", role=n.role, path=path)
        tree.selector = lambda *_: None
        rows = tree.elements({})["elements"]
        self.assertEqual(tree.node_path(button), "group[1]/button[1]")
        self.assertEqual(rows[-1]["path"], tree.node_path(button))
        self.assertNotEqual(rows[-2]["path"], rows[-1]["path"])

    def test_a_failed_release_sync_cannot_erase_the_restart_record(self):
        with tempfile.TemporaryDirectory() as folder, patch("Xlib.ext.xtest.fake_input"):
            path = Path(folder) / "held"
            hand = card_input.Hands(":test", "", own=False, ledger_path=path)
            hand.d = Mock()
            for send, field, code in ((hand.key, "keys", 49), (hand.button, "buttons", 1)):
                send(code, True)
                hand.d.sync.side_effect = OSError("lost connection")
                with self.assertRaises(OSError):
                    send(code, False)
                self.assertEqual(json.loads(path.read_text())[field], [code])
                hand.d.sync.side_effect = None
                send(code, False)
                self.assertEqual(json.loads(path.read_text())[field], [])

    def test_viewer_borrows_only_empty_codes_and_restores_them_after_release_or_disconnect(self):
        display = Mock()
        display.display.info = SimpleNamespace(min_keycode=8, max_keycode=11)
        table = [[97, 65], [0, 0], [0, 0], [0, 0]]
        display.get_modifier_mapping.return_value = [[9]]
        display.query_keymap.return_value = [0, 4] + [0] * 30   # code 10 held by someone else
        display.keysym_to_keycode.return_value = 0
        display.get_keyboard_mapping.side_effect = lambda code, n: table[code-8:code-8+n]
        display.change_keyboard_mapping.side_effect = lambda code, rows: table.__setitem__(code-8, list(rows[0]))
        with patch.object(view_rfb_gate.xdisplay, "Display", return_value=display), \
                patch.object(view_rfb_gate.xtest, "grab_control"), patch.object(view_rfb_gate.xtest, "fake_input") as send:
            viewer = view_rfb_gate.XInjector(":test")
            for disconnect in (False, True):
                viewer.key_event(True, 0xe9)
                send.assert_called_with(display, X.KeyPress, 11)
                self.assertEqual(table[3][0], 0xe9)
                if disconnect:
                    viewer.release_all()
                else:
                    viewer.key_event(False, 0xe9)
                    self.assertEqual(table[3][0], 0xe9)
                    with patch.object(view_rfb_gate.time, "monotonic", return_value=viewer.released[11] + 1):
                        viewer.expire()
                send.assert_called_with(display, X.KeyRelease, 11)
                self.assertEqual(table, [[97, 65], [0, 0], [0, 0], [0, 0]])

    def test_drawing_lifts_at_the_last_verified_point_even_when_the_stroke_redrew_it(self):
        host = mirror_host.Mirror.__new__(mirror_host.Mirror)
        host.room, host.buttons, host.src = (600, 400), {1}, Mock()
        host.guarded_origin, host.guarded_draw = None, (220, 90)
        host.cancel_pointer, host.pointer, host.verify_expect = Mock(), Mock(), Mock(return_value=False)
        check = Mock(data={"action": "up", "point": [220, 90], "button": 1})
        check.valid.return_value = True
        self.assertTrue(host.guarded_pointer(check))
        check.finish.assert_called_once_with(True)
        host.cancel_pointer.assert_called_once_with(1)
        host.pointer.assert_not_called()
        host.verify_expect.assert_not_called()

    def test_real_x_server_restores_the_borrowed_mapping_and_key_state(self):
        import os
        if not os.environ.get("OPENCODE_SEALED"):
            self.skipTest("requires a private X server")
        from test_view_host import start_xvfb
        proc, display = start_xvfb("640x480x24")
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait, 5)
        self.addCleanup(proc.terminate)
        observer = view_rfb_gate.xdisplay.Display(display)
        self.addCleanup(observer.close)
        low, high = observer.display.info.min_keycode, observer.display.info.max_keycode
        rows = lambda: [list(row) for row in observer.get_keyboard_mapping(low, high - low + 1)]
        before = rows()
        viewer = view_rfb_gate.XInjector(display)
        symbol = 0x01004e2d
        try:
            viewer.key_event(True, symbol)
            code = viewer.codes[symbol]
            self.assertIn(symbol, rows()[code - low])
            self.assertTrue(observer.query_keymap()[code // 8] & (1 << (code % 8)))
            viewer.key_event(False, symbol)
            self.assertIn(symbol, rows()[code - low])
            viewer.key_event(True, symbol)
            self.assertEqual(viewer.codes[symbol], code)
            self.assertNotIn(code, viewer.released)
        finally:
            viewer.release_all()
        self.assertEqual(rows(), before)
        self.assertFalse(observer.query_keymap()[code // 8] & (1 << (code % 8)))

    def test_a_drag_ends_where_it_was_to_while_the_window_manager_looks_at_the_click(self):
        """Click to focus: the pointer stands still for every program until the click is let go on, and they are told where it was all that time. A hand
        that works out its next move from there goes too far."""
        import os
        if not os.environ.get("OPENCODE_SEALED"):
            self.skipTest("requires a private X server")
        from test_view_host import start_xvfb
        from Xlib import X, display
        server, name = start_xvfb("480x320x24")
        self.addCleanup(server.stdout.close)
        self.addCleanup(server.wait, 5)
        self.addCleanup(server.terminate)
        manager = display.Display(name)
        self.addCleanup(manager.close)
        root = manager.screen().root
        window = root.create_window(0, 0, 480, 320, 0, X.CopyFromParent, X.InputOutput, X.CopyFromParent, event_mask=X.ButtonReleaseMask)
        window.map()
        window.grab_button(1, X.AnyModifier, True, X.ButtonPressMask, X.GrabModeSync, X.GrabModeAsync, X.NONE, X.NONE)
        manager.sync()
        hand = card_input.Hands(name, "", own=False)
        hand.connect()
        self.addCleanup(hand.close)
        hand.move(308, 20)
        hand.button(1, True)
        hand.move(288, 200)
        hand.move(288, 200)
        hand.button(1, False)
        manager.sync()
        manager.allow_events(X.ReplayPointer, X.CurrentTime)
        manager.sync()
        at = root.query_pointer()
        self.assertEqual((at.root_x, at.root_y), (288, 200))
        told = [manager.next_event() for _ in range(manager.pending_events())]
        self.assertEqual([(e.root_x, e.root_y) for e in told if e.type == X.ButtonRelease], [(288, 200)])

    def test_french_shift_digit_on_us_layout_does_not_type_exclamation(self):
        display = Mock()
        display.keysym_to_keycode.return_value = 10
        display.get_keyboard_mapping.return_value = [[ord("1"), ord("!")]]
        display.screen.return_value.root.query_pointer.return_value.mask = X.ShiftMask
        with patch.object(view_rfb_gate.xdisplay, "Display", return_value=display), \
                patch.object(view_rfb_gate.xtest, "grab_control"), patch.object(view_rfb_gate.xtest, "fake_input") as send:
            viewer = view_rfb_gate.XInjector(":test")
            viewer.borrow = Mock(return_value=149)
            viewer.key_event(True, ord("1"))
            viewer.key_event(False, ord("1"))
            viewer.borrow.assert_called_once_with(ord("1"))
            self.assertEqual([call.args[2] for call in send.call_args_list], [149, 149])

    def test_a_triple_click_is_one_validation_and_three_button_pairs(self):
        host = mirror_host.Mirror.__new__(mirror_host.Mirror)
        host.room, host.buttons, host.src = (600, 400), set(), Mock()
        host.root, host.swallow = Mock(), False
        host.root.query_pointer.return_value.mask = 0
        host.program_has_front, host.withdrawn = lambda: True, lambda: False
        host.on_picture, host.verify_expect, host.pointer = Mock(return_value=True), Mock(side_effect=[True]), Mock()
        host.cancel_pointer = Mock()
        check = Mock(data={"action": "click", "point": [220, 90], "button": 1, "clicks": 3})
        check.valid.return_value = True
        self.assertTrue(host.guarded_pointer(check))
        check.finish.assert_called_once_with(True)
        host.verify_expect.assert_called_once()
        self.assertEqual([call.args[0]["type"] for call in host.pointer.call_args_list],
                         [X.ButtonPress, X.ButtonRelease] * 3)
