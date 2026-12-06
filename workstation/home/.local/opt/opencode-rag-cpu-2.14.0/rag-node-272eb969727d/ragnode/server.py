"""The retrieval and parsing daemon on the V100: PROTOCOL.md over a Unix socket.

    python -m ragnode.server --config /path/to/config.json

One process owns the socket, the queues, the guard and the arbiter. Models live in worker processes (ragnode.worker):
  retrieval  embedder + reranker, resident (loaded at start, reloaded after a loss), interactive work first;
  parse      the document parser, started for a batch and ended when the queue has been empty for idle_exit_s.
A worker that fails or is ended returns its GPU memory to the driver; the daemon itself never touches the GPU.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import os
import secrets
import shutil
import sys
import time
from pathlib import Path

from . import __version__
from . import protocol as P
from .arbiter import Arbiter
from .guard import CardGuard

INTERACTIVE, BULK = 0, 1
RETRY_S = (5, 10, 20, 40, 60)
BULK_CHUNK = 64


def model_identity(spec):
    """A stable id for what an index was built with: the configured id plus the weights' digest prefix."""
    if spec is None:
        return None
    if spec.get("engine") == "fake" or not (spec.get("path") or spec.get("gguf")):
        return spec.get("id", "fake")
    h = hashlib.sha256()
    if spec.get("gguf"):  # a GGUF network: its file (size + first MiB), and the tokenizer that makes its ids
        st = os.stat(spec["gguf"])
        h.update(f"{os.path.basename(spec['gguf'])}:{st.st_size}".encode())
        with open(spec["gguf"], "rb") as f:
            h.update(f.read(1 << 20))
    for name in sorted(os.listdir(spec["path"])) if spec.get("path") else ():
        if name.endswith(".safetensors") or name == "pytorch_model.bin":
            st = os.stat(os.path.join(spec["path"], name))
            h.update(f"{name}:{st.st_size}".encode())
            with open(os.path.join(spec["path"], name), "rb") as f:
                h.update(f.read(1 << 20))
    for k in ("profile", "max_len", "dim"):
        h.update(f"{k}={spec.get(k)}".encode())
    return f"{spec['id']}#{h.hexdigest()[:12]}"


def parser_identity(spec):
    """Bind parse checkpoints to the complete parser assets and decoding settings."""
    if not spec or spec.get("backend") == "fake":
        return (spec or {}).get("id")
    h = hashlib.sha256()
    h.update(Path(__file__).with_name("native.py").read_bytes())
    h.update(Path(__file__).with_name("parse.py").read_bytes())
    h.update(Path(__file__).with_name("word_geometry.py").read_bytes())
    h.update(Path(__file__).with_name("geometry.py").read_bytes())
    settings = {k: spec.get(k) for k in ("id", "backend", "vlm_kind", "engine", "parallel", "ctx_per_slot",
                                           "max_table_tokens", "max_new_tokens", "layout_threshold", "dpi", "word_geometry", "visual_review")}
    h.update(json.dumps(settings, sort_keys=True, separators=(",", ":")).encode())
    sources = [(key, spec.get(key)) for key in ("layout_path", "path", "gguf", "mmproj", "llama_server")]
    for role in ("word_geometry", "visual_review"):
        auxiliary = spec.get(role) or {}
        sources += [(role + "_" + key, auxiliary.get(key)) for key in ("path", "det_path", "rec_path")]
    for key, value in sources:
        if not value:
            continue
        root = Path(value)
        files = sorted(p for p in root.iterdir() if p.is_file()) if root.is_dir() else [root]
        for file in files:
            h.update(f"{key}/{file.name}\0{file.stat().st_size}\0".encode())
            with file.open("rb") as stream:
                while chunk := stream.read(4 << 20):
                    h.update(chunk)
    return f"{spec['id']}#{h.hexdigest()[:16]}"


class Worker:
    """A ragnode.worker process and its one-request-at-a-time pipe, fed from a priority queue."""

    def __init__(self, daemon, role, spec):
        self.daemon, self.role, self.spec = daemon, role, spec
        self.proc, self.state, self.reason = None, "UNLOADED", None
        self.queue = asyncio.PriorityQueue()
        self.counter = itertools.count()
        self.pump_task = None
        self.load_ms, self.last_used = None, time.monotonic()
        self.attempt = 0
        self.inflight = None
        self.stop_lock = asyncio.Lock()

    @property
    def pid(self):
        return self.proc.pid if self.proc and self.proc.returncode is None else None

    async def start(self):
        async with self.daemon.admission:
            aligner = getattr(self.daemon, "aligner", None)
            if self.role == "parse" and aligner and aligner.proc and not self.daemon.align_active:
                await aligner.stop(reason="IDLE")
            if self.daemon.guard.state != "OK":
                return False
            plan = self.daemon.arbiter.plan(float(self.spec.get("cap_mib", 4096)))
            if plan["decision"] != "FIT":
                self.state, self.reason = "GPU_BUSY", plan.get("reason")
                return False
            try:
                return await self._start_admitted()
            except (OSError, ConnectionError, asyncio.TimeoutError, P.ProtocolError):
                await self.stop(reason="WORKER_ERROR")
                self.state, self.reason = "ERROR", "WORKER_ERROR"
                return False

    async def _start_admitted(self):
        env = dict(os.environ)
        env.update(self.daemon.config.get("worker_env", {}))
        env["RAGNODE_PARENT_PID"] = str(os.getpid())
        self.state, self.reason = "LOADING", None
        self.proc = await asyncio.create_subprocess_exec(self.spec.get("python", sys.executable), "-B", "-m", "ragnode.worker", stdin=asyncio.subprocess.PIPE,
                                                         stdout=asyncio.subprocess.PIPE, env=env, cwd=self.daemon.code_dir,
                                                         limit=P.LIMITS["max_json_bytes"] * 2)
        began = time.monotonic()
        out = await self._roundtrip({"type": "load", "role": self.role, "spec": self.spec}, timeout=600)
        if out.get("type") != "loaded":
            await self.stop(reason=out.get("code", "LOAD_FAILED"))
            self.state = "ERROR"
            return False
        self.load_ms = round((time.monotonic() - began) * 1000)
        self.state, self.attempt = "READY", 0
        self.pump_task = asyncio.ensure_future(self._pump())
        self.daemon.log("worker", tier=self.role, state="READY", load_ms=self.load_ms)
        return True

    async def _roundtrip(self, msg, timeout):
        msg = dict(msg, rid=secrets.token_hex(4))
        self.proc.stdin.write(P.encode_json(msg))
        await self.proc.stdin.drain()
        frame = await asyncio.wait_for(P.read_frame(self.proc.stdout), timeout)
        if frame is None:
            raise ConnectionError("worker ended")
        return json.loads(frame[1])

    async def call(self, msg, priority, timeout):
        fut = asyncio.get_running_loop().create_future()
        await self.queue.put((priority, next(self.counter), msg, fut, timeout))
        return await fut

    async def _pump(self):
        while True:
            priority, _, msg, fut, timeout = await self.queue.get()
            if fut.cancelled():
                continue
            self.inflight = fut
            try:
                out = await self._roundtrip(msg, timeout)
                self.last_used = time.monotonic()
                if not fut.done():
                    fut.set_result(out)
                if out.get("type") == "error" and out.get("code") in ("GPU_LOST", "GPU_OOM"):
                    self.daemon.worker_failed(self, out["code"])
            except Exception as exc:  # the worker died or hung: it is ended and every waiter told
                if not fut.done():
                    fut.set_result({"type": "error", "code": "DEADLINE" if isinstance(exc,asyncio.TimeoutError) else "WORKER_ERROR", "error": type(exc).__name__})
                self.daemon.worker_failed(self, "DEADLINE" if isinstance(exc,asyncio.TimeoutError) else "WORKER_ERROR")
                return
            finally:
                if self.inflight is fut:
                    self.inflight = None

    def fail_waiting(self, code):
        while not self.queue.empty():
            _, _, _, fut, _ = self.queue.get_nowait()
            if not fut.done():
                fut.set_result({"type": "error", "code": code})

    async def stop(self, reason="STOPPED"):
        async with self.stop_lock:
            await self._stop_locked(reason)

    async def _stop_locked(self, reason):
        self.state = "STOPPING"
        if self.inflight is not None and not self.inflight.done():
            self.inflight.set_result({"type":"error", "code":reason if reason in P.ERRORS else "MODEL_LOADING"})
        if self.pump_task:
            self.pump_task.cancel()
            self.pump_task = None
        if self.proc and self.proc.returncode is None:
            try:
                urgent = reason in ("CLIENT_CANCELLED","GPU_LOST")
                if urgent:
                    self.proc.terminate()
                else:
                    self.proc.stdin.close()
                await asyncio.wait_for(self.proc.wait(), 2 if urgent else 10)
            except (asyncio.TimeoutError, ProcessLookupError, BrokenPipeError, ConnectionResetError):
                try:
                    self.proc.kill()
                    await self.proc.wait()
                except ProcessLookupError:
                    pass
        self.proc = None
        self.state, self.reason = "UNLOADED", reason
        self.fail_waiting(reason if reason in P.ERRORS else "MODEL_LOADING")


