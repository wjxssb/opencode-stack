"""The embedder and the reranker on Debian's V100 (opencode-rag, PROTOCOL.md 1.0), reached through the SSH-forwarded Unix
socket: the same interface as retrieval_models.Embedder/Reranker, so l1_vectors uses either without knowing which.

Nothing here falls back to another model. A vector built by one embedder is never compared with one built by another: every
call names the model the index was built with (``expect``), and the service answers MODEL_MISMATCH rather than serve a
different one. When the card or the link is down every call raises RemoteUnavailable with the service's typed code
(GPU_LOST, GPU_HOT, GPU_BUSY, MODEL_LOADING, UNREACHABLE, ...): recalls go on with exact and word search and say so, and lines
not yet embedded wait for the service to come back.

Standard library and numpy only; the client side of the framing (1 byte type + 4 byte length + JSON) is repeated here so the
engine image needs nothing new.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time

HEADER = struct.Struct(">BI")
T_JSON = 0x4A
PASSAGE_CALL = 128   # passages per call: one call stays well under the service's frame and text limits


class RemoteUnavailable(Exception):
    def __init__(self, code, retry_after_ms=None):
        super().__init__(code)
        self.code, self.retry_after_ms = code, retry_after_ms


def _token(path):
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        raise RemoteUnavailable("TOKEN_MISSING") from None
    if mode & 0o077:
        raise RemoteUnavailable("TOKEN_NOT_PRIVATE")
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def _exact(conn, n):
    out = bytearray()
    while len(out) < n:
        chunk = conn.recv(min(1 << 20, n - len(out)))
        if not chunk:
            raise RemoteUnavailable("UNREACHABLE")
        out += chunk
    return bytes(out)


class Remote:
    def __init__(self, socket_path, token_file, timeout=30.0):
        self.socket_path, self.token_file, self.timeout = str(socket_path), str(token_file), timeout

    def call(self, request, timeout=None, binary=None):
        timeout = timeout or self.timeout
        token = _token(self.token_file)
        until = time.monotonic() + timeout  # one budget for connect, hello and answer
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(min(timeout, 10.0))
                conn.connect(self.socket_path)
                for obj in ({"type": "hello", "protocol": [1], "token": token, "client": {"name": "engmem-l1", "version": "1"}}, request):
                    conn.settimeout(max(.001, until - time.monotonic()))
                    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
                    conn.sendall(HEADER.pack(T_JSON, len(body)) + body)
                    if obj is request and binary is not None:
                        conn.sendall(HEADER.pack(0x42, len(binary)) + binary)
                answers = []
                for _ in range(2):
                    left = until - time.monotonic()
                    if left <= 0:
                        raise socket.timeout()
                    conn.settimeout(left)
                    kind, length = HEADER.unpack(_exact(conn, HEADER.size))
                    if kind != T_JSON or length > 8 << 20:
                        raise RemoteUnavailable('BAD_FRAME')
                    answers.append(json.loads(_exact(conn, length)))
                    if answers[-1].get("type") == "error":
                        break
        except RemoteUnavailable:
            raise
        except socket.timeout:
            raise RemoteUnavailable("DEADLINE") from None
        except (OSError, ValueError, struct.error):
            raise RemoteUnavailable("UNREACHABLE") from None
        answer = answers[-1]
        if answer.get("type") == "error":
            raise RemoteUnavailable(str(answer.get("code")), answer.get("retry_after_ms"))
        return answer

    def status(self, timeout=3.0):
        return self.call({"type": "status"}, timeout)


class RemoteEmbedder:
    def __init__(self, remote, expect, task="memory"):
        self.remote, self.expect, self.task = remote, expect, task

    def _encode(self, texts, kind, timeout=None):
        import numpy
        out = []
        for start in range(0, len(texts), PASSAGE_CALL):
            answer = self.remote.call({"type": "embed", "texts": list(texts[start:start + PASSAGE_CALL]), "kind": kind, "task": self.task,
                                       "expect": self.expect}, timeout)
            v = answer["vectors"]
            out.append(numpy.frombuffer(base64.b64decode(v["f16"]), dtype="<f2").reshape(v["n"], v["dim"]).astype(numpy.float32))
        return numpy.concatenate(out) if out else numpy.zeros((0, 0), dtype=numpy.float32)

    def passages(self, texts):
        return self._encode(texts, "passage", timeout=300.0)

    def queries(self, texts, timeout=None):
        return self._encode(texts, "query", timeout=timeout)


class RemoteReranker:
    def __init__(self, remote, expect, task="memory"):
        self.remote, self.expect, self.task = remote, expect, task

    def scores(self, query, texts, until=None):
        import numpy
        within = None
        if until is not None:
            within = max(0.0, until - time.monotonic())
            if within <= 0:
                raise TimeoutError("rerank_deadline")
        # The recall's own deadline bounds the whole call, connection included: a link that hangs mid-call costs no more.
        answer = self.remote.call({"type": "rerank", "query": query, "texts": list(texts), "task": self.task, "expect": self.expect,
                                   "within_ms": round(within * 900) if within is not None else None},
                                  timeout=max(0.2, within) if within is not None else 60.0)
        return numpy.asarray(answer["scores"], dtype=numpy.float32)


class RemoteDenseIndex:
    """A disposable V100-node copy of this exact index; its source stays here.

    Snapshot transfer runs in the existing index maintenance thread, never in
    the foreground recall. A stale/missing cache uses the authoritative local
    matrix with the same query vector until it is synchronized again.
    """
    def __init__(self, remote, model, index_id, available=lambda: True):
        self.remote, self.model, self.index_id, self.available = remote, model, index_id, available

    def sync(self, matrix, rows):
        import hashlib
        import numpy
        rows = [list(row) for row in rows]
        raw = numpy.asarray(matrix, dtype='<f4').tobytes()
        digest = hashlib.sha256(self.model.encode() + b'\0' + json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode() + b'\0' + raw).hexdigest()
        result = self.remote.call({'type': 'memory.index.put', 'index': self.index_id, 'revision': digest, 'model': self.model,
                    'rows': rows, 'dim': matrix.shape[1], 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}, timeout=60, binary=raw)
        if result.get('type') != 'index_ready' or result.get('revision') != digest or result.get('model') != self.model or result.get('rows') != len(rows):
            raise RemoteUnavailable('BAD_RESULT')
        return digest

    def search(self, vector, scope, limit, revision):
        import numpy
        # Different float32 reduction orders can swap close scores. Fetch the
        # cutoff neighbour as well and retain the original scorer for ambiguous
        # ordering. This query-only guard must not discard a valid snapshot.
        if not 0 < limit < 200:
            raise RemoteUnavailable('DENSE_TIE_GUARD')
        packed = {'n': 1, 'dim': len(vector), 'f16': base64.b64encode(numpy.asarray(vector, dtype='<f2').tobytes()).decode()}
        result = self.remote.call({'type': 'memory.search', 'index': self.index_id, 'revision': revision, 'expect': self.model,
                                 'query_vector': packed, 'scope': scope, 'limit': limit + 1}, timeout=.25)
        if result.get('type') != 'search_result' or result.get('revision') != revision or result.get('model') != self.model or result.get('scope') != scope:
            raise RemoteUnavailable('BAD_RESULT')
        hits = result.get('hits')
        if not isinstance(hits, list) or len(hits) > limit + 1 or any(not isinstance(row, list) or len(row) != 3 or not isinstance(row[0], str) or not isinstance(row[1], str)
             or not isinstance(row[2], (int, float)) or not numpy.isfinite(row[2]) for row in hits):
            raise RemoteUnavailable('BAD_RESULT')
        if len({(row[0], row[1]) for row in hits}) != len(hits):
            raise RemoteUnavailable('BAD_RESULT')
        if any(a[2] - b[2] <= 4e-6 for a, b in zip(hits, hits[1:])):
            raise RemoteUnavailable('DENSE_TIE_GUARD')
        return [tuple(row) for row in hits[:limit]]


# ---- one switch: the V100 while it answers, this workstation's CPU (the same embedder) the moment it does not ------------
QUERY_TIMEOUT_S = 0.5     # the V100 answers a query in 25-70 ms through the link; past this it is taken as down for this call
PROBE_SECONDS = 10.0      # how often a down remote is asked again (in the background, never inside a recall)
MEMORY_TASK = "Given a developer's request or question, retrieve the notes of past engineering sessions that answer or concern it"


class RerankSkipped(Exception):
    """No reranker this time (the V100 is not answering and the CPU has no budget for one): retrieval ranks without it,
    silently. ``code`` is what the l1 service sends back."""
    code = "RERANK_SKIPPED"


class LocalQwenEmbedder:
    """Qwen3-Embedding on this workstation's CPU (ONNX, FP32): the model opencode-rag serves, with its conventions (queries
    "Instruct: <task>\\nQuery:<text>", passages bare, the HF tokenizer that appends <|endoftext|>, 512 tokens, last-token
    pooling, L2 norm), so its vectors live in the same index. Measured against the V100's FP16 vectors before use."""

    def __init__(self, model, tokenizer, threads=4, maximum=512, task=MEMORY_TASK):
        import onnxruntime
        from tokenizers import Tokenizer
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads, options.inter_op_num_threads = threads, 1
        options.enable_cpu_mem_arena = False
        self.session = onnxruntime.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
        if self.session.get_providers() != ["CPUExecutionProvider"]:
            raise RuntimeError("local_embedder_not_on_cpu")
        self.tok = Tokenizer.from_file(str(tokenizer))
        self.tok.enable_truncation(max_length=maximum)
        self.tok.no_padding()
        self.task = task
        self.inputs = {i.name for i in self.session.get_inputs()}

    def _encode(self, texts):
        import numpy
        out = []
        for text in texts:  # one at a time: no padding, so the last position is the last token
            ids = self.tok.encode(text).ids
            n = len(ids)
            feed = {"input_ids": numpy.array([ids], dtype=numpy.int64), "attention_mask": numpy.ones((1, n), dtype=numpy.int64)}
            if "position_ids" in self.inputs:
                feed["position_ids"] = numpy.arange(n, dtype=numpy.int64)[None, :]
            for extra in self.inputs - feed.keys():  # an export with an empty past-key-value cache
                shape = [d if isinstance(d, int) else (1 if i == 0 else 0) for i, d in enumerate(self.session.get_inputs()[[x.name for x in self.session.get_inputs()].index(extra)].shape)]
                feed[extra] = numpy.zeros(shape, dtype=numpy.float32)
            hidden = self.session.run(None, feed)[0]
            v = hidden[0, -1].astype(numpy.float32)
            out.append(v / max(float(numpy.linalg.norm(v)), 1e-9))
        return numpy.stack(out) if out else numpy.zeros((0, 0), dtype=numpy.float32)

    def queries(self, texts, timeout=None):
        return self._encode([f"Instruct: {self.task}\nQuery:{t}" for t in texts])

    def passages(self, texts):
        return self._encode(list(texts))


