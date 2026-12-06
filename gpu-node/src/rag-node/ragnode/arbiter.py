"""Who may use how much of the V100: one arbiter in front of the card, built on the speech daemon's lease (PROTOCOL.md 8).

The card holds three kinds of tenant:
  speech     the ASR daemon's worker (cap 5,120 MiB, resident). It owns the only lease the card has.
  ours       this daemon's workers: retrieval (resident slice) and parsing (batch, on demand).
  foreign    anything else: the user's own Jupyter training, a stray process. Never killed, never signalled.

Before a worker of ours loads, ``plan(need_mib)`` reads the driver (nvidia-smi, the processes on the card) and answers
  FIT        free memory covers the need plus a margin: load next to speech.
  LEASE      it does not fit, foreign holds nothing, policy allows and the speech daemon is idle: borrow the card under the
             speech daemon's lease (scheduler role), for a bounded time, and give it back when the batch ends.
  BUSY       otherwise; with the reason (FOREIGN when someone else holds memory, NO_ROOM otherwise) and a retry delay.
There is no second lease: our resident slice is accounted here and the whole card is only ever borrowed through the speech
daemon, which reloads its model 5-9 s after the release.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

from . import protocol as P


def card(gpu_uuid=None, run=subprocess.run):
    """{"total","used","free"} MiB and [(pid, mib)] for the card, or None when the driver does not answer."""
    try:
        g = run(["nvidia-smi", "--query-gpu=uuid,memory.total,memory.used", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=15)
        a = run(["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,used_memory", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if g.returncode != 0 or a.returncode != 0:
        return None
    info = None
    for line in g.stdout.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) >= 3 and (not gpu_uuid or p[0] == gpu_uuid):
            info = {"total": float(p[1]), "used": float(p[2]), "free": float(p[1]) - float(p[2])}
            break
    if info is None:
        return None
    apps = []
    for line in a.stdout.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) >= 3 and (not gpu_uuid or p[0] == gpu_uuid):
            try:
                apps.append((int(p[1]), float(p[2])))
            except ValueError:
                continue
    info["apps"] = apps
    return info


def _cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return ""


class Arbiter:
    def __init__(self, config, log, ours=lambda: set(), reader=card, asr_marker="opencode-asr"):
        self.config, self.log, self.ours, self.reader, self.asr_marker = config, log, ours, reader, asr_marker
        self.gpu_uuid = config.get("gpu_uuid")
        self.margin = float(config.get("margin_mib", 768))
        self.foreign_allowance = float(config.get("foreign_allowance_mib", 256))
        asr = config.get("asr") or {}
        self.asr_socket, self.asr_token_file = asr.get("socket"), asr.get("scheduler_token_file")
        self.lease_policy = config.get("lease_policy", "never")  # never | idle
        self.lease = None

    def tenants(self, info):
        ours, speech, foreign = 0.0, 0.0, 0.0
        mine = self.ours()
        for pid, mib in info["apps"]:
            if pid in mine:
                ours += mib
            elif self.asr_marker in _cmdline(pid):
                speech += mib
            else:
                foreign += mib
        return {"ours": ours, "speech": speech, "foreign": foreign}

    def plan(self, need_mib, allow_lease=False):
        info = self.reader(self.gpu_uuid)
        if info is None:
            return {"decision": "BUSY", "reason": "GPU_LOST", "retry_after_ms": 30000}
        t = self.tenants(info)
        view = {"free_mib": round(info["free"]), "need_mib": round(need_mib), **{k + "_mib": round(v) for k, v in t.items()}}
        if info["free"] >= need_mib + self.margin:
            return {"decision": "FIT", **view}
        if t["foreign"] > self.foreign_allowance:
            return {"decision": "BUSY", "reason": "FOREIGN", "retry_after_ms": 60000, **view}
        if allow_lease and self.lease_policy == "idle" and self.asr_socket and info["free"] + t["speech"] >= need_mib + self.margin:
            return {"decision": "LEASE", **view}
        return {"decision": "BUSY", "reason": "NO_ROOM", "retry_after_ms": 30000, **view}

    # -- the speech daemon's lease, scheduler role ------------------------------------------------------------------------
    async def _asr_call(self, request, role="scheduler"):
        token = P.read_token_file(self.asr_token_file)
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(self.asr_socket), 5)
        try:
            # The speech daemon's framing is the same as ours (asrnode/protocol.py): type 'J' + length.
            writer.write(P.encode_json({"type": "hello", "protocol": [1], "token": token, "role": role,
                                        "client": {"name": "rag-arbiter", "version": "0.1.0"}}))
            await writer.drain()
            welcome = json.loads((await asyncio.wait_for(P.read_frame(reader), 10))[1])
            if welcome.get("type") != "welcome":
                return welcome
            writer.write(P.encode_json(request))
            await writer.drain()
            while True:
                kind, body = await asyncio.wait_for(P.read_frame(reader), 30)
                msg = json.loads(body)
                if msg.get("type") in ("lease", "error", "status"):
                    return msg
        finally:
            writer.close()

    async def speech_idle(self):
        status = await self._asr_call({"type": "status"})
        return status.get("type") == "status" and not status.get("sessions") and not status.get("queue") and not status.get("lease")

    async def borrow(self, ttl_ms=600000):
        if not await self.speech_idle():
            return None
        answer = await self._asr_call({"type": "lease_acquire", "gpu_uuid": self.gpu_uuid, "holder": "rag-parse", "ttl_ms": ttl_ms})
        if answer.get("type") == "lease" and answer.get("state") == "GRANTED":
            self.lease = answer["lease"]
            self.log("lease", state="GRANTED", lease=self.lease, ms=answer.get("release_ms"))
            return self.lease
        self.log("lease", state="REFUSED", code=answer.get("code"))
        return None

    async def renew(self, ttl_ms=600000):
        if self.lease:
            answer = await self._asr_call({"type": "lease_renew", "lease": self.lease, "ttl_ms": ttl_ms})
            if answer.get("type") != "lease":
                self.lease = None
            return self.lease

    async def give_back(self):
        if self.lease:
            lease, self.lease = self.lease, None
            try:
                await self._asr_call({"type": "lease_release", "lease": lease})
            finally:
                self.log("lease", state="RELEASED", lease=lease)
