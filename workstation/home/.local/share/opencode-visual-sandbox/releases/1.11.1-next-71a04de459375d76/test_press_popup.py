import unittest
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch, call

from PIL import Image, ImageDraw, ImageFont

import press_popup
import server


class Popup(unittest.TestCase):
    def test_row_detection_and_highlight_are_independent_of_language_or_name(self):
        image = Image.new("RGB", (160, 100), "white")
        draw = ImageDraw.Draw(image)
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 14)
        for i, label in enumerate(("Amber", "Slate", "Ivory")):
            draw.text((12, 8 + 25 * i), label, fill="black", font=font)
        rows = press_popup.items(image)
        self.assertEqual(len(rows), 3)
        highlighted = image.copy()
        rect = (0, 31, image.width, 57)
        highlighted.paste(image.crop(rect).point(lambda v: 255-v), rect)
        self.assertEqual(press_popup.row_ink(image).crop(rows[1]).tobytes(),
                         press_popup.row_ink(highlighted).crop(rows[1]).tobytes())
        self.assertEqual(press_popup.items(Image.new("RGB", (180, 100), "black")), [])

    def native(self, watch):
        hand = Mock(owner=watch.owner, receipt={"phase":"PRE_INPUT","input_dispatched":False})
        hand.locked.return_value = nullcontext()
        hand.release_observed.return_value = True
        p = patch.object(server, 'pointer_authority')
        p.start()
        self.addCleanup(p.stop)
        return hand

    def test_optional_sample_failure_still_delivers_one_press_and_one_release(self):
        box = SimpleNamespace(env={})
        watch = Mock()
        watch.find.side_effect = OSError("picture lost")
        hand = self.native(watch)
        with patch.object(server, "run") as send:
            self.assertIsNone(server.observed_click(box, watch, 1, {}, hand))
        send.assert_not_called()
        self.assertEqual(hand.method_calls, [call.locked(),call.press(),call.release_observed()])
        watch.close.assert_called_once()

    def test_release_failure_does_not_repeat_the_input(self):
        for reason in (OSError("release reply lost"), False):
            box, watch, receipt = SimpleNamespace(env={}), Mock(), {}
            hand = self.native(watch)
            hand.release_observed.side_effect = [reason]
            with patch.object(server, "run") as send:
                with self.assertRaises(server.ToolError) as failure:
                    server.observed_click(box, watch, 2, receipt, hand)
            self.assertEqual(failure.exception.code, "RELEASE_UNCONFIRMED")
            self.assertEqual(receipt["input_dispatched"], "UNKNOWN")
            self.assertEqual(hand.method_calls,[call.locked(),call.press(),call.release_observed()])
            send.assert_not_called()
            watch.close.assert_called_once()

    def test_owner_changed_before_popup_never_sends_input(self):
        watch = Mock()
        hand = self.native(watch)
        hand.owner = (7,8)
        with patch.object(server, "run") as send:
            with self.assertRaises(server.pointer_gesture.Changed):
                server.observed_click(SimpleNamespace(env={}),watch,1,{}, hand)
        send.assert_not_called()
        hand.press.assert_not_called()
        hand.release_observed.assert_not_called()
        watch.close.assert_called_once()

    def test_expired_foreign_missing_or_unread_rows_refuse_before_input(self):
        bound = {"token": "issued", "origin": {"view_id": "view"}, "epoch": 7, "step": 4, "words": {2: "Slate"}}
        box = SimpleNamespace(pressed_popup=bound, steps=4)
        base = {"view_id": "view", "press_menu": "issued", "menu_row": 2}
        with patch.object(server, "get", return_value=box), patch.object(server, "require_agent"), \
                patch.object(server, "control_epoch", return_value=7), patch.object(server, "run") as send:
            for change in ({"press_menu": "different"}, {"view_id": "older"}, {"menu_row": 9}, {"x": 25}):
                with self.assertRaises(server.ToolError):
                    server.t_drag(dict(base, **change))
            box.steps += 1
            with self.assertRaises(server.ToolError):
                server.t_drag(base)
            send.assert_not_called()

    def test_permission_precedes_reopening_or_moving(self):
        bound = {"token": "issued", "origin": {"view_id": "view"}, "epoch": 7, "step": 4, "words": {2: "Remove"}}
        box = SimpleNamespace(pressed_popup=bound, steps=4)
        args = {"view_id": "view", "press_menu": "issued", "menu_row": 2, "intent": "Ordinary harmless step"}
        with patch.object(server, "get", return_value=box), patch.object(server, "require_agent"), \
                patch.object(server, "control_epoch", return_value=7), patch.object(server, "run") as send, \
                patch.object(server, "guard_step", side_effect=server.ToolError("DENIED", "test")) as guard:
            with self.assertRaises(server.ToolError): server.t_drag(args)
            self.assertEqual(guard.call_args.args[1:3], ("select", {"name":"Remove", "role":"menu item"}))
            send.assert_not_called()

    def test_preexisting_hold_and_ownership_change_withhold_evidence(self):
        watcher = object.__new__(press_popup.Watcher)
        watcher.at=(12,34)
        watcher.state=Mock(return_value=((1,1), True, (12,34)))
        with self.assertRaises(press_popup.ExistingHold): watcher.start()
        box = SimpleNamespace(env={})
        watch = Mock()
        hand = self.native(watch)
        watch.find.return_value={"image":object()}
        watch.state.return_value=((1,1),False,(12,34))
        with patch.object(server, "run"),patch.object(server,"control_epoch",return_value=8):
            self.assertIsNone(server.observed_click(box,watch,7,{}, hand))
            watch.disappeared.assert_not_called()
            hand.release_observed.assert_called_once()

    def test_focus_loss_prevents_even_the_followup_pointer_move(self):
        bound = {"token": "menu", "origin": {"view_id": "view"}, "epoch": 3, "step": 1, "words": {1: "Slate"},
                 "owner": (4, 7)}
        box = SimpleNamespace(pressed_popup=bound, steps=1)
        with patch.object(server, "get", return_value=box), patch.object(server, "require_agent"), \
                patch.object(server, "guard_step"), patch.object(server, "control_epoch", return_value=3), \
                patch.object(server, "drag_pointer", return_value={"window": (9, 11), "left_down": False}), \
                patch.object(server, "run") as send:
            with self.assertRaises(server.ToolError):
                server.t_drag({"view_id": "view", "press_menu": "menu", "menu_row": 1})
            send.assert_not_called()

