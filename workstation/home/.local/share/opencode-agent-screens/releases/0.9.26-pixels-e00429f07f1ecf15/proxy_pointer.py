"""Guarded card input. The feed owns one private connection per gesture.

One seqpacket carries one operation and its patches. A fresh connection cannot
release another gesture, and an X event can neither consume a check nor answer it.
Only the current feed PID and the advertised host generation may use this channel.
The host still owns the final control, geometry and live frame checks.
"""
import json
import os
from pathlib import Path
import socket
import struct
import time
import uuid

LIMIT = 128 * 1024
FEED = ".pointer-feed.json"


def read(path):
    try:
        value = json.loads(path.read_bytes())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def started(pid):
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def identity(pid):
    return {"pid": pid, "start": started(pid)}


def publish_feed(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / FEED
    tmp = root / (FEED + "." + uuid.uuid4().hex)
    tmp.write_text(json.dumps(identity(os.getpid())))
    tmp.replace(path)


def peer(sock):
    pid, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.getuid() or pid <= 0 or started(pid) is None:
        raise PermissionError("unrecognized pointer peer")
    return identity(pid)


def stamp(directory):
    p = directory / "control.json"
    try:
        with p.open("rb") as f:
            st = os.fstat(f.fileno())
            c = json.load(f)
            if isinstance(c, dict) and c.get("mode") in ("human", "agent"):
                return [st.st_ino, st.st_mtime_ns, c.get("epoch"), c["mode"]]
    except (OSError, ValueError):
        pass
    return None


def endpoint(directory, name, fn):
    # A long card directory must not be truncated into another socket name.
    if not isinstance(name, str) or len(name) != 32 or any(c not in "0123456789abcdef" for c in name):
        raise ValueError("invalid pointer endpoint")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise PermissionError("card directory is not private")
        fn(f"/proc/self/fd/{fd}/.pointer-{name}")
    finally:
        os.close(fd)


def advertised(card):
    if not getattr(card, "dir", None):
        return None
    record = read(Path(card.dir) / "host.json")
    pid = record.get("pid")
    if (record.get("pointer_protocol") == 3 and isinstance(pid, int) and pid > 0 and
            record.get("start") and record["start"] == started(pid) and card.wid in (record.get("windows") or [])):
        return record
    return None


def send(sock, data):
    payload = json.dumps(data, allow_nan=False, separators=(",", ":")).encode()
    if len(payload) > LIMIT or sock.send(payload) != len(payload):
        raise OSError("pointer packet not sent")


class Client:
    def __init__(self, card, by):
        self.directory, self.wid, self.by = Path(card.dir), card.wid, by
        record = advertised(card)
        if not record:
            raise OSError("host unavailable")
        self.channel = record["pointer_channel"]
        self.control = stamp(self.directory)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.seq = 0
        try:
            self.sock.settimeout(0.2)
            endpoint(self.directory, self.channel, self.sock.connect)
            if peer(self.sock) != {k: record[k] for k in ("pid", "start")}:
                raise PermissionError("wrong host")
        except BaseException:
            self.close()
            raise

    def close(self):
        self.sock.close()

    def submit(self, action, button, point, size, patches, *, drawing=False, clicks=1):
        self.seq += 1
        self.end = time.monotonic() + 1.5
        self.sock.setblocking(False)
        send(self.sock, dict(seq=self.seq, channel=self.channel, wid=self.wid, control=self.control, by=self.by,
                             expires=self.end, action=action, drawing=drawing, clicks=clicks, button=button, point=point, size=size, patches=patches))

    def result(self):
        self.sock.settimeout(max(0.01, self.end - time.monotonic() + 0.5))
        reply = json.loads(self.sock.recv(2048))
        if (not isinstance(reply, dict) or type(reply.get("seq")) is not int or reply["seq"] != self.seq
                or reply.get("channel") != self.channel):
            raise OSError("unmatched pointer result")
        # Never turn a malformed or contradictory response into permission to
        # advance a gesture. A missing acknowledgement has an unknown outcome.
        ok, code = reply.get("ok"), reply.get("code")
        if type(ok) is not bool or (code is not None if ok else not isinstance(code, str) or not code):
            raise OSError("invalid pointer result")
        return reply


class Request:
    def __init__(self, port, data):
        self.port, self.data, self.conn = port, data, port.conn
        self.done = False

    def valid(self, room):
        p, d = self.port, self.data
        if self.done or p.conn is not self.conn or not p.current() or time.monotonic() >= d["expires"]:
            return False
        return list(room) == d["size"] and p.control == stamp(p.directory) and not p.disconnected()

    def finish(self, ok, code="CHANGED"):
        if self.done:
            return
        self.done = True
        p, d = self.port, self.data
        if self.conn is not p.conn:
            return
        if ok and d["action"] == "down":
            p.held = d["button"]
        try:
            send(self.conn, dict(seq=d["seq"], channel=p.name, ok=bool(ok), code=None if ok else code))
        except OSError:
            ok = False
        p.pending = None
        if ok and d["action"] in ("down", "move"):
            p.held = d["button"]
        else:
            p.reset(cancel=not ok)


class Port:
    """Polled by the window loop, never by a second independent pointer injector."""
    def __init__(self, directory, wid, cancel):
        self.directory, self.wid, self.cancel = Path(directory), wid, cancel
        self.name = uuid.uuid4().hex
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        endpoint(self.directory, self.name, self.listener.bind)
        self.listener.setblocking(False)
        self.listener.listen(4)
        self.conn = self.pending = self.held = self.owner = self.control = None
        self.seq = 0

    def record(self):
        return {"pointer_protocol": 3, "pointer_channel": self.name}

    def reset(self, cancel=True):
        if self.conn is not None:
            self.conn.close()
        held = self.held
        self.conn = self.pending = self.held = self.owner = self.control = None
        self.seq = 0
        if held and cancel:
            self.cancel(held)

    def close(self):
        self.reset()
        self.listener.close()
        (self.directory / (".pointer-" + self.name)).unlink(missing_ok=True)

    def current(self):
        h = read(self.directory / "host.json")
        return (h.get("pointer_channel") == self.name and self.wid in (h.get("windows") or []) and
                h.get("pid") == os.getpid() and h.get("start") == started(os.getpid()) and
                self.owner == read(self.directory.parent / FEED) and self.control == stamp(self.directory))

    def disconnected(self):
        try:
            return self.conn is None or self.conn.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
        except BlockingIOError:
            return False
        except OSError:
            return True

    def fds(self):
        return [self.conn if self.conn is not None and not self.pending else self.listener] if not self.pending else []

    def poll(self, room):
        if self.pending:
            return None
        if self.conn is not None and (not self.current() or self.disconnected() or time.monotonic() > self.idle):
            self.reset()
        if self.conn is None:
            try:
                self.conn, _ = self.listener.accept()
            except BlockingIOError:
                return None
            self.conn.setblocking(False)
            self.idle = time.monotonic() + 2
            try:
                self.owner = peer(self.conn)
                self.control = stamp(self.directory)
                if not self.control or not self.current():
                    self.reset()
                    return None
            except OSError:
                self.reset()
                return None
        try:
            raw = self.conn.recv(LIMIT + 1)
            if not raw or len(raw) > LIMIT:
                raise ValueError()
            d = json.loads(raw)
            op, button = d["action"], d["button"]
            x, y = d["point"]
            clicks = d.get("clicks", 1)
            allowed = ("move", "up") if self.held else ("click", "down", "wheel")
            if not (op in allowed and type(button) is int and button in ((4, 5, 6, 7) if op == "wheel" else (1, 2, 3, 8, 9))
                    and type(clicks) is int and 1 <= clicks <= (3 if op == "click" else 1)
                    and (not self.held or button == self.held) and d["channel"] == self.name and d["wid"] == self.wid
                    and type(d["seq"]) is int and d["seq"] == self.seq + 1 and d["control"] == self.control
                    and d["by"] == ("agent" if self.control[3] == "agent" else "user")
                    and d["size"] == list(room) and type(x) is int and type(y) is int and 0 <= x < room[0] and 0 <= y < room[1]
                    and time.monotonic() < d["expires"] <= time.monotonic() + 2
                    and isinstance(d["patches"], list) and 1 <= len(d["patches"]) <= 6):
                raise ValueError()
            self.seq += 1
            self.idle = time.monotonic() + 10
            self.pending = Request(self, d)
            return self.pending
        except BlockingIOError:
            return None
        except (ValueError, TypeError, KeyError, OSError, RecursionError):
            self.reset()
            return None
