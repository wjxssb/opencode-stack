#!/usr/bin/env python3
"""opencode-rag on the workstation's CPU: the same wire protocol (ragnode PROTOCOL.md 1.1) for `embed` and `rerank` only,
with the V100 daemon's own model code (ragnode.models Embedder/Reranker, ragnode.protocol framing) on device "cpu".
Reranks are passed to the V100 daemon (config "upstream"): measured on 2026-12-04, the same reranker on this CPU needs 4-8 s for
20 passages (Memory waits 4 s, automatic recall 900 ms); without the V100 a rerank fails as before and Memory goes on without it.

The user, 2026-12-04: 「V100 嵌入改用 CPU」 (approved). Memory v2.5 points its `ragSocket` here; document parsing and document
embeddings stay on the V100 daemon (rag.sock). Model ids are computed exactly as ragnode.server.model_identity does (weights'
size + first MiB, profile, max_len, dim), and the server refuses to start when they differ from the ids it is told to serve,
so an index built with the V100's vectors is only ever extended with the same model.

Usage: cpu_server.py --config <config.json>
config: {"socket", "token_file", "ragnode" (folder that holds the ragnode package), "threads" (for passages), "query_threads", "dtype",
         "embedder": {id, path, profile, max_len, budget}, "reranker": {…}, "tasks": {name: {embed, rerank}},
         "expect": {"embedder": "<id>#<12 hex>", "reranker": "<id>#<12 hex>"}}
Logs carry numbers and ids only (no text, query, path or token), as the V100 daemon's do.
"""
import argparse, asyncio, hashlib, itertools, json, math, os, queue, sys, threading, time

ap = argparse.ArgumentParser(); ap.add_argument("--config", required=True); args = ap.parse_args()
C = json.load(open(args.config))
sys.path.insert(0, C["ragnode"])
from ragnode import protocol as P  # noqa: E402
from ragnode import models as M  # noqa: E402

VERSION = "cpu-0.2.2"
BULK_CHUNK = 8
INTERACTIVE, BULK = 0, 1


def log(event, **kv):
    print(json.dumps({"t": round(time.time(), 3), "event": event, **kv}, separators=(",", ":")), flush=True)


def model_identity(spec):
    """Copied from ragnode.server.model_identity (rag-node-272eb969727d), safetensors branch."""
    h = hashlib.sha256()
    for name in sorted(os.listdir(spec["path"])):
        if name.endswith(".safetensors") or name == "pytorch_model.bin":
            st = os.stat(os.path.join(spec["path"], name))
            h.update(f"{name}:{st.st_size}".encode())
            with open(os.path.join(spec["path"], name), "rb") as f:
                h.update(f.read(1 << 20))
    for k in ("profile", "max_len", "dim"):
        h.update(f"{k}={spec.get(k)}".encode())
    return f"{spec['id']}#{h.hexdigest()[:12]}"


IDENTITY = {"embedder": model_identity(C["embedder"]), "reranker": model_identity(C["reranker"])}
for k, want in (C.get("expect") or {}).items():
    if IDENTITY[k] != want:
        log("refuse_start", reason="identity", which=k, have=IDENTITY[k], want=want)
        sys.exit(3)


def fatal(event, where, error):
    """A lane that cannot start leaves the server unable to answer: end the process so systemd starts it again (Codex on
    PR 82: a failed load left every embed at MODEL_LOADING, and a failed interactive lane was still announced READY)."""
    log(event, where=where, kind=type(error).__name__)
    sys.stdout.flush()
    os._exit(1)


