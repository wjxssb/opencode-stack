"""The fake daemon against PROTOCOL.md, through the reference client."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import stat
import tempfile
import unittest

from asrnode import fake
from asrnode import protocol as P
from asrnode.client import AsrClient, AsrError


def pcm(ms: int) -> bytes:
    return b"\x00\x00" * (ms * 16)


class FakeCase(unittest.IsolatedAsyncioTestCase):
    ARGS: list[str] = []

    async def asyncSetUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory(prefix="asr-fake-")
        self.socket = os.path.join(self.dir.name, "run", "asr.sock")
        self.token_file = os.path.join(self.dir.name, "token")
        self.scheduler_file = os.path.join(self.dir.name, "scheduler.token")
        opts = fake.parser().parse_args([
            "--socket", self.socket, "--token-file", self.token_file, "--new-token",
            "--scheduler-token-file", self.scheduler_file, "--decode-delay-ms", "20",
            "--release-ms", "10", "--reload-ms", "60", *self.ARGS,
        ])
        self.log = io.StringIO()
        self.stop = asyncio.Event()
        ready = asyncio.Event()
        self.server = asyncio.create_task(fake.serve(opts, ready, self.log, self.stop))
        await asyncio.wait_for(ready.wait(), 5)
        self.token = P.read_token_file(self.token_file)
        self.scheduler_token = P.read_token_file(self.scheduler_file)
        self.clients: list[AsrClient] = []

    async def asyncTearDown(self) -> None:
        for client in self.clients:
            await client.close()
        self.stop.set()
        await asyncio.wait_for(self.server, 5)
        self.dir.cleanup()

    async def client(self, role: str = "client") -> AsrClient:
        token = self.token if role == "client" else self.scheduler_token
        client = await AsrClient.connect(self.socket, token, role=role)
        self.clients.append(client)
        return client

    @staticmethod
    def of(messages: list[dict], kind: str) -> list[dict]:
        return [m for m in messages if m["type"] == kind]


class HelloTest(FakeCase):
    async def test_socket_and_token_modes(self) -> None:
        self.assertEqual(stat.S_IMODE(os.stat(self.socket).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.socket)).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.token_file).st_mode), 0o600)
        os.chmod(self.token_file, 0o644)
        with self.assertRaises(PermissionError):
            P.read_token_file(self.token_file)

    async def test_wrong_token_is_refused_and_closed(self) -> None:
        with self.assertRaises(AsrError) as ctx:
            await AsrClient.connect(self.socket, "x" * 43)
        self.assertEqual(ctx.exception.code, "UNAUTHORIZED")
        self.assertTrue(ctx.exception.fatal)
        self.assertFalse(ctx.exception.retryable)

    async def test_client_token_is_not_a_scheduler_token(self) -> None:
        with self.assertRaises(AsrError) as ctx:
            await AsrClient.connect(self.socket, self.token, role="scheduler")
        self.assertEqual(ctx.exception.code, "UNAUTHORIZED")

    async def test_first_frame_must_be_hello(self) -> None:
        reader, writer = await asyncio.open_unix_connection(self.socket)
        writer.write(P.encode_json({"type": "status"}))
        kind, payload = await P.read_frame(reader)
        self.assertEqual(json.loads(payload)["code"], "UNAUTHORIZED")
        self.assertIsNone(await P.read_frame(reader))
        writer.close()

    async def test_version_negotiation(self) -> None:
        with self.assertRaises(AsrError) as ctx:
            await AsrClient.connect(self.socket, self.token, protocol=[2, 3])
        self.assertEqual(ctx.exception.code, "PROTOCOL_UNSUPPORTED")
        self.assertEqual(ctx.exception.message["supported"], [1])
        client = await AsrClient.connect(self.socket, self.token, protocol=[1, 2])
        self.clients.append(client)
        self.assertEqual(client.welcome["protocol"], {"major": 1, "minor": P.PROTOCOL_MINOR})

    async def test_welcome_and_identity(self) -> None:
        client = await self.client()
        welcome = client.welcome
        self.assertEqual(welcome["limits"]["max_session_ms"], 300_000)
        self.assertIn("fallback", welcome["capabilities"])
        self.assertEqual([t["tier"] for t in welcome["tiers"]], ["gpu", "cpu"])
        for _ in welcome["tiers"]:
            record = await client.recv(2)
            self.assertEqual(record["type"], "identity")
            self.assertEqual(record["digest"], P.identity_digest(record))
            self.assertIn(record["timestamp_basis"], P.TIMESTAMP_BASES)
        self.assertEqual((await client.request({"type": "ping", "id": "a"}, "pong"))["id"], "a")
        status = await client.request({"type": "status"}, "status")
        self.assertIsNone(status["lease"])

    async def test_framing_errors(self) -> None:
        client = await self.client()
        client.writer.write(b"Z\x00\x00\x00\x01x")
        seen = []
        while (message := await client.recv(2)) is not None:
            seen.append(message)
        self.assertEqual(seen[-1]["code"], "BAD_FRAME")
        self.assertTrue(seen[-1]["fatal"])

        client = await self.client()
        client.writer.write(P.HEADER.pack(P.T_JSON, 1 << 20))
        seen = []
        while (message := await client.recv(2)) is not None:
            seen.append(message)
        self.assertEqual(seen[-1]["code"], "FRAME_TOO_LARGE")

    async def test_non_fatal_errors_keep_the_connection(self) -> None:
        client = await self.client()
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "frobnicate"}, "never")
        self.assertEqual(ctx.exception.code, "UNKNOWN_MESSAGE")
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "stop"}, "never")
        self.assertEqual(ctx.exception.code, "NO_SESSION")
        await client.send_audio(pcm(20))
        await client.send_audio(pcm(20))
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "ping"}, "never", timeout=2)
        self.assertEqual(ctx.exception.code, "NO_SESSION")
        self.assertIsNone((await client.recv(2))["id"])  # the pong of the ping above; the second frame was silent
        self.assertEqual((await client.request({"type": "ping", "id": "b"}, "pong"))["id"], "b")
        for bad, code in (({"language": "tlh"}, "UNSUPPORTED_LANGUAGE"),
                          ({"audio": {"sample_rate": 48000}}, "UNSUPPORTED_FORMAT"),
                          ({"vocabulary": ["x"] * 101}, "VOCABULARY_TOO_LARGE"),
                          ({"session": "has space"}, "BAD_MESSAGE")):
            with self.assertRaises(AsrError) as ctx:
                await client.request({"type": "start", **bad}, "state")
            self.assertEqual(ctx.exception.code, code)


class StreamTest(FakeCase):
    async def test_session_partials_and_finals(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(6000), speed=40, session="t-1", language="zh", vocabulary=["OpenCode"])
        self.assertEqual(messages[-1]["type"], "end")
        end = messages[-1]
        self.assertEqual((end["reason"], end["segments"], end["audio_ms"], end["dropped_ms"]), ("stopped", 3, 6000, 0))
        self.assertTrue(all(m.get("session", "t-1") == "t-1" for m in messages))
        states = self.of(messages, "state")
        self.assertEqual(states[0]["phase"], "LISTENING")
        self.assertEqual(states[-1]["phase"], "FINALIZING")
        finals = self.of(messages, "final")
        self.assertEqual([f["segment"] for f in finals], [0, 1, 2])
        self.assertEqual([(f["start_ms"], f["end_ms"]) for f in finals], [(0, 2400), (2400, 4800), (4800, 6000)])
        for final in finals:
            self.assertEqual((final["tier"], final["fallback"], final["timestamp_basis"]), ("gpu", False, "vad_segment_bounds"))
            self.assertEqual(len(final["identity"]), 64)
        text = "".join(f["text"] for f in finals)
        self.assertEqual(text, "".join(s["final"] for s in fake.DEFAULT_SCRIPT[:3]))
        # partials: whole hypothesis per open segment, rising rev, none after the final
        closed: set[int] = set()
        last_rev = 0
        for message in messages:
            if message["type"] == "final":
                closed.add(message["segment"])
            if message["type"] == "partial":
                self.assertNotIn(message["segment"], closed)
                self.assertGreater(message["rev"], last_rev)
                last_rev = message["rev"]
                self.assertEqual(message["tier"], "cpu")
                self.assertNotIn("level", message)
        self.assertGreaterEqual(len(self.of(messages, "partial")), 6)

    async def test_second_session_on_the_same_connection(self) -> None:
        client = await self.client()
        first = await client.stream(pcm(2600), speed=40)
        second = await client.stream(pcm(2600), speed=40, partials=False)
        self.assertEqual(first[-1]["reason"], "stopped")
        self.assertEqual(second[-1]["reason"], "stopped")
        self.assertEqual(self.of(second, "partial"), [])
        self.assertNotEqual(first[-1]["session"], second[-1]["session"])

    async def test_cancel_discards(self) -> None:
        client = await self.client()
        await client.send({"type": "start", "session": "c-1"})
        for _ in range(150):
            await client.send_audio(pcm(20))
        await client.send({"type": "cancel"})
        seen = []
        while True:
            message = await client.recv(5)
            seen.append(message)
            if message["type"] == "end":
                break
        self.assertEqual(seen[-1]["reason"], "cancelled")
        after_cancel = [m["type"] for m in seen[-1:]]
        self.assertEqual(after_cancel, ["end"])
        # nothing more arrives for the session
        self.assertEqual((await client.request({"type": "ping", "id": "z"}, "pong"))["id"], "z")

    async def test_odd_audio_frame_ends_the_session(self) -> None:
        client = await self.client()
        await client.send({"type": "start"})
        await client.send_audio(b"\x00" * 641)
        seen = []
        while True:
            message = await client.recv(5)
            seen.append(message)
            if message["type"] == "end":
                break
        self.assertEqual(self.of(seen, "error")[0]["code"], "BAD_AUDIO_FRAME")
        self.assertEqual((seen[-1]["reason"], seen[-1]["error"]), ("error", "BAD_AUDIO_FRAME"))

    async def test_two_sessions_then_busy(self) -> None:
        a, b, c = await self.client(), await self.client(), await self.client()
        await a.request({"type": "start"}, "state")
        await b.request({"type": "start"}, "state")
        with self.assertRaises(AsrError) as ctx:
            await c.request({"type": "start"}, "state")
        self.assertEqual(ctx.exception.code, "SERVER_BUSY")
        self.assertTrue(ctx.exception.retryable)
        with self.assertRaises(AsrError) as ctx:
            await a.request({"type": "start"}, "never")
        self.assertEqual(ctx.exception.code, "SESSION_ALREADY_OPEN")


def loud(ms: int) -> bytes:
    return (1000).to_bytes(2, "little", signed=True) * (ms * 16)


class SpeechStateTest(FakeCase):
    async def test_state_speech_follows_the_loudness_and_is_sent_when_it_changes(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(600) + loud(1000) + pcm(1000) + loud(400) + pcm(600), speed=40)
        listening = [s for s in self.of(messages, "state") if s["phase"] == "LISTENING"]
        self.assertEqual([s["speech"] for s in listening], [False, True, False, True, False])
        self.assertAlmostEqual(listening[1]["audio_ms"], 600, delta=40)
        self.assertAlmostEqual(listening[2]["audio_ms"], 1600 + 300, delta=40)     # held 300 ms after the last loud sample
        quiet = await client.stream(pcm(3000), speed=40)
        self.assertEqual({s["speech"] for s in self.of(quiet, "state")}, {False})


class SpeechNeverTest(FakeCase):
    ARGS = ["--speech", "never"]

    async def test_a_daemon_that_hears_no_speech_in_a_loud_sound(self) -> None:
        client = await self.client()
        messages = await client.stream(loud(3000), speed=40)
        self.assertEqual({s["speech"] for s in self.of(messages, "state")}, {False})
        self.assertEqual(len(self.of(messages, "final")), 2)        # the script goes on as ever


class SpeechAlwaysTest(FakeCase):
    ARGS = ["--speech", "always"]

    async def test_the_old_answer_is_still_there(self) -> None:
        client = await self.client()
        await client.send({"type": "start"})
        await client.send_audio(pcm(400))
        await asyncio.sleep(1.3)                                   # the periodic state, with audio in the segment
        await client.send({"type": "stop"})
        seen = []
        while True:
            message = await client.recv(5)
            seen.append(message)
            if message["type"] == "end":
                break
        self.assertIn(True, [s["speech"] for s in self.of(seen, "state")])


class LimitsTest(FakeCase):
    ARGS = ["--max-session-ms", "3000", "--idle-audio-timeout-ms", "300"]

    async def test_maximum_session_length(self) -> None:
        client = await self.client()
        self.assertEqual(client.welcome["limits"]["max_session_ms"], 3000)
        messages = await client.stream(pcm(5000), speed=40)
        end = messages[-1]
        self.assertEqual(end["reason"], "max_length")
        self.assertEqual(end["audio_ms"], 3000)
        self.assertGreater(end["dropped_ms"], 0)
        self.assertEqual([f["end_ms"] for f in self.of(messages, "final")], [2400, 3000])

    async def test_idle_audio_timeout(self) -> None:
        client = await self.client()
        await client.send({"type": "start"})
        await client.send_audio(pcm(1000))
        seen = []
        while True:
            message = await client.recv(5)
            seen.append(message)
            if message["type"] == "end":
                break
        self.assertEqual(seen[-1]["reason"], "idle_timeout")
        self.assertEqual(len(self.of(seen, "final")), 1)


class BackpressureTest(FakeCase):
    ARGS = ["--consume-rate", "1", "--max-backlog-ms", "500"]

    async def test_overflow_ends_the_session_and_says_what_was_dropped(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(4000))
        errors = self.of(messages, "error")
        self.assertEqual(errors[0]["code"], "BACKPRESSURE_OVERFLOW")
        self.assertTrue(errors[0]["retryable"])
        end = messages[-1]
        self.assertEqual((end["reason"], end["error"]), ("error", "BACKPRESSURE_OVERFLOW"))
        self.assertLess(end["audio_ms"], 4000)
        self.assertTrue(any(s["backlog_ms"] > 0 for s in self.of(messages, "state")))

    async def test_real_time_pace_does_not_overflow(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(1200), realtime=True)
        self.assertEqual(messages[-1]["reason"], "stopped")


class EvictionTest(FakeCase):
    async def test_lease_needs_the_scheduler_role_and_the_right_gpu(self) -> None:
        client = await self.client()
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "lease_acquire", "gpu_uuid": fake.FAKE_GPU_UUID, "holder": "v", "ttl_ms": 1000}, "lease")
        self.assertEqual(ctx.exception.code, "FORBIDDEN")
        scheduler = await self.client("scheduler")
        with self.assertRaises(AsrError) as ctx:
            await scheduler.request({"type": "lease_acquire", "gpu_uuid": "GPU-other", "holder": "v", "ttl_ms": 1000}, "lease")
        self.assertEqual(ctx.exception.code, "GPU_UUID_MISMATCH")
        with self.assertRaises(AsrError) as ctx:
            await scheduler.request({"type": "lease_acquire", "gpu_uuid": fake.FAKE_GPU_UUID, "holder": "v", "ttl_ms": 3_600_001}, "lease")
        self.assertEqual(ctx.exception.code, "LEASE_TOO_LONG")

    async def test_eviction_mid_session_finishes_on_the_cpu_tier_and_says_so(self) -> None:
        client, scheduler = await self.client(), await self.client("scheduler")
        await client.send({"type": "start", "session": "e-1"})
        seen: list[dict] = []

        async def feed(ms: int) -> None:
            for _ in range(ms // 20):
                await client.send_audio(pcm(20))
            await asyncio.sleep(0.08)

        await feed(3000)  # segment 0 closed on the GPU, segment 1 open
        lease = await scheduler.request({"type": "lease_acquire", "gpu_uuid": fake.FAKE_GPU_UUID,
                                         "holder": "vision", "ttl_ms": 60_000}, "lease")
        self.assertEqual(lease["state"], "GRANTED")
        status = await scheduler.request({"type": "status"}, "status")
        self.assertEqual(status["tiers"][0]["state"], "UNLOADED")
        self.assertEqual(status["lease"]["holder"], "vision")
        await feed(4000)  # segment 1 closes at 4800; segment 2 (4800-7200) opens while evicted
        released = await scheduler.request({"type": "lease_release", "lease": lease["lease"]}, "lease")
        self.assertEqual(released["state"], "RELEASED")
        await asyncio.sleep(0.2)  # reload
        await feed(5200)  # segment 2 closes on the CPU tier; segments 3 and 4 open after the return
        await client.send({"type": "stop"})
        while True:
            message = await client.recv(5)
            seen.append(message)
            if message["type"] == "end":
                break
        finals = self.of(seen, "final")
        self.assertEqual([f["tier"] for f in finals[:5]], ["gpu", "cpu", "cpu", "gpu", "gpu"])
        self.assertEqual([f["fallback"] for f in finals[:5]], [False, True, True, False, False])
        self.assertEqual([f["fallback_reason"] for f in finals[1:3]], ["GPU_EVICTED", "GPU_EVICTED"])
        self.assertEqual(finals[1]["model"], "fake-small")
        self.assertNotEqual(finals[0]["identity"], finals[1]["identity"])
        degraded = [s for s in self.of(seen, "state") if s["degraded"]]
        self.assertEqual((degraded[0]["tier"], degraded[0]["reason"]), ("cpu", "GPU_EVICTED"))
        back = [s for s in self.of(seen, "state") if not s["degraded"] and s["audio_ms"] > 7000]
        self.assertEqual(back[0]["tier"], "gpu")
        self.assertEqual(seen[-1]["reason"], "stopped")
        self.assertEqual(sorted(seen[-1]["tiers_used"]), ["cpu", "gpu"])

    async def test_lease_expires_by_itself_and_second_holder_waits(self) -> None:
        scheduler = await self.client("scheduler")
        lease = await scheduler.request({"type": "lease_acquire", "gpu_uuid": fake.FAKE_GPU_UUID,
                                         "holder": "vision", "ttl_ms": 150}, "lease")
        with self.assertRaises(AsrError) as ctx:
            await scheduler.request({"type": "lease_acquire", "gpu_uuid": fake.FAKE_GPU_UUID,
                                     "holder": "other", "ttl_ms": 150}, "lease")
        self.assertEqual(ctx.exception.code, "LEASE_HELD")
        await asyncio.sleep(0.4)
        status = await scheduler.request({"type": "status"}, "status")
        self.assertIsNone(status["lease"])
        self.assertEqual(status["tiers"][0]["state"], "READY")
        with self.assertRaises(AsrError) as ctx:
            await scheduler.request({"type": "lease_renew", "lease": lease["lease"], "ttl_ms": 100}, "lease")
        self.assertEqual(ctx.exception.code, "LEASE_UNKNOWN")

    async def test_one_shot_under_a_lease(self) -> None:
        client, scheduler = await self.client(), await self.client("scheduler")
        await scheduler.request({"type": "lease_acquire", "gpu_uuid": fake.FAKE_GPU_UUID, "holder": "vision", "ttl_ms": 60_000}, "lease")
        with self.assertRaises(AsrError) as ctx:
            await client.transcribe(pcm(3000))
        self.assertEqual(ctx.exception.code, "ASR_ENGINE_UNAVAILABLE")
        self.assertTrue(ctx.exception.retryable)
        self.assertIn("retry_after_ms", ctx.exception.message)
        result = await client.transcribe(pcm(3000), allow_fallback=True)
        self.assertEqual({s["tier"] for s in result["segments"]}, {"cpu"})
        self.assertTrue(all(s["fallback"] and s["fallback_reason"] == "GPU_EVICTED" for s in result["segments"]))
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "start", "tier": "gpu"}, "state")
        self.assertEqual(ctx.exception.code, "ASR_ENGINE_UNAVAILABLE")


class AutoEvictTest(FakeCase):
    ARGS = ["--evict-at-ms", "3000", "--evict-for-ms", "2000", "--gpu-only"]

    async def test_gpu_only_eviction_gives_no_text_and_a_reason(self) -> None:
        client = await self.client()
        self.assertNotIn("fallback", client.welcome["capabilities"])
        self.assertIn("stable_partials", client.welcome["capabilities"])
        self.assertEqual([t["tier"] for t in client.welcome["tiers"]], ["gpu"])
        messages = await client.stream(pcm(9700), speed=40)
        finals = self.of(messages, "final")
        self.assertEqual([(f["tier"], bool(f["text"]), f["flags"], f.get("reason")) for f in finals],
                         [("gpu", True, [], None), (None, False, ["FAILED"], "GPU_EVICTED"),
                          (None, False, ["FAILED"], "GPU_EVICTED"), ("gpu", True, [], None)])
        errors = self.of(messages, "error")
        self.assertEqual([(e["code"], e["reason"], e["retryable"]) for e in errors], [("ASR_ENGINE_UNAVAILABLE", "GPU_EVICTED", True)] * 2)
        partials = self.of(messages, "partial")
        self.assertEqual({p["tier"] for p in partials}, {"gpu"})
        self.assertTrue(all(p["text"].startswith(p["stable"]) for p in partials))
        self.assertTrue(any(p["stable"] for p in partials))
        self.assertFalse(any(3000 <= p["audio_ms"] < 5000 for p in partials))   # none while the GPU is away
        degraded = [s for s in self.of(messages, "state") if s["degraded"]]
        self.assertEqual((degraded[0]["tier"], degraded[0]["reason"]), (None, "GPU_EVICTED"))
        self.assertEqual(messages[-1]["reason"], "stopped")


class FailSegmentTest(FakeCase):
    ARGS = ["--fail-segment", "1"]

    async def test_failed_segment_is_flagged_and_the_session_continues(self) -> None:
        client = await self.client()
        messages = await client.stream(pcm(7500), speed=40)
        finals = self.of(messages, "final")
        self.assertEqual([f["flags"] for f in finals], [[], ["FAILED"], [], []])
        self.assertEqual(finals[1]["text"], "")
        error = self.of(messages, "error")[0]
        self.assertEqual((error["code"], error["fatal"], error["segment"]), ("ENGINE_FAILED", False, 1))
        self.assertLess(messages.index(error), messages.index(finals[1]))
        self.assertEqual(messages[-1]["reason"], "stopped")


class OneShotTest(FakeCase):
    async def test_whole_clip(self) -> None:
        client = await self.client()
        audio = os.urandom(32 * 5000)
        result = await client.transcribe(audio, request="r-1", language="auto")
        self.assertEqual((result["request"], result["status"], result["audio_ms"]), ("r-1", "TRANSCRIBED", 5000))
        self.assertEqual(result["pcm_sha256"], hashlib.sha256(audio).hexdigest())
        self.assertEqual([(s["start_ms"], s["end_ms"]) for s in result["segments"]], [(0, 2400), (2400, 4800), (4800, 5000)])
        self.assertEqual(result["text"], "".join(s["text"] for s in result["segments"]))
        self.assertEqual(result["timestamp_basis"], "vad_segment_bounds")
        digest = result["segments"][0]["identity"]
        self.assertEqual(P.identity_digest(result["identities"][digest]), digest)
        self.assertEqual(len(result["runtime_sha256"]), 64)
        whole = await client.transcribe(audio, segmentation="none")
        self.assertEqual((len(whole["segments"]), whole["timestamp_basis"]), (1, "clip_bounds"))
        empty = await client.transcribe(b"")
        self.assertEqual((empty["status"], empty["segments"]), ("NO_SPEECH", []))

    async def test_clip_errors(self) -> None:
        client = await self.client()
        too_long = {"type": "transcribe", "audio": {"bytes": 32 * 300_001 + 1}}
        with self.assertRaises(AsrError) as ctx:
            await client.request(too_long, "result")
        self.assertEqual(ctx.exception.code, "BAD_MESSAGE")
        too_long["audio"]["bytes"] = 32 * 300_002
        with self.assertRaises(AsrError) as ctx:
            await client.request(too_long, "result")
        self.assertEqual(ctx.exception.code, "CLIP_TOO_LONG")
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "transcribe", "segmentation": "none", "audio": {"bytes": 32 * 30_002}}, "result")
        self.assertEqual(ctx.exception.code, "CLIP_TOO_LONG")
        await client.send({"type": "transcribe", "request": "r-2", "audio": {"bytes": 6400}})
        await client.send_audio(pcm(100))
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "status"}, "status")
        self.assertEqual((ctx.exception.code, ctx.exception.message["request"]), ("CLIP_INCOMPLETE", "r-2"))
        await client.send({"type": "transcribe", "request": "r-3", "audio": {"bytes": 6400}})
        with self.assertRaises(AsrError) as ctx:
            await client.request({"type": "cancel"}, "never")
        self.assertEqual(ctx.exception.code, "CANCELLED")


class LogTest(FakeCase):
    async def test_log_has_ids_and_durations_only(self) -> None:
        client = await self.client()
        await client.stream(pcm(5000), speed=40, vocabulary=["SecretProjectName"], session="log-1")
        await client.transcribe(os.urandom(64000))
        with self.assertRaises(AsrError):
            await client.request({"type": "start", "language": "private words here"}, "state")
        lines = [json.loads(line) for line in self.log.getvalue().splitlines()]
        self.assertTrue(any(line["event"] == "segment" for line in lines))
        self.assertTrue(any(line["event"] == "oneshot" for line in lines))
        for line in lines:
            self.assertLessEqual(set(line), P.LOG_KEYS)
            for value in line.values():
                self.assertTrue(isinstance(value, (int, float)) or P.ID_RE.match(value), value)
        raw = self.log.getvalue()
        for secret in ("SecretProjectName", "private words", self.token, "Debian", "checkpoint", "模型", "pcm_sha256"):
            self.assertNotIn(secret, raw)

    async def test_logger_refuses_text(self) -> None:
        log = P.EventLog(io.StringIO())
        with self.assertRaises(KeyError):
            log("x", text="hello")
        with self.assertRaises(ValueError):
            log("x", reason="a sentence with spaces")
        with self.assertRaises(ValueError):
            log("x", model="把模型")


if __name__ == "__main__":
    unittest.main()
