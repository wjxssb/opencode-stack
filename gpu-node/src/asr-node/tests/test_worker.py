"""The worker state machine with the fake engine in a real child process."""
from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import time
import unittest

from asrnode import protocol as P
from asrnode.worker import PRIORITY_FINAL, PRIORITY_ONESHOT, PRIORITY_PARTIAL, Worker, WorkerError


def pcm(ms: int, value: int = 1000) -> bytes:
    return int(value).to_bytes(2, "little", signed=True) * (ms * 16)


class WorkerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.stream = io.StringIO()
        self.log = P.EventLog(self.stream)
        self.states: list[tuple[str, str | None]] = []
        self.workers: list[Worker] = []
        self.tmp = tempfile.TemporaryDirectory(prefix="asr-worker-")

    async def asyncTearDown(self) -> None:
        for worker in self.workers:
            await worker.close()
        self.tmp.cleanup()

    def worker(self, **spec) -> Worker:
        options = spec.pop("options", {})
        full = {"engine": "fake", "device": "cpu", "dtype": "float32", "options": {"label": "g", **options}, **spec}
        worker = Worker("gpu", full, self.log, lambda w: self.states.append((w.state, w.reason)))
        self.workers.append(worker)
        return worker

    def events(self) -> list[dict]:
        return [json.loads(line) for line in self.stream.getvalue().splitlines()]


class LifeCycleTest(WorkerCase):
    async def test_load_decode_release(self) -> None:
        worker = self.worker()
        self.assertEqual(worker.state, "UNLOADED")
        self.assertTrue(await worker.start())
        self.assertEqual(worker.state, "READY")
        self.assertEqual(worker.info["model"], "fake-g")
        self.assertEqual(worker.info["device"]["kind"], "cpu")
        reply = await worker.decode(pcm(1500), "zh", ["OpenCode"])
        self.assertEqual((reply["text"], reply["language"], reply["flags"]), ("g:1500ms+1v", "zh", []))
        pid = worker.proc.pid
        took = await worker.release("GPU_EVICTED")
        self.assertEqual((worker.state, worker.reason), ("UNLOADED", "GPU_EVICTED"))
        self.assertIsNone(worker.proc)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)  # the process is gone: its memory is back with the device
        self.assertLess(took, 3000)
        with self.assertRaises(WorkerError) as ctx:
            await worker.decode(pcm(100))
        self.assertEqual(ctx.exception.code, "GPU_EVICTED")
        self.assertTrue(await worker.start())
        self.assertEqual((await worker.decode(pcm(100)))["text"], "g:100ms")
        states = [s for s, _ in self.states]
        self.assertEqual(states, ["LOADING", "READY", "RELEASING", "UNLOADED", "LOADING", "READY"])  # BUSY is not announced

    async def test_silence_and_repetition_flags(self) -> None:
        worker = self.worker(options={"loop_on": [2]})
        await worker.start()
        reply = await worker.decode(pcm(500, 0))
        self.assertEqual((reply["text"], reply["flags"]), ("", ["NO_SPEECH"]))
        reply = await worker.decode(pcm(500))
        self.assertEqual(reply["flags"], ["SUPPRESSED_REPETITION"])
        self.assertEqual(reply["text"], "g:500ms 好的")

    async def test_a_decode_cut_at_its_token_budget_is_done_again_in_full(self) -> None:
        worker = self.worker(options={"budget_on": [1]})
        await worker.start()
        reply = await worker.decode(pcm(700), "zh", ["OpenCode"])
        self.assertEqual((reply["text"], reply["flags"], reply["budget_retry"]), ("g:700ms+1v/full", [], True))
        reply = await worker.decode(pcm(700))
        self.assertEqual((reply["text"], reply["flags"], reply["budget_retry"]), ("g:700ms", [], False))

    async def test_still_cut_with_the_whole_budget_is_flagged(self) -> None:
        worker = self.worker(options={"budget_always": True})
        await worker.start()
        reply = await worker.decode(pcm(700))
        self.assertEqual((reply["text"], reply["flags"], reply["budget_retry"]), ("g:cut", ["TOKEN_BUDGET"], True))

    async def test_release_waits_for_the_decode_in_flight(self) -> None:
        worker = self.worker(options={"delay_ms": 300})
        await worker.start()
        first = asyncio.ensure_future(worker.decode(pcm(200)))
        second = asyncio.ensure_future(worker.decode(pcm(300)))
        await asyncio.sleep(0.1)
        took = await worker.release("GPU_EVICTED", grace_ms=3000)
        self.assertEqual((await first)["text"], "g:200ms")
        with self.assertRaises(WorkerError) as ctx:
            await second
        self.assertEqual(ctx.exception.code, "GPU_EVICTED")
        self.assertGreaterEqual(took, 150)

    async def test_release_kills_after_the_grace_period(self) -> None:
        worker = self.worker(options={"hang_on": [1]})
        await worker.start()
        stuck = asyncio.ensure_future(worker.decode(pcm(200)))
        await asyncio.sleep(0.1)
        began = time.monotonic()
        await worker.release("GPU_EVICTED", grace_ms=200)
        self.assertLess(time.monotonic() - began, 3)
        self.assertEqual(worker.state, "UNLOADED")
        with self.assertRaises(WorkerError):
            await stuck

    async def test_priorities(self) -> None:
        worker = self.worker(options={"delay_ms": 60})
        await worker.start()
        order: list[str] = []

        async def job(name: str, priority: int) -> None:
            await worker.submit({"op": "decode"}, pcm(100), priority)
            order.append(name)

        tasks = [asyncio.ensure_future(job("first", PRIORITY_PARTIAL))]
        await asyncio.sleep(0.02)
        tasks += [asyncio.ensure_future(job(n, p)) for n, p in
                  (("partial", PRIORITY_PARTIAL), ("oneshot", PRIORITY_ONESHOT), ("final", PRIORITY_FINAL))]
        await asyncio.gather(*tasks)
        self.assertEqual(order, ["first", "final", "oneshot", "partial"])

    async def test_streaming_calls(self) -> None:
        worker = self.worker()
        await worker.start()
        await worker.stream("open", "s1")
        self.assertEqual((await worker.stream("feed", "s1", pcm(320)))["text"], "g~320ms")
        self.assertEqual((await worker.stream("feed", "s1", pcm(320)))["text"], "g~640ms")
        await worker.stream("close", "s1")
        with self.assertRaises(WorkerError):
            await worker.stream("feed", "s1", pcm(320))
        self.assertEqual(worker.state, "READY")

    async def test_idle_unload(self) -> None:
        worker = self.worker(idle_unload_s=0.2)
        await worker.start()
        await worker.decode(pcm(100))
        await asyncio.sleep(2.0)
        self.assertEqual((worker.state, worker.reason), ("UNLOADED", "IDLE"))
        self.assertTrue(await worker.start())