class Lane(threading.Thread):
    """A thread that runs jobs from its own queue. Two lanes share one loaded model (forward passes do not change it):
    "interactive" loads the models and runs queries (and local reranks); "bulk" embeds passages with its own tokenizer, since a
    fast tokenizer must not be used by two threads at once. 0.1.0 had one thread: a query waited behind a running
    64-passage batch (60 s measured on 2026-12-04, past automatic recall's 900 ms).

    Each lane has its own number of threads and its own priority, which the pool torch makes for it takes over. A query is
    short and someone waits for it: on a busy machine (load 27 to 31, 2026-12-22) eight threads, each step waiting for the
    last of them, brought 56 of 80 within 600 ms (median 311), four brought all 80 (median 192). Passages have time."""

    def __init__(self, name, threads, nicer=0, loader=None, ready=None):
        super().__init__(daemon=True, name=name)
        self.q, self.seq, self.loader, self.ready = queue.Queue(maxsize=64), itertools.count(), loader, ready
        self.threads, self.nicer = threads, nicer
        self.embedder = self.reranker = None

    def run(self):
        try:
            import torch
            if self.nicer:
                os.nice(self.nicer)  # of this thread and those it starts from here on (Linux)
            torch.get_num_threads()  # a thread takes over the process's number at its first use of torch: done now, then its own
            torch.set_num_threads(self.threads)
            if self.loader:
                self.loader(self)
            else:
                self.ready.wait()
                self.share(MODELS)
        except BaseException as error:  # noqa: BLE001
            fatal("lane_start", self.name, error)
        while True:
            job, loop, fut = self.q.get()
            if fut.cancelled():
                continue
            try:
                out = job(self)
                loop.call_soon_threadsafe(lambda f=fut, o=out: f.done() or f.set_result(o))
            except BaseException as error:  # noqa: BLE001 - handed to the caller as a typed error
                loop.call_soon_threadsafe(lambda f=fut, x=error: f.done() or f.set_exception(x))

    def share(self, owner):
        import copy
        from transformers import AutoTokenizer
        e = C["embedder"]
        self.embedder = copy.copy(owner.embedder)  # same model object, own tokenizer below
        self.embedder.tok = AutoTokenizer.from_pretrained(e["path"], padding_side=owner.embedder.profile["padding"])
        self.reranker = owner.reranker

    def submit(self, job):
        loop = asyncio.get_running_loop(); fut = loop.create_future()
        try:
            self.q.put_nowait((job, loop, fut))
        except queue.Full:
            # Drop expired work before refusing a fresh request. Never block the IPC event loop.
            with self.q.mutex:
                pending = self.q.queue
                for _ in range(len(pending)):
                    item = pending.popleft()
                    if not item[2].cancelled():
                        pending.append(item)
            try:
                self.q.put_nowait((job, loop, fut))
            except queue.Full:
                raise P.ProtocolError("DEADLINE") from None
        return fut


class Models:
    state, load_ms, embedder, reranker = "LOADING", None, None, None


MODELS = Models()
LOADED = threading.Event()


def load(lane):
    began = time.monotonic()
    dtype = C.get("dtype", "float32")
    e, r = C["embedder"], C["reranker"]
    lane.embedder = M.Embedder(e["path"], e["profile"], max_len=e.get("max_len", 512), token_budget=e.get("budget", 4096),
                               device="cpu", dtype=dtype, dim=e.get("dim"))
    # 2026-12-04 measurement (evidence/compare-*.json): a CPU rerank of 20 passages takes 4-8 s, past Memory's 4 s call and
    # 900 ms automatic recall, so reranks go to the V100 daemon (C["upstream"]) and the CPU reranker is loaded only on request.
    lane.reranker = M.Reranker(r["path"], r["profile"], max_len=r.get("max_len", 1024), token_budget=r.get("budget", 4096),
                               device="cpu", dtype=dtype) if r.get("load") else None
    MODELS.embedder, MODELS.reranker = lane.embedder, lane.reranker
    MODELS.load_ms = round((time.monotonic() - began) * 1000)
    LOADED.set()
    if not BULK_LANE_READY.wait(120):
        fatal("lane_start", "bulk", TimeoutError("the bulk lane did not start within 120 s"))
    MODELS.state = "READY"
    log("ready", load_ms=MODELS.load_ms, threads=BULK_LANE.threads, query_threads=QUERY_LANE.threads, dtype=dtype, lanes=2)


BULK_LANE_READY = threading.Event()


class BulkLane(Lane):
    def share(self, owner):
        super().share(owner)
        BULK_LANE_READY.set()


BULK_LANE = BulkLane("bulk", int(C.get("threads", 8)), nicer=10, ready=LOADED)
QUERY_LANE = Lane("interactive", int(C.get("query_threads", 4)), loader=load)


class _W:
    """What the request handlers read: the state, and where a job goes."""
    @property
    def state(self): return MODELS.state
    @property
    def reranker(self): return MODELS.reranker
    @property
    def load_ms(self): return MODELS.load_ms
    @property
    def q(self): return BULK_LANE.q

    def submit(self, priority, job):
        return (BULK_LANE if priority == BULK else QUERY_LANE).submit(job)

    def start(self):
        BULK_LANE.start(); QUERY_LANE.start()


W = _W()
TOKEN = P.read_token_file(C["token_file"])


def task_text(task, op):
    return ((C.get("tasks") or {}).get(task or "memory") or {}).get(op)