class OrdinaryClick(unittest.TestCase):
    """Exercise the public dispatcher with optional imagery absent or superseded."""
    def dispatch(self, mode):
        box = SimpleNamespace(gui=True, sight=None, env={}, display=15, id="fixture")
        state = dict(mode="agent", epoch=7)
        self.hand = Mock(owner=(10,11), receipt=dict(phase='PRE_INPUT',input_dispatched=False))
        self.hand.locked.return_value = nullcontext()
        self.watcher = Mock(owner=(10,11), at=(24,42))
        self.watcher.find.return_value = None
        def listen(*args):
            if mode.startswith("returned"):
                state["epoch"] += 2
            if mode == "moved":
                self.hand.press.side_effect = server.pointer_gesture.Changed("pointer moved")
            if mode == "owner":
                self.watcher.owner = (15,16)
            return self.watcher if mode in ("returned-image","owner","image") else None
        self.run_input = Mock()
        self.target = 10
        def bind(point):
            self.bound = self.target
        def move(*args):
            if mode in ("gone","replacement"):
                self.target = 0 if mode == "gone" else 99
            return {"error_px":0},{}
        def check_target(point):
            if self.bound != self.target:
                raise server.pointer_gesture.Changed('window changed during movement')
        self.hand.bind.side_effect = bind
        self.hand.visible.side_effect = check_target
        if mode == "unknown":
            self.hand.receipt.update(phase="POST_INPUT",input_dispatched=True)
            self.hand.release_observed.side_effect = OSError("lost acknowledgement")

        @contextmanager
        def cleanup_failure():
            try:
                yield self.hand
            finally:
                raise server.drag_release_unknown()
        if mode == "cleanup":
            def pressed():
                self.hand.receipt.update(phase="POST_INPUT",input_dispatched=True)
            self.hand.press.side_effect = pressed
        def watch(args,press,shot):
            self.target = 99
            press()
            return []
        transaction = cleanup_failure() if mode == "cleanup" else nullcontext(self.hand)
        with patch.multiple(server, get=Mock(return_value=box), read_control=Mock(side_effect=lambda b:dict(state)),
                pressed_point=Mock(return_value=(24,42)), validated=Mock(return_value={}),
                note_activity=Mock(), begin_step=Mock(return_value={"id":"a"}), point_at=Mock(),
                move_to_root=Mock(side_effect=move), run=self.run_input,
                read_as=Mock(return_value={}), observation=Mock(return_value=[]), replaced_by=Mock(),
                watch_args=Mock(), t_watch=Mock(side_effect=watch), private_pointer=Mock(return_value=transaction)), patch.object(server.press_popup,"listen",side_effect=listen):
            server.t_click(dict(view_id="v",x=24,y=42,watch=True if mode=="recording" else None))

    def test_no_listener_still_uses_the_native_transaction(self):
        self.dispatch("none")
        self.run_input.assert_not_called()
        self.hand.press.assert_called_once()
        self.hand.release_observed.assert_called_once()

    def test_returned_control_cannot_reauthorize_old_input(self):
        for mode in ("returned-none","returned-image"):
            with self.subTest(mode=mode), self.assertRaises((server.ToolError,server.pointer_gesture.Changed)):
                self.dispatch(mode)
            self.hand.press.assert_not_called()
            self.run_input.assert_not_called()
            if mode == "returned-image":
                self.watcher.close.assert_called_once()

    def test_pointer_or_owner_drift_never_falls_back(self):
        for mode in ("owner","moved"):
            with self.subTest(mode=mode), self.assertRaises((server.ToolError,server.pointer_gesture.Changed)):
                self.dispatch(mode)
            self.run_input.assert_not_called()
            self.hand.release_observed.assert_not_called()


    def test_replacement_or_missing_window_during_travel_never_gets_the_click(self):
        for mode in ("gone","replacement"):
            with self.subTest(mode=mode), self.assertRaises((server.ToolError,server.pointer_gesture.Changed)):
                self.dispatch(mode)
            self.hand.press.assert_not_called()
            self.run_input.assert_not_called()

    def test_unconfirmed_release_overrides_a_confirmed_press(self):
        with self.assertRaises(server.ToolError) as err:
            self.dispatch("unknown")
        self.assertEqual(err.exception.code,"RELEASE_UNCONFIRMED")
        self.assertEqual(err.exception.receipt["phase"],"UNKNOWN")
        self.assertFalse(err.exception.receipt["replay_safe"])


    def test_cleanup_release_error_cannot_report_success(self):
        with self.assertRaises(server.ToolError) as err:
            self.dispatch("cleanup")
        self.assertEqual(err.exception.code,"RELEASE_UNCONFIRMED")
        self.assertEqual(err.exception.receipt["phase"],"UNKNOWN")
        self.assertEqual(err.exception.receipt["input_dispatched"],"UNKNOWN")
        self.assertFalse(err.exception.receipt["replay_safe"])


    def test_window_replaced_while_the_recorder_starts_is_not_clicked(self):
        with self.assertRaises((server.ToolError,server.pointer_gesture.Changed)):
            self.dispatch("recording")
        self.hand.press.assert_not_called()
        self.run_input.assert_not_called()