class ParseJob:
    def __init__(self, job_id, path, pages, size, request_key=None, sha256=None, parser_id=None, mode="ocr"):
        self.id, self.path, self.pages, self.size = job_id, path, pages, size
        self.request_key, self.sha256 = request_key, sha256
        self.parser_id = parser_id
        self.mode, self.native, self.intent = mode, None, ""
        self.state, self.reason, self.result_path = "QUEUED", None, None
        self.created, self.started, self.finished = time.time(), None, None
        self.page_count = None
        self.retry_at = 0

    def view(self):
        return {"job": self.id, "state": self.state, "reason": self.reason, "pages": self.page_count, "bytes": self.size,
                "queued_s": round((self.started or time.time()) - self.created, 1),
                "parse_s": round((self.finished or time.time()) - self.started, 1) if self.started else None,
                "retry_after_ms": max(0,round((self.retry_at-time.time())*1000))}


class Daemon:
    def __init__(self, config, log, code_dir):
        self.config, self.log, self.code_dir = config, log, code_dir
        self.started = time.monotonic()
        self.instance = "r-" + secrets.token_hex(3)
        self.tokens = {"client": P.read_token_file(os.path.expanduser(config["tokens"]["client"]))}
        rt = config["retrieval"]
        self.retrieval_spec = dict(rt, pacing=config.get("pacing", {}))
        self.identity = {"embedder": model_identity(rt.get("embedder")), "reranker": model_identity(rt.get("reranker"))}
        self.retrieval = Worker(self, "retrieval", self.retrieval_spec)
        pc = config.get("parse")
        self.parse_spec = dict(pc, pacing=config.get("pacing", {})) if pc else None
        self.parser = Worker(self, "parse", self.parse_spec) if pc else None
        self.parse_identity = parser_identity((pc or {}).get("parser"))
        self.jobs, self.job_order, self.parse_requests = {}, [], {}
        self.parse_wake = asyncio.Event()
        self.parse_dir = Path(os.path.expanduser((pc or {}).get("work_dir", "/tmp/ragnode-parse")))
        g = config.get("guard", {})
        self.guard = CardGuard(config.get("gpu_uuid"), self._guard_log, self._guard_changed,
                               limit_c=g.get("limit_c", 86), resume_c=g.get("resume_c", 80), interval_s=g.get("interval_s", 10),
                               memory_limit_c=g.get("memory_limit_c", 84), memory_resume_c=g.get("memory_resume_c", 78),
                               fast_interval_s=g.get("fast_interval_s", 2), fast_above_c=g.get("fast_above_c", 75),
                               command=g.get("command"))
        self.arbiter = Arbiter(config, log, ours=self.our_pids, reader=self._card_reader())
        self.tasks = []
        self.speech_active = 0
        self.admission, self.align_lock = asyncio.Lock(), asyncio.Lock()
        self.align_active = 0
        align = config.get("alignment")
        self.aligner = Worker(self, "align", dict(align, pacing=config.get("pacing", {}))) if align else None
        self.align_identity = parser_identity(align) if align else None
        from .vector_cache import VectorCache
        self.vector_cache = VectorCache()
        self.connections = 0
        self.upload_slots = asyncio.Semaphore(P.LIMITS['max_binary_uploads'])
        e = rt.get('embedder') or {}
        self.embedding_dim = e.get('dim')
        if not self.embedding_dim and e.get('path'):
            metadata = json.loads((Path(e['path']) / 'config.json').read_text())
            self.embedding_dim = metadata.get('hidden_size') or metadata.get('text_config', {}).get('hidden_size')

    def _card_reader(self):
        fake = self.config.get("fake_card")
        if fake:
            return lambda uuid: dict(fake, apps=[tuple(a) for a in fake.get("apps", [])])
        from .arbiter import card
        return card

    def _guard_log(self, event, **fields):
        allowed = {k: v for k, v in fields.items() if k in P.LOG_KEYS}
        self.log(event, **allowed)

    def our_pids(self):
        """Our workers and their children (the parse worker's llama-server)."""
        pids = {p for p in (self.retrieval.pid, self.parser.pid if self.parser else None, self.aligner.pid if self.aligner else None) if p}
        for pid in list(pids):
            try:
                with open(f"/proc/{pid}/task/{pid}/children") as f:
                    pids.update(int(x) for x in f.read().split())
            except OSError:
                pass
        return pids

    def _guard_changed(self, state):
        self.log("guard", state=state)
        if state == "LOST":
            for w in (self.retrieval, self.parser, self.aligner):
                if w is not None and w.proc is not None:
                    asyncio.ensure_future(w.stop(reason="GPU_LOST"))
        elif state == "OK":
            self.kick()

    def kick(self):
        for t in self.tasks:
            if getattr(t, "_ragnode_wake", None):
                t._ragnode_wake.set()

    def spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task

    async def start(self):
        self.parse_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._recover_parse_jobs()
        self.spawn(self.guard.run())
        await asyncio.wait_for(self.guard.ready.wait(), 30)
        self.spawn(self._keep_retrieval())
        if self.parser:
            self.spawn(self._parse_loop())
            self.spawn(self._sweep_results())
        if self.aligner:
            self.spawn(self._align_idle())

    async def _align_idle(self):
        while True:
            await asyncio.sleep(5)
            async with self.admission:
                if self.aligner.proc and not self.align_active and time.monotonic() - self.aligner.last_used > 30:
                    await self.aligner.stop(reason="IDLE")

    async def align(self, msg, pcm):
        import base64
        if not self.aligner:
            raise P.ProtocolError("UNSUPPORTED_OPERATION", "word alignment is not configured")
        if not pcm or len(pcm) % 2 or len(pcm) > 30 * 32000 or msg.get("bytes") != len(pcm) or msg.get("sha256") != hashlib.sha256(pcm).hexdigest():
            raise P.ProtocolError("CHECKSUM_MISMATCH", "alignment takes at most 30 seconds of 16kHz mono PCM")
        text = msg.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 4000 or msg.get("language") not in ("Chinese", "English"):
            raise P.ProtocolError("BAD_MESSAGE", "need transcript and language Chinese or English")
        if msg.get("expect") is not None and msg["expect"] != self.align_identity:
            raise P.ProtocolError("MODEL_MISMATCH", model=self.align_identity)
        if self.align_active >= 4:
            raise P.ProtocolError("QUEUE_FULL", retry_after_ms=1000)
        self.align_active += 1
        try:
            async with self.align_lock:
                if self.aligner.proc is None and not await self.aligner.start():
                    raise P.ProtocolError("GPU_BUSY", retry_after_ms=30000)
                err = self.unavailable(self.aligner)
                if err:
                    raise err
                result = await self.aligner.call({"type": "align", "pcm": base64.b64encode(pcm).decode(), "text": text,
                                                   "language": msg["language"]}, BULK, 120)
                if result.get("type") != "alignment":
                    raise P.ProtocolError(result.get("code") if result.get("code") in P.ERRORS else "WORKER_ERROR")
                return {**result, "model": self.align_identity, "pcm_sha256": msg["sha256"],
                        "transcript_sha256": hashlib.sha256(text.encode()).hexdigest(),
                        "uncertainty": "Alignment follows the supplied transcript; it does not verify the words were spoken."}
        finally:
            self.align_active -= 1

    # -- retrieval worker lifecycle ----------------------------------------------------------------------------------------
    def worker_failed(self, worker, code):
        self.log("worker_failed", tier=worker.role, code=code)
        asyncio.ensure_future(worker.stop(reason=code))
        self.guard.poke()

    async def _keep_retrieval(self):
        need = float(self.config["retrieval"].get("cap_mib", 4096))
        while True:
            w = self.retrieval
            if w.proc is None and self.guard.state == "OK":
                plan = self.arbiter.plan(need)
                if plan["decision"] == "FIT":
                    ok = await w.start()
                    if not ok:
                        w.attempt += 1
                else:
                    w.state, w.reason = "GPU_BUSY", plan.get("reason")
                    self.log("plan", tier="retrieval", reason=plan.get("reason"), free_mib=plan.get("free_mib"),
                             need_mib=plan.get("need_mib"), foreign_mib=plan.get("foreign_mib"))
                    w.attempt += 1
            await asyncio.sleep(RETRY_S[min(w.attempt, len(RETRY_S) - 1)] if w.proc is None else 2)

    def tier_state(self, worker):
        if worker is None:
            return None
        if self.guard.state == "HOT":
            return "GPU_HOT"
        if self.guard.state == "LOST":
            return "GPU_LOST"
        return worker.state

    def unavailable(self, worker):
        state = self.tier_state(worker)
        if state in ("READY", "BUSY"):
            return None
        code = {"GPU_HOT": "GPU_HOT", "GPU_LOST": "GPU_LOST", "GPU_BUSY": "GPU_BUSY", "LEASED": "LEASED"}.get(state, "MODEL_LOADING")
        return P.ProtocolError(code, retry_after_ms=10000 if code == "GPU_HOT" else 30000, state=state,
                               reason=worker.reason if isinstance(worker.reason, str) else None)

    # -- requests -----------------------------------------------------------------------------------------------------
    def status(self):
        w = self.retrieval
        tiers = [{"tier": "retrieval", "state": self.tier_state(w), "reason": w.reason, "load_ms": w.load_ms,
                  "embedder": self.identity["embedder"], "reranker": self.identity["reranker"], "queue": w.queue.qsize()}]
        if self.parser:
            tiers.append({"tier": "parse", "state": self.tier_state(self.parser) if self.parser.proc else "UNLOADED",
                          "reason": self.parser.reason, "parser": self.parse_identity,
                          "queue": sum(1 for j in self.jobs.values() if j.state in ("QUEUED", "WAITING_GPU", "RUNNING"))})
        if self.aligner:
            tiers.append({"tier": "align", "state": self.tier_state(self.aligner), "model": self.align_identity,
                          "queue": self.align_active, "load_ms": self.aligner.load_ms})
        return {"type": "status", "server": {"name": "opencode-rag", "version": __version__, "instance": self.instance},
                "uptime_ms": round((time.monotonic() - self.started) * 1000), "tiers": tiers, "guard": self.guard.view(),
                "lease": self.arbiter.lease, "speech_active": self.speech_active, "align_active": self.align_active,
                "vector_cache": self.vector_cache.status()}

    async def embed(self, msg):
        texts = P.validate_texts(msg)
        kind = msg.get("kind", "passage")
        if kind not in ("query", "passage"):
            raise P.ProtocolError("BAD_MESSAGE", "kind is query or passage")
        expect = msg.get("expect")
        if expect is not None and expect != self.identity["embedder"]:
            raise P.ProtocolError("MODEL_MISMATCH", model=self.identity["embedder"])
        err = self.unavailable(self.retrieval)
        if err:
            raise err
        bulk = kind == "passage" and len(texts) > 4
        task_text = self.task_text(msg.get("task"), "embed")
        began = time.monotonic()
        vectors = []
        for start in range(0, len(texts), BULK_CHUNK if bulk else len(texts) or 1):
            out = await self.retrieval.call({"type": "embed", "texts": texts[start:start + BULK_CHUNK] if bulk else texts, "kind": kind,
                                             "bulk": bulk, "task_text": task_text}, BULK if bulk else INTERACTIVE, timeout=300)
            if out.get("type") != "vectors":
                raise P.ProtocolError(out.get("code") if out.get("code") in P.ERRORS else "INTERNAL")
            vectors.append(out["vectors"])
            if not bulk:
                break
        if len(vectors) == 1:
            packed = vectors[0]
        else:
            import base64
            packed = {"n": sum(v["n"] for v in vectors), "dim": vectors[0]["dim"],
                      "f16": base64.b64encode(b"".join(base64.b64decode(v["f16"]) for v in vectors)).decode()}
        self.log("embed", kind=kind, n=len(texts), ms=round((time.monotonic() - began) * 1000))
        return {"type": "vectors", "model": self.identity["embedder"], "vectors": packed,
                "ms": round((time.monotonic() - began) * 1000)}

    async def rerank(self, msg):
        query = msg.get("query")
        if not isinstance(query, str) or len(query) > P.LIMITS["max_query_chars"]:
            raise P.ProtocolError("BAD_MESSAGE", "query must be a string of at most max_query_chars")
        texts = P.validate_texts(msg, limit_key="max_rerank_texts")
        expect = msg.get("expect")
        if expect is not None and expect != self.identity["reranker"]:
            raise P.ProtocolError("MODEL_MISMATCH", model=self.identity["reranker"])
        if self.identity["reranker"] is None:
            raise P.ProtocolError("MODEL_MISMATCH", "no reranker configured")
        err = self.unavailable(self.retrieval)
        if err:
            raise err
        began = time.monotonic()
        within = msg.get("within_ms")
        timeout = max(0.5, float(within) / 1000) if isinstance(within, (int, float)) else 60
        try:
            out = await asyncio.wait_for(self.retrieval.call({"type": "rerank", "query": query, "texts": texts,
                                                              "task_text": self.task_text(msg.get("task"), "rerank")}, INTERACTIVE, timeout=120), timeout)
        except asyncio.TimeoutError:
            raise P.ProtocolError("DEADLINE") from None
        if out.get("type") != "scores":
            raise P.ProtocolError(out.get("code") if out.get("code") in P.ERRORS else "INTERNAL")
        self.log("rerank", pairs=len(texts), ms=round((time.monotonic() - began) * 1000))
        return {"type": "scores", "model": self.identity["reranker"], "scores": out["scores"], "ms": round((time.monotonic() - began) * 1000)}

    def task_text(self, task, op):
        from_config = (self.config.get("tasks") or {}).get(task or "memory") or {}
        return from_config.get(op)

    # -- parsing ------------------------------------------------------------------------------------------------------
    def _persist_parse_job(self, job):
        if job.request_key is None:
            return  # legacy jobs keep the v1.0 lifecycle
        directory = self.parse_dir / job.id
        data = {"schema": 1, "job": job.id, "request_key": job.request_key, "sha256": job.sha256, "parser": job.parser_id,
                "pages": job.pages, "size": job.size, "input": Path(job.path).name,
                "state": job.state, "reason": job.reason, "created": job.created,
                "started": job.started, "finished": job.finished, "page_count": job.page_count,
                "tries": getattr(job, "tries", 0), "retry_at":job.retry_at, "mode": job.mode, "intent":job.intent}
        tmp = directory / "job.json.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, directory / "job.json")
        dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def _recover_parse_jobs(self):
        for directory in self.parse_dir.iterdir():
            meta = directory / "job.json"
            if not directory.is_dir() or not meta.is_file():
                continue  # preserve legacy/unknown files; their ownership is not established
            try:
                data = json.loads(meta.read_text())
                job_id, key, sha, name = data["job"], data["request_key"], data["sha256"], data["input"]
                if (data.get("schema") != 1 or directory.name != job_id or not job_id.startswith("j-")
                        or not isinstance(key, str) or not P.ID_RE.fullmatch(key) or key in self.parse_requests
                        or not isinstance(sha, str) or len(sha) != 64 or name not in ("input.pdf", "input.png", "input.jpg")):
                    raise ValueError("invalid checkpoint")
                parser_id = data["parser"]
                if not isinstance(parser_id, str) or not parser_id:
                    raise ValueError("invalid parser identity")
                job = ParseJob(job_id, str(directory / name), data.get("pages"), data["size"], key, sha, parser_id)
                job.mode = data.get("mode", "ocr")
                job.intent = data.get("intent", "")
                if not isinstance(job.intent, str) or len(job.intent) > 2000:
                    raise ValueError("invalid review intent")
                if job.mode not in ("auto", "text", "ocr", "words", "review"):
                    raise ValueError("invalid parse mode")
                job.created, job.started, job.finished = data["created"], data.get("started"), data.get("finished")
                job.state, job.reason, job.page_count = data["state"], data.get("reason"), data.get("page_count")
                job.tries = data.get("tries", 0)
                job.retry_at = data.get("retry_at", 0)
                result = directory / "result.json"
                if result.is_file():
                    saved = json.loads(result.read_text())
                    if not isinstance(saved.get("pages"), list):
                        raise ValueError("invalid result")
                    job.state, job.reason, job.result_path = "DONE", None, str(result)
                    job.page_count, job.finished = len(saved["pages"]), job.finished or time.time()
                elif job.state in ("QUEUED", "WAITING_GPU", "RUNNING"):
                    if job.parser_id != self.parse_identity:
                        job.state, job.reason, job.finished = "FAILED", "RECOVERY_MODEL_MISMATCH", time.time()
                    elif not Path(job.path).is_file():
                        job.state, job.reason, job.finished = "FAILED", "RECOVERY_INPUT_MISSING", time.time()
                    elif hashlib.sha256(Path(job.path).read_bytes()).hexdigest() != sha:
                        job.state, job.reason, job.finished = "FAILED", "RECOVERY_CHECKSUM_MISMATCH", time.time()
                    else:
                        job.state, job.reason, job.started = "QUEUED", "RECOVERED", None
                elif job.state == "DONE":
                    job.state, job.reason, job.finished = "FAILED", "RECOVERY_RESULT_MISSING", time.time()
                elif job.state not in ("FAILED", "CANCELLED"):
                    raise ValueError("invalid state")
                self._persist_parse_job(job)
                self.jobs[job.id] = job
                self.parse_requests[key] = job.id
                self.job_order.append(job.id)
                self.log("parse_recovery", job=job.id, state=job.state, reason=job.reason)
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                self.log("parse_recovery", state="ERROR")

    async def parse_submit(self, msg, data):
        if not self.parser:
            raise P.ProtocolError("UNSUPPORTED_FORMAT", "parsing is not configured")
        if msg.get("expect_parser") is not None and msg["expect_parser"] != self.parse_identity:
            raise P.ProtocolError("MODEL_MISMATCH", model=self.parse_identity)
        if data is None or not (data.startswith(b"%PDF") or data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff"):
            raise P.ProtocolError("UNSUPPORTED_FORMAT", "a PDF, PNG or JPEG is expected")
        pages = msg.get("pages")
        if pages is not None and not (isinstance(pages, list) and 0 < len(pages) <= P.LIMITS["max_pages"]
                                      and all(type(p) is int and p > 0 for p in pages)):
            raise P.ProtocolError("BAD_MESSAGE", "pages is a bounded list of 1-based page numbers")
        request_key = msg.get("request_key")
        mode = msg.get("mode", "ocr")
        if mode not in ("auto", "text", "ocr", "words", "review"):
            raise P.ProtocolError("BAD_MESSAGE", "mode is auto, text or ocr")
        if mode == "auto":
            mode = "ocr"  # legacy alias: full GPU processing, never a native-text shortcut
        if mode == "words" and (self.parse_spec.get("parser", {}).get("backend") != "layout-vlm" or not isinstance(pages, list) or len(pages) != 1):
            raise P.ProtocolError("UNSUPPORTED_OPERATION", "word geometry needs configured assets and one selected page")
        intent = msg.get("intent", "")
        if not isinstance(intent, str) or len(intent) > 2000:
            raise P.ProtocolError("BAD_MESSAGE", "review intent must be at most 2000 characters")
        if mode == "review" and (not self.parse_spec["parser"].get("visual_review") or (data.startswith(b"%PDF") and pages is None) or (pages is not None and len(pages)>4)):
            raise P.ProtocolError("UNSUPPORTED_OPERATION", "visual review needs a configured pixel model and at most four pages")
        declared_sha = msg.get("sha256")
        if request_key is not None and (not isinstance(request_key, str) or not P.ID_RE.fullmatch(request_key)):
            raise P.ProtocolError("BAD_MESSAGE", "invalid request_key")
        if request_key is not None and (not isinstance(declared_sha, str) or len(declared_sha) != 64):
            raise P.ProtocolError("BAD_MESSAGE", "request_key requires sha256")
        if "bytes" in msg and (type(msg["bytes"]) is not int or msg["bytes"] != len(data)):
            raise P.ProtocolError("CHECKSUM_MISMATCH", "declared size differs from upload")
        actual_sha = hashlib.sha256(data).hexdigest()
        if declared_sha is not None and declared_sha != actual_sha:
            raise P.ProtocolError("CHECKSUM_MISMATCH", "upload digest differs")
        if request_key in self.parse_requests:
            job = self.jobs[self.parse_requests[request_key]]
            if job.sha256 != actual_sha or job.pages != pages or job.parser_id != self.parse_identity or job.mode != mode or job.intent != intent:
                raise P.ProtocolError("IDEMPOTENCY_CONFLICT", "request_key was used for another document or page selection")
            return {"type": "parse_job", **job.view(), "parser": job.parser_id, "sha256": job.sha256, "reused": True}
        queued = sum(1 for j in self.jobs.values() if j.state in ("QUEUED", "WAITING_GPU", "RUNNING"))
        if queued >= P.LIMITS["max_parse_queue"]:
            raise P.ProtocolError("QUEUE_FULL", retry_after_ms=60000)
        job_id = "j-" + secrets.token_hex(6)
        d = self.parse_dir / job_id
        d.mkdir(mode=0o700)
        ext = ".pdf" if data.startswith(b"%PDF") else (".png" if data[:4] == b"\x89PNG" else ".jpg")
        path = d / ("input" + ext)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        job = ParseJob(job_id, str(path), pages, len(data), request_key, actual_sha, self.parse_identity, mode)
        job.intent = intent
        self._persist_parse_job(job)
        self.jobs[job_id] = job
        if request_key is not None:
            self.parse_requests[request_key] = job_id
        self.job_order.append(job_id)
        self.parse_wake.set()
        self.log("parse_submit", job=job_id, bytes=len(data))
        return {"type": "parse_job", **job.view(), "parser": self.parse_identity, "sha256": actual_sha, "reused": False}

    def parse_status(self, msg):
        job = self.jobs.get(msg.get("job"))
        if job is None:
            raise P.ProtocolError("NO_JOB")
        return {"type": "parse_job", **job.view(), "parser": job.parser_id}

    def parse_result(self, msg):
        job = self.jobs.get(msg.get("job"))
        if job is None:
            raise P.ProtocolError("NO_JOB")
        if job.state != "DONE":
            return {"type": "parse_job", **job.view()}
        result = json.loads(Path(job.result_path).read_text())
        # Keyed results stay available through the TTL, even if an old client
        # asks to drop: a lost reply must not cause duplicate GPU work.
        if msg.get("drop", True) and job.request_key is None:
            self._drop(job)
        return {"type": "parse_result", "job": job.id, "parser": job.parser_id, "sha256": job.sha256, **result}

    async def parse_cancel(self, msg):
        job = self.jobs.get(msg.get("job"))
        if job is None:
            raise P.ProtocolError("NO_JOB")
        if job.state in ("QUEUED", "WAITING_GPU"):
            job.state, job.reason, job.finished = "CANCELLED", "CLIENT_CANCELLED", time.time()
            self._persist_parse_job(job)
            try:
                os.unlink(job.path)
            except FileNotFoundError:
                pass
            self.log("parse_cancel", job=job.id, state=job.state)
            return {"type": "parse_job", **job.view(), "cancelled": True}
        if job.state == "RUNNING":
            job.state, job.reason, job.finished = "CANCELLED", "CLIENT_CANCELLED", time.time()
            self._persist_parse_job(job)
            native_proc = getattr(job, "native_proc", None)
            if native_proc is not None and native_proc.returncode is None:
                native_proc.kill()
                await native_proc.wait()
            if job.mode != "text":
                await self.parser.stop(reason="CLIENT_CANCELLED")
            Path(job.path).unlink(missing_ok=True)
            self.log("parse_cancel", job=job.id, state=job.state)
            return {"type":"parse_job", **job.view(), "cancelled":True}
        return {"type": "parse_job", **job.view(), "cancelled": False}

    def _drop(self, job):
        shutil.rmtree(self.parse_dir / job.id, ignore_errors=True)
        self.jobs.pop(job.id, None)
        if job.request_key is not None and self.parse_requests.get(job.request_key) == job.id:
            self.parse_requests.pop(job.request_key, None)
        if job.id in self.job_order:
            self.job_order.remove(job.id)

    async def _sweep_results(self):
        ttl = float(self.config["parse"].get("result_ttl_s", 3600))
        while True:
            now = time.time()
            for job in list(self.jobs.values()):
                if (job.state in ("DONE", "FAILED", "CANCELLED") and job.finished and now - job.finished > ttl
                        and not (job.reason or "").startswith("RECOVERY_")):
                    self._drop(job)
            await asyncio.sleep(60)

    async def _parse_loop(self):
        pc = self.config["parse"]
        need, idle_exit = float(pc.get("cap_mib", 6144)), float(pc.get("idle_exit_s", 120))
        while True:
            pending = [self.jobs[j] for j in self.job_order if j in self.jobs and self.jobs[j].state in ("QUEUED", "WAITING_GPU") and self.jobs[j].retry_at <= time.time()]
            w = self.parser
            if not pending:
                if w.proc is not None and time.monotonic() - w.last_used > idle_exit:
                    await w.stop(reason="IDLE")
                    await self.arbiter.give_back()
                self.parse_wake.clear()
                try:
                    retry_times=[j.retry_at for j in self.jobs.values() if j.state in ('QUEUED','WAITING_GPU') and j.retry_at>time.time()]
                    wait=min(15,max(.05,min(retry_times)-time.time())) if retry_times else 15
                    await asyncio.wait_for(self.parse_wake.wait(), wait)
                except asyncio.TimeoutError:
                    pass
                continue
            # Inspect native PDFs before card admission or model loading. Each
            # inspection is an isolated, timed process; only this queue drives it.
            job = pending[0]
            if job.mode in ("text", "ocr") and job.native is None:
                job.state, job.started = "RUNNING", time.time()
                self._persist_parse_job(job)
                if not job.path.endswith(".pdf"):
                    if job.mode in ("text", "words"):
                        job.state, job.reason, job.finished = "FAILED", "UNSUPPORTED_FORMAT", time.time()
                        self._persist_parse_job(job)
                        continue
                    job.native = {"pages": []}
                else:
                    command = [sys.executable, "-B", "-m", "ragnode.native", job.path, json.dumps(job.pages)]
                    proc = await asyncio.create_subprocess_exec(*command, cwd=self.code_dir, stdout=asyncio.subprocess.PIPE,
                                    stderr=asyncio.subprocess.DEVNULL, limit=P.LIMITS["max_json_bytes"],
                                    env={**os.environ,"RAGNODE_PARENT_PID":str(os.getpid())})
                    job.native_proc = proc
                    try:
                        raw, _ = await asyncio.wait_for(proc.communicate(), 100 if job.mode == "words" else 60)
                        if proc.returncode or len(raw) > P.LIMITS["max_json_bytes"]:
                            raise ValueError("native extraction failed")
                        job.native = json.loads(raw)
                    except (asyncio.TimeoutError, ValueError):
                        if proc.returncode is None:
                            proc.kill()
                            await proc.wait()
                        if job.state == "CANCELLED":
                            continue
                        if job.mode == "text":
                            job.state, job.reason, job.finished = "FAILED", "PARSE_FAILED", time.time()
                            self._persist_parse_job(job)
                            continue
                        job.native = {"pages":[], "status":"NATIVE_AUXILIARY_UNAVAILABLE"}
                    finally:
                        job.native_proc = None
                if job.state == "CANCELLED":
                    continue
                if job.mode == "text":
                    self._finish_parse(job, job.native)
                    continue
                job.state, job.started = "QUEUED", None
                self._persist_parse_job(job)
            if job.mode == "review":
                job.state,job.reason,job.finished="FAILED","VISUAL_VERIFICATION_UNAVAILABLE",time.time()
                self._persist_parse_job(job)
                continue
            spec=self.parse_spec
            if self.speech_active:
                await asyncio.sleep(.1)
                continue
            if w.spec != spec:
                await w.stop(reason="PIPELINE_SWITCH")
                w.spec = spec
            need = float(spec.get("cap_mib", 7000))
            if self.guard.state != "OK":
                for j in pending:
                    j.state, j.reason = "WAITING_GPU", "GPU_" + self.guard.state
                await asyncio.sleep(5)
                continue
            if w.proc is None:
                plan = self.arbiter.plan(need, allow_lease=bool(pc.get("bulk_lease")))
                if plan["decision"] == "LEASE":
                    if await self.arbiter.borrow(ttl_ms=int(pc.get("lease_ttl_ms", 600000))):
                        await asyncio.sleep(2)
                        plan = self.arbiter.plan(need)
                if plan["decision"] != "FIT":
                    for j in pending:
                        if j.state in ("QUEUED", "WAITING_GPU"):
                            j.state, j.reason = "WAITING_GPU", plan.get("reason")
                    self.log("plan", tier="parse", reason=plan.get("reason"), free_mib=plan.get("free_mib"), need_mib=plan.get("need_mib"),
                             foreign_mib=plan.get("foreign_mib"))
                    await asyncio.sleep(plan.get("retry_after_ms", 30000) / 1000)
                    continue
                if not await w.start():
                    if job.state not in ("QUEUED", "WAITING_GPU"):
                        continue
                    job.tries = getattr(job,"tries",0)+1
                    job.reason = w.reason if w.reason in P.ERRORS else "WORKER_ERROR"
                    job.state = "FAILED" if job.tries >= 3 else "WAITING_GPU"
                    job.finished = time.time() if job.state == "FAILED" else None
                    job.retry_at = time.time()+float(pc.get("retry_base_s",30))*job.tries
                    self._persist_parse_job(job)
                    continue
            if w.state != "READY":  # stopping after a failure, or still loading: never hand a job to it
                await asyncio.sleep(2)
                continue
            job = pending[0]
            if job.state not in ("QUEUED", "WAITING_GPU"):
                continue  # it may have been cancelled while the worker loaded
            job.state, job.reason, job.started = "RUNNING", None, time.time()
            self._persist_parse_job(job)
            out_dir = self.parse_dir / job.id
            if self.arbiter.lease:
                await self.arbiter.renew()
            gpu_pages = job.pages  # every selected page is parsed, regardless of its text layer
            out = await w.call({"type": "parse_pages", "path": job.path, "pages": gpu_pages, "out": str(out_dir), "intent":job.intent if job.mode == "review" else None}, BULK,
                               timeout=float(pc.get("job_timeout_s", 3600)))
            if job.state == "CANCELLED":
                continue
            job.finished = time.time()
            if out.get("type") == "parsed":
                for page in out["pages"]:
                    page.setdefault("source_kind", "ocr_or_layout")
                    page.setdefault("uncertainty", ["OCR content requires visual review; no calibrated text confidence is available."])
                if job.native and job.native["pages"]:
                    native = {p["page"]:p for p in job.native["pages"]}
                    parsed = {p["page"]:p for p in out["pages"]}
                    if set(parsed) != set(native):
                        job.state, job.reason = "FAILED", "PARSE_INCOMPLETE"
                        self._persist_parse_job(job)
                        continue
                    # Preserve exact native text/words as auxiliary evidence; never
                    # substitute it for a missing GPU page or skip model execution.
                    for page in out["pages"]:
                        evidence = native[page["page"]]
                        page["native_evidence"] = {"engine":"pymupdf-text-layer-v1", "compute_device":"local_deterministic",
                            "source_kind":"native_auxiliary", "markdown":evidence.get("markdown", ""), "words":evidence.get("words", []),
                            "decision":evidence.get("decision"), "coordinate_space":evidence.get("coordinate_space")}
                        page["text_sources_differ"] = "".join(evidence.get("markdown", "").split()) != "".join(page.get("markdown", "").split())
                if job.mode=="words":
                    from .parse import block_geometry_pages
                    out=block_geometry_pages(out)
                self._finish_parse(job, out)
            elif out.get("code") in ("GPU_LOST", "GPU_OOM", "WORKER_ERROR", "MODEL_LOADING") and getattr(job, "tries", 0) < 3:
                # the card, not the document: wait and try again (the worker restarts; an OOM waits for memory to free)
                job.tries = getattr(job, "tries", 0) + 1
                job.state, job.reason, job.started, job.finished = "WAITING_GPU", out.get("code"), None, None
                self._persist_parse_job(job)
                self.log("parse_retry", job=job.id, code=out.get("code"), n=job.tries)
                job.retry_at = time.time()+float(pc.get("retry_base_s",30))*job.tries
                self._persist_parse_job(job)
            else:
                job.state, job.reason = "FAILED", out.get("code") or "PARSE_FAILED"
                self._persist_parse_job(job)
                try:
                    os.unlink(job.path)
                except OSError:
                    pass
                self.log("parse_failed", job=job.id, code=job.reason)

    def _finish_parse(self, job, out):
        job.finished = time.time()
        result = {"pages": out["pages"], "engine": out.get("engine"), "compute_device": out.get("compute_device", "local_deterministic" if job.mode == "text" else "v100" if self.parse_spec.get("engine") != "fake" else "fixture"),
                  "quality_profile": {"text":"native_auxiliary", "words":"auxiliary_geometry", "review":"visual_review"}.get(job.mode,"full" if self.parser.spec.get("parser",{}).get("backend")=="layout-vlm" else "evaluation_candidate"), "mode": job.mode, "model_versions":{"pipeline_digest":job.parser_id,"engine":out.get("engine"),"models":self.parser.spec.get("parser",{}).get("model_versions",{})}, "vram":out.get("vram"),"gpu_execution":out.get("gpu_execution"), "seconds": round(job.finished - job.started, 2)}
        directory = self.parse_dir / job.id
        rp, tmp = directory / "result.json", directory / "result.json.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(result, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, rp)
        job.state, job.result_path, job.page_count = "DONE", str(rp), len(out["pages"])
        self._persist_parse_job(job)
        Path(job.path).unlink(missing_ok=True)
        self.log("parse_done", job=job.id, pages=job.page_count, seconds=round(job.finished - job.started, 2))


class Connection:
    def __init__(self, daemon, reader, writer):
        self.daemon, self.reader, self.writer = daemon, reader, writer
        self.conn = "c-" + secrets.token_hex(3)

    def send(self, obj):
        self.writer.write(P.encode_json(obj))

    async def serve(self):
        if self.daemon.connections >= P.LIMITS['max_connections']:
            self.send(P.error_message('QUEUE_FULL', retry_after_ms=1000, fatal=True))
            return await self.close()
        self.daemon.connections += 1
        try:
            await self._serve()
        finally:
            self.daemon.connections -= 1

    async def _serve(self):
        try:
            frame = await asyncio.wait_for(P.read_frame(self.reader), P.HELLO_TIMEOUT_S)
        except asyncio.TimeoutError:
            self.send(P.error_message("HELLO_TIMEOUT"))
            return await self.close()
        except P.ProtocolError as exc:
            self.send(P.error_message(exc.code))
            return await self.close()
        if frame is None:
            return await self.close()
        try:
            hello = P.parse_json(frame[1])
        except P.ProtocolError:
            self.send(P.error_message("UNAUTHORIZED"))
            return await self.close()
        if hello.get("type") != "hello" or not P.token_matches(hello.get("token"), self.daemon.tokens["client"]):
            self.send(P.error_message("UNAUTHORIZED"))
            self.daemon.log("unauthorized", conn=self.conn)
            return await self.close()
        if P.PROTOCOL_MAJOR not in (hello.get("protocol") or []):
            self.send(P.error_message("PROTOCOL_UNSUPPORTED", supported=[P.PROTOCOL_MAJOR]))
            return await self.close()
        self.send({"type": "welcome", "protocol": {"major": P.PROTOCOL_MAJOR, "minor": P.PROTOCOL_MINOR},
                   "server": {"name": "opencode-rag", "version": __version__, "instance": self.daemon.instance},
                   "limits": P.LIMITS, "capabilities": ["embed", "rerank", "memory.embed", "memory.rerank", "memory.search", "memory.index.put"]
                       + (["speech.transcribe"] if self.daemon.config.get("asr", {}).get("client_source") else [])
                       + (["speech.align"] if self.daemon.aligner else [])
                       + (["document.visual_review"] if (self.daemon.parse_spec or {}).get("parser", {}).get("visual_review") else [])
                       + (["document.ocr.words"] if (self.daemon.parse_spec or {}).get("parser", {}).get("backend")=="layout-vlm" else [])
                       + (["parse", "parse_integrity_v1", "parse_idempotency_v1", "parse_cancel_queued", "parse_cancel_running", "full_quality_v1", "document.parse", "document.ocr", "document.analyze"] if self.daemon.parser else []),
                   **{k: v for k, v in self.daemon.status().items() if k in ("tiers", "guard")}})
        await self.writer.drain()
        while True:
            try:
                frame = await asyncio.wait_for(P.read_frame(self.reader), P.IDLE_CONNECTION_S)
            except asyncio.TimeoutError:
                break
            except P.ProtocolError as exc:
                self.send(P.error_message(exc.code))
                break
            if frame is None:
                break
            kind, payload = frame
            if kind != P.T_JSON:
                self.send(P.error_message("BAD_FRAME", "binary frame without a request"))
                break
            rid = None
            try:
                msg = P.parse_json(payload)
                rid = msg.get("id")
                answer = await self.dispatch(msg)
            except P.ProtocolError as exc:
                answer = P.error_message(exc.code, exc.message, **exc.extra)
                if ERRORS_FATAL(exc.code):
                    self.send(dict(answer, id=rid))
                    break
            except Exception as exc:  # noqa: BLE001
                answer = P.error_message("INTERNAL", type(exc).__name__)
                self.daemon.log("internal", error=type(exc).__name__)
            if rid is not None:
                answer["id"] = rid
            try:
                self.send(answer)
                await self.writer.drain()
            except (ConnectionError, ValueError):
                break
        await self.close()

    async def dispatch(self, msg):
        if msg['type'] in ('parse_submit', 'document.parse', 'document.ocr', 'document.analyze', 'speech.transcribe', 'speech.align', 'memory.index.put'):
            async with self.daemon.upload_slots:
                return await self._dispatch(msg)
        return await self._dispatch(msg)

    async def _dispatch(self, msg):
        t = msg["type"]
        d = self.daemon
        if t == "status":
            return d.status()
        if t == "ping":
            return {"type": "pong"}
        if t in ("embed", "memory.embed"):
            return await d.embed(msg)
        if t in ("rerank", "memory.rerank"):
            return await d.rerank(msg)
        if t == "memory.search":
            if msg.get('index') is not None:
                return self.daemon.vector_cache.search(msg, self.daemon.identity['embedder'], self.daemon.embedding_dim)
            from .search import search
            return await search(d, msg)
        if t == 'memory.index.put':
            frame = await asyncio.wait_for(P.read_frame(self.reader), 120)
            if frame is None or frame[0] != P.T_BINARY:
                raise P.ProtocolError('BAD_FRAME')
            return d.vector_cache.put(msg, frame[1], d.identity['embedder'], d.embedding_dim)
        if t in ("parse_submit", "document.parse", "document.ocr", "document.analyze"):
            frame = await asyncio.wait_for(P.read_frame(self.reader), 120)
            if frame is None or frame[0] != P.T_BINARY:
                raise P.ProtocolError("BAD_FRAME", "parse_submit is followed by one binary frame")
            if t != "parse_submit":
                msg = dict(msg, mode="words" if t == "document.ocr" and msg.get("geometry") == "words" else {"document.parse": "ocr", "document.ocr": "ocr", "document.analyze": "text"}[t])
            return await d.parse_submit(msg, frame[1])
        if t == "parse_status":
            return d.parse_status(msg)
        if t == "parse_result":
            return d.parse_result(msg)
        if t == "parse_cancel":
            return await d.parse_cancel(msg)
        if t in ("speech.transcribe", "speech.align"):
            frame = await asyncio.wait_for(P.read_frame(self.reader), 30)
            if frame is None or frame[0] != P.T_BINARY:
                raise P.ProtocolError("BAD_FRAME", "speech.transcribe requires a PCM binary frame")
            if t == "speech.align":
                return await d.align(msg, frame[1])
            if d.speech_active >= 2:
                raise P.ProtocolError("QUEUE_FULL", retry_after_ms=1000)
            from .speech import transcribe
            pcm=frame[1]
            if not pcm or len(pcm)%2 or len(pcm)>120*32000 or msg.get('bytes')!=len(pcm) or msg.get('sha256')!=hashlib.sha256(pcm).hexdigest():
                raise P.ProtocolError('CHECKSUM_MISMATCH')
            d.speech_active += 1
            try:
                return await transcribe(d.config.get("asr", {}), msg, frame[1])
            finally:
                d.speech_active -= 1
                d.parse_wake.set()
        raise P.ProtocolError("UNKNOWN_MESSAGE")

    async def close(self):
        try:
            await self.writer.drain()
            self.writer.close()
            await self.writer.wait_closed()
        except (ConnectionError, OSError):
            pass


def ERRORS_FATAL(code):
    return P.ERRORS.get(code, (False, False))[1]


async def amain(config, code_dir):
    log = P.EventLog()
    daemon = Daemon(config, log, code_dir)
    sock = config["socket"]
    Path(sock).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.unlink(sock)
    except FileNotFoundError:
        pass
    old = os.umask(0o177)
    server = await asyncio.start_unix_server(lambda r, w: Connection(daemon, r, w).serve(), path=sock, limit=64 << 10)
    os.umask(old)
    os.chmod(sock, 0o600)
    ours = os.stat(sock).st_ino
    await daemon.start()
    log("listening", state="READY")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    import signal
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    server.close()
    for task in daemon.tasks:
        task.cancel()
    await asyncio.gather(*daemon.tasks, return_exceptions=True)
    for w in (daemon.retrieval, daemon.parser, daemon.aligner):
        if w is not None:
            await w.stop(reason="SHUTTING_DOWN")
    await daemon.arbiter.give_back()
    try:
        if os.stat(sock).st_ino == ours:  # never the socket of a daemon that started on the same path after this one
            os.unlink(sock)
    except FileNotFoundError:
        pass
    log("stopped")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    a = ap.parse_args()
    config = json.loads(Path(a.config).read_text())
    code_dir = str(Path(__file__).resolve().parent.parent)
    asyncio.run(amain(config, code_dir))


if __name__ == "__main__":
    main()
