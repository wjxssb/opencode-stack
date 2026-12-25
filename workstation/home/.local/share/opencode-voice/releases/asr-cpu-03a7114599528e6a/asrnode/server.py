"""The ASR daemon: PROTOCOL.md over a Unix socket, in front of two workers.

    python -m asrnode.server --config /path/to/config.json

One process owns the socket, the sessions, the voice-activity segmentation and
the lease; each model lives in its own worker process (asrnode.worker). The
GPU tier gives the finals; the CPU tier gives live partials and stands in when
the GPU model is loading, evicted or broken, and every final says which tier
and model produced it.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import hashlib
import json
import os
import secrets
import signal
import sys
import time
from typing import Any

from . import __version__, engines, identity
from . import protocol as P
from .guard import CardGuard
from .vad import SAMPLE_RATE, Segment, Segmenter, VadConfig, make_detector
from .worker import PRIORITY_FINAL, PRIORITY_ONESHOT, PRIORITY_PARTIAL, Worker, WorkerError

PARTIAL_STEP_MS = 480          # live partials from the CPU tier: one feed per this much audio
GPU_PARTIAL = {"first_ms": 900, "step_ms": 480}   # partials from the GPU model: see Session.maybe_gpu_partial
GPU_WAIT_MS = 15000            # without a fallback tier, a closed segment waits this long for a loading GPU model
# What is not given to a model as it is (config "gates"; 0 switches a gate off):
#   min_speech_ms   a segment in which the detector heard speech for less than this gets an empty NO_SPEECH final and
#                   no decode: a click, a cough, a scrap of a word. Measured 2026-12-03 with Silero as deployed on the
#                   235 one-word utterances of ASCEND test that are at most 1.3 s long: 160 ms drops 5 of them (2.1 %:
#                   嗯, 对, 哦 heard for 96 to 128 ms), 192 ms 10, 224 ms 16, 256 ms 30 (12.8 %); no two-word
#                   utterance is heard for less than 288 ms. None of the bake-off's 50 clips without speech opens a
#                   segment at all, so the gate is for what those clips do not hold.
#   prompt_min_ms   audio shorter than this is decoded without the vocabulary prompt: with little to hear, a model
#                   writes the prompt's own words. A segment carries about 0.6 s of padding around its speech, so
#                   1500 ms means under about 0.9 s of speech. Not measured on this model: the bake-off's prompt leak
#                   (28 of 50 clips without speech) is on clips of 3 s and longer, and its vocabulary runs hold four
#                   utterances under 1.5 s.
GATES = {"min_speech_ms": 160, "prompt_min_ms": 1500}
_UNIT = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]|[A-Za-z0-9']+|[^\s]")
KNOWN_FLAGS = set(P.FLAGS)
GPU_RETRY_S = (5, 10, 20, 40, 60)
UNAVAILABLE = {"GPU_EVICTED", "GPU_LOADING", "GPU_ERROR", "GPU_UNAVAILABLE", "GPU_HOT", "GPU_LOST", "IDLE",
               "SHUTTING_DOWN", "ENGINE_OOM"}


def _debug_traceback() -> None:
    """Tracebacks can quote text in flight, so they are printed only on request."""
    if os.environ.get("ASRNODE_DEBUG_STDERR"):
        import traceback

        traceback.print_exc()


def samples_ms(samples: int) -> int:
    return samples * 1000 // SAMPLE_RATE


class Daemon:
    def __init__(self, config: dict[str, Any], log: P.EventLog, instance: str):
        self.config = config
        self.log = log
        self.instance = instance
        self.started = time.monotonic()
        self.limits = dict(P.LIMITS)
        self.limits.update(config.get("limits", {}))
        self.token = P.read_token_file(config["token_file"])
        self.scheduler_token = P.read_token_file(config["scheduler_token_file"]) if config.get("scheduler_token_file") else None
        if self.scheduler_token and self.scheduler_token == self.token:
            raise ValueError("the scheduler token must differ from the client token")
        self.gpu_uuid = config.get("gpu_uuid")
        vad = dict(config.get("vad", {}))
        self.vad_model = vad.pop("model", None)
        self.vad_config = VadConfig(max_segment_ms=self.limits["max_segment_ms"], **vad)
        self.vad_settings = {**make_detector(self.vad_model).settings(), **self.vad_config.settings()}
        self.code_sha = identity.code_sha256()
        self.lock_sha = identity.lock_sha256(config.get("lock_file"))
        self.runtime_sha = identity.runtime_sha256(self.code_sha, self.lock_sha)
        self.workers: dict[str, Worker] = {}
        for tier in P.TIERS:
            spec = config.get("tiers", {}).get(tier)
            if spec:
                self.workers[tier] = Worker(tier, dict(spec), log, self._worker_changed)
        self.manifests: dict[str, str] = {}
        cpu_engine = config.get("tiers", {}).get("cpu", {}).get("engine")
        self._cpu_streams = bool(cpu_engine) and engines.is_streaming(cpu_engine)
        # Without a CPU tier there is no fallback: when the GPU model is not READY sessions
        # say why (state.reason) and produce no text; a segment closed while the model is
        # loading waits for it (gpu_wait_ms).
        self.fallback = "cpu" in self.workers and "gpu" in self.workers and config.get("fallback", True)
        self.gpu_wait_ms = int(config.get("gpu_wait_ms", GPU_WAIT_MS))
        gates = dict(config.get("gates") or {})
        unknown = set(gates) - set(GATES)
        if unknown:
            raise ValueError(f"unknown gates: {sorted(unknown)}")
        self.gates = {key: max(0, int(gates.get(key, default))) for key, default in GATES.items()}
        partials = dict(config.get("partials") or {})
        source = partials.get("source") or ("cpu" if self._cpu_streams else "gpu")
        if source == "gpu" and "gpu" not in self.workers:
            source = "none"
        if source == "cpu" and not self._cpu_streams:
            source = "none"
        self.partial_source = source
        self.gpu_partial = {k: int(partials.get(k, v)) for k, v in GPU_PARTIAL.items()}
        self.identities: dict[str, dict[str, Any]] = {}
        self.lease: dict[str, Any] | None = None
        self._lease_timer: asyncio.TimerHandle | None = None
        self.sessions: set["Session"] = set()
        self.connections: set["Connection"] = set()
        self.oneshot_lock = asyncio.Lock()
        self.oneshot_waiting = 0
        self._gpu_retry_at = 0.0
        self._gpu_failures = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self.closing = False
        # health and temperature of the card (see guard.py); on by default for a CUDA tier
        self.guard: CardGuard | None = None
        self.gpu_block: str | None = None   # GPU_HOT or GPU_LOST while the guard forbids loading
        gpu_spec = config.get("tiers", {}).get("gpu")
        guard_cfg = config.get("guard")
        if gpu_spec and (guard_cfg is not None or str(gpu_spec.get("device", "")).startswith("cuda")):
            guard_cfg = dict(guard_cfg or {})
            if guard_cfg.pop("enabled", True):
                known = ("limit_c", "resume_c", "interval_s", "command", "memory_limit_c", "memory_resume_c",
                         "fast_interval_s", "fast_above_c")
                self.guard = CardGuard(self.gpu_uuid, log, self._guard_changed,
                                       **{k: guard_cfg[k] for k in known if k in guard_cfg})

    def spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -- start-up ------------------------------------------------------
    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        for tier, worker in self.workers.items():
            model_dir = worker.spec.get("model_dir")
            if model_dir:
                # every byte of the model is hashed once per daemon start
                self.manifests[tier] = (await loop.run_in_executor(None, identity.model_manifest, model_dir))[1]
            else:
                self.manifests[tier] = identity.MISSING
        # the socket opens right after this; the models load behind it and the
        # tier states say LOADING until they are in
        if "cpu" in self.workers:
            self.spawn(self._keep_cpu())
        if self.guard:
            self.spawn(self.guard.run())
        if "gpu" in self.workers:
            self.spawn(self._keep_gpu())

    def _guard_changed(self, state: str) -> None:
        worker = self.workers.get("gpu")
        if state == "OK":
            self.gpu_block = None
            self._gpu_retry_at = 0.0
            self._gpu_failures = 0
            return
        self.gpu_block = "GPU_HOT" if state == "HOT" else "GPU_LOST"
        if worker:
            # a hot card: let the decode in flight finish, then take the load off;
            # a lost card: end the worker at once, there is nothing to wait for
            self.spawn(worker.release(self.gpu_block, P.RELEASE_GRACE_MS if state == "HOT" else 0))

    async def _keep_cpu(self) -> None:
        worker = self.workers["cpu"]
        failures = 0
        while not self.closing:
            if worker.state in ("UNLOADED", "ERROR"):
                if await worker.start():
                    failures = 0
                else:
                    failures += 1
                    await asyncio.sleep(GPU_RETRY_S[min(failures - 1, len(GPU_RETRY_S) - 1)])
            await asyncio.sleep(0.5)

    async def _keep_gpu(self) -> None:
        """Load the GPU model whenever nothing forbids it; retry with a growing
        delay when it cannot be loaded (memory taken by someone else)."""
        worker = self.workers["gpu"]
        if self.guard:
            await self.guard.ready.wait()   # never load onto a card that is hot or does not answer
        while not self.closing:
            wanted = (self.lease is None and self.gpu_block is None and worker.state in ("UNLOADED", "ERROR")
                      and worker.reason != "IDLE")
            if self.gpu_block and worker.state in ("UNLOADED", "ERROR") and worker.reason != self.gpu_block:
                worker.reason = self.gpu_block   # say why it stays unloaded
                self._worker_changed(worker)
            if wanted and time.monotonic() >= self._gpu_retry_at:
                if await worker.start() and self._device_ok(worker):
                    self._gpu_failures = 0
                else:
                    delay = GPU_RETRY_S[min(self._gpu_failures, len(GPU_RETRY_S) - 1)]
                    self._gpu_failures += 1
                    self._gpu_retry_at = time.monotonic() + delay
            await asyncio.sleep(0.5)

    def _device_ok(self, worker: Worker) -> bool:
        uuid = (worker.info.get("device") or {}).get("uuid")
        if self.gpu_uuid and uuid and uuid != self.gpu_uuid:
            self.log("wrong_device", tier=worker.tier, gpu_uuid=uuid)
            self.spawn(worker.release("GPU_ERROR", 0))
            return False
        return True

    def kick_gpu(self) -> None:
        """Load on demand after an idle unload."""
        worker = self.workers.get("gpu")
        if worker and self.lease is None and self.gpu_block is None and worker.state == "UNLOADED" and worker.reason == "IDLE":
            worker.reason = "GPU_LOADING"
            self._gpu_retry_at = 0.0

    # -- tiers -----------------------------------------------------------
    def _worker_changed(self, worker: Worker) -> None:
        tier = worker.tier
        before = (self.identities.get(tier) or {}).get("digest")
        if worker.available() and worker.info:
            if tier not in self.identities or not self.identities[tier].get("_live"):
                info = worker.info
                decoding = {"engine": info.get("decoding", {}), "segmentation": self.vad_settings,
                            "postprocess": {"cut_repetition": {"min_repeats": 5, "max_period": 12}},
                            "gates": dict(self.gates)}
                record = identity.build(tier, info["engine"], info["model"], info.get("model_revision", "unknown"),
                                        self.manifests.get(tier, identity.MISSING), self.code_sha, self.lock_sha,
                                        info["dtype"], info["device"], decoding, "vad_segment_bounds")
                record["_live"] = True
                self.identities[tier] = record
        elif tier in self.identities:
            self.identities[tier]["_live"] = False
        after = self.identity_digest(tier)
        if after != before or not worker.available():
            for conn in list(self.connections):
                conn.send_identity(tier)
        for session in list(self.sessions):
            session.tier_changed()

    def identity_digest(self, tier: str) -> str | None:
        record = self.identities.get(tier)
        return record["digest"] if record and record.get("_live") else None

    def identity_record(self, tier: str) -> dict[str, Any]:
        return {k: v for k, v in self.identities[tier].items() if not k.startswith("_")}

    def tiers(self) -> list[dict[str, Any]]:
        out = []
        for tier, worker in self.workers.items():
            out.append({"tier": tier, "state": worker.state, "reason": worker.reason,
                        "model": worker.info.get("model") or worker.spec.get("options", {}).get("model_name"),
                        "identity": self.identity_digest(tier),
                        "vocabulary": worker.info.get("vocabulary", "none")})
        return out

    def available(self, tier: str) -> bool:
        worker = self.workers.get(tier)
        return bool(worker and worker.available())

    def gpu_reason(self) -> str:
        worker = self.workers.get("gpu")
        if worker is None:
            return "GPU_UNAVAILABLE"
        if self.gpu_coming() and worker.state != "LOADING":
            return "GPU_LOADING"   # not loaded, but nothing stops the keeper from loading it now
        reason = worker.reason or "GPU_UNAVAILABLE"
        return {"IDLE": "GPU_LOADING", "ENGINE_OOM": "GPU_ERROR"}.get(reason, reason if reason.startswith("GPU_") else "GPU_ERROR")

    def gpu_coming(self) -> bool:
        """The GPU model is loading, or is about to be: no lease, no guard block, no error."""
        worker = self.workers.get("gpu")
        if worker is None or self.closing:
            return False
        if worker.state == "LOADING":
            return True
        return (worker.state == "UNLOADED" and self.lease is None and self.gpu_block is None
                and worker.reason in (None, "GPU_LOADING", "GPU_EVICTED", "IDLE"))

    def retry_after_ms(self) -> int:
        if self.lease:
            return max(1000, int((self.lease["expires"] - time.monotonic()) * 1000))
        worker = self.workers.get("gpu")
        return max(2000, worker.load_ms) if worker and worker.load_ms else 5000

    def capabilities(self) -> list[str]:
        # what this daemon is configured to do, not what happens to be loaded right now
        out = ["stream", "vocabulary", "oneshot"]
        if self.partial_source != "none":
            out.append("partials")
        if self.partial_source == "gpu":
            out.append("stable_partials")
        if self.fallback:
            out.append("fallback")
        if self.scheduler_token and "gpu" in self.workers:
            out.append("lease")
        return out

    # -- lease (PROTOCOL 8) ----------------------------------------------
    def lease_view(self) -> dict[str, Any] | None:
        if not self.lease:
            return None
        return {"holder": self.lease["holder"], "gpu_uuid": self.lease["gpu_uuid"],
                "expires_in_ms": max(0, int((self.lease["expires"] - time.monotonic()) * 1000))}

    async def lease_acquire(self, req: dict[str, Any]) -> dict[str, Any]:
        worker = self.workers.get("gpu")
        if worker is None or req["gpu_uuid"] != self.gpu_uuid:
            raise P.ProtocolError("GPU_UUID_MISMATCH", "the model is not on that GPU")
        if self.lease and self.lease["holder"] != req["holder"]:
            raise P.ProtocolError("LEASE_HELD", "another holder has the lease",
                                  retry_after_ms=self.lease_view()["expires_in_ms"])
        lease_id = self.lease["lease"] if self.lease else "L-" + secrets.token_hex(3)
        # the lease exists before the release starts, so the keeper does not reload meanwhile
        self.lease = {"lease": lease_id, "holder": req["holder"], "gpu_uuid": req["gpu_uuid"],
                      "expires": time.monotonic() + req["ttl_ms"] / 1000}
        release_ms = await worker.release("GPU_EVICTED", P.RELEASE_GRACE_MS)
        if self.lease is None or self.lease["lease"] != lease_id:
            raise P.ProtocolError("LEASE_UNKNOWN", "the lease ended while the model was leaving")
        self.lease["expires"] = time.monotonic() + req["ttl_ms"] / 1000
        self._arm_lease_timer()
        self.log("lease_granted", lease=lease_id, holder=req["holder"], gpu_uuid=req["gpu_uuid"], release_ms=release_ms)
        return {"type": "lease", "lease": lease_id, "state": "GRANTED", "gpu_uuid": req["gpu_uuid"],
                "holder": req["holder"], "expires_in_ms": req["ttl_ms"], "release_ms": release_ms}

    def _arm_lease_timer(self) -> None:
        if self._lease_timer:
            self._lease_timer.cancel()
        delay = max(0.0, self.lease["expires"] - time.monotonic())
        self._lease_timer = asyncio.get_running_loop().call_later(delay, self._lease_over, "lease_expired")

    def lease_renew(self, lease_id: Any, ttl_ms: int) -> dict[str, Any]:
        if not self.lease or self.lease["lease"] != lease_id:
            raise P.ProtocolError("LEASE_UNKNOWN", "no such lease")
        self.lease["expires"] = time.monotonic() + ttl_ms / 1000
        self._arm_lease_timer()
        return {"type": "lease", "lease": lease_id, "state": "GRANTED", "gpu_uuid": self.lease["gpu_uuid"],
                "holder": self.lease["holder"], "expires_in_ms": ttl_ms}

    def lease_release(self, lease_id: Any) -> dict[str, Any]:
        if not self.lease or self.lease["lease"] != lease_id:
            raise P.ProtocolError("LEASE_UNKNOWN", "no such lease")
        view = {"type": "lease", "lease": lease_id, "state": "RELEASED", "gpu_uuid": self.lease["gpu_uuid"],
                "holder": self.lease["holder"]}
        self._lease_over("lease_released")
        return view

    def _lease_over(self, event: str) -> None:
        if not self.lease:
            return
        self.log(event, lease=self.lease["lease"], holder=self.lease["holder"])
        self.lease = None
        if self._lease_timer:
            self._lease_timer.cancel()
            self._lease_timer = None
        self._gpu_retry_at = 0.0   # the keeper loads the model again
        self._gpu_failures = 0

    # -- gates ----------------------------------------------------------
    def unheard(self, segment: Segment) -> bool:
        """Whether the detector heard too little speech in the segment for it to be decoded at all. Never the two
        halves of a forced cut (one stretch of speech), never a clip the detector did not measure."""
        return (segment.speech_ms is not None and not segment.forced and not segment.continues
                and segment.speech_ms < self.gates["min_speech_ms"])

    def prompted(self, pcm_bytes: int, vocabulary: list[str]) -> list[str]:
        """The vocabulary to decode this much audio with: none for audio shorter than the prompt gate."""
        if vocabulary and pcm_bytes < self.gates["prompt_min_ms"] * P.BYTES_PER_MS:
            return []
        return vocabulary

    # -- decoding with fallback (PROTOCOL 5.7) ----------------------------
    async def decode(self, pcm: bytes, language: str, vocabulary: list[str], wanted: str, forced_reason: str | None,
                     allow_fallback: bool, priority: int) -> dict[str, Any]:
        """Decode one segment. Returns the worker reply plus `tier`,
        `fallback_reason`; raises WorkerError when no permitted tier could."""
        vocabulary = self.prompted(len(pcm), vocabulary)
        reason = forced_reason
        if wanted == "gpu" and reason is None:
            if self.available("gpu"):
                try:
                    reply = await self.workers["gpu"].decode(pcm, language, vocabulary, priority)
                    return dict(reply, tier="gpu", fallback_reason=None)
                except WorkerError as exc:
                    reason = exc.code if exc.code in ("ENGINE_FAILED", "ENGINE_OOM") else self.gpu_reason()
                    if exc.code in ("GPU_EVICTED", "GPU_HOT", "GPU_LOST"):
                        reason = exc.code
                    elif self.guard and exc.code == "ENGINE_FAILED":
                        self.guard.poke()   # was it the card? the guard looks now, not at its next tick
            else:
                reason = self.gpu_reason()
        if wanted == "gpu" and (not allow_fallback or not self.fallback):
            raise WorkerError(reason or "GPU_UNAVAILABLE")
        if not self.available("cpu"):
            raise WorkerError("ASR_ENGINE_UNAVAILABLE" if reason in UNAVAILABLE or reason is None else reason)
        try:
            reply = await self.workers["cpu"].decode(pcm, language, vocabulary, priority)
        except WorkerError as exc:
            raise WorkerError("ENGINE_FAILED" if exc.code not in ("ENGINE_OOM",) else exc.code) from None
        return dict(reply, tier="cpu", fallback_reason=reason if wanted == "gpu" else None)

    async def close(self) -> None:
        self.closing = True
        for session in list(self.sessions):
            session.shutdown()
        if self.sessions:
            await asyncio.wait([s.task for s in self.sessions], timeout=5)
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for worker in self.workers.values():
            await worker.close()


class Session:
    """One streaming session: audio in, segments out, finals in order."""

    def __init__(self, conn: "Connection", params: dict[str, Any]):
        self.conn = conn
        self.daemon = conn.daemon
        self.id = params["session"]
        self.params = params
        self.limits = self.daemon.limits
        self.wanted = "cpu" if params["tier"] == "cpu" else "gpu"
        self.segmenter = Segmenter(make_detector(self.daemon.vad_model), self.daemon.vad_config)
        self.pcm = bytearray()
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.received = 0
        self.consumed = 0
        self.dropped = 0
        self.undecoded_ms = 0
        self.accepting = True
        self.phase = "LISTENING"
        self.ended = False
        self.last_audio = time.monotonic()
        self.last_state: tuple[Any, ...] | None = None
        # the open segment
        self.open: tuple[int, int] | None = None
        self.open_fallback: str | None = None
        self.stream_id: str | None = None
        self.fed_upto = 0
        self.partial_busy = False
        self.rev = 0
        self.gpu_partial_upto = 0        # samples covered by the last GPU partial decode
        self.last_hyp: list[tuple[str, int, int]] | None = None   # units of the previous partial hypothesis
        self.stable_units = 0
        # finals
        self.pending: list[asyncio.Task[dict[str, Any]]] = []
        self.delivered = 0
        self.previous_text = ""
        self.tiers_used: list[str] = []
        self.fatal: str | None = None
        self.wake = asyncio.Event()
        self.deliverer = self.daemon.spawn(self.deliver())
        self.task = self.daemon.spawn(self.run())

    # -- tier ----------------------------------------------------------
    def tier(self) -> tuple[str | None, bool, str | None]:
        daemon = self.daemon
        if self.wanted == "cpu":
            return ("cpu" if daemon.available("cpu") else None, False, None)
        if daemon.available("gpu"):
            return ("gpu", False, None)
        return ("cpu" if daemon.fallback and daemon.available("cpu") else None, True, daemon.gpu_reason())

    def tier_changed(self) -> None:
        if self.ended:
            return
        tier, degraded, reason = self.tier()
        if degraded and self.daemon.fallback and self.open is not None and self.open_fallback is None:
            self.open_fallback = reason
        self.send_state()

    def backlog_ms(self) -> int:
        return (self.received - self.consumed) // P.BYTES_PER_MS + self.undecoded_ms

    def send_state(self, periodic: bool = False) -> None:
        tier, degraded, reason = self.tier()
        worker = self.daemon.workers.get(tier or self.wanted)
        # READY and BUSY alternate with every request: not a change worth a message
        shown = "READY" if worker and worker.available() else (worker.state if worker else "UNLOADED")
        key = (self.phase, tier, degraded, reason, shown, self.segmenter.speech)
        if not periodic and key == self.last_state:
            return
        self.last_state = key
        self.conn.out.send({
            "type": "state", "session": self.id, "phase": self.phase, "tier": tier,
            "worker": shown, "degraded": degraded, "reason": reason,
            "speech": self.segmenter.speech, "audio_ms": self.consumed // P.BYTES_PER_MS,
            "remaining_ms": max(0, self.limits["max_session_ms"] - self.received // P.BYTES_PER_MS),
            "backlog_ms": self.backlog_ms(),
        }, key=("state:" + self.id) if periodic else None)

    # -- inbound (called by the connection's reader) -----------------------
    def on_audio(self, payload: bytes) -> None:
        self.last_audio = time.monotonic()
        if not self.accepting:
            self.dropped += len(payload)
            return
        if len(payload) % 2:
            self.accepting = False
            self.queue.put_nowait(("fail", "BAD_AUDIO_FRAME", "odd-length audio frame"))
            return
        room = self.limits["max_session_ms"] * P.BYTES_PER_MS - self.received
        take = min(len(payload), room)
        if take:
            self.received += take
            self.pcm += payload[:take]
            self.queue.put_nowait(("audio", take))
        if take < len(payload) or room == take:
            self.dropped += len(payload) - take
            self.accepting = False
            self.queue.put_nowait(("finish", "max_length"))
        elif self.backlog_ms() > self.limits["max_backlog_ms"]:
            self.accepting = False
            self.queue.put_nowait(("fail", "BACKPRESSURE_OVERFLOW", "backlog above max_backlog_ms"))

    def stop(self) -> None:
        if self.accepting:
            self.accepting = False
            self.queue.put_nowait(("finish", "stopped"))

    def shutdown(self) -> None:
        if self.accepting:
            self.accepting = False
            self.queue.put_nowait(("finish", "shutdown"))

    async def cancel(self) -> None:
        if self.ended:
            return
        for task in (self.task, self.deliverer, *self.pending):
            task.cancel()
        await asyncio.gather(self.task, self.deliverer, *self.pending, return_exceptions=True)
        self.close_stream()
        self.finish("cancelled", None)

    # -- processing ------------------------------------------------------
    async def run(self) -> None:
        self.send_state()
        self.daemon.kick_gpu()
        idle = self.limits["idle_audio_timeout_ms"] / 1000
        try:
            while True:
                try:
                    item = await asyncio.wait_for(self.queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    if self.accepting and time.monotonic() - self.last_audio > idle:
                        self.accepting = False
                        await self.finalize("idle_timeout")
                        return
                    self.send_state(periodic=True)
                    continue
                if item[0] == "audio":
                    chunk = bytes(self.pcm[self.consumed:self.consumed + item[1]])
                    self.consumed += item[1]
                    self.handle(self.segmenter.feed(chunk))
                    if self.fatal:
                        await self.abort(self.fatal)
                        return
                    self.maybe_partial()
                elif item[0] == "finish":
                    await self.finalize(item[1])
                    return
                else:
                    self.conn.out.send(P.error_message(item[1], item[2], session=self.id))
                    if item[1] == "BACKPRESSURE_OVERFLOW":
                        await self.finalize("error", item[1])
                    else:
                        await self.abort(item[1], announce=False)
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.daemon.log("error", session=self.id, code="INTERNAL", reason=type(exc).__name__)
            _debug_traceback()
            await self.abort("INTERNAL")

    def handle(self, events: list[tuple[Any, ...]]) -> None:
        for event in events:
            if event[0] == "speech":
                self.send_state()
            elif event[0] == "open":
                if not self.open_segment(event[1], event[2]):
                    return
            elif event[0] == "close":
                self.close_segment(event[1])

    def open_segment(self, index: int, start: int) -> bool:
        tier, degraded, reason = self.tier()
        if tier is None and self.daemon.fallback:
            self.fatal = "ASR_ENGINE_UNAVAILABLE"
            return False
        self.open = (index, start)
        # with a fallback tier, a segment that saw the GPU away is decoded by the CPU tier;
        # without one it waits for the GPU (decode_segment), so nothing is forced
        self.open_fallback = reason if degraded and self.daemon.fallback else None
        self.fed_upto = start
        self.gpu_partial_upto = start
        self.last_hyp = None
        self.stable_units = 0
        self.stream_id = None
        cpu = self.daemon.workers.get("cpu")
        if (self.params["partials"] and self.daemon.partial_source == "cpu" and cpu and cpu.available()
                and cpu.info.get("streaming")):
            self.stream_id = f"{self.id}:{index}"
            self._quiet(cpu.stream("open", self.stream_id, language=self.params["language"],
                                   vocabulary=self.params["vocabulary"]))
        return True

    @staticmethod
    def _quiet(future: "asyncio.Future[Any]") -> None:
        future.add_done_callback(lambda f: f.cancelled() or f.exception())

    def close_stream(self) -> None:
        cpu = self.daemon.workers.get("cpu")
        if self.stream_id and cpu and cpu.available():
            self._quiet(cpu.stream("close", self.stream_id))
        self.stream_id = None

    def maybe_partial(self) -> None:
        if self.daemon.partial_source == "gpu":
            self.maybe_gpu_partial()
            return
        if self.open is None or self.stream_id is None or self.partial_busy:
            return
        upto = self.consumed // 2
        if samples_ms(upto - self.fed_upto) < PARTIAL_STEP_MS:
            return
        cpu = self.daemon.workers.get("cpu")
        if not cpu or not cpu.available():
            return
        index, start = self.open
        stream_id = self.stream_id
        chunk = bytes(self.pcm[self.fed_upto * 2:upto * 2])
        self.fed_upto = upto
        self.partial_busy = True
        future = cpu.stream("feed", stream_id, chunk)

        def done(result: "asyncio.Future[dict[str, Any]]") -> None:
            self.partial_busy = False
            if result.cancelled() or result.exception() or self.ended:
                return
            if self.open is None or self.open[0] != index or self.stream_id != stream_id:
                return  # the segment closed meanwhile: its final is on the way
            self.rev += 1
            self.conn.out.send({"type": "partial", "session": self.id, "segment": index, "rev": self.rev,
                                "text": result.result().get("text", ""), "tier": "cpu",
                                "start_ms": samples_ms(start), "audio_ms": samples_ms(upto)},
                               key=f"partial:{self.id}:{index}")

        future.add_done_callback(done)

    def maybe_gpu_partial(self) -> None:
        """Partials from the GPU model: the open segment so far is decoded again once
        `first_ms` of it exists and then every `step_ms` of new audio. At most one such
        decode per session is in flight; while it runs new audio only accumulates, so the
        card never queues partials behind each other, and finals (higher priority in the
        worker) go first. Text unchanged over two decodes is `stable`."""
        if self.open is None or self.partial_busy or not self.params["partials"]:
            return
        if not self.segmenter.speech:
            # a pause has begun: the segment is likely to close within min_silence_ms, and a
            # partial started now would only make its final wait on the card
            return
        daemon = self.daemon
        gpu = daemon.workers.get("gpu")
        if not gpu or not gpu.available():
            return
        index, start = self.open
        upto = self.consumed // 2
        length = samples_ms(upto - start)
        if length < daemon.gpu_partial["first_ms"]:
            return
        if self.gpu_partial_upto > start and samples_ms(upto - self.gpu_partial_upto) < daemon.gpu_partial["step_ms"]:
            return
        if gpu.queued() > 0:
            return  # a final (or another session's work) is waiting: it goes first, the partial comes later
        self.gpu_partial_upto = upto
        self.partial_busy = True
        chunk = bytes(self.pcm[start * 2:upto * 2])
        future = gpu.decode(chunk, self.params["language"], daemon.prompted(len(chunk), self.params["vocabulary"]), PRIORITY_PARTIAL)

        def done(result: "asyncio.Future[dict[str, Any]]") -> None:
            self.partial_busy = False
            if result.cancelled() or result.exception() is not None or self.ended:
                return
            if self.open is None or self.open[0] != index:
                return  # the segment closed meanwhile: its final is on the way
            text = result.result().get("text", "")
            stable = self.stability(text)
            self.rev += 1
            self.conn.out.send({"type": "partial", "session": self.id, "segment": index, "rev": self.rev,
                                "text": text, "stable": stable, "tier": "gpu",
                                "start_ms": samples_ms(start), "audio_ms": samples_ms(upto)},
                               key=f"partial:{self.id}:{index}")
            self.maybe_gpu_partial()  # audio that arrived meanwhile may already be due

        future.add_done_callback(done)

    def stability(self, text: str) -> str:
        """The prefix of `text` whose units (CJK characters, Latin words, punctuation)
        were the same in the previous hypothesis, never including the last unit of
        the current one (it may be a word cut off mid-way)."""
        units = [(m.group(), m.start(), m.end()) for m in _UNIT.finditer(text)]
        previous, self.last_hyp = self.last_hyp, units
        if not previous:
            self.stable_units = 0
            return ""
        common = 0
        while common < min(len(previous), len(units) - 1) and previous[common][0] == units[common][0]:
            common += 1
        self.stable_units = common
        return text[:units[common - 1][2]] if common else ""

    def close_segment(self, segment: Segment) -> None:
        forced_reason = self.open_fallback if self.wanted == "gpu" else None
        self.close_stream()
        self.open = None
        self.open_fallback = None
        pcm = bytes(self.pcm[segment.start * 2:segment.end * 2])
        self.undecoded_ms += samples_ms(segment.end - segment.start)
        self.pending.append(self.daemon.spawn(self.decode_segment(segment, pcm, forced_reason)))
        self.wake.set()

    async def decode_segment(self, segment: Segment, pcm: bytes, forced_reason: str | None) -> dict[str, Any]:
        base = {"type": "final", "session": self.id, "segment": segment.index,
                "start_ms": samples_ms(segment.start), "end_ms": samples_ms(segment.end),
                "timestamp_basis": "vad_segment_bounds", "_speech_ms": segment.speech_ms}
        began = time.monotonic()
        daemon = self.daemon
        if daemon.unheard(segment):
            # too little speech to be worth a decode (and to be trusted if decoded): no model is asked
            return dict(base, text="", tier=None, model=None, identity=None, fallback=False, fallback_reason=None,
                        language=None, decode_ms=0, flags=["NO_SPEECH"], _gate="SHORT_SPEECH")
        if not daemon.fallback and self.wanted == "gpu":
            # no fallback: wait while the model is (re)loading, give up at once for any other reason
            gpu = daemon.workers.get("gpu")
            while gpu and not gpu.available() and (time.monotonic() - began) * 1000 < daemon.gpu_wait_ms:
                if not daemon.gpu_coming():
                    break
                await asyncio.sleep(0.05)
        try:
            reply = await daemon.decode(pcm, self.params["language"], self.params["vocabulary"], self.wanted,
                                        forced_reason, True, PRIORITY_FINAL)
        except WorkerError as exc:
            unavailable = not daemon.available("gpu")
            reason = daemon.gpu_reason() if unavailable else None
            code = "ASR_ENGINE_UNAVAILABLE" if unavailable else (exc.code if exc.code in P.ERRORS else "ENGINE_FAILED")
            return dict(base, text="", tier=None, model=None, identity=None, fallback=False, fallback_reason=None,
                        language=None, decode_ms=int((time.monotonic() - began) * 1000), flags=["FAILED"],
                        reason=reason, _error=code)
        tier = reply["tier"]
        flags = [f for f in reply.get("flags", []) if f in KNOWN_FLAGS]
        if segment.forced:
            flags.append("FORCED_CUT")
        language = reply.get("language") or (None if self.params["language"] == "auto" else self.params["language"])
        return dict(base, text=reply.get("text", ""), tier=tier, model=self.daemon.workers[tier].info.get("model"),
                    identity=self.daemon.identity_digest(tier) or self.daemon.identities.get(tier, {}).get("digest"),
                    fallback=reply["fallback_reason"] is not None, fallback_reason=reply["fallback_reason"],
                    language=language, decode_ms=reply.get("decode_ms", 0), flags=flags)

    async def deliver(self) -> None:
        """Send finals in segment order, however the decodes finish."""
        while True:
            while self.delivered >= len(self.pending):
                self.wake.clear()
                await self.wake.wait()
            final = await self.pending[self.delivered]
            self.delivered += 1
            error = final.pop("_error", None)
            gate = final.pop("_gate", None)
            speech_ms = final.pop("_speech_ms", None)
            self.undecoded_ms -= final["end_ms"] - final["start_ms"]
            if error:
                self.conn.out.send(P.error_message(error, "no tier could decode the segment", session=self.id,
                                                   segment=final["segment"], reason=final.get("reason"),
                                                   retry_after_ms=self.daemon.retry_after_ms()))
            else:
                final["text"] = P.joint(self.previous_text, final["text"])
                if final["text"]:
                    self.previous_text = final["text"]
                if final["tier"] and final["tier"] not in self.tiers_used:
                    self.tiers_used.append(final["tier"])
            self.conn.out.send(final)
            self.daemon.log("segment", session=self.id, segment=final["segment"], tier=final["tier"],
                            model=final["model"], identity=final["identity"], decode_ms=final["decode_ms"],
                            audio_ms=final["end_ms"] - final["start_ms"], reason=gate or final["fallback_reason"], code=error,
                            flags=P.flags_word(final["flags"]), speech_ms=speech_ms)

    async def finalize(self, reason: str, error: str | None = None) -> None:
        self.phase = "FINALIZING"
        self.send_state()
        self.handle(self.segmenter.flush())
        timeout = self.limits["finalize_timeout_ms"] / 1000
        if self.pending:
            _done, pending = await asyncio.wait(self.pending, timeout=timeout)
            if pending:
                for task in pending:
                    task.cancel()
                self.conn.out.send(P.error_message("FINALIZE_TIMEOUT", "finals did not arrive in time", session=self.id))
                reason, error = "error", "FINALIZE_TIMEOUT"
            else:
                deadline = time.monotonic() + 2
                while self.delivered < len(self.pending) and time.monotonic() < deadline:
                    await asyncio.sleep(0.005)
        self.deliverer.cancel()
        self.finish(reason, error)

    async def abort(self, code: str, announce: bool = True) -> None:
        if announce:
            self.conn.out.send(P.error_message(code, "the session cannot continue", session=self.id,
                                               retry_after_ms=self.daemon.retry_after_ms() if P.ERRORS[code][0] else None))
        try:
            for task in (self.deliverer, *self.pending):
                task.cancel()
            self.close_stream()
        finally:
            self.finish("error", code)

    def finish(self, reason: str, error: str | None) -> None:
        if self.ended:
            return
        self.ended = True
        self.phase = "ENDED"
        audio_ms = self.consumed // P.BYTES_PER_MS
        self.conn.out.send({"type": "end", "session": self.id, "reason": reason, "error": error,
                            "segments": self.delivered, "audio_ms": audio_ms,
                            "dropped_ms": self.dropped // P.BYTES_PER_MS, "tiers_used": self.tiers_used})
        self.daemon.log("session_end", session=self.id, reason=reason, code=error, segments=self.delivered,
                        audio_ms=audio_ms, dropped_ms=self.dropped // P.BYTES_PER_MS)
        self.pcm = bytearray()  # audio lives no longer than the session
        self.previous_text = ""
        self.daemon.sessions.discard(self)
        if self.conn.session is self:
            self.conn.session = None


class Connection:
    def __init__(self, daemon: Daemon, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.daemon = daemon
        self.reader = reader
        self.out = P.Outbox(writer)
        self.id = "c-" + secrets.token_hex(3)
        self.role = "client"
        self.session: Session | None = None
        self.clip: dict[str, Any] | None = None
        self.clip_task: asyncio.Task[None] | None = None
        self.no_session_reported = False
        self.greeted = False

    async def serve(self) -> None:
        log = self.daemon.log
        try:
            await self.hello()
            self.daemon.connections.add(self)
            while True:
                idle = None if (self.session or self.clip or self.clip_task) else P.IDLE_CONNECTION_MS / 1000
                try:
                    frame = await asyncio.wait_for(P.read_frame(self.reader), timeout=idle)
                except asyncio.TimeoutError:
                    break
                if frame is None or self.out.overflowed:
                    break
                kind, payload = frame
                try:
                    if kind == P.T_AUDIO:
                        self.on_audio(payload)
                    else:
                        await self.on_message(P.parse_json(payload))
                except P.ProtocolError as exc:
                    self.out.send(P.error_message(exc.code, exc.message, **exc.extra))
                    log("error", conn=self.id, code=exc.code)
                    if P.ERRORS[exc.code][1]:
                        break
        except P.ProtocolError as exc:
            self.out.send(P.error_message(exc.code, exc.message, **exc.extra))
            log("error", conn=self.id, code=exc.code)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self.daemon.connections.discard(self)
            if self.session:
                await self.session.cancel()
            if self.clip_task:
                self.clip_task.cancel()
            await self.out.close()
            log("disconnect", conn=self.id)

    async def hello(self) -> None:
        daemon = self.daemon
        try:
            frame = await asyncio.wait_for(P.read_frame(self.reader), timeout=P.HELLO_TIMEOUT_MS / 1000)
        except asyncio.TimeoutError:
            raise P.ProtocolError("HELLO_TIMEOUT", "no hello in time") from None
        if frame is None:
            raise ConnectionError
        kind, payload = frame
        msg = P.parse_json(payload) if kind == P.T_JSON else {"type": ""}
        if msg["type"] != "hello":
            raise P.ProtocolError("UNAUTHORIZED", "hello required")
        role = msg.get("role", "client")
        expected = {"client": daemon.token, "scheduler": daemon.scheduler_token}.get(role)
        if not P.token_matches(msg.get("token"), expected):
            raise P.ProtocolError("UNAUTHORIZED", "unauthorized")
        if daemon.closing:
            raise P.ProtocolError("SHUTTING_DOWN", "the daemon is stopping")
        major = P.negotiate(msg.get("protocol"))
        self.role = role
        name, version = P.clean_client(msg.get("client"))
        daemon.log("connect", conn=self.id, role=role, client_name=name, client_version=version)
        self.out.send({
            "type": "welcome", "protocol": {"major": major, "minor": P.PROTOCOL_MINOR},
            "server": {"name": "opencode-asr", "version": __version__, "instance": daemon.instance},
            "capabilities": daemon.capabilities(), "limits": daemon.limits,
            "tiers": daemon.tiers(), "lease": daemon.lease_view(),
        })
        self.greeted = True
        for tier in daemon.workers:
            self.send_identity(tier)

    def send_identity(self, tier: str) -> None:
        if not self.greeted:
            return
        if self.daemon.identity_digest(tier):
            self.out.send({"type": "identity", **self.daemon.identity_record(tier)})
        else:
            self.out.send({"type": "identity", "tier": tier, "digest": None})

    def on_audio(self, payload: bytes) -> None:
        if self.clip is not None:
            clip = self.clip
            clip["pcm"] += payload
            if len(clip["pcm"]) > clip["bytes"]:
                self.clip = None
                raise P.ProtocolError("BAD_MESSAGE", "more audio than announced", request=clip["request"], field="audio.bytes")
            if len(clip["pcm"]) == clip["bytes"]:
                self.clip = None
                self.clip_task = self.daemon.spawn(self.transcribe(clip))
            return
        if self.session is None:
            if not self.no_session_reported:
                self.no_session_reported = True
                raise P.ProtocolError("NO_SESSION", "audio without an open session")
            return
        self.session.on_audio(payload)

    async def on_message(self, msg: dict[str, Any]) -> None:
        kind = msg["type"]
        daemon = self.daemon
        if self.clip is not None and kind != "ping":
            clip, self.clip = self.clip, None
            daemon.oneshot_waiting -= 1
            raise P.ProtocolError("CANCELLED" if kind == "cancel" else "CLIP_INCOMPLETE", "clip not completed",
                                  request=clip["request"])
        if kind == "ping":
            self.out.send({"type": "pong", "id": msg.get("id")})
        elif kind == "identity":
            for tier in daemon.workers:
                self.send_identity(tier)
        elif kind == "status":
            gpu = daemon.workers.get("gpu")
            self.out.send({
                "type": "status", "tiers": daemon.tiers(), "lease": daemon.lease_view(),
                "sessions": len(daemon.sessions), "queue": daemon.oneshot_waiting,
                "uptime_ms": int((time.monotonic() - daemon.started) * 1000),
                "vram": {"cap_mib": (gpu.spec.get("memory_cap_mib") if gpu else None), "peak_mib": gpu.peak_mib if gpu else 0},
                "guard": daemon.guard.view() if daemon.guard else None,
                "last_load_ms": {tier: worker.load_ms for tier, worker in daemon.workers.items()},
            })
        elif kind == "start":
            if self.session or self.clip_task:
                raise P.ProtocolError("SESSION_ALREADY_OPEN", "one session or request per connection")
            params = P.validate_start(msg, daemon.limits)
            if daemon.closing:
                raise P.ProtocolError("SHUTTING_DOWN", "the daemon is stopping")
            if len(daemon.sessions) >= daemon.limits["max_sessions"]:
                raise P.ProtocolError("SERVER_BUSY", "session limit reached", retry_after_ms=1000)
            if params["tier"] == "gpu" and not daemon.available("gpu"):
                daemon.kick_gpu()
                raise P.ProtocolError("ASR_ENGINE_UNAVAILABLE", "the GPU tier is not ready", session=params["session"],
                                      retry_after_ms=daemon.retry_after_ms())
            if (daemon.fallback and not daemon.available("gpu" if params["tier"] == "gpu" else "cpu")
                    and not daemon.available("gpu")):
                raise P.ProtocolError("ASR_ENGINE_UNAVAILABLE", "no tier can serve", session=params["session"],
                                      retry_after_ms=daemon.retry_after_ms())
            if "cpu" not in daemon.workers and params["tier"] == "cpu":
                raise P.ProtocolError("ASR_ENGINE_UNAVAILABLE", "this daemon has no CPU tier", session=params["session"])
            if params["tier"] == "cpu" and not daemon.available("cpu"):
                raise P.ProtocolError("ASR_ENGINE_UNAVAILABLE", "the CPU tier is not ready", session=params["session"],
                                      retry_after_ms=daemon.retry_after_ms())
            self.no_session_reported = False
            self.session = Session(self, params)
            daemon.sessions.add(self.session)
            daemon.log("session_start", conn=self.id, session=params["session"])
        elif kind == "stop":
            if not self.session:
                raise P.ProtocolError("NO_SESSION", "no open session")
            self.session.stop()
        elif kind == "cancel":
            if self.session:
                await self.session.cancel()
            elif self.clip_task:
                self.clip_task.cancel()
            else:
                raise P.ProtocolError("NO_SESSION", "no open session or request")
        elif kind == "transcribe":
            if self.session or self.clip_task:
                raise P.ProtocolError("SESSION_ALREADY_OPEN", "one session or request per connection")
            params = P.validate_transcribe(msg, daemon.limits)
            if daemon.closing:
                raise P.ProtocolError("SHUTTING_DOWN", "the daemon is stopping")
            if daemon.oneshot_waiting >= P.ONESHOT_QUEUE:
                raise P.ProtocolError("SERVER_BUSY", "one-shot queue full", request=params["request"], retry_after_ms=2000)
            daemon.oneshot_waiting += 1
            params.update(pcm=bytearray(), began=time.monotonic())
            if params["bytes"] == 0:
                self.clip_task = daemon.spawn(self.transcribe(params))
            else:
                self.clip = params
        elif kind in ("lease_acquire", "lease_renew", "lease_release"):
            if self.role != "scheduler":
                raise P.ProtocolError("FORBIDDEN", "the call needs the scheduler role")
            if kind == "lease_acquire":
                self.out.send(await daemon.lease_acquire(P.validate_lease_acquire(msg)))
            elif kind == "lease_renew":
                self.out.send(daemon.lease_renew(msg.get("lease"), P.validate_ttl(msg.get("ttl_ms"))))
            else:
                self.out.send(daemon.lease_release(msg.get("lease")))
        else:
            raise P.ProtocolError("UNKNOWN_MESSAGE", "unknown type")

    # -- one-shot (PROTOCOL 6) ---------------------------------------------
    async def transcribe(self, clip: dict[str, Any]) -> None:
        daemon, request = self.daemon, clip["request"]
        phase = "QUEUED"
        wanted = clip["tier"]

        def state() -> None:
            worker = daemon.workers.get("cpu" if wanted == "cpu" else "gpu")
            self.out.send({"type": "state", "request": request, "phase": phase, "tier": wanted,
                           "worker": worker.state if worker else "UNLOADED", "degraded": False, "reason": None},
                          key="state:" + request)

        async def ticker() -> None:
            while True:
                await asyncio.sleep(4)
                state()

        tick = daemon.spawn(ticker())
        released = False
        try:
            state()
            async with daemon.oneshot_lock:
                queue_ms = int((time.monotonic() - clip["began"]) * 1000)
                daemon.oneshot_waiting -= 1
                released = True
                if wanted == "auto":
                    wanted = "gpu" if daemon.available("gpu") or not daemon.available("cpu") else "cpu"
                if wanted == "gpu" and not daemon.available("gpu"):
                    worker = daemon.workers.get("gpu")
                    if worker and worker.reason == "IDLE" and daemon.lease is None:
                        daemon.kick_gpu()
                        for _ in range(600):
                            if worker.available() or worker.state == "ERROR":
                                break
                            await asyncio.sleep(0.1)
                    if not daemon.available("gpu") and not (clip["allow_fallback"] and daemon.available("cpu")):
                        raise P.ProtocolError("ASR_ENGINE_UNAVAILABLE", "the GPU tier is not ready", request=request,
                                              retry_after_ms=daemon.retry_after_ms())
                if wanted == "cpu" and not daemon.available("cpu"):
                    raise P.ProtocolError("ASR_ENGINE_UNAVAILABLE", "the CPU tier is not ready", request=request,
                                          retry_after_ms=daemon.retry_after_ms())
                pcm = bytes(clip["pcm"])
                clip["pcm"] = bytearray()
                total = len(pcm) // 2
                phase = "DECODING"
                state()
                began = time.monotonic()
                if clip["segmentation"] == "none":
                    segments = [Segment(0, 0, total)] if total else []
                    basis = "clip_bounds"
                else:
                    segments = await asyncio.get_running_loop().run_in_executor(None, self._segment, pcm)
                    basis = "vad_segment_bounds"
                out, text, used = [], "", {}
                for segment in segments:
                    if daemon.unheard(segment):
                        out.append({"segment": len(out), "start_ms": samples_ms(segment.start), "end_ms": samples_ms(segment.end),
                                    "text": "", "tier": None, "model": None, "identity": None, "fallback": False,
                                    "fallback_reason": None, "language": None, "decode_ms": 0, "flags": ["NO_SPEECH"]})
                        daemon.log("segment", request=request, segment=len(out) - 1, decode_ms=0, reason="SHORT_SPEECH",
                                   audio_ms=out[-1]["end_ms"] - out[-1]["start_ms"], flags="NO_SPEECH", speech_ms=segment.speech_ms)
                        continue
                    try:
                        reply = await daemon.decode(pcm[segment.start * 2:segment.end * 2], clip["language"],
                                                    clip["vocabulary"], wanted, None, clip["allow_fallback"],
                                                    PRIORITY_ONESHOT)
                    except WorkerError as exc:
                        code = exc.code if exc.code in P.ERRORS else "ASR_ENGINE_UNAVAILABLE"
                        raise P.ProtocolError(code, "the request could not be decoded", request=request,
                                              retry_after_ms=daemon.retry_after_ms()) from None
                    tier = reply["tier"]
                    piece = P.joint(text, reply.get("text", ""))
                    text += piece
                    digest = daemon.identity_digest(tier) or daemon.identities[tier]["digest"]
                    used[digest] = daemon.identity_record(tier)
                    flags = [f for f in reply.get("flags", []) if f in KNOWN_FLAGS] + (["FORCED_CUT"] if segment.forced else [])
                    out.append({"segment": len(out), "start_ms": samples_ms(segment.start), "end_ms": samples_ms(segment.end),
                                "text": piece, "tier": tier, "model": daemon.workers[tier].info.get("model"),
                                "identity": digest, "fallback": reply["fallback_reason"] is not None,
                                "fallback_reason": reply["fallback_reason"],
                                "language": reply.get("language") or (None if clip["language"] == "auto" else clip["language"]),
                                "decode_ms": reply.get("decode_ms", 0), "flags": flags})
                    daemon.log("segment", request=request, segment=len(out) - 1, tier=tier, model=out[-1]["model"],
                               identity=digest, decode_ms=out[-1]["decode_ms"],
                               audio_ms=out[-1]["end_ms"] - out[-1]["start_ms"], reason=reply["fallback_reason"],
                               flags=P.flags_word(flags), speech_ms=segment.speech_ms)
                decode_ms = int((time.monotonic() - began) * 1000)
                self.out.send({
                    "type": "result", "request": request,
                    "status": "TRANSCRIBED" if any(s["text"] for s in out) else "NO_SPEECH",
                    "audio_ms": samples_ms(total), "pcm_sha256": hashlib.sha256(pcm).hexdigest(), "text": text,
                    "timestamp_basis": basis, "segments": out, "identities": used,
                    "runtime_sha256": daemon.runtime_sha, "queue_ms": queue_ms, "decode_ms": decode_ms,
                })
                daemon.log("oneshot", conn=self.id, request=request, audio_ms=samples_ms(total), decode_ms=decode_ms,
                           queue_ms=queue_ms, segments=len(out))
        except P.ProtocolError as exc:
            self.out.send(P.error_message(exc.code, exc.message, **exc.extra))
            daemon.log("error", conn=self.id, request=request, code=exc.code)
        except asyncio.CancelledError:
            self.out.send(P.error_message("CANCELLED", "cancelled by the client", request=request))
        except Exception as exc:  # noqa: BLE001
            _debug_traceback()
            self.out.send(P.error_message("INTERNAL", "internal error", request=request))
            daemon.log("error", conn=self.id, request=request, code="INTERNAL", reason=type(exc).__name__)
        finally:
            if not released:
                daemon.oneshot_waiting -= 1
            tick.cancel()
            clip["pcm"] = bytearray()
            self.clip_task = None

    def _segment(self, pcm: bytes) -> list[Segment]:
        segmenter = Segmenter(make_detector(self.daemon.vad_model), self.daemon.vad_config)
        events = segmenter.feed(pcm) + segmenter.flush()
        return [event[1] for event in events if event[0] == "close"]


async def serve(config: dict[str, Any], ready: asyncio.Event | None = None, log_stream: Any = None,
                stop: asyncio.Event | None = None) -> None:
    instance = "d-" + secrets.token_hex(3)
    log = P.EventLog(log_stream, instance)
    socket_path = config["socket"]
    directory = os.path.dirname(os.path.abspath(socket_path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    daemon = Daemon(config, log, instance)
    if os.path.lexists(socket_path):
        os.unlink(socket_path)
    tasks: set[asyncio.Task[None]] = set()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        tasks.add(task)
        try:
            await Connection(daemon, reader, writer).serve()
        finally:
            tasks.discard(task)

    await daemon.start()
    old_umask = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(handle, path=socket_path)
    finally:
        os.umask(old_umask)
    log("listening", pid=os.getpid())
    if stop is None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stop.set)
    if ready is not None:
        ready.daemon = daemon  # type: ignore[attr-defined]
        ready.set()
    try:
        await stop.wait()
    finally:
        server.close()
        await daemon.close()
        for task in list(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            os.unlink(socket_path)
        except FileNotFoundError:
            pass
        log("stopped", pid=os.getpid())


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="asrnode.server", description="opencode-asr daemon")
    ap.add_argument("--config", required=True)
    args = ap.parse_args(argv)
    with open(args.config, encoding="utf-8") as handle:
        config = json.load(handle)
    asyncio.run(serve(config))


if __name__ == "__main__":
    main()
