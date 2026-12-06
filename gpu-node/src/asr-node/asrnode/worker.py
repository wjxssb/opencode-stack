"""A model in its own process, and the parent-side handle that owns it.

Parent side (`Worker`): the state machine of PROTOCOL 4

    UNLOADED -> LOADING -> READY <-> BUSY -> RELEASING -> UNLOADED      ERROR

one request at a time to the child, a memory cap, one restart after an
out-of-memory error, an optional idle unload, and `release()` for the lease:
the child process exits, so its GPU memory really goes back to the driver.

Child side (`python -m asrnode.worker`): loads one engine and answers
requests on stdin/stdout. Its stdout and stderr proper are closed to the
engine libraries, which like to print what they recognise.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import signal
import struct
import sys
import time
from typing import Any

IPC_HEAD = struct.Struct(">II")
IPC_MAX = 64 << 20

PRIORITY_FINAL = 0     # a closed segment of a live session
PRIORITY_ONESHOT = 1   # whole-clip requests wait behind live segments
PRIORITY_PARTIAL = 2   # advisory text


class WorkerError(Exception):
    """`code` is a protocol error code or a fallback reason."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code} {detail}".strip())
        self.code = code
        self.detail = detail


class _ChildGone(Exception):
    pass


def _pack(message: dict[str, Any], blob: bytes = b"") -> bytes:
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return IPC_HEAD.pack(len(body), len(blob)) + body + blob


