"""Both a covered click and pending operations get a negative result."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import mirror_host


class MirrorAcknowledgement(unittest.TestCase):
    def test_covered_pointer_and_following_requests_are_not_acknowledged_as_sent(self):
        m = mirror_host.Mirror.__new__(mirror_host.Mirror)
        m.src = SimpleNamespace(grab_server=lambda: None, ungrab_server=lambda: None, sync=lambda: None)
        m.root = SimpleNamespace(query_pointer=lambda: SimpleNamespace(mask=0))
        m.buttons, m.swallow, m.room = set(), set(), (200, 200)
        m.program_has_front = m.on_picture = m.verify_expect = lambda *a: True
        m.withdrawn = lambda: False
        m.pointer = Mock(return_value="covered")
        pending = [Mock(data=dict(point=[30, 30], button=1, action="click")) for _ in range(2)]
        m.queue = [dict(kind="guarded", type=4, guard=check) for check in pending]
        m.inject()
        m.pointer.assert_called_once()
        for check in pending:
            check.finish.assert_called_once_with(False, "COVERED")
        self.assertEqual(m.queue, [])