async def embed(msg):
    texts = P.validate_texts(msg)
    kind = msg.get("kind", "passage")
    if kind not in ("query", "passage"):
        raise P.ProtocolError("BAD_MESSAGE", "kind is query or passage")
    if msg.get("expect") is not None and msg["expect"] != IDENTITY["embedder"]:
        raise P.ProtocolError("MODEL_MISMATCH", model=IDENTITY["embedder"])
    if W.state != "READY":
        raise P.ProtocolError("MODEL_LOADING")
    # A short indexing request is still background work. Expiry applies to the
    # whole request including queue time and all chunks. A cancelled future is
    # skipped by Lane.run, even when the caller has already disconnected.
    bulk = kind == "passage"
    within = msg.get("within_ms", 120000 if bulk else 30000)
    if type(within) not in (int, float) or not 0 < within <= 3600000 or not math.isfinite(within):
        raise P.ProtocolError("BAD_MESSAGE", "invalid embedding deadline")
    until = time.monotonic() + within / 1000
    tt, began, parts = task_text(msg.get("task"), "embed"), time.monotonic(), []
    step = BULK_CHUNK if bulk else max(1, len(texts))
    for start in range(0, len(texts), step):
        chunk = texts[start:start + step]
        def encode(lane, c=chunk):
            if time.monotonic() >= until:
                raise P.ProtocolError("DEADLINE")
            return lane.embedder.encode(c, kind, task=tt)
        left = until - time.monotonic()
        if left <= 0:
            raise P.ProtocolError("DEADLINE")
        try:
            parts.append(await asyncio.wait_for(W.submit(BULK if bulk else INTERACTIVE, encode), left))
        except asyncio.TimeoutError:
            raise P.ProtocolError("DEADLINE") from None
    import numpy as np
    matrix = np.concatenate(parts) if parts else np.zeros((0, 0), dtype=np.float32)
    ms = round((time.monotonic() - began) * 1000)
    log("embed", kind=kind, n=len(texts), ms=ms)
    return {"type": "vectors", "model": IDENTITY["embedder"], "vectors": P.pack_vectors(matrix), "ms": ms}