class Worker:
    def __init__(self, tier: str, spec: dict[str, Any], log: Any, on_change: Any = None):
        self.tier = tier
        self.spec = spec
        self.log = log
        self.on_change = on_change
        self.state = "UNLOADED"
        self.reason: str | None = None
        self.info: dict[str, Any] = {}
        self.load_ms = 0
        self.peak_mib = 0
        self.proc: asyncio.subprocess.Process | None = None
        self._queue: asyncio.PriorityQueue[Any] = asyncio.PriorityQueue()
        self._seq = itertools.count()
        self._runner: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()       # serialises start/release/respawn
        self._idle = asyncio.Event()      # set while no request is with the child
        self._idle.set()
        self._last_used = time.monotonic()
        self._oom_restarted = False

    # -- state ---------------------------------------------------------
    def available(self) -> bool:
        return self.state in ("READY", "BUSY")

    def _set(self, state: str, reason: str | None = None) -> None:
        if (state, reason) == (self.state, self.reason):
            return
        routine = {state, self.state} == {"READY", "BUSY"}  # every request; not worth a log line or a callback
        self.state, self.reason = state, reason
        if routine:
            return
        self.log("worker_state", tier=self.tier, worker_state=state, reason=reason,
                 pid=self.proc.pid if self.proc else None)
        if self.on_change:
            self.on_change(self)

    # -- child process ---------------------------------------------------
    async def _spawn_and_load(self) -> None:
        env = dict(os.environ)
        env.update(self.spec.get("env", {}))
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                         env.get("PYTHONPATH")]))
        debug = bool(os.environ.get("ASRNODE_DEBUG_STDERR"))
        self.proc = await asyncio.create_subprocess_exec(
            self.spec.get("python", sys.executable), "-B", "-m", "asrnode.worker",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=None if debug else asyncio.subprocess.DEVNULL, env=env, limit=IPC_MAX)
        began = time.monotonic()
        load = {k: self.spec.get(k) for k in ("engine", "model_dir", "device", "dtype", "options", "memory_fraction",
                                             "memory_cap_mib", "threads")}
        reply, _ = await self._call({"op": "load", **load}, b"", self.spec.get("load_timeout_s", 300))
        if not reply.get("ok"):
            await self._kill()
            raise WorkerError("ENGINE_OOM" if reply.get("error") == "OOM" else "ENGINE_FAILED", reply.get("exc", ""))
        self.info = reply
        self.load_ms = int((time.monotonic() - began) * 1000)
        self.peak_mib = max(self.peak_mib, reply.get("vram_mib", 0))
        self.log("worker_loaded", tier=self.tier, model=self.info.get("model"), load_ms=self.load_ms,
                 vram_mib=reply.get("vram_mib"), pid=self.proc.pid)

    async def _call(self, message: dict[str, Any], blob: bytes, timeout: float) -> tuple[dict[str, Any], bytes]:
        proc = self.proc
        if proc is None or proc.returncode is not None:
            raise _ChildGone()
        try:
            proc.stdin.write(_pack(message, blob))
            await proc.stdin.drain()
            head = await asyncio.wait_for(proc.stdout.readexactly(IPC_HEAD.size), timeout)
            json_len, blob_len = IPC_HEAD.unpack(head)
            body = await asyncio.wait_for(proc.stdout.readexactly(json_len + blob_len), 30)
        except (asyncio.IncompleteReadError, ConnectionError, BrokenPipeError):
            raise _ChildGone() from None
        except asyncio.TimeoutError:
            await self._kill()
            raise _ChildGone() from None
        return json.loads(body[:json_len]), body[json_len:]

    async def _kill(self, grace: float = 0.0) -> int | None:
        proc, self.proc = self.proc, None
        if proc is None:
            return None
        if proc.returncode is None:
            try:
                proc.send_signal(signal.SIGTERM if grace else signal.SIGKILL)
                await asyncio.wait_for(proc.wait(), grace or 5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
        return proc.returncode

    # -- life cycle ------------------------------------------------------
    async def start(self) -> bool:
        """Load the model if it is not loaded. True when the worker is READY."""
        async with self._lock:
            if self.available():
                return True
            self._set("LOADING", "GPU_LOADING" if self.tier == "gpu" else None)
            try:
                await self._spawn_and_load()
            except WorkerError as exc:
                self._set("UNLOADED" if exc.code == "ENGINE_OOM" else "ERROR",
                          "GPU_UNAVAILABLE" if exc.code == "ENGINE_OOM" else "GPU_ERROR")
                return False
            except (_ChildGone, OSError):
                code = await self._kill()
                self.log("worker_exit", tier=self.tier, exit_code=code)
                self._set("ERROR", "GPU_ERROR")
                return False
            self._oom_restarted = False
            self._last_used = time.monotonic()
            self._set("READY")
            if self._runner is None or self._runner.done():
                self._runner = asyncio.get_running_loop().create_task(self._run())
            return True

    async def release(self, reason: str, grace_ms: int = 3000) -> int:
        """Give the device back: let the request in flight finish (up to
        `grace_ms`), then end the child process. Returns the time it took."""
        began = time.monotonic()
        async with self._lock:
            if self.state == "UNLOADED" and self.proc is None:
                self._set("UNLOADED", reason)
                return 0
            self._set("RELEASING", reason)
            self._fail_queued(reason)
            try:
                await asyncio.wait_for(self._idle.wait(), grace_ms / 1000)
            except asyncio.TimeoutError:
                pass
            code = await self._kill(grace=2.0)
            self.log("worker_exit", tier=self.tier, exit_code=code, reason=reason)
            self._set("UNLOADED", reason)
        return int((time.monotonic() - began) * 1000)

    async def close(self) -> None:
        if self._runner:
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)
        self._fail_queued("SHUTTING_DOWN")
        await self._kill(grace=2.0)
        self.state, self.reason = "UNLOADED", "SHUTTING_DOWN"

    def _fail_queued(self, reason: str) -> None:
        while not self._queue.empty():
            _prio, _seq, _msg, _blob, future = self._queue.get_nowait()
            if not future.done():
                future.set_exception(WorkerError(reason))

    # -- requests --------------------------------------------------------
    def submit(self, message: dict[str, Any], blob: bytes = b"", priority: int = PRIORITY_FINAL) -> "asyncio.Future[dict[str, Any]]":
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        if not self.available():
            future.set_exception(WorkerError(self.reason or "GPU_UNAVAILABLE"))
        else:
            self._queue.put_nowait((priority, next(self._seq), message, blob, future))
        return future

    def decode(self, pcm: bytes, language: str = "auto", vocabulary: list[str] | None = None,
               priority: int = PRIORITY_FINAL) -> "asyncio.Future[dict[str, Any]]":
        return self.submit({"op": "decode", "language": language, "vocabulary": vocabulary or []}, pcm, priority)

    def stream(self, op: str, stream: str, pcm: bytes = b"", language: str = "auto",
               vocabulary: list[str] | None = None) -> "asyncio.Future[dict[str, Any]]":
        return self.submit({"op": "stream_" + op, "stream": stream, "language": language,
                            "vocabulary": vocabulary or []}, pcm, PRIORITY_PARTIAL)

    def queued(self) -> int:
        return self._queue.qsize()

    async def _run(self) -> None:
        idle_unload = self.spec.get("idle_unload_s") or 0
        while True:
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                if idle_unload and self.state == "READY" and time.monotonic() - self._last_used > idle_unload:
                    asyncio.get_running_loop().create_task(self.release("IDLE"))
                continue
            _prio, _seq, message, blob, future = item
            if future.done():
                continue
            if self.state != "READY":
                future.set_exception(WorkerError(self.reason or "GPU_UNAVAILABLE"))
                continue
            self._idle.clear()
            self._set("BUSY")
            try:
                reply = await self._serve(message, blob)
                if not future.done():
                    future.set_result(reply)
            except WorkerError as exc:
                if not future.done():
                    # a fresh exception: the caught one carries this task's frames in
                    # its traceback, and a caller that clears them would end this loop
                    future.set_exception(WorkerError(exc.code, exc.detail))
            except asyncio.CancelledError:
                if not future.done():
                    future.set_exception(WorkerError("SHUTTING_DOWN"))
                raise
            finally:
                self._last_used = time.monotonic()
                self._idle.set()
                if self.state == "BUSY":
                    self._set("READY")

    async def _serve(self, message: dict[str, Any], blob: bytes) -> dict[str, Any]:
        audio_s = len(blob) / 32000
        timeout = self.spec.get("decode_timeout_s") or max(15.0, 6 * audio_s)
        for attempt in (1, 2):
            try:
                reply, _ = await self._call(message, blob, timeout)
            except _ChildGone:
                code = await self._kill()
                self.log("worker_exit", tier=self.tier, exit_code=code)
                await self._respawn("GPU_ERROR")
                raise WorkerError("ENGINE_FAILED", "worker process died") from None
            self.peak_mib = max(self.peak_mib, reply.get("vram_mib", 0))
            if reply.get("ok"):
                self._oom_restarted = False
                return reply
            if reply.get("error") != "OOM":
                raise WorkerError("ENGINE_FAILED", reply.get("exc", ""))
            # out of memory: one restart of the worker, one more try
            self.log("worker_oom", tier=self.tier, vram_mib=reply.get("vram_mib"))
            if attempt == 2 or self._oom_restarted:
                await self._kill()
                self._set("ERROR", "ENGINE_OOM")
                raise WorkerError("ENGINE_OOM")
            self._oom_restarted = True
            if not await self._respawn("ENGINE_OOM"):
                raise WorkerError("ENGINE_OOM")
        raise AssertionError

    async def _respawn(self, reason: str) -> bool:
        await self._kill()
        self.state, self.reason = "LOADING", reason
        self.log("worker_state", tier=self.tier, worker_state="LOADING", reason=reason)
        if self.on_change:
            self.on_change(self)
        try:
            await self._spawn_and_load()
        except (WorkerError, _ChildGone, OSError):
            await self._kill()
            self._set("ERROR", reason)
            return False
        self.state, self.reason = "BUSY", None  # the caller is still serving a request
        return True


