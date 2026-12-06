"""The real daemon (server + worker processes + VAD) with fake engines."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import stat
import tempfile
import unittest

import numpy as np

from asrnode import protocol as P
from asrnode import server
from asrnode.client import AsrClient, AsrError

GPU_UUID = "GPU-test-0000"
RATE = 16000
_rng = np.random.default_rng(11)


def quiet(ms: int) -> np.ndarray:
    return 0.001 * _rng.standard_normal(ms * 16)


def speech(ms: int) -> np.ndarray:
    t = np.arange(ms * 16) / RATE
    return 0.3 * np.sin(2 * np.pi * 220 * t) * (1 + 0.4 * np.sin(2 * np.pi * 5 * t)) + 0.001 * _rng.standard_normal(ms * 16)


def pcm(*parts: np.ndarray) -> bytes:
    return (np.clip(np.concatenate(parts), -1, 1) * 32767).astype("<i2").tobytes()


TWO = pcm(quiet(500), speech(1500), quiet(900), speech(1200), quiet(900))


class ServerCase(unittest.IsolatedAsyncioTestCase):
    GPU: dict = {}
    CPU: dict | None = {}
    LIMITS: dict = {}
    GPU_SPEC: dict = {}
    EXTRA: dict = {}

    async def asyncSetUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory(prefix="asr-server-")
        self.socket = os.path.join(self.dir.name, "run", "asr.sock")
        token_file = os.path.join(self.dir.name, "token")
        scheduler_file = os.path.join(self.dir.name, "scheduler.token")
        self.token = P.write_token_file(token_file)
        self.scheduler_token = P.write_token_file(scheduler_file)
        tiers = {"gpu": {"engine": "fake", "device": "cpu", "dtype": "float16",
                         "options": {"label": "g", **self.GPU}, **self.GPU_SPEC}}
        if self.CPU is not None:
            tiers["cpu"] = {"engine": "fake", "device": "cpu", "dtype": "float32", "threads": 2,
                            "options": {"label": "c", "vocabulary_mode": "none", **self.CPU}}
        self.config = {"socket": self.socket, "token_file": token_file, "scheduler_token_file": scheduler_file,
                       "gpu_uuid": GPU_UUID, "tiers": tiers, "limits": self.LIMITS, **self.EXTRA}
        self.log = io.StringIO()
        self.stop = asyncio.Event()
        self.ready = asyncio.Event()
        self.server = asyncio.create_task(server.serve(self.config, self.ready, self.log, self.stop))
        await asyncio.wait_for(self.ready.wait(), 10)
        self.daemon = self.ready.daemon
        await self.until(lambda: self.daemon.available("gpu") and (self.CPU is None or self.daemon.available("cpu")))
        self.clients: list[AsrClient] = []

    async def asyncTearDown(self) -> None:
        for client in self.clients:
            await client.close()
        self.stop.set()
        await asyncio.wait_for(self.server, 15)
        self.dir.cleanup()

    async def until(self, condition, timeout: float = 8.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("condition not reached")
            await asyncio.sleep(0.02)

    async def client(self, role: str = "client") -> AsrClient:
        client = await AsrClient.connect(self.socket, self.token if role == "client" else self.scheduler_token, role=role)
        self.clients.append(client)
        return client

    async def feed(self, client: AsrClient, audio: bytes, speed: float = 20) -> None:
        for offset in range(0, len(audio), 640):
            await client.send_audio(audio[offset:offset + 640])
            await asyncio.sleep(0.02 / speed)

    async def drain(self, client: AsrClient, until: str = "end") -> list[dict]:
        seen = []
        while True:
            message = await client.recv(10)
            self.assertIsNotNone(message)
            seen.append(message)
            if message["type"] == until:
                return seen

    @staticmethod
    def of(messages: list[dict], kind: str) -> list[dict]:
        return [m for m in messages if m["type"] == kind]

    def events(self) -> list[dict]:
        return [json.loads(line) for line in self.log.getvalue().splitlines()]


class StreamTest(ServerCase):
    async def test_socket_modes_and_hello(self) -> None:
        self.assertEqual(stat.S_IMODE(os.stat(self.socket).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.socket)).st_mode), 0o700)
        with self.assertRaises(AsrError) as ctx:
            await AsrClient.connect(self.socket, "x" * 43)
        self.assertEqual(ctx.exception.code, "UNAUTHORIZED")
        with self.assertRaises(AsrError) as ctx:
            await AsrClient.connect(self.socket, self.token, role="scheduler")
        self.assertEqual(ctx.exception.code, "UNAUTHORIZED")
        with self.assertRaises(AsrError) as ctx:
            await AsrClient.connect(self.socket, self.token, protocol=[7])
        self.assertEqual(ctx.exception.code, "PROTOCOL_UNSUPPORTED")
        client = await self.client()
        welcome = client.welcome
        self.assertEqual(welcome["server"]["name"], "opencode-asr")
        self.assertEqual(sorted(welcome["capabilities"]), ["fallback", "lease", "oneshot", "partials", "stream", "vocabulary"])
        self.assertEqual([(t["tier"], t["state"], t["model"], t["vocabulary"]) for t in welcome["tiers"]],
                         [("gpu", "READY", "fake-g", "prompt"), ("cpu", "READY", "fake-c", "none")])
        for tier in welcome["tiers"]:
            record = await client.recv(2)
            self.assertEqual((record["type"], record["tier"]), ("identity", tier["tier"]))
            self.assertEqual(record["digest"], tier["identity"])
            self.assertEqual(record["digest"], P.identity_digest(record))
            self.assertEqual(record["timestamp_basis"], "vad_segment_bounds")
            self.assertEqual(record["decoding"]["segmentation"]["detector"], "energy")
            self.assertEqual(len(record["code_sha256"]), 64)
            self.assertEqual(record["lock_sha256"], "0" * 64)  # no lockfile configured: visible, not hidden
        self.assertEqual(welcome["tiers"][0]["identity"] != welcome["tiers"][1]["identity"], True)

    async def test_two_segments_with_partials_then_finals(self) -> None:
        client = await self.client()
        messages = await client.stream(TWO, speed=20, session="t-1", language="zh", vocabulary=["OpenCode", "MCP"])
        end = messages[-1]
        self.assertEqual((end["type"], end["reason"], end["segments"], end["audio_ms"], end["tiers_used"]),
                         ("end", "stopped", 2, 5000, ["gpu"]))
        finals = self.of(messages, "final")
        self.assertEqual([f["segment"] for f in finals], [0, 1])
        first, second = finals
        self.assertAlmostEqual(first["start_ms"], 500 - 192, delta=120)
        self.assertAlmostEqual(first["end_ms"], 2000 + 192, delta=120)
        self.assertAlmostEqual(second["start_ms"], 2900 - 192, delta=120)
        self.assertLessEqual(first["end_ms"], second["start_ms"])
        for final in finals:
            self.assertEqual((final["tier"], final["model"], final["fallback"], final["flags"]), ("gpu", "fake-g", False, []))
            self.assertEqual(final["identity"], client.welcome["tiers"][0]["identity"])
            self.assertEqual(final["language"], "zh")
        duration = first["end_ms"] - first["start_ms"]
        self.assertEqual(first["text"], f"g:{duration}ms+2v")
        self.assertTrue(second["text"].startswith(" g:"))  # Latin after Latin: the joint gets a space
        partials = self.of(messages, "partial")
        self.assertGreaterEqual(len(partials), 3)
        self.assertEqual({p["tier"] for p in partials}, {"cpu"})
        self.assertTrue(all(p["text"].startswith("c~") for p in partials))
        closed: set[int] = set()
        last_rev = 0
        for message in messages:
            if message["type"] == "final":
                closed.add(message["segment"])
            elif message["type"] == "partial":
                self.assertNotIn(message["segment"], closed)
                self.assertGreater(message["rev"], last_rev)
                last_rev = message["rev"]
        states = self.of(messages, "state")
        self.assertEqual((states[0]["phase"], states[0]["tier"], states[0]["degraded"]), ("LISTENING", "gpu", False))
        self.assertIn(True, [s["speech"] for s in states])
        self.assertEqual(states[-1]["phase"], "FINALIZING")

    async def test_stop_inside_speech_finalises_the_open_segment(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(quiet(400), speech(1500)), speed=20)
        finals = self.of(messages, "final")
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["end_ms"], 1900)
        self.assertEqual(messages[-1]["reason"], "stopped")

    async def test_silence_gives_no_segment(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(quiet(3000)), speed=30)
        self.assertEqual(self.of(messages, "final"), [])
        self.assertEqual((messages[-1]["reason"], messages[-1]["segments"]), ("stopped", 0))

    async def test_cancel(self) -> None:
        client = await self.client()
        await client.send({"type": "start", "session": "c-1"})
        await self.feed(client, pcm(quiet(400), speech(1200)))
        await client.send({"type": "cancel"})
        seen = await self.drain(client)
        self.assertEqual(seen[-1]["reason"], "cancelled")
        self.assertEqual(self.of(seen, "final"), [])
        self.assertEqual((await client.request({"type": "ping", "id": "p"}, "pong"))["id"], "p")
        self.assertEqual(len(self.daemon.sessions), 0)

    async def test_sessions_follow_each_other_and_limit(self) -> None:
        a, b, c = await self.client(), await self.client(), await self.client()
        first = await a.stream(TWO, speed=30)
        second = await a.stream(TWO, speed=30, partials=False)
        self.assertEqual((first[-1]["segments"], second[-1]["segments"]), (2, 2))
        self.assertEqual(self.of(second, "partial"), [])
        await a.request({"type": "start"}, "state")
        await b.request({"type": "start"}, "state")
        with self.assertRaises(AsrError) as ctx:
            await c.request({"type": "start"}, "state")
        self.assertEqual((ctx.exception.code, ctx.exception.retryable), ("SERVER_BUSY", True))

    async def test_log_has_no_audio_text_or_vocabulary(self) -> None:
        client = await self.client()
        await client.stream(TWO, speed=30, vocabulary=["SecretProjectName"], session="log-1")
        await client.transcribe(TWO, vocabulary=["AnotherSecret"])
        raw = self.log.getvalue()
        for forbidden in ("SecretProjectName", "AnotherSecret", "g:", "c~", self.token, self.scheduler_token,
                          hashlib.sha256(TWO).hexdigest()):
            self.assertNotIn(forbidden, raw)
        events = self.events()
        self.assertTrue({"segment", "oneshot", "session_end", "worker_loaded"} <= {e["event"] for e in events})
        for event in events:
            self.assertLessEqual(set(event), P.LOG_KEYS)


class EvictionTest(ServerCase):
    async def lease(self, scheduler: AsrClient, ttl_ms: int = 60_000, holder: str = "vision") -> dict:
        return await scheduler.request({"type": "lease_acquire", "gpu_uuid": GPU_UUID, "holder": holder, "ttl_ms": ttl_ms}, "lease")

    async def test_roles_and_gpu_uuid(self) -> None:
        client, scheduler = await self.client(), await self.client("scheduler")
        with self.assertRaises(AsrError) as ctx:
            await self.lease(client)
        self.assertEqual(ctx.exception.code, "FORBIDDEN")
        with self.assertRaises(AsrError) as ctx:
            await scheduler.request({"type": "lease_acquire", "gpu_uuid": "GPU-other", "holder": "v", "ttl_ms": 1000}, "lease")
        self.assertEqual(ctx.exception.code, "GPU_UUID_MISMATCH")
        self.assertTrue(self.daemon.available("gpu"))

    async def test_eviction_mid_session_then_return(self) -> None:
        client, scheduler = await self.client(), await self.client("scheduler")
        gpu_pid = self.daemon.workers["gpu"].proc.pid
        await client.send({"type": "start", "session": "e-1"})
        await self.feed(client, pcm(quiet(400), speech(1200), quiet(800), speech(600)))  # segment 0 done, 1 open
        lease = await self.lease(scheduler)
        self.assertEqual(lease["state"], "GRANTED")
        self.assertIn("release_ms", lease)
        with self.assertRaises(ProcessLookupError):
            os.kill(gpu_pid, 0)  # granted only after the worker process is gone
        status = await scheduler.request({"type": "status"}, "status")
        self.assertEqual((status["tiers"][0]["state"], status["lease"]["holder"]), ("UNLOADED", "vision"))
        await self.feed(client, pcm(speech(600), quiet(800), speech(1000), quiet(800)))  # 1 closes, 2 whole: both on CPU
        released = await scheduler.request({"type": "lease_release", "lease": lease["lease"]}, "lease")
        self.assertEqual(released["state"], "RELEASED")
        await self.until(lambda: self.daemon.available("gpu"))
        await self.feed(client, pcm(speech(1000), quiet(800)))  # segment 3 opens after the return
        await client.send({"type": "stop"})
        seen = await self.drain(client)
        finals = self.of(seen, "final")
        self.assertEqual([(f["segment"], f["tier"], f["fallback"], f["fallback_reason"]) for f in finals],
                         [(0, "gpu", False, None), (1, "cpu", True, "GPU_EVICTED"), (2, "cpu", True, "GPU_EVICTED"),
                          (3, "gpu", False, None)])
        self.assertEqual([f["model"] for f in finals], ["fake-g", "fake-c", "fake-c", "fake-g"])
        self.assertTrue(finals[1]["text"].strip().startswith("c:"))
        self.assertNotEqual(finals[0]["identity"], finals[1]["identity"])
        degraded = [s for s in self.of(seen, "state") if s["degraded"]]
        self.assertEqual((degraded[0]["tier"], degraded[0]["reason"]), ("cpu", "GPU_EVICTED"))
        self.assertEqual(self.of(seen, "state")[-2]["tier"], "gpu")
        identities = [(m["tier"], m.get("digest")) for m in self.of(seen, "identity")]
        self.assertIn(("gpu", None), identities)                       # gone
        self.assertIn(("gpu", finals[0]["identity"]), identities)      # and back with the same identity
        self.assertEqual((seen[-1]["reason"], sorted(seen[-1]["tiers_used"])), ("stopped", ["cpu", "gpu"]))
        self.assertEqual(self.of(seen, "error"), [])

    async def test_lease_expiry_reloads_and_second_holder_waits(self) -> None:
        scheduler = await self.client("scheduler")
        lease = await self.lease(scheduler, ttl_ms=400)
        with self.assertRaises(AsrError) as ctx:
            await self.lease(scheduler, holder="someone-else")
        self.assertEqual(ctx.exception.code, "LEASE_HELD")
        renewed = await scheduler.request({"type": "lease_renew", "lease": lease["lease"], "ttl_ms": 300}, "lease")
        self.assertEqual(renewed["state"], "GRANTED")
        await self.until(lambda: self.daemon.lease is None)
        await self.until(lambda: self.daemon.available("gpu"))
        with self.assertRaises(AsrError) as ctx:
            await scheduler.request({"type": "lease_release", "lease": lease["lease"]}, "lease")
        self.assertEqual(ctx.exception.code, "LEASE_UNKNOWN")

    async def test_one_shot_and_strict_start_under_a_lease(self) -> None:
        client, scheduler = await self.client(), await self.client("scheduler")
        await self.lease(scheduler)
        with self.assertRaises(AsrError) as ctx:
            await client.transcribe(TWO)
        self.assertEqual((ctx.exception.code, ctx.exception.retryable), ("ASR_ENGINE_UNAVAILABLE", True))
        self.assertGreater(ctx.exception.message["retry_after_ms"], 0)
        result = await client.transcribe(TWO, allow_fallback=True)
        self.assertEqual([(s["tier"], s["fallback"], s["fallback_reason"]) for s in result["segments"]],
                         [("cpu", True, "GPU_EVICTED")] * 2)
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "start", "tier": "gpu"}, "state")
        self.assertEqual(ctx.exception.code, "ASR_ENGINE_UNAVAILABLE")
        state = await client.request({"type": "start"}, "state")  # tier auto: runs degraded and says so
        self.assertEqual((state["tier"], state["degraded"], state["reason"]), ("cpu", True, "GPU_EVICTED"))


class SlowGpuTest(ServerCase):
    GPU = {"delay_ms": 400}

    async def test_eviction_during_a_one_shot_request(self) -> None:
        client, scheduler = await self.client(), await self.client("scheduler")
        pending = asyncio.ensure_future(client.transcribe(TWO))
        await asyncio.sleep(0.25)  # the first segment is being decoded
        lease = await scheduler.request({"type": "lease_acquire", "gpu_uuid": GPU_UUID, "holder": "vision", "ttl_ms": 60_000}, "lease")
        self.assertGreaterEqual(lease["release_ms"], 100)  # it waited for the decode in flight
        with self.assertRaises(AsrError) as ctx:
            await pending
        self.assertEqual((ctx.exception.code, ctx.exception.retryable), ("GPU_EVICTED", True))

    async def test_finals_stay_in_order_when_the_gpu_is_slower_than_the_cpu(self) -> None:
        client, scheduler = await self.client(), await self.client("scheduler")
        await client.send({"type": "start"})
        await self.feed(client, pcm(quiet(400), speech(1000), quiet(700), speech(500)), speed=40)
        await scheduler.request({"type": "lease_acquire", "gpu_uuid": GPU_UUID, "holder": "vision", "ttl_ms": 60_000}, "lease")
        await self.feed(client, pcm(speech(500), quiet(700)), speed=40)
        await client.send({"type": "stop"})
        seen = await self.drain(client)
        self.assertEqual([f["segment"] for f in self.of(seen, "final")], [0, 1])


class BacklogTest(ServerCase):
    GPU = {"delay_ms": 1500}
    LIMITS = {"max_backlog_ms": 2500}

    async def test_undecoded_audio_counts_and_overflows(self) -> None:
        client = await self.client()
        audio = pcm(*[part for _ in range(6) for part in (quiet(600), speech(1000))], quiet(600))
        messages = await client.stream(audio, speed=30)
        error = self.of(messages, "error")[0]
        self.assertEqual((error["code"], error["retryable"]), ("BACKPRESSURE_OVERFLOW", True))
        end = messages[-1]
        self.assertEqual((end["reason"], end["error"]), ("error", "BACKPRESSURE_OVERFLOW"))
        self.assertGreater(end["dropped_ms"], 0)
        self.assertTrue(any(s["backlog_ms"] > 1000 for s in self.of(messages, "state")))
        self.assertEqual([f["segment"] for f in self.of(messages, "final")], list(range(end["segments"])))


class LimitsTest(ServerCase):
    LIMITS = {"max_session_ms": 2990, "idle_audio_timeout_ms": 400, "max_segment_ms": 2000}

    async def test_maximum_session_length(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(quiet(300), speech(1000), quiet(700), speech(2500)), speed=30)
        end = messages[-1]
        self.assertEqual((end["reason"], end["audio_ms"]), ("max_length", 2990))
        self.assertGreaterEqual(end["dropped_ms"], 10)  # the frame that crossed the limit was split
        self.assertEqual(self.of(messages, "final")[-1]["end_ms"], 2990)

    async def test_idle_audio_timeout(self) -> None:
        client = await self.client()
        await client.send({"type": "start"})
        await self.feed(client, pcm(quiet(300), speech(900)))
        seen = await self.drain(client)
        self.assertEqual(seen[-1]["reason"], "idle_timeout")
        self.assertEqual(len(self.of(seen, "final")), 1)

    async def test_long_speech_is_cut_and_flagged(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(quiet(300), speech(2600)), speed=30)
        finals = self.of(messages, "final")
        self.assertEqual(len(finals), 2)
        self.assertEqual(finals[0]["flags"], ["FORCED_CUT"])
        self.assertEqual(finals[0]["end_ms"], finals[1]["start_ms"])
        self.assertLessEqual(finals[0]["end_ms"] - finals[0]["start_ms"], 2000)


class GpuFailsTest(ServerCase):
    GPU = {"fail_on": [1]}

    async def test_failed_gpu_decode_falls_back_and_says_so(self) -> None:
        client = await self.client()
        messages = await client.stream(TWO, speed=30)
        finals = self.of(messages, "final")
        self.assertEqual([(f["tier"], f["fallback"], f["fallback_reason"]) for f in finals],
                         [("cpu", True, "ENGINE_FAILED"), ("gpu", False, None)])
        self.assertEqual(self.of(messages, "error"), [])


class GpuOomTest(ServerCase):
    GPU = {"oom_always": True}

    async def test_out_of_memory_twice_then_cpu_without_a_retry_loop(self) -> None:
        client = await self.client()
        messages = await client.stream(TWO, speed=30)
        finals = self.of(messages, "final")
        self.assertEqual([(f["tier"], f["fallback_reason"]) for f in finals], [("cpu", "ENGINE_OOM"), ("cpu", "GPU_ERROR")])
        events = [e["event"] for e in self.events()]
        self.assertEqual(events.count("worker_oom"), 2)
        self.assertEqual(sum(1 for e in self.events() if e["event"] == "worker_loaded" and e["tier"] == "gpu"), 2)
        with self.assertRaises(AsrError) as ctx:
            await client.transcribe(TWO)
        self.assertEqual(ctx.exception.code, "ASR_ENGINE_UNAVAILABLE")


class NoCpuTest(ServerCase):
    """The installed form since 2026-11-12: one GPU tier, no fallback anywhere."""
    CPU = None
    GPU = {"fail_on": [1]}

    async def test_without_a_fallback_a_failed_segment_is_flagged(self) -> None:
        client = await self.client()
        self.assertNotIn("fallback", client.welcome["capabilities"])
        self.assertIn("stable_partials", client.welcome["capabilities"])
        self.assertEqual([t["tier"] for t in client.welcome["tiers"]], ["gpu"])
        messages = await client.stream(TWO, speed=30, partials=False)
        finals = self.of(messages, "final")
        self.assertEqual([f["flags"] for f in finals], [["FAILED"], []])
        self.assertEqual((finals[0]["text"], finals[0]["tier"]), ("", None))
        error = self.of(messages, "error")[0]
        self.assertEqual((error["code"], error["segment"], error["fatal"]), ("ENGINE_FAILED", 0, False))
        self.assertLess(messages.index(error), messages.index(finals[0]))
        self.assertEqual(self.of(messages, "partial"), [])
        self.assertEqual(messages[-1]["reason"], "stopped")

    async def test_a_cpu_session_is_refused(self) -> None:
        client = await self.client()
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "start", "tier": "cpu"}, "state")
        self.assertEqual(ctx.exception.code, "ASR_ENGINE_UNAVAILABLE")


class GpuOnlyTest(ServerCase):
    CPU = None
    GPU = {"load_ms": 400}

    async def lease(self, scheduler: AsrClient) -> dict:
        return await scheduler.request({"type": "lease_acquire", "gpu_uuid": GPU_UUID, "holder": "vision", "ttl_ms": 60_000}, "lease")

    async def test_partials_come_from_the_gpu_and_grow_a_stable_prefix(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(quiet(400), speech(2600), quiet(900)), speed=2)
        partials = self.of(messages, "partial")
        self.assertGreaterEqual(len(partials), 3)
        self.assertEqual({p["tier"] for p in partials}, {"gpu"})
        for p in partials:
            self.assertTrue(p["text"].startswith(p["stable"]))   # stable is always a prefix of the text
            self.assertTrue(p["text"].startswith("g:"))           # the GPU engine, decoding the open segment so far
        self.assertEqual(partials[0]["stable"], "")              # nothing is stable after a single decode
        self.assertEqual(partials[-1]["stable"], "g:")           # what did not change ("g", ":"); never the last unit
        lengths = [int(p["text"][2:].split("ms")[0]) for p in partials]
        self.assertEqual(lengths, sorted(lengths))               # each covers the open segment up to its audio_ms
        self.assertGreaterEqual(lengths[0], 900)
        for p in partials:                                       # one decode per 480 ms of new audio at most
            pass
        gaps = [b["audio_ms"] - a["audio_ms"] for a, b in zip(partials, partials[1:])]
        self.assertTrue(all(g >= 480 for g in gaps), gaps)
        finals = self.of(messages, "final")
        self.assertEqual([(f["tier"], f["fallback"]) for f in finals], [("gpu", False)])

    async def test_evicted_means_no_text_and_a_typed_state_then_back(self) -> None:
        client, scheduler = await self.client(), await self.client("scheduler")
        await client.send({"type": "start", "session": "g-1", "partials": False})
        await self.feed(client, pcm(quiet(400), speech(900), quiet(800)))          # segment 0 on the GPU
        lease = await self.lease(scheduler)
        await self.feed(client, pcm(speech(900), quiet(800)))                       # segment 1 while evicted
        await asyncio.sleep(0.3)
        await scheduler.request({"type": "lease_release", "lease": lease["lease"]}, "lease")
        await self.until(lambda: self.daemon.available("gpu"))
        await self.feed(client, pcm(speech(900), quiet(800)))                       # segment 2 after the return
        await client.send({"type": "stop"})
        seen = await self.drain(client)
        finals = self.of(seen, "final")
        self.assertEqual([(f["tier"], bool(f["text"]), f["flags"], f.get("reason")) for f in finals],
                         [("gpu", True, [], None), (None, False, ["FAILED"], "GPU_EVICTED"), ("gpu", True, [], None)])
        error = self.of(seen, "error")[0]
        self.assertEqual((error["code"], error["reason"], error["retryable"], error["segment"]),
                         ("ASR_ENGINE_UNAVAILABLE", "GPU_EVICTED", True, 1))
        evicted = [s for s in self.of(seen, "state") if s["reason"] == "GPU_EVICTED"]
        self.assertTrue(evicted)
        self.assertTrue(all(s["tier"] is None and s["degraded"] for s in evicted))
        self.assertEqual(seen[-1]["reason"], "stopped")
        self.assertEqual(seen[-1]["tiers_used"], ["gpu"])

    async def test_a_segment_closed_while_the_model_loads_waits_for_it(self) -> None:
        client, scheduler = await self.client(), await self.client("scheduler")
        lease = await self.lease(scheduler)
        state = await client.request({"type": "start", "partials": False}, "state")   # start is allowed: it says why
        self.assertEqual((state["tier"], state["reason"]), (None, "GPU_EVICTED"))
        await scheduler.request({"type": "lease_release", "lease": lease["lease"]}, "lease")  # loading takes 400 ms
        await self.feed(client, pcm(quiet(200), speech(500), quiet(600)), speed=40)
        self.assertFalse(self.daemon.available("gpu"))
        await client.send({"type": "stop"})
        seen = await self.drain(client)
        finals = self.of(seen, "final")
        self.assertEqual([(f["tier"], bool(f["text"]), f["flags"]) for f in finals], [("gpu", True, [])])
        self.assertIn("GPU_LOADING", [s["reason"] for s in self.of(seen, "state")])
        self.assertEqual(self.of(seen, "error"), [])

    async def test_one_shot_has_no_fallback_either(self) -> None:
        client, scheduler = await self.client(), await self.client("scheduler")
        await self.lease(scheduler)
        with self.assertRaises(AsrError) as ctx:
            await client.transcribe(TWO, allow_fallback=True)
        self.assertEqual(ctx.exception.code, "ASR_ENGINE_UNAVAILABLE")


class IdleUnloadTest(ServerCase):
    GPU_SPEC = {"idle_unload_s": 0.3}
    GPU = {"load_ms": 300}

    async def test_model_leaves_when_idle_and_returns_on_demand(self) -> None:
        await self.until(lambda: self.daemon.workers["gpu"].reason == "IDLE"
                         and self.daemon.workers["gpu"].state == "UNLOADED", timeout=6)   # RELEASING has the reason too
        self.assertEqual(self.daemon.workers["gpu"].state, "UNLOADED")
        client = await self.client()
        messages = await client.stream(pcm(quiet(300), speech(800), quiet(900), speech(1500), quiet(2500), speech(800), quiet(900)), speed=4)
        finals = self.of(messages, "final")
        self.assertEqual((finals[0]["tier"], finals[0]["fallback_reason"]), ("cpu", "GPU_LOADING"))
        self.assertEqual((finals[-1]["tier"], finals[-1]["fallback"]), ("gpu", False))


class GuardTest(ServerCase):
    """A hot or lost card: the model leaves, sessions go on on the CPU tier and say why."""

    async def asyncSetUp(self) -> None:
        self.probe = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False)
        self.set_card(45)
        type(self).EXTRA = {"guard": {"limit_c": 80, "resume_c": 60, "interval_s": 0.05, "command": ["cat", self.probe.name]}}
        await super().asyncSetUp()

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        if os.path.exists(self.probe.name):
            os.unlink(self.probe.name)

    def set_card(self, temp: float | None) -> None:
        if temp is None:
            os.unlink(self.probe.name)     # the probe command fails: the card does not answer
            return
        with open(self.probe.name + ".new", "w") as handle:
            handle.write(f"GPU-other, 99, 99, 300\n{GPU_UUID}, {temp}, {temp - 3}, 120.5\n")
        os.replace(self.probe.name + ".new", self.probe.name)

    async def test_hot_card_rests_and_returns(self) -> None:
        client = await self.client()
        status = await client.request({"type": "status"}, "status")
        self.assertEqual((status["guard"]["state"], status["guard"]["temp_c"], status["guard"]["limit_c"]), ("OK", 45.0, 80))
        gpu_pid = self.daemon.workers["gpu"].proc.pid
        await client.send({"type": "start", "session": "h-1"})
        await self.feed(client, pcm(quiet(400), speech(1200), quiet(800), speech(600)))   # segment 0 on the GPU, 1 open
        self.set_card(82)
        await self.until(lambda: self.daemon.workers["gpu"].state == "UNLOADED")
        with self.assertRaises(ProcessLookupError):
            os.kill(gpu_pid, 0)                       # the load is really off the card
        await self.feed(client, pcm(speech(600), quiet(800), speech(900), quiet(800)))
        self.set_card(70)                             # cooler, but not yet at the resume temperature
        await asyncio.sleep(0.4)
        self.assertEqual((self.daemon.guard.state, self.daemon.workers["gpu"].state), ("HOT", "UNLOADED"))
        with self.assertRaises(AsrError) as ctx:
            other = await self.client()
            await other.transcribe(TWO)               # strict one-shot: no silent fallback
        self.assertEqual((ctx.exception.code, ctx.exception.retryable), ("ASR_ENGINE_UNAVAILABLE", True))
        self.set_card(58)
        await self.until(lambda: self.daemon.available("gpu"))
        await self.feed(client, pcm(speech(900), quiet(800)))
        await client.send({"type": "stop"})
        seen = await self.drain(client)
        finals = self.of(seen, "final")
        self.assertEqual([(f["tier"], f["fallback_reason"]) for f in finals],
                         [("gpu", None), ("cpu", "GPU_HOT"), ("cpu", "GPU_HOT"), ("gpu", None)])
        degraded = [s for s in self.of(seen, "state") if s["degraded"]]
        self.assertEqual((degraded[0]["tier"], degraded[0]["reason"]), ("cpu", "GPU_HOT"))
        self.assertEqual(self.of(seen, "error"), [])
        status = await client.request({"type": "status"}, "status")
        self.assertEqual((status["guard"]["state"], status["guard"]["max_temp_c"]), ("OK", 82.0))
        events = [e for e in self.events() if e["event"] == "gpu_guard"]
        self.assertEqual([e["reason"] for e in events], ["GPU_HOT", "GPU_OK"])
        self.assertEqual(events[0]["temp_c"], 82.0)

    async def test_lost_card_ends_the_worker_and_nothing_is_reloaded_until_it_answers(self) -> None:
        client = await self.client()
        gpu_pid = self.daemon.workers["gpu"].proc.pid
        await client.send({"type": "start", "session": "l-1"})
        await self.feed(client, pcm(quiet(400), speech(1200), quiet(800), speech(600)))
        self.set_card(None)
        await self.until(lambda: self.daemon.guard.state == "LOST" and self.daemon.workers["gpu"].state == "UNLOADED")
        with self.assertRaises(ProcessLookupError):
            os.kill(gpu_pid, 0)
        loads_before = sum(1 for e in self.events() if e["event"] == "worker_loaded" and e["tier"] == "gpu")
        await self.feed(client, pcm(speech(600), quiet(800), speech(900), quiet(800)))
        await asyncio.sleep(0.5)
        self.assertEqual(sum(1 for e in self.events() if e["event"] == "worker_loaded" and e["tier"] == "gpu"), loads_before)
        tiers = self.daemon.tiers()
        self.assertEqual((tiers[0]["state"], tiers[0]["reason"]), ("UNLOADED", "GPU_LOST"))
        await client.send({"type": "stop"})
        seen = await self.drain(client)
        finals = self.of(seen, "final")
        self.assertEqual([(f["tier"], f["fallback_reason"]) for f in finals],
                         [("gpu", None), ("cpu", "GPU_LOST"), ("cpu", "GPU_LOST")])
        self.assertEqual(seen[-1]["reason"], "stopped")
        self.set_card(44)                              # the card answers again (three good probes)
        await self.until(lambda: self.daemon.available("gpu"))
        self.assertEqual([e["reason"] for e in self.events() if e["event"] == "gpu_guard"], ["GPU_LOST", "GPU_OK"])

    async def test_nothing_is_loaded_onto_a_card_that_is_hot_at_start(self) -> None:
        # a second daemon whose card is hot from the first probe on
        hot = self.probe.name + ".hot"
        with open(hot, "w") as handle:
            handle.write(f"{GPU_UUID}, 85, 80, 200\n")
        config = json.loads(json.dumps(self.config))
        config["socket"] = os.path.join(self.dir.name, "run2", "asr.sock")
        config["guard"]["command"] = ["cat", hot]
        stop, ready, log = asyncio.Event(), asyncio.Event(), io.StringIO()
        task = asyncio.create_task(server.serve(config, ready, log, stop))
        try:
            await asyncio.wait_for(ready.wait(), 10)
            daemon = ready.daemon
            await self.until(lambda: daemon.gpu_block == "GPU_HOT" and daemon.available("cpu"))
            await asyncio.sleep(0.4)
            self.assertEqual(daemon.workers["gpu"].state, "UNLOADED")
            self.assertNotIn('"worker_loaded","instance":"%s","tier":"gpu"' % daemon.instance, log.getvalue())
            client = await AsrClient.connect(config["socket"], self.token)
            self.clients.append(client)
            tier = client.welcome["tiers"][0]
            self.assertEqual((tier["state"], tier["reason"]), ("UNLOADED", "GPU_HOT"))
            state = await client.request({"type": "start"}, "state")
            self.assertEqual((state["tier"], state["degraded"], state["reason"]), ("cpu", True, "GPU_HOT"))
        finally:
            stop.set()
            await asyncio.wait_for(task, 15)
            os.unlink(hot)


class GatesTest(ServerCase):
    """What is not given to the model: segments with too little speech, and the vocabulary for short audio."""
    CPU = None
    GPU = {"fail_on": [2]}            # a second decode would fail: a gated segment must not be one
    EXTRA = {"gates": {"min_speech_ms": 400, "prompt_min_ms": 1500}}

    async def test_a_scrap_of_speech_gets_an_empty_final_and_no_decode(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(quiet(500), speech(200), quiet(900), speech(1500), quiet(900)), speed=20,
                                       session="g-1", partials=False, vocabulary=["OpenCode", "MCP"])
        finals = self.of(messages, "final")
        self.assertEqual([f["segment"] for f in finals], [0, 1])
        scrap, said = finals
        self.assertEqual((scrap["text"], scrap["tier"], scrap["model"], scrap["identity"], scrap["flags"], scrap["decode_ms"]),
                         ("", None, None, None, ["NO_SPEECH"], 0))
        self.assertNotIn("reason", scrap)                      # nothing failed: a client must not read an outage into it
        self.assertEqual((scrap["fallback"], scrap["fallback_reason"]), (False, None))
        self.assertEqual((said["tier"], said["flags"]), ("gpu", []))       # the engine's first and only call
        self.assertTrue(said["text"].startswith("g:"))
        self.assertEqual(self.of(messages, "error"), [])
        end = messages[-1]
        self.assertEqual((end["reason"], end["segments"], end["tiers_used"]), ("stopped", 2, ["gpu"]))
        logged = [e for e in self.events() if e["event"] == "segment" and e.get("session") == "g-1"]
        self.assertEqual([(e.get("reason"), e.get("flags"), e.get("tier")) for e in logged], [("SHORT_SPEECH", "NO_SPEECH", None), (None, None, "gpu")])
        self.assertLess(logged[0]["speech_ms"], 400)
        self.assertGreaterEqual(logged[0]["speech_ms"], 96)
        self.assertGreaterEqual(logged[1]["speech_ms"], 1400)
        for event in self.events():
            self.assertLessEqual(set(event), P.LOG_KEYS)



class PromptGateTest(ServerCase):
    CPU = None
    EXTRA = {"gates": {"min_speech_ms": 400, "prompt_min_ms": 1500}}

    async def test_short_audio_is_decoded_without_the_vocabulary(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(quiet(500), speech(600), quiet(900), speech(1800), quiet(900)), speed=20,
                                       partials=False, vocabulary=["OpenCode", "MCP"])
        short, long = self.of(messages, "final")
        self.assertLess(short["end_ms"] - short["start_ms"], 1500)
        self.assertRegex(short["text"], r"^g:\d+ms$")                       # no "+2v": the prompt was left out
        self.assertGreaterEqual(long["end_ms"] - long["start_ms"], 1500)
        self.assertRegex(long["text"], r"^ g:\d+ms\+2v$")
        # the same for a whole clip, with and without the detector
        whole = await client.transcribe(pcm(speech(1000)), segmentation="none", vocabulary=["OpenCode"])
        self.assertEqual(whole["segments"][0]["text"], "g:1000ms")
        whole = await client.transcribe(pcm(speech(1600)), segmentation="none", vocabulary=["OpenCode"])
        self.assertEqual(whole["segments"][0]["text"], "g:1600ms+1v")

    async def test_a_whole_clip_lists_the_scrap_as_no_speech(self) -> None:
        client = await self.client()
        result = await client.transcribe(pcm(quiet(500), speech(200), quiet(900), speech(1500), quiet(900)))
        self.assertEqual([(s["segment"], bool(s["text"]), s["tier"], s["flags"]) for s in result["segments"]],
                         [(0, False, None, ["NO_SPEECH"]), (1, True, "gpu", [])])
        self.assertEqual((result["status"], result["text"]), ("TRANSCRIBED", result["segments"][1]["text"]))
        only = await client.transcribe(pcm(quiet(500), speech(200), quiet(900)))
        self.assertEqual((only["status"], only["text"], [s["flags"] for s in only["segments"]]), ("NO_SPEECH", "", [["NO_SPEECH"]]))
        # a clip decoded whole was not measured by the detector: never gated
        whole = await client.transcribe(pcm(speech(200)), segmentation="none")
        self.assertEqual((whole["segments"][0]["tier"], whole["segments"][0]["text"]), ("gpu", "g:200ms"))

    async def test_the_gates_are_part_of_the_identity(self) -> None:
        client = await self.client()
        record = await client.recv(2)
        self.assertEqual((record["type"], record["decoding"]["gates"]), ("identity", {"min_speech_ms": 400, "prompt_min_ms": 1500}))


class DefaultGatesTest(ServerCase):
    CPU = None

    async def test_as_installed_a_short_word_is_decoded_and_a_click_is_not(self) -> None:
        self.assertEqual(self.daemon.gates, {"min_speech_ms": 160, "prompt_min_ms": 1500})
        client = await self.client()
        messages = await client.stream(pcm(quiet(500), speech(300), quiet(900), speech(100), quiet(900)), speed=20, partials=False)
        finals = self.of(messages, "final")
        self.assertEqual([(bool(f["text"]), f["tier"], f["flags"]) for f in finals], [(True, "gpu", []), (False, None, ["NO_SPEECH"])])

    async def test_unknown_gates_are_refused_and_zero_switches_one_off(self) -> None:
        with self.assertRaises(ValueError):
            server.Daemon({**self.config, "gates": {"min_speach_ms": 100}}, P.EventLog(io.StringIO()), "d-x")
        daemon = server.Daemon({**self.config, "gates": {"min_speech_ms": 0, "prompt_min_ms": 0}}, P.EventLog(io.StringIO()), "d-y")
        from asrnode.vad import Segment
        self.assertFalse(daemon.unheard(Segment(0, 0, 1600, False, 96)))
        self.assertEqual(daemon.prompted(320, ["a"]), ["a"])
        self.assertTrue(self.daemon.unheard(Segment(0, 0, 1600, False, 128)))
        self.assertFalse(self.daemon.unheard(Segment(0, 0, 1600, False, 160)))
        self.assertFalse(self.daemon.unheard(Segment(0, 0, 1600, True, 32)))                    # cut by force: speech goes on
        self.assertFalse(self.daemon.unheard(Segment(0, 0, 1600, False, 32, True)))             # the rest of a forced cut
        self.assertFalse(self.daemon.unheard(Segment(0, 0, 1600)))                              # not measured


class ForcedCutGateTest(ServerCase):
    CPU = None
    LIMITS = {"max_segment_ms": 2000}
    EXTRA = {"gates": {"min_speech_ms": 5000}}

    async def test_the_parts_of_a_forced_cut_are_never_gated(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(quiet(300), speech(2600), quiet(900), speech(1000), quiet(900)), speed=30, partials=False)
        finals = self.of(messages, "final")
        self.assertEqual([(bool(f["text"]), f["flags"]) for f in finals], [(True, ["FORCED_CUT"]), (True, []), (False, ["NO_SPEECH"])])


class TokenBudgetTest(ServerCase):
    CPU = None
    GPU = {"budget_on": [1]}

    async def test_a_cut_decode_is_done_again_and_then_whole(self) -> None:
        client = await self.client()
        messages = await client.stream(TWO, speed=30, partials=False, session="b-1")
        finals = self.of(messages, "final")
        self.assertEqual([f["flags"] for f in finals], [[], []])
        self.assertTrue(finals[0]["text"].endswith("/full"))
        self.assertFalse(finals[1]["text"].endswith("/full"))


class TokenBudgetStaysTest(ServerCase):
    CPU = None
    GPU = {"budget_always": True}

    async def test_a_decode_still_cut_is_delivered_with_its_flag_and_logged(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(quiet(300), speech(2600)), speed=30, partials=False, session="b-2")
        finals = self.of(messages, "final")
        self.assertEqual([f["flags"] for f in finals], [["TOKEN_BUDGET"]])
        self.assertEqual(finals[0]["text"], "g:cut")
        logged = [e for e in self.events() if e["event"] == "segment" and e.get("session") == "b-2"]
        self.assertEqual([e["flags"] for e in logged], ["TOKEN_BUDGET"])
        result = await client.transcribe(TWO)
        self.assertEqual([s["flags"] for s in result["segments"]], [["TOKEN_BUDGET"]] * 2)
        raw = self.log.getvalue()
        self.assertNotIn("g:cut", raw)


class TokenBudgetForcedTest(ServerCase):
    CPU = None
    GPU = {"budget_always": True}
    LIMITS = {"max_segment_ms": 2000}

    async def test_flags_are_one_word_in_the_log(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(quiet(300), speech(2600)), speed=30, partials=False, session="b-3")
        self.assertEqual(self.of(messages, "final")[0]["flags"], ["TOKEN_BUDGET", "FORCED_CUT"])
        logged = [e for e in self.events() if e["event"] == "segment" and e.get("session") == "b-3"]
        self.assertEqual(logged[0]["flags"], "TOKEN_BUDGET.FORCED_CUT")


class OneShotTest(ServerCase):
    async def test_whole_clip(self) -> None:
        client = await self.client()
        result = await client.transcribe(TWO, request="r-1", language="en")
        self.assertEqual((result["request"], result["status"], result["audio_ms"]), ("r-1", "TRANSCRIBED", 5000))
        self.assertEqual(result["pcm_sha256"], hashlib.sha256(TWO).hexdigest())
        self.assertEqual(len(result["segments"]), 2)
        self.assertEqual(result["text"], "".join(s["text"] for s in result["segments"]))
        self.assertEqual(result["timestamp_basis"], "vad_segment_bounds")
        segment = result["segments"][0]
        self.assertEqual((segment["tier"], segment["model"], segment["fallback"], segment["language"]), ("gpu", "fake-g", False, "en"))
        record = result["identities"][segment["identity"]]
        self.assertEqual(P.identity_digest(record), segment["identity"])
        self.assertEqual(result["runtime_sha256"],
                         hashlib.sha256((record["code_sha256"] + record["lock_sha256"]).encode()).hexdigest())
        whole = await client.transcribe(TWO, segmentation="none")
        self.assertEqual((len(whole["segments"]), whole["timestamp_basis"], whole["segments"][0]["end_ms"]), (1, "clip_bounds", 5000))
        silent = await client.transcribe(pcm(quiet(2000)))
        self.assertEqual((silent["status"], silent["segments"]), ("NO_SPEECH", []))
        cpu = await client.transcribe(TWO, tier="cpu")
        self.assertEqual([(s["tier"], s["fallback"]) for s in cpu["segments"]], [("cpu", False)] * 2)

    async def test_clip_errors_and_cancel(self) -> None:
        client = await self.client()
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "transcribe", "audio": {"bytes": 32 * 300_002}}, "result")
        self.assertEqual(ctx.exception.code, "CLIP_TOO_LONG")
        await client.send({"type": "transcribe", "request": "r-2", "audio": {"bytes": 6400}})
        await client.send_audio(TWO[:640])
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "status"}, "status")
        self.assertEqual((ctx.exception.code, ctx.exception.message["request"]), ("CLIP_INCOMPLETE", "r-2"))
        self.assertEqual(self.daemon.oneshot_waiting, 0)
        self.assertEqual((await client.transcribe(TWO))["status"], "TRANSCRIBED")


class ShutdownTest(ServerCase):
    async def test_stopping_the_daemon_finalises_open_sessions(self) -> None:
        client = await self.client()
        await client.send({"type": "start"})
        await self.feed(client, pcm(quiet(400), speech(1200)))
        self.stop.set()
        seen = await self.drain(client)
        self.assertEqual(seen[-1]["reason"], "shutdown")
        self.assertEqual(len(self.of(seen, "final")), 1)
        self.assertFalse(os.path.exists(self.socket) and self.server.done())


if __name__ == "__main__":
    unittest.main()