class FailureTest(WorkerCase):
    async def test_load_failure_is_an_error_state(self) -> None:
        worker = self.worker(options={"load_fail": True})
        self.assertFalse(await worker.start())
        self.assertEqual((worker.state, worker.reason), ("ERROR", "GPU_ERROR"))

    async def test_no_memory_at_load_leaves_it_unloaded_and_a_retry_works(self) -> None:
        marker = os.path.join(self.tmp.name, "load-once")
        worker = self.worker(options={"load_fail_once": marker})
        self.assertFalse(await worker.start())
        self.assertEqual((worker.state, worker.reason), ("UNLOADED", "GPU_UNAVAILABLE"))
        self.assertTrue(await worker.start())

    async def test_engine_exception_fails_the_job_only(self) -> None:
        worker = self.worker(options={"fail_on": [1]})
        await worker.start()
        with self.assertRaises(WorkerError) as ctx:
            await worker.decode(pcm(100))
        self.assertEqual(ctx.exception.code, "ENGINE_FAILED")
        self.assertEqual(worker.state, "READY")
        self.assertEqual((await worker.decode(pcm(100)))["text"], "g:100ms")

    async def test_out_of_memory_restarts_once_and_retries(self) -> None:
        marker = os.path.join(self.tmp.name, "oom-once")
        worker = self.worker(options={"oom_once": marker})
        await worker.start()
        first_pid = worker.proc.pid
        reply = await worker.decode(pcm(700))
        self.assertEqual(reply["text"], "g:700ms")
        self.assertNotEqual(worker.proc.pid, first_pid)
        self.assertEqual(worker.state, "READY")
        events = [e["event"] for e in self.events()]
        self.assertEqual(events.count("worker_oom"), 1)
        self.assertEqual(events.count("worker_loaded"), 2)

    async def test_out_of_memory_twice_is_an_error_without_a_loop(self) -> None:
        worker = self.worker(options={"oom_always": True})
        await worker.start()
        with self.assertRaises(WorkerError) as ctx:
            await worker.decode(pcm(700))
        self.assertEqual(ctx.exception.code, "ENGINE_OOM")
        self.assertEqual((worker.state, worker.reason), ("ERROR", "ENGINE_OOM"))
        events = [e["event"] for e in self.events()]
        self.assertEqual(events.count("worker_oom"), 2)       # the first try and the one retry
        self.assertEqual(events.count("worker_loaded"), 2)    # exactly one restart
        with self.assertRaises(WorkerError):
            await worker.decode(pcm(100))
        self.assertEqual(events.count("worker_loaded"), 2)

    async def test_crash_fails_the_job_and_reloads(self) -> None:
        worker = self.worker(options={"crash_on": [2]})
        await worker.start()
        self.assertEqual((await worker.decode(pcm(100)))["text"], "g:100ms")
        with self.assertRaises(WorkerError) as ctx:
            await worker.decode(pcm(100))
        self.assertEqual(ctx.exception.code, "ENGINE_FAILED")
        self.assertEqual(worker.state, "READY")
        self.assertEqual((await worker.decode(pcm(100)))["text"], "g:100ms")  # a new process
        exits = [e for e in self.events() if e["event"] == "worker_exit"]
        self.assertEqual(exits[0]["exit_code"], 71)

    async def test_hang_is_cut_by_the_timeout(self) -> None:
        worker = self.worker(options={"hang_on": [2]}, decode_timeout_s=0.3)
        await worker.start()
        await worker.decode(pcm(100))
        with self.assertRaises(WorkerError) as ctx:
            await worker.decode(pcm(100))
        self.assertEqual(ctx.exception.code, "ENGINE_FAILED")
        self.assertEqual(worker.state, "READY")
        self.assertEqual((await worker.decode(pcm(100)))["text"], "g:100ms")

    async def test_log_carries_no_text(self) -> None:
        worker = self.worker()
        await worker.start()
        await worker.decode(pcm(300), "zh", ["SecretTerm"])
        raw = self.stream.getvalue()
        self.assertNotIn("SecretTerm", raw)
        self.assertNotIn("300ms", raw)
        for event in self.events():
            self.assertLessEqual(set(event), P.LOG_KEYS)


if __name__ == "__main__":
    unittest.main()