# ---------------------------------------------------------------------------
# child process
# ---------------------------------------------------------------------------

def _is_oom(exc: BaseException) -> bool:
    from .engines.base import EngineOOM

    if isinstance(exc, EngineOOM) or type(exc).__name__ in ("OutOfMemoryError", "MemoryError"):
        return True
    text = str(exc).lower()
    return "out of memory" in text or "would exceed allowed memory" in text


def _vram_mib() -> int:
    torch = sys.modules.get("torch")
    if torch is None or not torch.cuda.is_available():
        return 0
    return int(torch.cuda.max_memory_reserved() // (1 << 20))


def _device_record(device: str, threads: int | None) -> dict[str, Any]:
    if device.startswith("cuda"):
        import torch

        index = int(device.split(":")[1]) if ":" in device else 0
        props = torch.cuda.get_device_properties(index)
        return {"kind": "cuda", "uuid": "GPU-" + str(props.uuid), "name": props.name}
    name = "cpu"
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("model name"):
                    name = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    return {"kind": "cpu", "uuid": None, "name": name, "threads": threads}


def child_main() -> None:
    import numpy as np

    from .engines import create
    from .engines.base import cut_repetition

    stdin = os.fdopen(os.dup(0), "rb")
    out = os.fdopen(os.dup(1), "wb")
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)  # engine libraries print; none of it may reach the pipe or a log
    if not os.environ.get("ASRNODE_DEBUG_STDERR"):
        os.dup2(devnull, 2)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    engine = None

    def read() -> tuple[dict[str, Any], bytes] | None:
        head = stdin.read(IPC_HEAD.size)
        if len(head) < IPC_HEAD.size:
            return None
        json_len, blob_len = IPC_HEAD.unpack(head)
        body = stdin.read(json_len + blob_len)
        if len(body) < json_len + blob_len:
            return None
        return json.loads(body[:json_len]), body[json_len:]

    def reply(message: dict[str, Any]) -> None:
        out.write(_pack(message))
        out.flush()

    def audio_of(blob: bytes) -> "np.ndarray":
        return np.frombuffer(blob, dtype="<i2").astype(np.float32) / 32768.0

    while True:
        request = read()
        if request is None:
            break
        message, blob = request
        op = message.get("op")
        began = time.monotonic()
        try:
            if op == "load":
                device = message.get("device") or "cpu"
                threads = message.get("threads")
                if threads:
                    os.environ["OMP_NUM_THREADS"] = str(threads)
                if device.startswith("cuda"):
                    import torch

                    # The cap is on this process's allocator (weights, activations,
                    # cache). The CUDA context, about 0.4 GiB, comes on top of it.
                    fraction = message.get("memory_fraction")
                    cap_mib = message.get("memory_cap_mib")
                    if cap_mib:
                        total = torch.cuda.get_device_properties(torch.device(device)).total_memory
                        fraction = min(1.0, float(cap_mib) * (1 << 20) / total)
                    if fraction:
                        torch.cuda.set_per_process_memory_fraction(float(fraction), torch.device(device))
                elif threads and "torch" in sys.modules:
                    sys.modules["torch"].set_num_threads(int(threads))
                options = dict(message.get("options") or {})
                if threads:
                    options.setdefault("threads", threads)
                engine = create(message["engine"], model_dir=message.get("model_dir"), device=device,
                                dtype=message.get("dtype") or "float32", **options)
                engine.load()
                reply({"ok": True, "engine": engine.name, "model": engine.model_name, "dtype": engine.dtype,
                       "device": _device_record(device, threads), "decoding": engine.decoding(),
                       "model_revision": engine.model_revision(), "vocabulary": engine.vocabulary_mode,
                       "streaming": engine.streaming, "vram_mib": _vram_mib(),
                       "load_ms": int((time.monotonic() - began) * 1000)})
            elif op == "decode":
                audio = audio_of(blob)
                result = engine.decode(audio, message.get("language", "auto"), message.get("vocabulary") or [])
                retried = False
                if "TOKEN_BUDGET" in result.flags and getattr(engine, "retry_full", False):
                    # the text was cut at the budget for this length of audio: once more with the whole budget.
                    # Still cut after that: the flag stays, and the receiver knows the text is not complete.
                    result = engine.decode(audio, message.get("language", "auto"), message.get("vocabulary") or [], full=True)
                    retried = True
                text, cut = cut_repetition(result.text.strip())
                flags = list(result.flags)
                if cut:
                    flags.append("SUPPRESSED_REPETITION")
                if not text and "NO_SPEECH" not in flags:
                    flags.append("NO_SPEECH")
                reply({"ok": True, "text": text, "language": result.language, "flags": flags, "budget_retry": retried,
                       "decode_ms": int((time.monotonic() - began) * 1000), "vram_mib": _vram_mib()})
            elif op == "stream_open":
                engine.stream_open(message["stream"], message.get("language", "auto"), message.get("vocabulary") or [])
                reply({"ok": True})
            elif op == "stream_feed":
                reply({"ok": True, "text": engine.stream_feed(message["stream"], audio_of(blob)),
                       "decode_ms": int((time.monotonic() - began) * 1000)})
            elif op == "stream_close":
                engine.stream_close(message["stream"])
                reply({"ok": True})
            elif op == "exit":
                reply({"ok": True})
                break
            else:
                reply({"ok": False, "error": "FAILED", "exc": "UnknownOp"})
        except BaseException as exc:  # noqa: BLE001 - everything is reported to the parent
            if isinstance(exc, (SystemExit, KeyboardInterrupt)):
                raise
            oom = _is_oom(exc)
            if oom and "torch" in sys.modules and sys.modules["torch"].cuda.is_available():
                sys.modules["torch"].cuda.empty_cache()
            if os.environ.get("ASRNODE_DEBUG_STDERR"):
                import traceback

                traceback.print_exc()
            reply({"ok": False, "error": "OOM" if oom else "FAILED", "exc": type(exc).__name__, "vram_mib": _vram_mib()})


if __name__ == "__main__":
    child_main()
