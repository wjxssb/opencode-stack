import unittest
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from Xlib import X
from Xlib.ext import xinput

import pointer_gesture
import server


class GestureContract(unittest.TestCase):
    def test_route_contains_corners_and_stays_in_segments(self):
        self.assertEqual(pointer_gesture.trajectory((4,4), [], (4,4)), [])
        schedule=pointer_gesture.trajectory((10,10), [(70,10),(70,60)], (15,60))
        points=[p for _,p in schedule]
        self.assertIn((70,10),points)
        self.assertIn((70,60),points)
        self.assertEqual(points[-1],(15,60))
        self.assertTrue(all(x==70 or y in (10,60) for x,y in points))
        self.assertEqual([f for f,_ in schedule],sorted(f for f,_ in schedule))

    def test_invalid_timing_and_mixed_gestures_send_nothing(self):
        box=SimpleNamespace(gui=True)
        cases=[{'hold_ms':-1},{'hold_ms':True},{'hold_ms':2001}, {'waypoints':[{'x':2,'y':3}]*7},
               {'waypoints':[{'x':2,'y':float('nan')}]}, {'waypoints':[{'x':2,'y':3,'view_id':'other'}]},
               {'waypoints':[{'x':2,'y':3,'cell':'D2'}]}, {'hold_ms':200,'inspect_press':True},
               {'hold_ms':200,'press_menu':'seen','menu_row':1}]
        with patch.object(server,'get',return_value=box),patch.object(server,'require_agent',return_value={}), \
             patch.object(server, 'private_pointer') as hand, patch.object(server,'run') as dispatch:
            for case in cases:
                with self.subTest(case=case),self.assertRaises(server.ToolError):
                    server.t_drag({'view_id':'current',**case})
            with self.assertRaises(server.ToolError):
                server.t_move({'dwell_ms':2.3})
            hand.assert_not_called()
            dispatch.assert_not_called()

    def test_do_not_release_a_button_replaced_by_another_source(self):
        native=pointer_gesture.PrivatePointer.__new__(pointer_gesture.PrivatePointer)
        native.button,native.owned,native.display=1,True,Mock()
        native.mask=(X.Button1Mask,)
        native.root,native.raw=Mock(),Mock()
        native.root.query_pointer.return_value.mask=X.Button1Mask
        native.raw.drain.return_value=[(1,xinput.RawButtonRelease),(1,xinput.RawButtonPress)]
        with patch.object(pointer_gesture.xtest,'fake_input') as inject:
            self.assertFalse(native.release())
            self.assertFalse(native.release())
        inject.assert_not_called()
        self.assertFalse(native.owned)

    def test_takeover_reports_preceding_partial_input(self):
        box=SimpleNamespace(id='private-sandbox')
        for sent in (True,'POINTER_ONLY','UNKNOWN'):
            reply=server.user_still_holds(box,{'phase':'UNKNOWN','input_dispatched':sent})
            note=json.loads(reply['content'][0]['text'])
            self.assertIn('already have reached',note['next'])
            self.assertNotIn('nothing was sent',note['next'])


class DeferredRelease(unittest.TestCase):
    def hand(self, transitions, pressed=False):
        native = pointer_gesture.PrivatePointer.__new__(pointer_gesture.PrivatePointer)
        native.owned, native.button, native.mask = True, 1, (X.Button1Mask,)
        native.display, native.raw, native.root = Mock(), Mock(), Mock()
        native.raw.drain.side_effect = [[], *transitions]
        held = SimpleNamespace(mask=X.Button1Mask)
        up = SimpleNamespace(mask=0)
        native.root.query_pointer.side_effect = [held, held] + [held if pressed else up] * 5
        return native

    def test_delayed_release_is_observed_without_injecting_twice(self):
        hand = self.hand([[], [(1, xinput.RawButtonRelease)]])
        with patch.object(pointer_gesture.xtest, 'fake_input') as send:
            self.assertTrue(hand.release_observed())
            send.assert_called_once_with(hand.display, X.ButtonRelease, 1)
        self.assertFalse(hand.owned)
        self.assertEqual(hand.display.grab_server.call_count, hand.display.ungrab_server.call_count)

    def test_replacement_is_never_claimed_or_released_again(self):
        hand = self.hand([[(1, xinput.RawButtonRelease), (1, xinput.RawButtonPress)]], pressed=True)
        with patch.object(pointer_gesture.xtest, 'fake_input') as send:
            self.assertFalse(hand.release_observed())
            self.assertFalse(hand.release_observed())
            self.assertEqual(send.call_count, 1)

    def test_an_unwitnessed_release_stays_unconfirmed(self):
        hand = self.hand([[]])
        with patch.object(pointer_gesture.xtest, 'fake_input') as send, \
                patch.object(pointer_gesture.time, 'monotonic', side_effect=[0, 1]):
            self.assertFalse(hand.release_observed())
            self.assertEqual(send.call_count, 1)

