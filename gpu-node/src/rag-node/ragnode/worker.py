"""The model worker: one process holding the GPU models, driven by the daemon over its stdin/stdout.

    python -m ragnode.worker            (started by ragnode.server; never by hand)

Frames as in protocol.py. Requests: {"type":"load","role":"retrieval"|"parse","spec":{…}}, {"type":"embed",…},
{"type":"rerank",…}, {"type":"parse_pages",…}, {"type":"info"}. One request at a time; the daemon orders them (queries before
bulk work). A worker that dies takes its GPU memory with it, so the daemon never needs to free memory itself.

Bulk work is paced inside the worker (thermal.Pacer: temperature, and an average-power budget after the 2026-11-13 card loss
at 68 °C and ~290 W); queries and reranks are never paced, they are short.
"""
from __future__ import annotations

import base64
import json
import os
import struct
import sys
import time
import traceback

from . import protocol as P

HEADER = P.HEADER


def _read(stream):
    head = stream.read(HEADER.size)
    if len(head) < HEADER.size:
        return None
    kind, length = HEADER.unpack(head)
    body = stream.read(length)
    return kind, body


def _write(stream, obj):
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
    if len(body) > P.LIMITS['max_json_bytes']:
        body = json.dumps({'type':'error','code':'RESULT_TOO_LARGE','error':'Use smaller page windows',
                           'rid':obj.get('rid'),'max_pages_hint':8},separators=(',',':')).encode()
    stream.write(HEADER.pack(P.T_JSON, len(body)) + body)
    stream.flush()


class SpeechActivity:
    """Is a dictation running on the speech daemon? (its status: sessions > 0 or a queued one-shot). Asked at most once a
    second over its socket with the scheduler token; any failure counts as 'not busy' so a broken link never stalls work."""

    def __init__(self, sock, token_file):
        self.sock, self.token_file, self.at, self.value = sock, token_file, 0.0, False

    def busy(self):
        import socket
        now = time.monotonic()
        if now - self.at < 1.0:
            return self.value
        self.at = now
        try:
            token = P.read_token_file(self.token_file)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                c.settimeout(2)
                c.connect(self.sock)
                for obj in ({"type": "hello", "protocol": [1], "token": token, "role": "scheduler", "client": {"name": "rag-yield", "version": "0.1.0"}},
                            {"type": "status"}):
                    body = json.dumps(obj).encode()
                    c.sendall(HEADER.pack(P.T_JSON, len(body)) + body)
                answers = []
                for _ in range(2):
                    head = c.recv(HEADER.size, socket.MSG_WAITALL)
                    _, n = HEADER.unpack(head)
                    buf = b""
                    while len(buf) < n:
                        buf += c.recv(n - len(buf))
                    answers.append(json.loads(buf))
            st = answers[-1]
            self.value = st.get("type") == "status" and bool(st.get("sessions") or st.get("queue"))
        except Exception:
            self.value = False
        return self.value


