"""Synchronous client for PROTOCOL.md, standard library only (it also runs inside the Memory container, which has numpy).

    python3 -m ragnode.client --socket S --token-file T status
    python3 -m ragnode.client --socket S --token-file T embed --kind query "text" ...
    python3 -m ragnode.client --socket S --token-file T parse file.pdf [--wait 600]

One connection per call by default (Memory's pattern: a call that fails leaves nothing open). Errors arrive as RagError with
the daemon's code, retryable flag and retry_after_ms; a socket that is not there or not answering is RagError("UNREACHABLE").
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import socket
import struct
import sys
import time

HEADER = struct.Struct(">BI")
T_JSON, T_BINARY = 0x4A, 0x42


class RagError(Exception):
    def __init__(self, code, retryable=True, retry_after_ms=None, detail=None):
        super().__init__(code)
        self.code, self.retryable, self.retry_after_ms, self.detail = code, retryable, retry_after_ms, detail or {}


def read_token(path):
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        raise PermissionError(f"token file {path} must be private (mode {mode:o})")
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def _recv_exact(conn, n):
    chunks, got = [], 0
    while got < n:
        b = conn.recv(min(1 << 20, n - got))
        if not b:
            raise RagError("UNREACHABLE", detail={"why": "closed"})
        chunks.append(b)
        got += len(b)
    return b"".join(chunks)


class Client:
    def __init__(self, socket_path, token=None, token_file=None, name="ragnode-client", timeout=30.0):
        self.socket_path, self.timeout, self.name = socket_path, timeout, name
        self.token = token if token is not None else read_token(token_file)
        self.conn, self.welcome = None, None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def open(self, timeout=None):
        try:
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.settimeout(timeout or min(self.timeout, 10.0))
            c.connect(self.socket_path)
        except OSError as exc:
            raise RagError("UNREACHABLE", detail={"why": type(exc).__name__}) from None
        self.conn = c
        self._send({"type": "hello", "protocol": [1], "token": self.token, "client": {"name": self.name, "version": "0.1.0"}})
        w = self._recv(timeout or 10.0)
        if w.get("type") != "welcome":
            self.close()
            raise RagError(w.get("code", "UNAUTHORIZED"), retryable=bool(w.get("retryable")))
        self.welcome = w
        return w

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            finally:
                self.conn = None

    def _send(self, obj, binary=None):
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
        data = HEADER.pack(T_JSON, len(body)) + body
        if binary is not None:
            data += HEADER.pack(T_BINARY, len(binary)) + binary
        try:
            self.conn.sendall(data)
        except OSError as exc:
            raise RagError("UNREACHABLE", detail={"why": type(exc).__name__}) from None

    def _recv(self, timeout):
        self.conn.settimeout(timeout)
        try:
            kind, length = HEADER.unpack(_recv_exact(self.conn, HEADER.size))
            if kind != T_JSON or length > 8 << 20:
                raise RagError("BAD_FRAME", retryable=False)
            body = _recv_exact(self.conn, length)
        except socket.timeout:
            raise RagError("DEADLINE") from None
        except OSError as exc:
            raise RagError("UNREACHABLE", detail={"why": type(exc).__name__}) from None
        try:
            out = json.loads(body)
            if not isinstance(out, dict) or not isinstance(out.get("type"), str):
                raise ValueError("invalid message")
            return out
        except (ValueError, UnicodeError):
            raise RagError("BAD_FRAME", retryable=False) from None

    def call(self, obj, timeout=None, binary=None):
        own = self.conn is None
        if own:
            self.open()
        try:
            self._send(obj, binary)
            answer = self._recv(timeout or self.timeout)
        finally:
            if own:
                self.close()
        if answer.get("type") == "error":
            raise RagError(answer["code"], bool(answer.get("retryable")), answer.get("retry_after_ms"), answer)
        return answer

    # -- operations ----------------------------------------------------------------------------------------------------
    def status(self, timeout=5.0):
        return self.call({"type": "status"}, timeout)

    def embed(self, texts, kind="passage", task="memory", expect=None, timeout=None):
        import numpy as np
        out = self.call({"type": "embed", "texts": list(texts), "kind": kind, "task": task, "expect": expect}, timeout)
        v = out["vectors"]
        raw = base64.b64decode(v["f16"])
        return np.frombuffer(raw, dtype="<f2").reshape(v["n"], v["dim"]).astype(np.float32), out["model"]

    def rerank(self, query, texts, task="memory", expect=None, within_ms=None, timeout=None):
        out = self.call({"type": "rerank", "query": query, "texts": list(texts), "task": task, "expect": expect, "within_ms": within_ms},
                        timeout)
        return out["scores"], out["model"]

    def parse_submit(self, data, pages=None, timeout=120.0, request_key=None):
        msg = {"type": "parse_submit", "pages": pages, "bytes": len(data)}
        if request_key is not None:
            msg.update(request_key=request_key, sha256=hashlib.sha256(data).hexdigest())
        return self.call(msg, timeout, binary=data)

    def parse_status(self, job):
        return self.call({"type": "parse_status", "job": job}, 10.0)

    def parse_result(self, job, drop=True, timeout=60.0):
        return self.call({"type": "parse_result", "job": job, "drop": drop}, timeout)

    def parse_cancel(self, job):
        return self.call({"type": "parse_cancel", "job": job}, 10.0)

    def parse(self, data, pages=None, wait_s=1800.0, poll_s=2.0):
        job = self.parse_submit(data, pages)["job"]
        until = time.monotonic() + wait_s
        while time.monotonic() < until:
            st = self.parse_status(job)
            if st["state"] == "DONE":
                return self.parse_result(job)
            if st["state"] == "FAILED":
                raise RagError(st.get("reason") or "PARSE_FAILED", retryable=False, detail=st)
            time.sleep(poll_s)
        raise RagError("DEADLINE", detail={"job": job})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True)
    ap.add_argument("--token-file", required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    e = sub.add_parser("embed")
    e.add_argument("--kind", default="query")
    e.add_argument("texts", nargs="+")
    p = sub.add_parser("parse")
    p.add_argument("file")
    p.add_argument("--wait", type=float, default=1800)
    a = ap.parse_args()
    c = Client(a.socket, token_file=a.token_file)
    try:
        if a.cmd == "status":
            print(json.dumps(c.status(), indent=1))
        elif a.cmd == "embed":
            v, model = c.embed(a.texts, a.kind)
            print(json.dumps({"model": model, "shape": list(v.shape)}))
        else:
            r = c.parse(open(a.file, "rb").read(), wait_s=a.wait)
            print(json.dumps({"pages": len(r["pages"]), "seconds": r.get("seconds"), "parser": r.get("parser")}))
    except RagError as exc:
        print(json.dumps({"error": exc.code, "retryable": exc.retryable, "retry_after_ms": exc.retry_after_ms}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
