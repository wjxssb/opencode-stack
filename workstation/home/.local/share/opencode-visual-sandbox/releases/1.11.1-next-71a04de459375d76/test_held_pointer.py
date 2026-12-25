"""Permission, replay and native ownership contracts of a continued private left press."""
from contextlib import nullcontext
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Xlib.ext import xinput

import held_pointer
import server


class HeldPointerTest(unittest.TestCase):
    def setUp(self):
        self.box = SimpleNamespace(id='box', owner='session', gui=True, views={'opener': {}})
        self.api = SimpleNamespace(PRIVATE_ONLY=True, ToolError=server.ToolError, caller=lambda: 'session')
        self.start = dict(hold_phase='press', view_id='opener', x=2, y=5)

    def refused(self, args, code):
        with self.assertRaises(server.ToolError) as caught:
            held_pointer.dispatch(self.api, self.box, args, {})
        self.assertEqual(caught.exception.code, code)
        self.assertIs(caught.exception.receipt['input_dispatched'], False)

    def test_only_exact_owner_and_private_gui(self):
        self.api.caller = lambda: 'related-child'
        self.refused(self.start, 'HOLD_NOT_AUTHORIZED')
        self.api.caller = lambda: 'session'
        self.api.PRIVATE_ONLY = False
        self.refused(self.start, 'HOLD_NOT_AUTHORIZED')

    def test_invalid_combinations_and_deadlines_precede_input(self):
        for fields in ({'hold_ms': 1}, {'hold_timeout_ms': False}, {'hold_timeout_ms': 30001}, {'button': 'right'},
                       {'modifiers': ['Shift']}, {'menu_row': 2}, {'hold_id': 'old'}, {'waypoints': []}):
            with self.subTest(fields=fields):
                self.refused(dict(self.start, **fields), 'INVALID_ARGUMENT')

    def test_same_view_cannot_repeat_even_after_expiry(self):
        self.box.held_start_views = {'opener'}
        self.refused(self.start, 'HOLD_ALREADY_SENT')

    def test_terminal_handle_does_not_dispatch_again(self):
        self.box.held_pointer = SimpleNamespace(owner='session', view='opener', token='bound',
            final={'state': 'ended', 'reason': 'released', 'selection_dispatched': True})
        data = {'hold_phase': 'release', 'view_id': 'opener', 'hold_id': 'bound', 'menu_row': 2}
        note = json.loads(held_pointer.dispatch(self.api, self.box, data, {})[0]['text'])
        self.assertIs(note['action_receipt']['input_dispatched'], False)
        self.assertIs(note['performed'], False)
        self.refused(dict(data, hold_id='another handle'), 'UNKNOWN_HOLD')
        self.refused(dict(data, view_id='another image'), 'UNKNOWN_HOLD')

    def test_lost_worker_fallback_requires_uninterrupted_acknowledged_ownership(self):
        lease = object.__new__(held_pointer.Lease)
        lease.witness, lease.owner, lease.token = Mock(), 'session', 'test_token'
        lease.witness.locked.side_effect = nullcontext
        lease.witness.release.return_value = True
        down, up = xinput.RawButtonPress, xinput.RawButtonRelease
        with patch.object(held_pointer.cu_step, 'Task'):
            for ack, events, expected in ((True, [(1, down)], True), (False, [(1, down)], False),
                                         (True, [(1, down), (1, up)], False),
                                         (True, [(1, down), (1, up), (1, down)], False)):
                with self.subTest(ack=ack, events=events):
                    lease.acknowledged = ack
                    lease.witness.raw.drain.return_value = events
                    lease.witness.release.reset_mock()
                    self.assertIs(lease.lost_worker()['release_confirmed'], expected)
                    self.assertEqual(lease.witness.release.call_count, int(expected))
