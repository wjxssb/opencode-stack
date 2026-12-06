"""Transport: NDJSON over TCP loopback, request ids, operation ids, deadlines; bpy only on the main thread.

Frame = one JSON object per line (UTF-8, '\n'; JSON never contains a raw newline). Client → add-on:
  {"v":1, "type":"request", "id":"r7", "op":"edit", "params":{...}, "operation_id":"op-…", "deadline_ms":20000}
Add-on → client:
  {"v":1, "type":"response", "id":"r7", "ok":true, "result":{...}, "operation_id":"op-…", "state":"SUCCEEDED",
   "scene_revision":13, "timing":{"queue_ms":…, "main_ms":…}}
  {"v":1, "type":"response", "id":"r7", "ok":false, "error":{"code":"STALE_CONTEXT", "message":…, "details":…,
   "next_action":…}, ...}
A main-thread op still running at its deadline answers ok:true, state RUNNING (or QUEUED) and keeps running;
op_status / op_wait (answered without the main thread) return its outcome later. The same operation_id is never
executed twice: a repeat returns the recorded state or result (`replayed`). Requests are multiplexed: any number
may be in flight per connection; replies carry the request id.

Answered on the connection thread (work while the main thread is busy): hello, ping, status, op_status, op_wait,
lease_status, lease_release, pause. Everything else is queued for the main thread; when a render/bake is running or
the main thread has not ticked for MAIN_STALL_S, such ops are answered at once with RENDER_BUSY / MAIN_THREAD_BUSY.
"""
import json
import os
import queue
import secrets
import socket
import threading
import time
import traceback
import uuid

import bpy

from . import runtime as rt

MAX_FRAME = 64 * 1024 * 1024
MAIN_STALL_S = 1.0
JOURNAL_KEEP = 512
JOURNAL_BYTES = 64 * 1024 * 1024
TICK_ACTIVE = 0.004
TICK_IDLE = 0.02
ACTIVE_WINDOW_S = 5.0
CLIENT_OPS = {"hello", "ping", "status", "op_status", "op_wait", "lease_status", "lease_release", "pause"}


def token_path():
    return os.environ.get("OBB_TOKEN_FILE") or os.path.join(rt.state_dir(), "token")


def ensure_token():
    path = token_path()
    try:
        with open(path, encoding="utf-8") as f:
            tok = f.read().strip()
        if tok:
            return tok
    except OSError:
        pass
    tok = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    return tok


class Journal:
    """operation_id → state/result; bounded; thread-safe."""

    def __init__(self):
        self.lock = threading.Lock()
        self.ops = {}
        self.order = []
        self.bytes = 0

    def begin(self, op_id, op, session):
        with self.lock:
            rec = self.ops.get(op_id)
            if rec is not None:
                return rec, False
            rec = {"operation_id": op_id, "op": op, "session": session, "state": "QUEUED", "t_queued": time.time(),
                   "event": threading.Event()}
            self.ops[op_id] = rec
            self.order.append(op_id)
            self._prune()
            return rec, True

    def get(self, op_id):
        with self.lock:
            return self.ops.get(op_id)

    def finish(self, rec, ok, payload, main_ms):
        with self.lock:
            rec["state"] = "SUCCEEDED" if ok else "FAILED"
            rec["t_done"] = time.time()
            rec["main_ms"] = round(main_ms, 1)
            rec["result" if ok else "error"] = payload
            try:
                rec["bytes"] = len(json.dumps(payload, default=str))
            except Exception:
                rec["bytes"] = 0
            self.bytes += rec["bytes"]
            self._prune()
        rec["event"].set()

    def _prune(self):
        while len(self.order) > JOURNAL_KEEP or self.bytes > JOURNAL_BYTES:
            old = self.order.pop(0)
            rec = self.ops.pop(old, None)
            if rec:
                self.bytes -= rec.get("bytes", 0)

    def view(self, rec, with_payload=True):
        out = {k: rec.get(k) for k in ("operation_id", "op", "state", "t_queued", "t_started", "t_done", "main_ms")}
        if with_payload and rec.get("state") in ("SUCCEEDED", "FAILED"):
            out["result" if rec["state"] == "SUCCEEDED" else "error"] = rec.get("result") if rec["state"] == "SUCCEEDED" else rec.get("error")
        return out


