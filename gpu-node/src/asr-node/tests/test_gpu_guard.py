"""The evaluation's card guard, with scripted readings instead of nvidia-smi."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from eval import gpu


def reading(temp: float, power: float = 100.0) -> dict:
    return {"temp_c": temp, "power_w": power, "util_pct": 90.0, "mem_mib": 5000.0}


class GuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.log = os.path.join(self.tmp.name, "thermal.csv")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hot_flag_and_maxima(self) -> None:
        guard = gpu.Guard(self.log, "m-fp16", limit_c=80)
        with mock.patch.object(gpu, "sample", side_effect=[reading(55, 120), reading(79, 180), reading(80, 150), reading(70, 60)]):
            for _ in range(2):
                guard.read_once()
            self.assertFalse(guard.hot)
            guard.read_once()
            self.assertTrue(guard.hot)
            guard.read_once()
        self.assertTrue(guard.hot)  # stays set: the run must stop, not carry on when the reading dips
        self.assertFalse(guard.lost)
        self.assertEqual((guard.max_temp_c, guard.max_power_w, guard.samples), (80, 180, 4))
        with open(self.log) as handle:
            lines = handle.read().splitlines()
        self.assertEqual(lines[0], "utc,label,temp_c,power_w,util_pct,mem_mib,core_c,memory_c,note")
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[3].endswith("LIMIT"))

    def test_lost_needs_two_failed_probes(self) -> None:
        guard = gpu.Guard(self.log, "m", limit_c=80)
        with mock.patch.object(gpu, "sample", side_effect=[None, reading(50)]):
            self.assertIsNotNone(guard.read_once())
        self.assertFalse(guard.lost)
        with mock.patch.object(gpu, "sample", side_effect=[None, None]):
            self.assertIsNone(guard.read_once())
        self.assertTrue(guard.lost)
        with open(self.log) as handle:
            self.assertIn("CARD_LOST", handle.read())

    def test_wait_cool(self) -> None:
        with mock.patch.object(gpu, "sample", side_effect=[reading(70), reading(60), reading(45)]), \
                mock.patch.object(gpu.time, "sleep"):
            self.assertEqual(gpu.wait_cool(46, 600, self.log), (True, 45))
        with mock.patch.object(gpu, "sample", return_value=reading(70)), mock.patch.object(gpu.time, "sleep"), \
                mock.patch.object(gpu.time, "monotonic", side_effect=[0, 10, 700, 800]):
            self.assertEqual(gpu.wait_cool(46, 600), (False, 70))
        with mock.patch.object(gpu, "sample", return_value=None):
            with self.assertRaises(gpu.CardLost):
                gpu.wait_cool(46, 600)

    def test_failed_nvidia_smi_is_a_lost_card_not_a_stack_trace(self) -> None:
        with mock.patch.object(gpu, "_smi", return_value=None):
            self.assertIsNone(gpu.sample())
            self.assertFalse(gpu.healthy())
            with self.assertRaises(gpu.CardLost):
                gpu.busy()
            self.assertEqual(gpu.own_used_mib(), 0)
        line = f"{gpu.GPU_UUID}, 41, 25.50, 0, 3, 47\nGPU-other, 90, 300, 100, 9000, 95\n"
        with mock.patch.object(gpu, "_smi", return_value=line):
            self.assertEqual(gpu.sample(), {"temp_c": 47.0, "power_w": 25.5, "util_pct": 0.0, "mem_mib": 3.0,
                                            "core_c": 41.0, "memory_c": 47.0})  # the hotter of core and memory counts


if __name__ == "__main__":
    unittest.main()