class Lane:
    """The one switch point. ``side`` is "v100" or "cpu"; a failure or a slow answer moves it to "cpu" at once (the call that
    saw it is answered by the CPU), a background probe moves it back. Every move is one private journal line; nothing reaches
    a recall's frame."""

    def __init__(self, remote, embedder, local, reranker=None, log=print, clock=time.monotonic, probe_seconds=PROBE_SECONDS,
                 query_timeout=QUERY_TIMEOUT_S, start_probe=True):
        import threading
        self.remote, self.embedder, self.local, self.reranker = remote, embedder, local, reranker
        self.log, self.clock, self.probe_seconds, self.query_timeout = log, clock, probe_seconds, query_timeout
        self.side, self.why, self.lock = "v100", None, threading.Lock()
        self.served = {"v100": 0, "cpu": 0}
        if start_probe:
            threading.Thread(target=self._probe_loop, name="lane-probe", daemon=True).start()

    def _down(self, why):
        with self.lock:
            if self.side != "cpu":
                self.side, self.why = "cpu", why
                self.log(json.dumps({"event": "l1_lane_side", "side": "cpu", "reason": why}))

    def probe(self):
        """True when the V100 answers status with its retrieval tier ready (and the switch moved back)."""
        try:
            st = self.remote.status(timeout=2.0)
            ok = any(t.get("tier") == "retrieval" and t.get("state") == "READY" and t.get("embedder") == self.embedder.expect for t in st.get("tiers", []))
        except RemoteUnavailable:
            ok = False
        if ok and self.side != "v100":
            with self.lock:
                self.side, self.why = "v100", None
            self.log(json.dumps({"event": "l1_lane_side", "side": "v100"}))
        return ok

    def _probe_loop(self):
        while True:
            time.sleep(self.probe_seconds)
            if self.side == "cpu":
                self.probe()

    def _serve(self, side):
        self.served[side] += 1

    def queries(self, texts, timeout=None):
        if self.side == "v100":
            try:
                v = self.embedder.queries(texts, timeout=self.query_timeout)
                self._serve("v100")
                return v
            except RemoteUnavailable as exc:
                self._down(exc.code)
        self._serve("cpu")
        return self.local.queries(texts)

    def passages(self, texts):
        if self.side == "v100":
            try:
                v = self.embedder.passages(texts)
                self._serve("v100")
                return v
            except RemoteUnavailable as exc:
                self._down(exc.code)
        self._serve("cpu")
        return self.local.passages(texts)


class LaneReranker:
    """The reranker behind the same switch: on the V100 only. While the lane is on the CPU, or when the V100 fails or runs
    past the recall's own deadline, the recall ranks without a reranker (RerankSkipped), and the switch moves to the CPU."""

    def __init__(self, lane, reranker):
        self.lane, self.reranker = lane, reranker

    def scores(self, query, texts, until=None):
        if self.lane.side != "v100":
            raise RerankSkipped()
        try:
            return self.reranker.scores(query, texts, until=until)
        except RemoteUnavailable as exc:
            self.lane._down(exc.code)
            raise RerankSkipped() from None
        except TimeoutError:
            raise RerankSkipped() from None