class Server:
    def __init__(self, port, dispatch):
        self.port = port
        self.dispatch = dispatch          # op → fn(params) (main thread)
        self.sock = None
        self.running = False
        self.thread = None
        self.clients = {}
        self.clients_lock = threading.Lock()
        self.mainq = queue.Queue()
        self.journal = Journal()
        self.token = ensure_token()
        self.last_request = 0.0
        self.busy = None                  # (operation_id, op, since) while the main thread runs our op
        self.stats = {"requests": 0, "main_ops": 0, "errors": 0}

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        if self.running:
            return
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        for attempt in range(20):  # a previous listener of this process may still be releasing the port
            try:
                s.bind(("127.0.0.1", self.port))
                break
            except OSError as e:
                if e.errno != 98 or attempt == 19:  # EADDRINUSE
                    s.close()
                    raise
                time.sleep(0.1)
        s.listen(16)
        s.settimeout(0.5)
        self.sock = s
        self.running = True
        self.thread = threading.Thread(target=self._accept, name="obb-accept", daemon=True)
        self.thread.start()
        if not bpy.app.timers.is_registered(self._tick):
            bpy.app.timers.register(self._tick, first_interval=TICK_IDLE, persistent=True)

    def stop(self):
        self.running = False
        try:
            if bpy.app.timers.is_registered(self._tick):
                bpy.app.timers.unregister(self._tick)
        except Exception:
            pass
        with self.clients_lock:
            conns = list(self.clients.values())
            self.clients.clear()
        for c in conns:
            c.close()
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)  # wakes the accept thread now, not at its next timeout
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=1.0)
            self.thread = None

    # ------------------------------------------------------------------ network threads
    def _accept(self):
        while self.running:
            try:
                s, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if addr[0] not in ("127.0.0.1", "::1"):
                s.close()
                continue
            c = Conn(self, s)
            with self.clients_lock:
                self.clients[c.id] = c
            threading.Thread(target=c.loop, name=f"obb-client-{c.id[:6]}", daemon=True).start()

    def drop(self, c):
        with self.clients_lock:
            self.clients.pop(c.id, None)
        rt.LEASE.release(client=c.id)

    # ------------------------------------------------------------------ requests
    def handle(self, c, msg):
        self.stats["requests"] += 1
        self.last_request = time.time()
        rid, op = msg.get("id"), msg.get("op")
        params = msg.get("params") or {}
        if not c.authed:
            if op != "hello" or params.get("token") != self.token:
                c.send({"v": 1, "type": "response", "id": rid, "ok": False,
                        "error": {"code": "PROTOCOL_ERROR", "message": "send hello with the token first"}})
                c.close()
                return
        if op in CLIENT_OPS:
            c.send(self._client_op(c, rid, op, params))
            return
        if op not in self.dispatch:
            c.send(self._error(rid, "VALIDATION_FAILED", f"unknown op '{op}'", {"valid": sorted(set(self.dispatch) | CLIENT_OPS)}))
            return
        op_id = msg.get("operation_id") or params.get("operation_id") or f"op-{uuid.uuid4().hex[:16]}"
        params = {**params, "operation_id": op_id, "session": params.get("session") or msg.get("session") or c.session,
                  "client": c.id}
        busy = self._busy_reason(op)
        existing = self.journal.get(op_id)
        if busy and existing is None and not params.get("queue_if_busy"):
            c.send(self._error(rid, busy[0], busy[1], busy[2], op_id))
            return
        rec, fresh = self.journal.begin(op_id, op, params.get("session"))
        if fresh:
            self.mainq.put((rec, op, params))
        deadline = msg.get("deadline_ms")
        waited = rec["event"].wait(None if deadline is None else max(0.0, float(deadline) / 1000.0))
        c.send(self._outcome(rid, rec, replayed=not fresh, finished=waited))

    def _busy_reason(self, op):
        if op in ("lookup",):
            return None
        data = rt.SHARED.data
        if data["render"]["active"] and op not in ("capsule", "status"):
            return ("RENDER_BUSY", "a render or bake is running in Blender",
                    {"since": data["render"]["since"], "next_action": rt.NEXT_ACTION["RENDER_BUSY"]})
        stall = time.time() - data["main"]["last_tick"]
        if stall > MAIN_STALL_S:
            b = self.busy
            return ("MAIN_THREAD_BUSY", f"Blender's main thread has not run for {stall:.1f}s",
                    {"stalled_s": round(stall, 1), "our_op": {"operation_id": b[0], "op": b[1], "running_s": round(time.time() - b[2], 1)} if b else None,
                     "queue": self.mainq.qsize(), "next_action": rt.NEXT_ACTION["MAIN_THREAD_BUSY"]})
        return None

    def _client_op(self, c, rid, op, params):
        base = {"v": 1, "type": "response", "id": rid, "ok": True}
        if op == "hello":
            c.authed = True
            c.client_name = params.get("client")
            c.session = params.get("session")
            return {**base, "result": {"protocol": rt.PROTOCOL, "addon": rt.RUNTIME_VERSION, "blender": bpy.app.version_string,
                                       "client_id": c.id, "instance": rt.INSTANCE, "scene_revision": rt.SHARED.data["scene_revision"],
                                       "context_revision": rt.SHARED.data["context_revision"]}}
        if op == "ping":
            return {**base, "result": {"pong": True, "scene_revision": rt.SHARED.data["scene_revision"], "t": time.time()}}
        if op == "status":
            data = rt.SHARED.get()
            b = self.busy
            data["main"]["stalled_s"] = round(time.time() - data["main"]["last_tick"], 3)
            data["main"]["our_op"] = {"operation_id": b[0], "op": b[1], "running_s": round(time.time() - b[2], 2)} if b else None
            data["queue"] = self.mainq.qsize()
            data["lease"] = rt.LEASE.view()
            data["clients"] = len(self.clients)
            data["stats"] = dict(self.stats)
            return {**base, "result": data}
        if op in ("op_status", "op_wait"):
            rec = self.journal.get(params.get("operation_id"))
            if rec is None:
                return {**base, "result": {"operation_id": params.get("operation_id"), "state": "UNKNOWN",
                                           "why": "not in this Blender's journal (never received, or pruned)"}}
            if op == "op_wait" and rec["state"] in ("QUEUED", "RUNNING"):
                d = params.get("deadline_ms")
                rec["event"].wait(None if d is None else max(0.0, float(d) / 1000.0))
            return {**base, "result": self.journal.view(rec)}
        if op == "lease_status":
            return {**base, "result": {"lease": rt.LEASE.view()}}
        if op == "lease_release":
            return {**base, "result": {"released": rt.LEASE.release(session=params.get("session") or c.session)}}
        if op == "pause":
            rt.SHARED.update(paused=True)
            return {**base, "result": {"paused": True, "note": "only the user can resume, from the OpenCode panel in Blender"}}
        return self._error(rid, "VALIDATION_FAILED", f"unknown op {op}")

    def _error(self, rid, code, message, details=None, op_id=None):
        err = {"code": code, "message": message}
        if details:
            if "next_action" in details:
                err["next_action"] = details.pop("next_action")
            err["details"] = details
        out = {"v": 1, "type": "response", "id": rid, "ok": False, "error": err,
               "scene_revision": rt.SHARED.data["scene_revision"]}
        if op_id:
            out["operation_id"] = op_id
            out["state"] = "REFUSED"
        return out

    def _outcome(self, rid, rec, replayed, finished):
        out = {"v": 1, "type": "response", "id": rid, "operation_id": rec["operation_id"], "state": rec["state"],
               "scene_revision": rt.SHARED.data["scene_revision"], "replayed": replayed}
        if rec["state"] in ("QUEUED", "RUNNING"):
            out["ok"] = True
            out["pending"] = True
            out["result"] = {"state": rec["state"], "operation_id": rec["operation_id"],
                             "running_s": round(time.time() - (rec.get("t_started") or rec["t_queued"]), 2)}
            return out
        out["ok"] = rec["state"] == "SUCCEEDED"
        if out["ok"]:
            out["result"] = rec.get("result")
        else:
            out["error"] = rec.get("error")
        out["timing"] = {"queue_ms": round(((rec.get("t_started") or rec["t_queued"]) - rec["t_queued"]) * 1000, 1),
                         "main_ms": rec.get("main_ms")}
        return out

    # ------------------------------------------------------------------ main thread
    def _tick(self):
        if not self.running:
            return None
        now = time.time()
        rt.SHARED.data["main"]["last_tick"] = now
        rt.ACT.tick()
        while True:
            try:
                rec, op, params = self.mainq.get_nowait()
            except queue.Empty:
                break
            rec["state"] = "RUNNING"
            rec["t_started"] = time.time()
            self.busy = (rec["operation_id"], op, rec["t_started"])
            rt.SHARED.update(main={"busy_op": op, "since": rec["t_started"], "last_tick": time.time()})
            t0 = time.perf_counter()
            try:
                result = self.dispatch[op](params)
                ok = True
            except rt.OBBError as e:
                result, ok = e.as_dict(), False
            except Exception as e:
                traceback.print_exc()
                result, ok = {"code": "PYTHON_RUNTIME", "message": f"bridge bug in {op}: {type(e).__name__}: {e}"[:500],
                              "details": {"traceback": traceback.format_exc()[-1500:]}}, False
                self.stats["errors"] += 1
            self.stats["main_ops"] += 1
            self.busy = None
            rt.SHARED.update(main={"busy_op": None, "since": None, "last_tick": time.time()})
            self.journal.finish(rec, ok, result, (time.perf_counter() - t0) * 1000)
        return TICK_ACTIVE if now - self.last_request < ACTIVE_WINDOW_S else TICK_IDLE


