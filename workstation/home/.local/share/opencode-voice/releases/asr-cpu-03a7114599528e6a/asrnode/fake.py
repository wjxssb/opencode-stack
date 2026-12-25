"""A fake ASR daemon: speaks PROTOCOL.md completely, recognises nothing.

For any PCM it receives it plays a script of partials and finals, paced by the
amount of audio received. Standard library only.

    python3 -m asrnode.fake --socket DIR/asr.sock --token-file DIR/token --new-token
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import signal
import time
from typing import Any

from . import __version__
from . import protocol as P

DEFAULT_SCRIPT = [
    {"final": "把 media-analysis 的模型换到 Debian 的 V100 上，"},
    {"final": "然后给 OpenCode 加上语音输入。"},
    {"final": "先跑一遍 checkpoint，再看 trace 里的 reviewer 结果。"},
    {"final": "tmux 里的 Blender MCP 还连着吗？"},
]
FAKE_GPU_UUID = "GPU-00000000-0000-0000-0000-00000000fa4e"
MIN_SEGMENT_MS = 200
SPEECH_PEAK = 328          # a sample this far from zero (-40 dB below full scale) is "speech" for --speech level
SPEECH_HANG_MS = 300       # … and the state stays on this long after the last one


def draft_of(final: str) -> str:
    """What a weaker live tier might show: lower case, no punctuation."""
    return re.sub(r"[，。？！,.?!-]", " ", final).lower().strip()


def fake_identity(tier: str, model: str, dtype: str, device: dict[str, Any]) -> dict[str, Any]:
    def h(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    record = {
        "tier": tier,
        "engine": "fake",
        "model": model,
        "model_revision": "none",
        "model_manifest_sha256": h("manifest:" + model),
        "code_sha256": h("code:" + __version__),
        "lock_sha256": h("lock:none"),
        "dtype": dtype,
        "device": device,
        "decoding": {"scripted": True},
        "timestamp_basis": "vad_segment_bounds",
    }
    record["digest"] = P.identity_digest(record)
    record["loaded_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return record


class Daemon:
    def __init__(self, opts: argparse.Namespace, token: str, scheduler_token: str | None, log: P.EventLog, instance: str):
        self.opts = opts
        self.token = token
        self.scheduler_token = scheduler_token
        self.log = log
        self.instance = instance
        self.started = time.monotonic()
        self.limits = dict(P.LIMITS)
        for key in ("max_session_ms", "idle_audio_timeout_ms", "max_backlog_ms", "max_sessions"):
            value = getattr(opts, key, None)
            if value is not None:
                self.limits[key] = value
        self.script = DEFAULT_SCRIPT
        if opts.script:
            with open(opts.script, encoding="utf-8") as handle:
                self.script = json.load(handle)["segments"]
        self.gpu_state = "READY"
        self.gpu_reason: str | None = None
        self.lease: dict[str, Any] | None = None
        self._lease_timer: asyncio.TimerHandle | None = None
        self.sessions: set["Session"] = set()
        self.identities = {
            "gpu": fake_identity("gpu", "fake-large", "float16", {"kind": "cuda", "uuid": opts.gpu_uuid, "name": "Fake GPU"}),
            "cpu": fake_identity("cpu", "fake-small", "float32", {"kind": "cpu", "uuid": None, "name": "cpu"}),
        }

    # -- tiers ---------------------------------------------------------
    def has_cpu(self) -> bool:
        return not self.opts.no_cpu

    def tiers(self) -> list[dict[str, Any]]:
        out = [{
            "tier": "gpu", "state": self.gpu_state, "model": "fake-large",
            "identity": self.identities["gpu"]["digest"] if self.gpu_state in ("READY", "BUSY") else None,
            "vocabulary": "prompt",
        }]
        if self.has_cpu():
            out.append({"tier": "cpu", "state": "READY", "model": "fake-small",
                        "identity": self.identities["cpu"]["digest"], "vocabulary": "none"})
        return out

    def lease_view(self) -> dict[str, Any] | None:
        if not self.lease:
            return None
        return {"holder": self.lease["holder"], "gpu_uuid": self.lease["gpu_uuid"],
                "expires_in_ms": max(0, int((self.lease["expires"] - time.monotonic()) * 1000))}

    def set_gpu(self, state: str, reason: str | None) -> None:
        self.gpu_state, self.gpu_reason = state, reason
        self.log("worker_state", tier="gpu", worker_state=state, reason=reason)
        for session in list(self.sessions):
            session.tier_changed()

    # -- lease ---------------------------------------------------------
    async def lease_acquire(self, req: dict[str, Any]) -> dict[str, Any]:
        if req["gpu_uuid"] != self.opts.gpu_uuid:
            raise P.ProtocolError("GPU_UUID_MISMATCH", "the model is not on that GPU")
        if self.lease and self.lease["holder"] != req["holder"]:
            raise P.ProtocolError("LEASE_HELD", "another holder has the lease",
                                  retry_after_ms=self.lease_view()["expires_in_ms"])
        began = time.monotonic()
        if self.gpu_state != "UNLOADED":
            self.set_gpu("RELEASING", "GPU_EVICTED")
            await asyncio.sleep(self.opts.release_ms / 1000)
            self.set_gpu("UNLOADED", "GPU_EVICTED")
        lease_id = self.lease["lease"] if self.lease else "L-" + secrets.token_hex(2)
        self.lease = {"lease": lease_id, "holder": req["holder"], "gpu_uuid": req["gpu_uuid"],
                      "expires": time.monotonic() + req["ttl_ms"] / 1000}
        self._arm_lease_timer()
        release_ms = int((time.monotonic() - began) * 1000)
        self.log("lease_granted", lease=lease_id, holder=req["holder"], gpu_uuid=req["gpu_uuid"], release_ms=release_ms)
        return {"type": "lease", "lease": lease_id, "state": "GRANTED", "gpu_uuid": req["gpu_uuid"],
                "holder": req["holder"], "expires_in_ms": req["ttl_ms"], "release_ms": release_ms}

    def _arm_lease_timer(self) -> None:
        if self._lease_timer:
            self._lease_timer.cancel()
        delay = max(0.0, self.lease["expires"] - time.monotonic())
        self._lease_timer = asyncio.get_running_loop().call_later(delay, self._lease_over, "expired")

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
        self._lease_over("released")
        return view

    def _lease_over(self, why: str) -> None:
        if not self.lease:
            return
        self.log("lease_" + why, lease=self.lease["lease"], holder=self.lease["holder"])
        self.lease = None
        if self._lease_timer:
            self._lease_timer.cancel()
            self._lease_timer = None
        self.set_gpu("LOADING", "GPU_LOADING")
        asyncio.get_running_loop().call_later(self.opts.reload_ms / 1000, self._reloaded)

    def _reloaded(self) -> None:
        if self.lease is None and self.gpu_state == "LOADING":
            self.identities["gpu"]["loaded_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self.set_gpu("READY", None)


class Session:
    """One streaming session of the fake. Audio is consumed by `run`."""

    def __init__(self, conn: "Connection", params: dict[str, Any]):
        self.conn = conn
        self.daemon = conn.daemon
        self.id = params["session"]
        self.params = params
        self.limits = conn.daemon.limits
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.received = 0   # bytes accepted
        self.consumed = 0   # bytes processed
        self.dropped = 0    # bytes refused
        self.accepting = True
        self.phase = "LISTENING"
        self.segment = 0
        self.segment_start_ms = 0
        self.partials_sent = 0
        self.rev = 0
        self.previous_text = ""
        self.tiers_used: list[str] = []
        self.segment_fallback: str | None = None
        self.last_shown = ""
        self.finals: list[asyncio.Task[None]] = []
        self.last_tier: tuple[str | None, bool, str | None] | None = None
        self.last_audio = time.monotonic()
        self.ended = False
        self.speech = False      # --speech level: what `state.speech` says, from the loudness of the audio
        self.quiet_ms = 0
        self.task = asyncio.get_running_loop().create_task(self.run())

    # -- tier ----------------------------------------------------------
    def auto_evicted(self) -> bool:
        at = self.daemon.opts.evict_at_ms
        if at is None:
            return False
        now = self.consumed // P.BYTES_PER_MS
        return at <= now < at + self.daemon.opts.evict_for_ms

    def tier(self) -> tuple[str | None, bool, str | None]:
        """(tier, degraded, reason) for the next final."""
        if self.params["tier"] == "cpu":
            return ("cpu" if self.daemon.has_cpu() else None, False, None)
        if self.daemon.gpu_state in ("READY", "BUSY") and not self.auto_evicted():
            return ("gpu", False, None)
        reason = "GPU_EVICTED" if self.auto_evicted() else (self.daemon.gpu_reason or "GPU_UNAVAILABLE")
        return ("cpu" if self.daemon.has_cpu() else None, True, reason)

    def tier_changed(self) -> None:
        if self.ended:
            return
        current = self.tier()
        if current != self.last_tier:
            if current[1] and self.segment_fallback is None:
                self.segment_fallback = current[2] or "GPU_UNAVAILABLE"
            self.send_state()

    # -- outbound ------------------------------------------------------
    def send_state(self, periodic: bool = False) -> None:
        tier, degraded, reason = self.tier()
        self.last_tier = (tier, degraded, reason)
        audio_ms = self.consumed // P.BYTES_PER_MS
        elapsed = audio_ms - self.segment_start_ms
        self.conn.out.send({
            "type": "state", "session": self.id, "phase": self.phase, "tier": tier,
            "worker": self.daemon.gpu_state if tier != "cpu" else "READY",
            "degraded": degraded, "reason": reason,
            "speech": self.phase == "LISTENING" and self.hears(elapsed),
            "audio_ms": audio_ms,
            "remaining_ms": max(0, self.limits["max_session_ms"] - self.received // P.BYTES_PER_MS),
            "backlog_ms": (self.received - self.consumed) // P.BYTES_PER_MS,
        }, key=("state:" + self.id) if periodic else None)

    def hears(self, elapsed: int) -> bool:
        """`state.speech`. The fake has no detector: --speech level (the default) goes by loudness, so that a client
        can be tested against a daemon that hears speech and one that does not; always: as soon as a segment has
        audio; never: not at all (a sound the real detector would not take for speech: music, a fan)."""
        mode = self.daemon.opts.speech
        return elapsed > 0 if mode == "always" else self.speech if mode == "level" else False

    def listen(self, take: int, loud: bool) -> None:
        was = self.speech
        if loud:
            self.speech, self.quiet_ms = True, 0
        else:
            self.quiet_ms += take // P.BYTES_PER_MS
            if self.quiet_ms >= SPEECH_HANG_MS:
                self.speech = False
        if self.speech != was and self.daemon.opts.speech == "level" and not self.ended:
            self.send_state()      # as the daemon does on every change of its detector

    # -- inbound (called by the connection's reader) ---------------------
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
            samples = memoryview(payload[:take]).cast("h")
            self.queue.put_nowait(("audio", take, max(max(samples), -min(samples)) >= SPEECH_PEAK))
        if take < len(payload) or room == take:
            self.dropped += len(payload) - take
            self.accepting = False
            self.queue.put_nowait(("finish", "max_length"))
            return
        if (self.received - self.consumed) > self.limits["max_backlog_ms"] * P.BYTES_PER_MS:
            self.accepting = False
            self.queue.put_nowait(("fail", "BACKPRESSURE_OVERFLOW", "backlog above max_backlog_ms"))

    def stop(self) -> None:
        if self.accepting:
            self.accepting = False
            self.queue.put_nowait(("finish", "stopped"))

    async def cancel(self, reason: str = "cancelled") -> None:
        if self.ended:
            return
        self.task.cancel()
        for task in self.finals:
            task.cancel()
        await asyncio.gather(self.task, *self.finals, return_exceptions=True)
        self.finish(reason, None)

    # -- the scripted recogniser -----------------------------------------
    async def run(self) -> None:
        self.send_state()
        opts = self.daemon.opts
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
                    if opts.consume_rate:
                        await asyncio.sleep(item[1] / P.BYTES_PER_MS / 1000 / opts.consume_rate)
                    self.consumed += item[1]
                    self.listen(item[1], item[2])
                    if not self.advance():
                        return
                elif item[0] == "finish":
                    await self.finalize(item[1])
                    return
                else:  # fail
                    self.conn.out.send(P.error_message(item[1], item[2], session=self.id))
                    if item[1] == "BACKPRESSURE_OVERFLOW":
                        await self.finalize("error", item[1])
                    else:
                        self.finish("error", item[1])
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            self.conn.out.send(P.error_message("INTERNAL", "fake daemon bug", session=self.id))
            self.finish("error", "INTERNAL")

    def advance(self) -> bool:
        """Emit what the script owes for the audio consumed so far."""
        opts = self.daemon.opts
        audio_ms = self.consumed // P.BYTES_PER_MS
        self.tier_changed()
        gpu_only = not self.daemon.has_cpu()
        while audio_ms - self.segment_start_ms >= opts.segment_ms:
            self.close_segment(self.segment_start_ms + opts.segment_ms)
        elapsed = audio_ms - self.segment_start_ms
        due = elapsed // opts.partial_every_ms
        # without a CPU tier (the installed form) the partials come from the GPU model
        # and there are none while it is away
        if due > self.partials_sent and self.params["partials"] and (not gpu_only or self.tier()[0] == "gpu"):
            self.partials_sent = due
            self.rev += 1
            draft = self.line().get("draft") or draft_of(self.line()["final"])
            shown = draft[: max(1, len(draft) * elapsed // opts.segment_ms)]
            stable = ""
            if gpu_only and self.last_shown and shown.startswith(self.last_shown):
                stable = self.last_shown.rstrip()
                stable = stable[: stable.rfind(" ") + 1].rstrip() if " " in stable else ""
            self.last_shown = shown
            self.conn.out.send({
                "type": "partial", "session": self.id, "segment": self.segment, "rev": self.rev,
                "text": shown, "stable": stable, "tier": "gpu" if gpu_only else "cpu",
                "start_ms": self.segment_start_ms, "audio_ms": audio_ms,
            }, key=f"partial:{self.id}:{self.segment}")
        return True

    def line(self) -> dict[str, Any]:
        return self.daemon.script[self.segment % len(self.daemon.script)]

    def close_segment(self, end_ms: int, forced: bool = False) -> None:
        opts = self.daemon.opts
        # A segment that opened, or was open, while the GPU tier was away is
        # decoded by the CPU tier, even if the GPU is back when it closes.
        tier = "cpu" if self.params["tier"] == "cpu" else "gpu"
        fallback_reason = None
        unavailable = None
        if tier == "gpu" and self.segment_fallback:
            if self.daemon.has_cpu():
                tier, fallback_reason = "cpu", self.segment_fallback
            else:
                unavailable = self.segment_fallback   # no fallback: this segment gets no text
        failed = opts.fail_segment == self.segment or unavailable is not None
        text = "" if failed else P.joint(self.previous_text, self.line()["final"])
        if text:
            self.previous_text = text
        identity = self.daemon.identities[tier] if unavailable is None else {"model": None, "digest": None}
        message = {
            "type": "final", "session": self.id, "segment": self.segment, "text": text,
            "start_ms": self.segment_start_ms, "end_ms": end_ms, "tier": None if unavailable else tier,
            "model": identity["model"], "identity": identity["digest"],
            "fallback": fallback_reason is not None, "fallback_reason": fallback_reason,
            "language": "zh" if self.params["language"] == "auto" else self.params["language"],
            "decode_ms": opts.decode_delay_ms, "timestamp_basis": "vad_segment_bounds",
            "flags": ["FAILED"] if failed else (["FORCED_CUT"] if forced else []),
        }
        if unavailable:
            message["reason"] = unavailable
        elif tier not in self.tiers_used:
            self.tiers_used.append(tier)
        self.daemon.log("segment", session=self.id, segment=self.segment, tier=message["tier"], model=identity["model"],
                        identity=identity["digest"], audio_ms=end_ms - self.segment_start_ms,
                        decode_ms=opts.decode_delay_ms, reason=fallback_reason or unavailable)
        previous = self.finals[-1] if self.finals else None
        self.finals.append(asyncio.get_running_loop().create_task(self.deliver(message, failed, previous, unavailable)))
        self.last_shown = ""
        self.segment += 1
        self.segment_start_ms = end_ms
        self.partials_sent = 0
        _tier, degraded, reason = self.tier()
        self.segment_fallback = (reason or "GPU_UNAVAILABLE") if degraded else None

    async def deliver(self, message: dict[str, Any], failed: bool, previous: asyncio.Task[None] | None,
                      unavailable: str | None = None) -> None:
        await asyncio.sleep(self.daemon.opts.decode_delay_ms / 1000)
        if previous is not None:
            await asyncio.gather(previous, return_exceptions=True)
        if unavailable:
            self.conn.out.send(P.error_message("ASR_ENGINE_UNAVAILABLE", "the GPU model is not available", session=self.id,
                                               segment=message["segment"], reason=unavailable,
                                               retry_after_ms=self.daemon.opts.reload_ms))
        elif failed:
            self.conn.out.send(P.error_message("ENGINE_FAILED", "scripted failure", session=self.id,
                                               segment=message["segment"]))
        self.conn.out.send(message)

    async def finalize(self, reason: str, error: str | None = None) -> None:
        self.phase = "FINALIZING"
        self.send_state()
        audio_ms = self.consumed // P.BYTES_PER_MS
        if audio_ms - self.segment_start_ms >= MIN_SEGMENT_MS and self.tier()[0] is not None:
            self.close_segment(audio_ms)
        timeout = self.limits["finalize_timeout_ms"] / 1000
        done, pending = await asyncio.wait(self.finals, timeout=timeout) if self.finals else (set(), set())
        if pending:
            for task in pending:
                task.cancel()
            self.conn.out.send(P.error_message("FINALIZE_TIMEOUT", "finals did not arrive in time", session=self.id))
            reason, error = "error", "FINALIZE_TIMEOUT"
        self.finish(reason, error)

    def finish(self, reason: str, error: str | None) -> None:
        if self.ended:
            return
        self.ended = True
        self.phase = "ENDED"
        self.conn.out.send({
            "type": "end", "session": self.id, "reason": reason, "error": error,
            "segments": self.segment, "audio_ms": self.consumed // P.BYTES_PER_MS,
            "dropped_ms": self.dropped // P.BYTES_PER_MS, "tiers_used": self.tiers_used,
        })
        self.daemon.log("session_end", session=self.id, reason=reason, code=error, segments=self.segment,
                        audio_ms=self.consumed // P.BYTES_PER_MS, dropped_ms=self.dropped // P.BYTES_PER_MS)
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

    async def serve(self) -> None:
        log = self.daemon.log
        try:
            await self.hello()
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
            if self.session:
                await self.session.cancel()
            if self.clip_task:
                self.clip_task.cancel()
            await self.out.close()
            log("disconnect", conn=self.id)

    async def hello(self) -> None:
        try:
            frame = await asyncio.wait_for(P.read_frame(self.reader), timeout=P.HELLO_TIMEOUT_MS / 1000)
        except asyncio.TimeoutError:
            raise P.ProtocolError("HELLO_TIMEOUT", "no hello in time") from None
        if frame is None:
            raise ConnectionError
        kind, payload = frame
        if kind != P.T_JSON:
            raise P.ProtocolError("UNAUTHORIZED", "hello required")
        msg = P.parse_json(payload)
        if msg["type"] != "hello":
            raise P.ProtocolError("UNAUTHORIZED", "hello required")
        role = msg.get("role", "client")
        expected = {"client": self.daemon.token, "scheduler": self.daemon.scheduler_token}.get(role)
        if not P.token_matches(msg.get("token"), expected):
            raise P.ProtocolError("UNAUTHORIZED", "unauthorized")
        major = P.negotiate(msg.get("protocol"))
        self.role = role
        name, version = P.clean_client(msg.get("client"))
        self.daemon.log("connect", conn=self.id, role=role, client_name=name, client_version=version)
        capabilities = ["stream", "partials", "vocabulary", "oneshot", "lease"]
        if not self.daemon.has_cpu():
            capabilities.append("stable_partials")
        if self.daemon.has_cpu():
            capabilities.append("fallback")
        self.out.send({
            "type": "welcome", "protocol": {"major": major, "minor": P.PROTOCOL_MINOR},
            "server": {"name": "opencode-asr-fake", "version": __version__, "instance": self.daemon.instance},
            "capabilities": capabilities, "limits": self.daemon.limits,
            "tiers": self.daemon.tiers(), "lease": self.daemon.lease_view(),
        })
        self.send_identities()

    def send_identities(self) -> None:
        for tier in self.daemon.tiers():
            record = dict(self.daemon.identities[tier["tier"]])
            if tier["identity"] is None:
                record = {"tier": tier["tier"], "digest": None}
            self.out.send({"type": "identity", **record})

    def on_audio(self, payload: bytes) -> None:
        if self.clip is not None:
            clip = self.clip
            clip["hash"].update(payload)
            clip["got"] += len(payload)
            if clip["got"] > clip["bytes"]:
                self.clip = None
                raise P.ProtocolError("BAD_MESSAGE", "more audio than announced", request=clip["request"], field="audio.bytes")
            if clip["got"] == clip["bytes"]:
                self.clip = None
                self.clip_task = asyncio.get_running_loop().create_task(self.transcribe(clip))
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
            code = "CANCELLED" if kind == "cancel" else "CLIP_INCOMPLETE"
            raise P.ProtocolError(code, "clip not completed", request=clip["request"])
        if kind == "ping":
            self.out.send({"type": "pong", "id": msg.get("id")})
        elif kind == "identity":
            self.send_identities()
        elif kind == "status":
            self.out.send({
                "type": "status", "tiers": daemon.tiers(), "lease": daemon.lease_view(),
                "sessions": len(daemon.sessions), "queue": 0,
                "uptime_ms": int((time.monotonic() - daemon.started) * 1000),
                "vram": {"cap_mib": 0, "peak_mib": 0}, "last_load_ms": {"gpu": daemon.opts.reload_ms, "cpu": 0},
            })
        elif kind == "start":
            if self.session or self.clip_task:
                raise P.ProtocolError("SESSION_ALREADY_OPEN", "one session or request per connection")
            params = P.validate_start(msg, daemon.limits)
            if len(daemon.sessions) >= daemon.limits["max_sessions"]:
                raise P.ProtocolError("SERVER_BUSY", "session limit reached", retry_after_ms=1000)
            if params["tier"] == "gpu" and daemon.gpu_state not in ("READY", "BUSY"):
                raise P.ProtocolError("ASR_ENGINE_UNAVAILABLE", "the GPU tier is not ready",
                                      session=params["session"], retry_after_ms=daemon.opts.reload_ms)
            if params["tier"] == "cpu" and not daemon.has_cpu():
                raise P.ProtocolError("ASR_ENGINE_UNAVAILABLE", "no CPU tier", session=params["session"])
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
            params.update(got=0, hash=hashlib.sha256(), began=time.monotonic())
            if params["bytes"] == 0:
                self.clip_task = asyncio.get_running_loop().create_task(self.transcribe(params))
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

    async def transcribe(self, clip: dict[str, Any]) -> None:
        daemon, opts, request = self.daemon, self.daemon.opts, clip["request"]

        def state(phase: str) -> None:
            self.out.send({"type": "state", "request": request, "phase": phase, "tier": clip["tier"],
                           "worker": daemon.gpu_state, "degraded": False, "reason": None})

        try:
            state("QUEUED")
            gpu_ready = daemon.gpu_state in ("READY", "BUSY")
            wanted = clip["tier"] if clip["tier"] != "auto" else ("gpu" if gpu_ready else "cpu")
            tier, fallback_reason = wanted, None
            if wanted == "gpu" and not gpu_ready:
                if not clip["allow_fallback"] or not daemon.has_cpu():
                    raise P.ProtocolError("ASR_ENGINE_UNAVAILABLE", "the GPU tier is not ready",
                                          request=request, retry_after_ms=opts.reload_ms)
                tier, fallback_reason = "cpu", daemon.gpu_reason or "GPU_UNAVAILABLE"
            if tier == "cpu" and not daemon.has_cpu():
                raise P.ProtocolError("ASR_ENGINE_UNAVAILABLE", "no CPU tier", request=request)
            state("DECODING")
            await asyncio.sleep(opts.decode_delay_ms / 1000)
            if tier == "gpu" and daemon.gpu_state not in ("READY", "BUSY"):
                if not clip["allow_fallback"] or not daemon.has_cpu():
                    raise P.ProtocolError("GPU_EVICTED", "a lease took the model during the request",
                                          request=request, retry_after_ms=opts.reload_ms)
                tier, fallback_reason = "cpu", "GPU_EVICTED"
            audio_ms = clip["bytes"] // P.BYTES_PER_MS
            identity = daemon.identities[tier]
            basis = "clip_bounds" if clip["segmentation"] == "none" else "vad_segment_bounds"
            step = audio_ms if clip["segmentation"] == "none" else opts.segment_ms
            segments, text, start = [], "", 0
            while audio_ms - start >= MIN_SEGMENT_MS:
                end = min(audio_ms, start + step)
                piece = P.joint(text, daemon.script[len(segments) % len(daemon.script)]["final"])
                text += piece
                segments.append({
                    "segment": len(segments), "start_ms": start, "end_ms": end, "text": piece, "tier": tier,
                    "model": identity["model"], "identity": identity["digest"],
                    "fallback": fallback_reason is not None, "fallback_reason": fallback_reason,
                    "language": "zh" if clip["language"] == "auto" else clip["language"],
                    "decode_ms": opts.decode_delay_ms, "flags": [],
                })
                start = end
            record = {k: v for k, v in identity.items() if k != "type"}
            runtime = hashlib.sha256((identity["code_sha256"] + identity["lock_sha256"]).encode()).hexdigest()
            self.out.send({
                "type": "result", "request": request, "status": "TRANSCRIBED" if segments else "NO_SPEECH",
                "audio_ms": audio_ms, "pcm_sha256": clip["hash"].hexdigest(), "text": text,
                "timestamp_basis": basis, "segments": segments,
                "identities": {identity["digest"]: record} if segments else {},
                "runtime_sha256": runtime,
                "queue_ms": 0, "decode_ms": opts.decode_delay_ms,
            })
            daemon.log("oneshot", conn=self.id, request=request, tier=tier, model=identity["model"],
                       identity=identity["digest"], audio_ms=audio_ms, decode_ms=opts.decode_delay_ms,
                       segments=len(segments), duration_ms=int((time.monotonic() - clip["began"]) * 1000))
        except P.ProtocolError as exc:
            self.out.send(P.error_message(exc.code, exc.message, **exc.extra))
            daemon.log("error", conn=self.id, request=request, code=exc.code)
        except asyncio.CancelledError:
            self.out.send(P.error_message("CANCELLED", "cancelled by the client", request=request))
        finally:
            self.clip_task = None


async def serve(opts: argparse.Namespace, ready: asyncio.Event | None = None, log_stream: Any = None,
                stop: asyncio.Event | None = None) -> None:
    directory = os.path.dirname(os.path.abspath(opts.socket))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    if opts.new_token and not os.path.exists(opts.token_file):
        P.write_token_file(opts.token_file)
    token = P.read_token_file(opts.token_file)
    scheduler_token = None
    if opts.scheduler_token_file:
        if opts.new_token and not os.path.exists(opts.scheduler_token_file):
            P.write_token_file(opts.scheduler_token_file)
        scheduler_token = P.read_token_file(opts.scheduler_token_file)
    instance = "d-" + secrets.token_hex(3)
    log = P.EventLog(log_stream, instance)
    daemon = Daemon(opts, token, scheduler_token, log, instance)
    if os.path.lexists(opts.socket):
        os.unlink(opts.socket)
    connections: set[asyncio.Task[None]] = set()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        connections.add(task)
        try:
            await Connection(daemon, reader, writer).serve()
        finally:
            connections.discard(task)

    old_umask = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(handle, path=opts.socket)
    finally:
        os.umask(old_umask)
    log("listening", pid=os.getpid())
    if stop is None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stop.set)
    if ready is not None:
        ready.set()
    try:
        await stop.wait()
    finally:
        server.close()
        for task in list(connections):
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)
        try:
            os.unlink(opts.socket)
        except FileNotFoundError:
            pass
        log("stopped", pid=os.getpid())


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="asrnode.fake", description=__doc__.split("\n")[0])
    ap.add_argument("--socket", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--scheduler-token-file")
    ap.add_argument("--new-token", action="store_true", help="create missing token files (mode 0600)")
    ap.add_argument("--script", help='JSON file {"segments":[{"final":"…","draft":"…"}]}')
    ap.add_argument("--segment-ms", type=int, default=2400)
    ap.add_argument("--partial-every-ms", type=int, default=320)
    ap.add_argument("--decode-delay-ms", type=int, default=150)
    ap.add_argument("--consume-rate", type=float, default=0.0, help="process audio at R x real time (0 = unlimited)")
    ap.add_argument("--evict-at-ms", type=int)
    ap.add_argument("--evict-for-ms", type=int, default=5000)
    ap.add_argument("--fail-segment", type=int)
    ap.add_argument("--speech", choices=("level", "always", "never"), default="level",
                    help="what state.speech says: by the audio's loudness, always while a segment has audio, or never")
    ap.add_argument("--no-cpu", "--gpu-only", dest="no_cpu", action="store_true",
                    help="mirror the installed service: one GPU tier, partials from it with `stable`, no fallback")
    ap.add_argument("--gpu-uuid", default=FAKE_GPU_UUID)
    ap.add_argument("--release-ms", type=int, default=50)
    ap.add_argument("--reload-ms", type=int, default=1500)
    ap.add_argument("--max-session-ms", type=int)
    ap.add_argument("--idle-audio-timeout-ms", type=int)
    ap.add_argument("--max-backlog-ms", type=int)
    ap.add_argument("--max-sessions", type=int)
    return ap


def main(argv: list[str] | None = None) -> None:
    asyncio.run(serve(parser().parse_args(argv)))


if __name__ == "__main__":
    main()
