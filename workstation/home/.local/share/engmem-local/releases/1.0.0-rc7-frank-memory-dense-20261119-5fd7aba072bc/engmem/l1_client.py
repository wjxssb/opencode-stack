"""The bridge's way to the CPU model service (l1_vectors): one JSON line each way over a unix socket. No numpy, no model in this process."""
from __future__ import annotations

import json
import socket


class ModelsUnavailable(Exception):
    pass


class ModelClient:
    def __init__(self, path):
        self.path = str(path)

    def _call(self, request, timeout):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(timeout)
                conn.connect(self.path)
                conn.sendall(json.dumps(request, ensure_ascii=False).encode() + b"\n")
                with conn.makefile("rb") as stream:
                    answer = json.loads(stream.readline())
        except (OSError, ValueError) as exc:
            raise ModelsUnavailable(type(exc).__name__) from None
        if "error" in answer:
            raise ModelsUnavailable(str(answer["error"]))
        return answer

    def search(self, query, scope, *, limit=50, timeout=30.0):
        return self._call({"op": "search", "query": query, "scope": scope, "limit": limit, "within": timeout}, timeout)

    def rerank(self, query, texts, *, timeout=30.0):
        return self._call({"op": "rerank", "query": query, "texts": texts, "within": timeout}, timeout)["scores"]

    def status(self, *, timeout=2.0):
        return self._call({"op": "status"}, timeout)