class Conn:
    def __init__(self, server, sock):
        self.server = server
        self.sock = sock
        self.id = uuid.uuid4().hex
        self.authed = False
        self.session = None
        self.client_name = None
        self.wlock = threading.Lock()
        self.closed = False

    def send(self, obj):
        data = (json.dumps(obj, default=str, separators=(",", ":")) + "\n").encode("utf-8")
        with self.wlock:
            if self.closed:
                return
            try:
                self.sock.sendall(data)
            except OSError:
                self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        self.server.drop(self)

    def loop(self):
        buf = b""
        try:
            while self.server.running and not self.closed:
                chunk = self.sock.recv(1 << 16)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_FRAME and b"\n" not in buf:
                    self.send({"v": 1, "type": "response", "id": None, "ok": False,
                               "error": {"code": "PROTOCOL_ERROR", "message": f"frame larger than {MAX_FRAME} bytes"}})
                    break
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8"))
                        if not isinstance(msg, dict):
                            raise ValueError("frame is not an object")
                    except (ValueError, UnicodeDecodeError) as e:
                        self.send({"v": 1, "type": "response", "id": None, "ok": False,
                                   "error": {"code": "PROTOCOL_ERROR", "message": f"bad frame: {e}"[:200]}})
                        if not self.authed:
                            raise ConnectionAbortedError("unauthenticated garbage")
                        continue
                    if not self.authed or msg.get("op") == "hello":
                        # Authentication is ordered: nothing after hello may be checked before hello is done.
                        self._safe_handle(msg)
                        continue
                    # Every other request runs on its own thread: a long main-thread op never blocks this
                    # connection's pings, status queries or other requests (multiplexing).
                    threading.Thread(target=self._safe_handle, args=(msg,), daemon=True).start()
        except (OSError, ConnectionAbortedError):
            pass
        finally:
            self.close()

    def _safe_handle(self, msg):
        try:
            self.server.handle(self, msg)
        except Exception as e:
            traceback.print_exc()
            self.send({"v": 1, "type": "response", "id": msg.get("id"), "ok": False,
                       "error": {"code": "PROTOCOL_ERROR", "message": f"{type(e).__name__}: {e}"[:300]}})
