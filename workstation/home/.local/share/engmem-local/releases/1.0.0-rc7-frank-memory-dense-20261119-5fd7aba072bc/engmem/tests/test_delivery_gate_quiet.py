"""Delivery's admission check against the shared model gate (2026-10-21): the gate's own required quiet time decides,
a short remaining spacing is waited for inline, a call in flight or an exhausted budget still defers."""
import time
import unittest
from unittest.mock import patch

from engmem.deliver import Deliverer


def worker(statuses):
    w = Deliverer.__new__(Deliverer)
    w.d = {'quiet_seconds': 45}
    w.stats = {}
    seq = iter(statuses)
    last = [None]
    def status():
        last[0] = next(seq, last[0])
        return last[0]
    w.gate_status = status
    return w


class GateQuiet(unittest.TestCase):
    def test_the_gates_own_required_quiet_decides(self):
        self.assertTrue(worker([{'quiet_seconds': 6, 'required_quiet': 5, 'budget_remaining': 10}]).gate_quiet())
        # without required_quiet the configured delivery quiet time still applies
        self.assertFalse(worker([{'quiet_seconds': 6, 'budget_remaining': 10}]).gate_quiet())
        self.assertTrue(worker([{'quiet_seconds': 46, 'budget_remaining': 10}]).gate_quiet())

    def test_a_local_shared_model_keeps_its_long_quiet_window(self):
        self.assertFalse(worker([{'quiet_seconds': 20, 'required_quiet': 45, 'budget_remaining': 10}]).gate_quiet())

    def test_short_remaining_spacing_is_waited_for_not_deferred(self):
        w = worker([{'quiet_seconds': 2, 'required_quiet': 5, 'budget_remaining': 10},
                    {'quiet_seconds': 5.1, 'required_quiet': 5, 'budget_remaining': 10}])
        with patch('engmem.deliver.time.sleep') as sleep:
            self.assertTrue(w.gate_quiet())
        self.assertAlmostEqual(sleep.call_args[0][0], 3.0)

    def test_a_call_in_flight_or_no_budget_defers(self):
        with patch('engmem.deliver.time.sleep') as sleep:
            self.assertFalse(worker([{'quiet_seconds': 0, 'required_quiet': 5, 'budget_remaining': 10}]).gate_quiet())
            self.assertFalse(worker([{'quiet_seconds': 9, 'required_quiet': 5, 'budget_remaining': 0}]).gate_quiet())
            # another call started while waiting: still defers
            self.assertFalse(worker([{'quiet_seconds': 3, 'required_quiet': 5, 'budget_remaining': 10},
                                     {'quiet_seconds': 0, 'required_quiet': 5, 'budget_remaining': 10}]).gate_quiet())
        self.assertLessEqual(max((c[0][0] for c in sleep.call_args_list), default=0), Deliverer.GATE_SPACING_WAIT_S)

    def test_after_waiting_out_the_spacing_the_gate_is_judged_afresh(self):
        w = worker([{'quiet_seconds': 2, 'required_quiet': 5, 'budget_remaining': 10},
                    {'quiet_seconds': 6, 'required_quiet': 5, 'budget_remaining': 10, 'selection_rejected': 'memory_model_not_served'}])
        with patch('engmem.deliver.time.sleep'):
            self.assertFalse(w.gate_quiet())
        self.assertTrue(w.stats['last_defer'].startswith('memory_model_not_selectable'))

    def test_an_unreachable_gate_defers(self):
        w = Deliverer.__new__(Deliverer); w.d = {'quiet_seconds': 45}
        def broken():
            raise OSError('gate down')
        w.gate_status = broken
        self.assertFalse(w.gate_quiet())


if __name__ == '__main__':
    unittest.main()
