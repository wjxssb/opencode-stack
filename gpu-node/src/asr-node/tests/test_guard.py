from __future__ import annotations

import unittest

from asrnode.guard import CardGuard, default_command, parse


class ParseTest(unittest.TestCase):
    def test_parse(self) -> None:
        text = "GPU-a, 41, 38, 25.53\nGPU-b, 77, 81, 180.2\n"
        self.assertEqual(parse(text, "GPU-b"), {"temp_c": 81.0, "core_c": 77.0, "memory_c": 81.0, "power_w": 180.2})
        self.assertEqual(parse(text, None), {"temp_c": 41.0, "core_c": 41.0, "memory_c": 38.0, "power_w": 25.53})
        self.assertIsNone(parse(text, "GPU-c"))
        self.assertIsNone(parse("GPU-a, [N/A], [N/A], [N/A]\n", "GPU-a"))
        self.assertEqual(parse("GPU-a, 50, N/A, N/A\n", "GPU-a"), {"temp_c": 50.0, "core_c": 50.0, "memory_c": None, "power_w": None})
        self.assertIsNone(parse("Unable to determine the device handle\n", "GPU-a"))
        self.assertIn("temperature.gpu", default_command()[1])


class StateTest(unittest.IsolatedAsyncioTestCase):
    async def test_transitions(self) -> None:
        readings: list = []
        seen: list[str] = []
        logged: list[tuple] = []
        guard = CardGuard("GPU-a", lambda event, **f: logged.append((event, f)), seen.append, limit_c=80, resume_c=60)
        guard.read = lambda: readings.pop(0)  # type: ignore[method-assign]

        async def feed(*values) -> None:
            readings.extend(values)
            await guard.step()

        t = lambda temp: {"temp_c": temp, "core_c": temp, "memory_c": None, "power_w": 100.0}
        await feed(t(50))
        self.assertEqual((guard.state, seen), ("OK", []))
        self.assertTrue(guard.ready.is_set())
        await feed(t(79.9))
        await feed(t(80))
        self.assertEqual((guard.state, seen), ("HOT", ["HOT"]))
        await feed(t(61))                      # hysteresis: still resting
        self.assertEqual(guard.state, "HOT")
        await feed(t(60))
        self.assertEqual((guard.state, seen), ("OK", ["HOT", "OK"]))
        await feed(None, t(55))                # one missed answer, then a good one: not a loss
        self.assertEqual(guard.state, "OK")
        await feed(None, None)
        self.assertEqual((guard.state, seen[-1]), ("LOST", "LOST"))
        await feed(t(40))
        await feed(t(40))
        self.assertEqual(guard.state, "LOST")  # two good answers are not enough
        await feed(t(40))
        self.assertEqual((guard.state, seen), ("OK", ["HOT", "OK", "LOST", "OK"]))
        await feed(None, None)
        await feed(t(85))
        await feed(t(85))
        await feed(t(85))
        self.assertEqual(guard.state, "HOT")   # back, but too hot to load
        self.assertEqual(guard.view()["max_temp_c"], 85)
        self.assertEqual([f["reason"] for e, f in logged if e == "gpu_guard"],
                         ["GPU_HOT", "GPU_OK", "GPU_LOST", "GPU_OK", "GPU_LOST", "GPU_HOT"])

    async def test_resume_must_be_below_limit(self) -> None:
        with self.assertRaises(ValueError):
            CardGuard("GPU-a", lambda *a, **k: None, lambda s: None, limit_c=70, resume_c=70)


class DefaultsTest(unittest.IsolatedAsyncioTestCase):
    """The installed values: HOT at 86 °C core or 84 °C memory, back at 80 / 78 °C,
    sampling every 10 s, every 2 s from 75 °C."""

    async def test_core_and_memory_limits_and_sampling(self) -> None:
        readings: list = []
        seen: list[str] = []
        guard = CardGuard("GPU-a", lambda *a, **k: None, seen.append)
        guard.read = lambda: readings.pop(0)  # type: ignore[method-assign]
        r = lambda core, memory: {"temp_c": max(core, memory), "core_c": core, "memory_c": memory, "power_w": 200.0}

        async def feed(*values) -> None:
            readings.extend(values)
            await guard.step()

        await feed(r(60, 58))
        self.assertTrue(guard.memory_watched)
        self.assertEqual((guard.state, guard.next_interval()), ("OK", 10.0))
        await feed(r(75, 70))
        self.assertEqual(guard.next_interval(), 2.0)            # fast sampling from 75 °C
        await feed(r(85, 83))
        self.assertEqual(guard.state, "OK")                     # 85 / 83: still under both limits
        await feed(r(82, 84))
        self.assertEqual(seen, ["HOT"])                         # memory at 84 °C is enough
        await feed(r(79, 79))
        self.assertEqual(guard.state, "HOT")                    # core cool, memory not yet at 78 °C
        self.assertEqual(guard.next_interval(), 2.0)            # stays fast while HOT
        await feed(r(80, 78))
        self.assertEqual(seen, ["HOT", "OK"])
        await feed(r(86, 70))
        self.assertEqual(seen, ["HOT", "OK", "HOT"])            # core at 86 °C
        view = guard.view()
        self.assertEqual((view["limit_c"], view["resume_c"], view["memory_limit_c"], view["memory_resume_c"]), (86.0, 80.0, 84.0, 78.0))
        self.assertEqual((view["max_core_c"], view["max_memory_c"]), (86, 84))

    async def test_no_memory_sensor_means_core_only(self) -> None:
        readings: list = []
        seen: list[str] = []
        guard = CardGuard("GPU-a", lambda *a, **k: None, seen.append)
        guard.read = lambda: readings.pop(0)  # type: ignore[method-assign]
        readings.append({"temp_c": 70.0, "core_c": 70.0, "memory_c": None, "power_w": None})
        await guard.step()
        self.assertFalse(guard.memory_watched)
        self.assertIsNone(guard.view()["memory_limit_c"])
        readings.append({"temp_c": 85.0, "core_c": 85.0, "memory_c": None, "power_w": None})
        await guard.step()
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
