"""Minimal stdio MCP client for tests: spawn a server, initialize, list tools, call tools with optional _meta."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import uuid


class McpClient:
    def __init__(self, argv, env=None, cwd=None):
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env={**os.environ, **(env or {})}, cwd=cwd, text=True, bufsize=1, start_new_session=True)
        self._id = 0
        self._pending = {}
        self._lock = threading.Lock()
        self.progress = []
        self.stderr = []
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=lambda: [self.stderr.append(l) for l in self.p.stderr], daemon=True).start()

    def _read(self):
        for line in self.p.stdout:
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("method") == "notifications/progress":
                self.progress.append(msg["params"])
                continue
            ev = self._pending.get(msg.get("id"))
            if ev:
                ev["msg"] = msg
                ev["event"].set()

    def request(self, method, params=None, timeout=600):
        with self._lock:
            self._id += 1
            rid = self._id
        ev = {"event": threading.Event()}
        self._pending[rid] = ev
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        if not ev["event"].wait(timeout):
            raise TimeoutError(f"{method} timed out")
        self._pending.pop(rid, None)
        msg = ev["msg"]
        if "error" in msg:
            raise RuntimeError(msg["error"])
        return msg["result"]

    def initialize(self):
        r = self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.p.stdin.flush()
        return r

    def tools(self):
        return self.request("tools/list")["tools"]

    def call(self, name, args=None, *, session="ses_test", key=None, timeout=600, progress=False):
        meta = {"ai.opencode/sessionID": session, "traceparent": f"00-{uuid.uuid4().hex}-{uuid.uuid4().hex[:16]}-01",
                "ai.opencode/idempotencyKey": key or uuid.uuid4().hex}
        if progress:
            meta["progressToken"] = uuid.uuid4().hex
        t0 = time.time()
        r = self.request("tools/call", {"name": name, "arguments": args or {}, "_meta": meta}, timeout=timeout)
        r["_elapsed"] = round(time.time() - t0, 2)
        r["_key"] = meta["ai.opencode/idempotencyKey"]
        return r

    def close(self, timeout=30):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            self.p.kill()
        return self.p.returncode


def text(r):
    return "\n".join(c.get("text", "") for c in r.get("content", []) if c.get("type") == "text")


def images(r):
    return [c for c in r.get("content", []) if c.get("type") == "image"]