class Engines:
    def __init__(self):
        self.embedder = self.reranker = self.parser = None
        self.pacer = None
        self.fake = False

    def load(self, msg):
        spec = msg["spec"]
        if spec.get("engine") == "fake":
            from . import fake
            self.fake = True
            if msg["role"] == "retrieval":
                self.embedder, self.reranker = fake.Embedder(spec.get("embedder", {})), fake.Reranker()
            elif msg["role"] == "align":
                self.aligner = fake.Aligner()
            else:
                self.parser = fake.Parser()
            return {"type": "loaded", "role": msg["role"], "load_ms": 0, "vram": {"alloc_mib": 0}}
        import torch
        from .models import Embedder, Reranker, cap_memory
        from .thermal import Pacer
        if self.pacer is None:
            pacing = spec.get("pacing", {})
            speech = spec.get("yield_to_speech")
            check = SpeechActivity(speech["socket"], speech["token_file"]).busy if speech else None
            self.pacer = Pacer(csv_path=pacing.get("csv"), yield_check=check, **{k: v for k, v in pacing.items() if k != "csv"}).start()
        cap_memory(spec.get("cap_mib"))
        began = time.monotonic()
        if msg["role"] == "retrieval":
            e, r = spec["embedder"], spec.get("reranker")
            if e.get("engine") == "llama.cpp":
                from .models import LlamaEmbedder
                self.embedder = LlamaEmbedder(dict(e, cuda_visible_devices=os.environ.get("CUDA_VISIBLE_DEVICES", "")))
            else:
                self.embedder = Embedder(e["path"], e["profile"], max_len=e.get("max_len", 512), dim=e.get("dim"),
                                         token_budget=e.get("budget", 16384))
            self.reranker = Reranker(r["path"], r["profile"], max_len=r.get("max_len", 1024), token_budget=r.get("budget", 16384)) if r else None
        elif msg["role"] == "align":
            from .alignment import Aligner
            self.aligner = Aligner(spec, self.pacer)
        else:
            from .parse import load_parser
            self.parser = load_parser(spec, pacer=self.pacer)
        return {"type": "loaded", "role": msg["role"], "load_ms": round((time.monotonic() - began) * 1000),
                "vram": {"alloc_mib": round(torch.cuda.memory_allocated() / 2 ** 20)}}

    def embed(self, msg):
        if msg.get("bulk") and self.pacer is not None:
            self.pacer.pace()
        vectors = self.embedder.encode(msg["texts"], msg.get("kind", "passage"), task=msg.get("task_text"))
        return {"type": "vectors", "vectors": P.pack_vectors(vectors)}

    def rerank(self, msg):
        scores = self.reranker.scores(msg["query"], msg["texts"], task=msg.get("task_text"))
        return {"type": "scores", "scores": [round(float(s), 4) for s in scores]}

    def parse_pages(self, msg):
        result = self.parser.parse(msg["path"], msg.get("pages"), msg.get("out"), **({"intent":msg["intent"]} if msg.get("intent") is not None else {}))
        found={p['page'] for p in result.get('pages',[])}
        if not found or (msg.get('pages') and not set(msg['pages']).issubset(found)):
            raise ValueError('PARSE_INCOMPLETE')
        return {"type": "parsed", **result, "vram":self.info({}).get("vram")}

    def align(self, msg):
        return self.aligner.align(msg)

    def info(self, _msg):
        if self.fake:
            return {"type": "info", "vram": {"alloc_mib": 0, "peak_mib": 0}, "pacer": None}
        import torch
        return {"type": "info", "vram": {"alloc_mib": round(torch.cuda.memory_allocated() / 2 ** 20),
                                         "peak_mib": round(torch.cuda.max_memory_allocated() / 2 ** 20)},
                "pacer": self.pacer.summary() if self.pacer else None}


def main():
    P.arm_parent_guard()
    os.umask(0o077)
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr  # nothing a library prints may reach the frame stream
    engines = Engines()
    while True:
        frame = _read(stdin)
        if frame is None:
            return 0
        msg = json.loads(frame[1])
        rid = msg.get("rid")
        try:
            handler = getattr(engines, msg["type"])
            out = handler(msg)
        except Exception as exc:  # noqa: BLE001 - reported by class name only: tracebacks can quote text in flight
            code = "GPU_OOM" if type(exc).__name__ == "OutOfMemoryError" else "WORKER_ERROR"
            if msg.get("type")=="parse_pages" and (isinstance(exc,ValueError) or type(exc).__name__ in ('FileDataError','EmptyFileError','UnidentifiedImageError')):
                code="PARSE_FAILED"
            if type(exc).__name__ == "CardLost":
                code = "GPU_LOST"
            out = {"type": "error", "code": code, "error": type(exc).__name__}
            if os.environ.get("RAGNODE_DEBUG_STDERR"):
                traceback.print_exc()
        out["rid"] = rid
        _write(stdout, out)


if __name__ == "__main__":
    sys.exit(main())