class Upstream:
    """One kept connection to the V100 daemon (the SSH-forwarded rag.sock) for reranks; requests go one after another."""

    def __init__(self, spec):
        self.spec, self.conn, self.lock = spec, None, asyncio.Lock()

    async def _open(self):
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(self.spec["socket"], limit=P.LIMITS["max_json_bytes"] + 64), 3)
        writer.write(P.encode_json({"type": "hello", "protocol": [1], "token": P.read_token_file(self.spec["token_file"]),
                                    "client": {"name": "opencode-rag-cpu", "version": "1"}}))
        await writer.drain()
        frame = await asyncio.wait_for(P.read_frame(reader), 6)
        welcome = P.parse_json(frame[1]) if frame else {}
        if welcome.get("type") != "welcome":
            writer.close(); raise ConnectionError(welcome.get("code") or "no welcome")
        self.conn = (reader, writer)

    async def call(self, msg, timeout):
        """One deadline for the whole call: waiting for the shared connection, opening it and reading the answer (Codex on
        PR 82: a 900 ms recall queued behind a slow rerank was forwarded after its caller had given up). A request whose
        time ran out while it waited is answered DEADLINE and never sent."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        left = lambda: deadline - loop.time()  # noqa: E731
        try:
            await asyncio.wait_for(self.lock.acquire(), max(0.0, left()))
        except asyncio.TimeoutError:
            raise P.ProtocolError("DEADLINE") from None
        try:
            for attempt in (1, 2):  # a kept connection the daemon closed is opened again once
                if left() <= 0:
                    raise P.ProtocolError("DEADLINE")
                try:
                    if self.conn is None:
                        await asyncio.wait_for(self._open(), max(0.0, min(3.0, left())))
                    reader, writer = self.conn
                    writer.write(P.encode_json(msg)); await writer.drain()
                    frame = await asyncio.wait_for(P.read_frame(reader), max(0.0, left()))
                    if frame is None:
                        raise ConnectionError("closed")
                    return P.parse_json(frame[1])
                except asyncio.TimeoutError:
                    self.drop(); raise P.ProtocolError("DEADLINE") from None
                except (OSError, ConnectionError, asyncio.IncompleteReadError, P.ProtocolError):
                    self.drop()
                    if attempt == 2:
                        raise P.ProtocolError("GPU_LOST", "the V100 daemon is not reachable") from None
        finally:
            self.lock.release()

    def drop(self):
        if self.conn:
            self.conn[1].close()
        self.conn = None


UPSTREAM = Upstream(C["upstream"]) if C.get("upstream") else None


async def rerank(msg):
    if W.reranker is None:
        if UPSTREAM is None:
            raise P.ProtocolError("MODEL_MISMATCH", "no reranker here")
        if msg.get("expect") is not None and msg["expect"] != IDENTITY["reranker"]:
            raise P.ProtocolError("MODEL_MISMATCH", model=IDENTITY["reranker"])
        began, within = time.monotonic(), msg.get("within_ms")
        timeout = max(0.5, float(within) / 1000) if isinstance(within, (int, float)) else 60
        out = await UPSTREAM.call(msg, timeout)
        log("rerank", pairs=len(msg.get("texts") or []), ms=round((time.monotonic() - began) * 1000), via="v100",
            **({"code": out.get("code")} if out.get("type") == "error" else {}))
        return out
    query = msg.get("query")
    if not isinstance(query, str) or len(query) > P.LIMITS["max_query_chars"]:
        raise P.ProtocolError("BAD_MESSAGE", "query must be a string of at most max_query_chars")
    texts = P.validate_texts(msg, limit_key="max_rerank_texts")
    if msg.get("expect") is not None and msg["expect"] != IDENTITY["reranker"]:
        raise P.ProtocolError("MODEL_MISMATCH", model=IDENTITY["reranker"])
    if W.state != "READY":
        raise P.ProtocolError("MODEL_LOADING")
    within = msg.get("within_ms")
    began = time.monotonic()
    until = began + max(0.5, float(within) / 1000) if isinstance(within, (int, float)) else None
    tt = task_text(msg.get("task"), "rerank")
    try:
        scores = await W.submit(INTERACTIVE, lambda lane: lane.reranker.scores(query, texts, task=tt, until=until))
    except TimeoutError:
        log("rerank", pairs=len(texts), ms=round((time.monotonic() - began) * 1000), deadline=True)
        raise P.ProtocolError("DEADLINE") from None
    ms = round((time.monotonic() - began) * 1000)
    log("rerank", pairs=len(texts), ms=ms)
    return {"type": "scores", "model": IDENTITY["reranker"], "scores": scores, "ms": ms}


STARTED = time.monotonic()


def tiers():
    return [{"tier": "retrieval", "state": W.state, "reason": None, "embedder": IDENTITY["embedder"], "reranker": IDENTITY["reranker"],
             "load_ms": W.load_ms, "queue": W.q.qsize() + QUERY_LANE.q.qsize(), "device": "cpu", "lanes": 2}]


async def handle(reader, writer):
    async def send(obj):
        writer.write(P.encode_json(obj)); await writer.drain()
    try:
        try:
            frame = await asyncio.wait_for(P.read_frame(reader), P.HELLO_TIMEOUT_S)
        except asyncio.TimeoutError:
            await send(P.error_message("HELLO_TIMEOUT")); return
        except P.ProtocolError as error:
            await send(P.error_message(error.code, error.message)); return
        if frame is None:
            return
        try:
            hello = P.parse_json(frame[1]) if frame[0] == P.T_JSON else {}
        except P.ProtocolError:
            hello = {}
        if hello.get("type") != "hello" or not P.token_matches(str(hello.get("token", "")), TOKEN):
            await send(P.error_message("UNAUTHORIZED")); return
        await send({"type": "welcome", "protocol": {"major": 1, "minor": 0},
                    "server": {"name": "opencode-rag", "version": VERSION, "instance": f"cpu-{os.getpid()}"},
                    "limits": P.LIMITS, "capabilities": ["embed", "rerank"], "tiers": tiers()})
        while True:
            try:
                frame = await P.read_frame(reader)
            except P.ProtocolError as error:
                await send(P.error_message(error.code, error.message)); return
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            if frame is None:
                return
            kind, payload = frame
            if kind != P.T_JSON:
                await send(P.error_message("BAD_FRAME")); continue
            msg = None
            try:
                msg = P.parse_json(payload)
                op = msg.get("type")
                if op == "ping": out = {"type": "pong"}
                elif op == "status": out = {"type": "status", "server": {"name": "opencode-rag", "version": VERSION},
                                            "uptime_ms": round((time.monotonic() - STARTED) * 1000), "tiers": tiers()}
                elif op == "embed": out = await embed(msg)
                elif op == "rerank": out = await rerank(msg)
                else: raise P.ProtocolError("BAD_MESSAGE", "this server answers ping, status, embed and rerank")
            except P.ProtocolError as error:
                out = P.error_message(error.code, error.message, **error.extra)
            except Exception as error:  # noqa: BLE001
                log("internal", kind=type(error).__name__)
                out = P.error_message("INTERNAL")
            if isinstance(msg, dict) and "id" in msg:
                out["id"] = msg["id"]
            await send(out)
    except (ConnectionResetError, BrokenPipeError):
        # A client that reached its own deadline need not receive a reply.
        return
    finally:
        writer.close()


async def main():
    sock = C["socket"]
    os.makedirs(os.path.dirname(sock), mode=0o700, exist_ok=True)
    os.chmod(os.path.dirname(sock), 0o700)
    if os.path.exists(sock):
        os.unlink(sock)
    W.start()
    old = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(handle, path=sock, limit=P.LIMITS["max_json_bytes"] + 64)
    finally:
        os.umask(old)
    log("listening", embedder=IDENTITY["embedder"], reranker=IDENTITY["reranker"])
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
