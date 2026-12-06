#!/usr/bin/env python3
"""mcp-remote-bridge: a local stdio MCP server that forwards to a remote Streamable HTTP MCP server.

Run behind mcp-lazy, so OpenCode lists the tools from mcp-lazy's cache and this bridge (and its remote session) exists
only while calls are being made:

    mcp-lazy --name codesearch --cache-ignore-cwd --idle-reap 300 --reap-catalog-only 30 -- \\
        /usr/bin/python3 -I -B bridge.py --url https://mcp.grep.app

What it guarantees (audit 2026-11-12: codesearch and libdocs dropped and never came back):
- It never exits because of the remote side. A dropped connection, an expired session (404), a 5xx/429 or a timeout
  re-initializes the remote session and retries with bounded backoff; when that is used up the call gets a typed,
  retryable error ("UPSTREAM_UNAVAILABLE ... A retry may succeed.") and the next call starts over. So the server is
  never "failed" or "disabled" in OpenCode because the remote end had a bad minute.
- No push stream: it never opens the GET stream. One remote session per bridge process, opened on the first request.
- Headers come from --header NAME=VALUE or --header-file NAME=PATH (the file's content, stripped). Header values are
  never logged, printed or put into an error message; the log names the header, never its value.

Only for servers whose calls are safe to repeat (search and documentation lookups): a call whose answer was lost in
transit is sent again. Standard library only.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import threading
import time
import urllib.parse

VERSION = "0.1.0"
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
LOCAL_METHODS = {"ping"}


class Upstream(Exception):
    """A remote failure worth a retry. `expired` means the session id is gone (404)."""

    def __init__(self, kind: str, detail: str, *, expired: bool = False, status: int | None = None):
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail, self.expired, self.status = kind, detail, expired, status


class Fatal(Exception):
    """A remote answer that a retry does not change (4xx other than 404/408/425/429)."""

    def __init__(self, status: int, detail: str):
        super().__init__(f"HTTP {status}: {detail}")
        self.status, self.detail = status, detail


class Bridge:
    def __init__(self, url: str, headers: dict, *, timeout: float, deadline: float, backoff: list, log):
        self.url = urllib.parse.urlsplit(url)
        if self.url.scheme not in ("http", "https") or not self.url.hostname or self.url.username or self.url.password:
            raise SystemExit("--url must be http(s)://host[:port]/path without credentials")
        self.path = (self.url.path or "/") + (("?" + self.url.query) if self.url.query else "")
        self.headers = headers
        self.secrets = [v for v in headers.values() if v]
        self.timeout, self.deadline, self.backoff = timeout, deadline, backoff
        self.log = log
        self.session: str | None = None
        self.ready = False                    # initialized; a stateless server gives no session id at all
        self.protocol: str | None = None
        self.init_params: dict | None = None
        self.init_result: dict | None = None
        self.lock = threading.Lock()          # one (re)initialize at a time
        self.out = threading.Lock()           # one line at a time on stdout
        self.inflight: dict = {}              # client request id -> {"cancel": Event, "conn": HTTPConnection|None}
        self.generation = 0

    # ---- output ------------------------------------------------------------------------------------------------
    def send(self, msg: dict) -> None:
        line = json.dumps(msg, separators=(",", ":"), ensure_ascii=False)
        with self.out:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def scrub(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "<redacted>")
        return text[:300]

    # ---- HTTP --------------------------------------------------------------------------------------------------
    def _conn(self, timeout: float):
        cls = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
        return cls(self.url.hostname, self.url.port, timeout=timeout)

    def post(self, message: dict, *, want: object = None, track: dict | None = None, timeout: float | None = None):
        """POST one JSON-RPC message. Returns the response to `want` (a request id), forwarding any other message the
        server streams (progress, logging) to the client; None for a notification (202)."""
        body = json.dumps(message, separators=(",", ":")).encode()
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **self.headers}
        if self.session:
            h["Mcp-Session-Id"] = self.session
        if self.protocol:
            h["MCP-Protocol-Version"] = self.protocol
        conn = self._conn(timeout or self.timeout)
        if track is not None:
            track["conn"] = conn
        try:
            conn.request("POST", self.path, body=body, headers=h)
            r = conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            raise Upstream("CONNECTION", type(e).__name__ + (": " + self.scrub(str(e)) if str(e) else "")) from None
        try:
            sid = r.getheader("Mcp-Session-Id")
            if r.status == 404:
                # with a session id: it expired. Without one (a stateless server, or a proxy or CDN in front of it): the
                # same answer to a new session decides; a wrong URL fails every attempt and ends as a typed error.
                r.read()
                raise Upstream("SESSION_EXPIRED" if self.session else "HTTP_404", "the remote server does not know this session or path",
                               expired=True, status=404)
            if r.status in RETRYABLE_STATUS:
                r.read()
                raise Upstream("HTTP_" + str(r.status), r.reason or "", status=r.status)
            if r.status >= 400:
                detail = r.read(2000).decode("utf-8", "replace")
                raise Fatal(r.status, self.scrub(detail))
            if sid and message.get("method") == "initialize":
                self.session = sid
            if want is None:
                r.read()
                return None
            ctype = (r.getheader("Content-Type") or "").split(";")[0].strip().lower()
            if ctype == "text/event-stream":
                return self._sse(r, want, track)
            raw = r.read()
            try:
                value = json.loads(raw)
            except ValueError:
                raise Upstream("BAD_RESPONSE", f"not JSON ({len(raw)} bytes)") from None
            for m in value if isinstance(value, list) else [value]:
                if isinstance(m, dict) and m.get("id") == want and ("result" in m or "error" in m):
                    return m
                if isinstance(m, dict):
                    self.send(m)
            raise Upstream("BAD_RESPONSE", "no answer for this request in the response")
        except (OSError, http.client.HTTPException) as e:
            if track is not None and track["cancel"].is_set():
                raise Cancelled() from None
            raise Upstream("CONNECTION", type(e).__name__) from None
        finally:
            conn.close()

    def _sse(self, r, want, track):
        data = []
        while True:
            if track is not None and track["cancel"].is_set():
                raise Cancelled()
            line = r.readline()
            if not line:
                raise Upstream("STREAM_ENDED", "the event stream ended before the answer")
            line = line.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
                continue
            if line == "" and data:
                try:
                    m = json.loads("\n".join(data))
                except ValueError:
                    data = []
                    continue
                data = []
                if isinstance(m, dict) and m.get("id") == want and ("result" in m or "error" in m):
                    return m
                if isinstance(m, dict) and "method" in m:
                    self.send(m)           # progress / logging for the client

    # ---- session -----------------------------------------------------------------------------------------------
    def initialize(self, generation: int) -> None:
        with self.lock:
            if self.generation != generation and self.ready:
                return                      # another thread re-initialized meanwhile
            self.session, self.protocol, self.ready = None, None, False
            params = self.init_params or {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "mcp-remote-bridge", "version": VERSION}}
            m = self.post({"jsonrpc": "2.0", "id": "bridge-init", "method": "initialize", "params": params}, want="bridge-init")
            if "error" in m:
                raise Fatal(400, self.scrub(json.dumps(m["error"])))
            self.init_result = m["result"]
            self.protocol = m["result"].get("protocolVersion") or params.get("protocolVersion")
            self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.ready = True
            self.generation += 1
            self.log(f"remote session opened (generation {self.generation}, protocol {self.protocol})")

    def call(self, msg: dict, track: dict | None = None) -> dict:
        """Forward one request with re-initialize and bounded retry. Raises Upstream when the budget is used up."""
        start = time.monotonic()
        last: Upstream | None = None
        for attempt, pause in enumerate([0.0] + self.backoff):
            if pause:
                if track is not None and track["cancel"].wait(pause):
                    raise Cancelled()
                if track is None:
                    time.sleep(pause)
            left = self.deadline - (time.monotonic() - start)
            if left <= 1:
                break
            gen = self.generation
            try:
                if not self.ready:
                    self.initialize(gen)
                return self.post(msg, want=msg["id"], track=track, timeout=min(self.timeout, left))
            except Upstream as e:
                if track is not None and track["cancel"].is_set():
                    raise Cancelled() from None
                last = e
                if e.expired or e.kind in ("CONNECTION", "STREAM_ENDED") or (e.status or 0) >= 500:
                    with self.lock:
                        if self.generation == gen:
                            self.ready = False     # the next attempt opens a new session
                self.log(f"attempt {attempt + 1} for {msg.get('method')}: {e.kind}")
        raise last or Upstream("DEADLINE", "no attempt fitted in the deadline")

    # ---- client side -------------------------------------------------------------------------------------------
    def handle(self, msg: dict) -> None:
        method, rid = msg.get("method"), msg.get("id")
        if rid is None:                                   # a notification from the client
            if method == "notifications/cancelled":
                target = (msg.get("params") or {}).get("requestId")
                t = self.inflight.get(json.dumps(target))
                if t:
                    t["cancel"].set()
                    c = t.get("conn")
                    if c is not None:
                        try:
                            c.sock and c.sock.shutdown(2)
                        except OSError:
                            pass
                if self.session:
                    try:
                        self.post(msg, timeout=10)
                    except (Upstream, Fatal):
                        pass
            return                                        # notifications/initialized: the bridge sends its own
        if method == "initialize":
            self.init_params = msg.get("params") or {}
            try:
                self.initialize(self.generation)
                self.send({"jsonrpc": "2.0", "id": rid, "result": self.init_result})
            except (Upstream, Fatal) as e:
                # no catalog without the remote end: OpenCode retries a failed local server; the bridge keeps running
                self.send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": f"UPSTREAM_UNAVAILABLE: {e}",
                                                                   "data": {"retryable": True}}})
            return
        if method in LOCAL_METHODS:
            self.send({"jsonrpc": "2.0", "id": rid, "result": {}})
            return
        threading.Thread(target=self._request, args=(msg,), daemon=True).start()

    def _request(self, msg: dict) -> None:
        rid = msg["id"]
        key = json.dumps(rid)
        track = {"cancel": threading.Event(), "conn": None}
        self.inflight[key] = track
        try:
            self.send(self.call(msg, track))
        except Cancelled:
            pass                                          # a cancelled request gets no answer
        except (Upstream, Fatal) as e:
            code = "UPSTREAM_UNAVAILABLE" if isinstance(e, Upstream) else "UPSTREAM_REFUSED"
            retry = "maybe" if isinstance(e, Upstream) else "no"
            sentence = "A retry may succeed." if isinstance(e, Upstream) else "Retrying unchanged fails the same way."
            text = f"{code}: {self.url.hostname} {e} ({sentence})"
            if msg.get("method") == "tools/call":
                self.send({"jsonrpc": "2.0", "id": rid, "result": {
                    "isError": True, "content": [{"type": "text", "text": text}],
                    "structuredContent": {"ok": False, "error": {"code": code, "message": text, "fault": "state" if retry == "maybe" else "capability",
                                                                 "retry": retry, "upstream": self.url.hostname}}}})
            else:
                self.send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": text,
                                                                   "data": {"code": code, "retryable": retry == "maybe"}}})
        finally:
            self.inflight.pop(key, None)

    def close(self) -> None:
        if not self.session:
            return
        try:
            conn = self._conn(5)
            conn.request("DELETE", self.path, headers={**self.headers, "Mcp-Session-Id": self.session})
            conn.getresponse().read()
            conn.close()
        except (OSError, http.client.HTTPException):
            pass


class Cancelled(Exception):
    pass


def parse_headers(pairs: list, files: list) -> dict:
    out = {}
    for p in pairs or []:
        name, sep, value = p.partition("=")
        if not sep or not name:
            raise SystemExit("--header takes NAME=VALUE")
        out[name] = value
    for p in files or []:
        name, sep, path = p.partition("=")
        if not sep or not name:
            raise SystemExit("--header-file takes NAME=PATH")
        try:
            with open(path, encoding="utf-8") as f:
                out[name] = f.read().strip()
        except OSError as e:
            raise SystemExit(f"--header-file {name}: cannot read the file ({type(e).__name__})")
    return out


def main(argv=None) -> None:
    a = argparse.ArgumentParser(prog="mcp-remote-bridge", allow_abbrev=False)
    a.add_argument("--url", required=True)
    a.add_argument("--header", action="append", metavar="NAME=VALUE")
    a.add_argument("--header-file", action="append", metavar="NAME=PATH")
    a.add_argument("--timeout", type=float, default=45.0, help="seconds per HTTP attempt")
    a.add_argument("--deadline", type=float, default=80.0, help="seconds for all attempts of one request")
    a.add_argument("--backoff", default="1,2,4", help="pauses between attempts, seconds")
    a.add_argument("--name", default="")
    args = a.parse_args(argv)
    name = args.name or urllib.parse.urlsplit(args.url).hostname or "remote"

    def log(text: str) -> None:
        sys.stderr.write(f"mcp-remote-bridge[{name}] {text}\n")
        sys.stderr.flush()

    b = Bridge(args.url, parse_headers(args.header, args.header_file), timeout=args.timeout, deadline=args.deadline,
               backoff=[float(x) for x in args.backoff.split(",") if x.strip()], log=log)
    if b.headers:
        log("headers: " + ", ".join(sorted(b.headers)))   # names only
    import signal
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # mcp-lazy's reap: close the remote session on the way out
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            for m in msg if isinstance(msg, list) else [msg]:
                if isinstance(m, dict):
                    b.handle(m)
    finally:
        b.close()


if __name__ == "__main__":
    main()