class HitWindow(unittest.TestCase):
    def test_existing_menu_or_inactive_frame_must_still_be_the_hit_target(self):
        from types import SimpleNamespace as N
        from pointer_gesture import PrivateClick, Changed
        hand = object.__new__(PrivateClick)
        def window(wid, child):
            return N(id=wid, translate_coords=lambda *_:N(same_screen=True,child=child))
        hand.root = window(1,window(8,window(23,0)))
        hand.bind((2,3))
        self.assertEqual(hand.hit,(8,23))
        hand.visible((2,3))
        for other in (window(9,window(23,0)),window(8,window(42,0)),0):
            hand.root = window(1,other)
            with self.assertRaises(Changed):
                hand.visible((2,3))

class ClickTime(unittest.TestCase):
    def test_first_dispatch_sets_replay_time_only_after_target_check(self):
        from contextlib import nullcontext
        box = SimpleNamespace(gui=True,display=22)
        real = pointer_gesture.PrivateClick
        hand = object.__new__(real)
        hand.display, hand.button, hand.receipt, hand.owned = Mock(), 1, {}, False
        hand.initialize, hand.locked, hand.check = Mock(), nullcontext, Mock()
        hand.position = (1,2)
        hand.raw = Mock()
        hand.raw.drain.return_value = [(1,xinput.RawButtonPress)]
        hand.visible = Mock(side_effect=pointer_gesture.Changed('replaced'))
        hand.begin_drag_visibility = Mock()
        stamps = []
        def dispatch(*args):
            stamps.append(server.CALL.input_at)
        with patch.object(server.CALL,'input_at',None,create=True), \
                patch.object(pointer_gesture,'PrivateClick',return_value=hand), \
                patch.object(pointer_gesture.xtest,'fake_input',side_effect=dispatch), \
                patch.object(server.time,'time',return_value=900.125) as clock, \
                server.private_pointer(box,1,click=True) as gesture:
            with self.assertRaises(pointer_gesture.Changed):
                gesture.press()
            self.assertIsNone(server.CALL.input_at)
            hand.visible.side_effect = None
            clock.return_value = 902.5
            gesture.press()
            gesture.owned = False
            clock.return_value = 903.
            gesture.press()
            gesture.owned = False
            self.assertEqual(stamps,[902.5,902.5])


    def test_focus_change_only_to_original_hit_after_one_confirmed_press(self):
        hand = object.__new__(pointer_gesture.PrivateClick)
        hand.root = SimpleNamespace(translate_coords=lambda *_: SimpleNamespace(same_screen=True,child=0))
        with self.assertRaises(pointer_gesture.Changed):
            hand.bind((20,30))
        hand.owner, hand.hit, hand.position = (7,7),(5,9,23),(20,30)
        hand.focus = Mock(return_value=(9,23))
        hand.hit_path = Mock(return_value=hand.hit)
        hand.receipt = dict(input_dispatched='POINTER_ONLY')
        self.assertFalse(hand.focus_matches())
        hand.receipt['input_dispatched'] = True
        self.assertTrue(hand.focus_matches())
        self.assertEqual(hand.owner,(9,23))
        hand.focus.return_value = (33,33)
        self.assertFalse(hand.focus_matches())

class ChordCleanup(unittest.TestCase):
    def test_only_modifier_keys_left_is_not_a_lost_button_release(self):
        from contextlib import nullcontext
        from pointer_chord import ModifiedPointer
        box = SimpleNamespace(gui=True,display=22)
        hand = object.__new__(ModifiedPointer)
        hand.display, hand.keys, hand.owned = Mock(), Mock(), False
        hand.keys.owned = ["ctrl"]
        hand.initialize, hand.locked, hand.check = Mock(), nullcontext, Mock()
        hand.owner = (6,9)
        hand.receipt = dict(phase="POST_INPUT",input_dispatched=True)
        chord = dict(box=box,names=["ctrl"],window=hand.owner,epoch=3,report={})
        with patch.object(server.CALL,"pointer_chord",chord,create=True), \
                patch.object(server,"control_epoch",return_value=3), \
                patch.object(server.pointer_chord,"ModifiedPointer",return_value=hand), \
                patch.object(pointer_gesture.xtest,"fake_input") as send, \
                server.private_pointer(box,1):
            pass
        hand.keys.release.assert_called_once()
        send.assert_not_called()

    def test_owned_but_unconfirmed_cleanup_must_still_be_unknown(self):
        from contextlib import nullcontext
        box = SimpleNamespace(gui=True,display=22)
        hand = Mock(owned=True,receipt=dict(phase="POST_INPUT",input_dispatched=True))
        hand.locked.return_value = nullcontext()
        hand.release.return_value = False
        with patch.object(pointer_gesture,"PrivateClick",return_value=hand), self.assertRaises(server.ToolError) as err:
            with server.private_pointer(box,1,click=True):
                pass
        self.assertEqual(err.exception.code,"RELEASE_UNCONFIRMED")
        self.assertEqual(err.exception.receipt['phase'],'UNKNOWN')
        hand.release.assert_called_once()
