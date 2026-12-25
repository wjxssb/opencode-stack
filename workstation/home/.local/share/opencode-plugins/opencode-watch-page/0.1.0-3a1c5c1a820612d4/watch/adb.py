"""The adb server's own protocol over its socket (standard library only). No adb program is run for a request, so there is no
output to guess from: the server says OKAY or FAIL with the reason, and a command's exit code comes back as such.

A watch can sit behind more than one adb server at once (the person's own one, and an emulator keeping its own): every
question goes to the servers in order, and which server knows a device is remembered, so later calls go straight to it.
"""
import os
import shutil
import socket
import struct
import subprocess
import time

HOST = "127.0.0.1"
PORT = int(os.environ.get("ANDROID_ADB_SERVER_PORT") or 5037)  # the server this process was started for
EXTRA = []  # others to ask when the first one has no answer; watch-connect remembers them between runs
_HERE = {}  # serial → the port that knows it


def ports():
    return [PORT] + [p for p in EXTRA if p != PORT]


class AdbError(Exception):
    """kind: server (no adb server), gone (the watch stopped answering), refused (the server or the watch said no)."""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def _read(sock, n):
    data = bytearray()
    while len(data) < n:
        part = sock.recv(n - len(data))
        if not part:
            raise AdbError("gone", "连接中途断了")
        data += part
    return bytes(data)


def _ask(sock, request):
    body = request.encode()
    sock.sendall(b"%04x" % len(body) + body)
    if _read(sock, 4) != b"OKAY":
        why = _read(sock, int(_read(sock, 4), 16)).decode(errors="replace")
        gone = any(w in why for w in ("offline", "not found", "closed", "no devices"))
        raise AdbError("gone" if gone else "refused", why)


def _dial(port, timeout):
    try:
        sock = socket.create_connection((HOST, port), timeout=3)
    except OSError as e:
        raise AdbError("server", f"电脑上的 adb 服务没开（{HOST}:{port}，{e.strerror or e}）") from None
    sock.settimeout(timeout)
    return sock


def _host_on(port, request, timeout=10):
    with _dial(port, timeout) as sock:
        _ask(sock, "host:" + request)
        return _read(sock, int(_read(sock, 4), 16)).decode(errors="replace")


def host(request, timeout=10):
    """A question to the servers themselves; every answer, in the order asked."""
    said, last = [], None
    for port in ports():
        try:
            said.append(_host_on(port, request, timeout))
            last = None
        except (TimeoutError, ConnectionError):
            raise AdbError("gone", f"adb 服务 {timeout} 秒没有回答 {request.split(':')[0]}") from None
        except AdbError as e:
            if e.kind == "server":
                last = e
                continue
            raise
    if said:
        return "\n".join(said)
    raise last or AdbError("server", "没有一个 adb 服务在听")


def devices():
    """[(serial, state, model, port)] of every server that answers, each device once."""
    rows, seen = [], set()
    for port in ports():
        try:
            text = _host_on(port, "devices-l", 10)
        except AdbError as e:
            if e.kind == "server":
                continue
            raise
        for line in text.splitlines():
            f = line.split()
            if len(f) >= 2 and f[0] not in seen:
                seen.add(f[0])
                rows.append((f[0], f[1], next((x[6:] for x in f[2:] if x.startswith("model:")), ""), port))
                _HERE[f[0]] = port
    return rows


def _stream_on(port, serial, service, timeout):
    sock = _dial(port, timeout)
    try:
        _ask(sock, f"host:transport:{serial}")
        _ask(sock, service)
        return sock
    except BaseException as e:
        sock.close()
        if isinstance(e, (TimeoutError, ConnectionError)):
            raise AdbError("gone", "手表没有回应") from None
        raise


def stream(serial, service, timeout):
    """An open socket to one service of one device, on whichever server knows it."""
    first = _HERE.get(serial)
    order = ([first] if first else []) + [p for p in ports() if p != first]
    last = None
    for port in order:
        try:
            sock = _stream_on(port, serial, service, timeout)
            _HERE[serial] = port
            return sock
        except AdbError as e:
            if e.kind == "server" or (e.kind == "gone" and "not found" in str(e)):
                last = e  # this server does not know it: ask the next
                continue
            raise
    raise last or AdbError("gone", "手表没有回应")


def shell(serial, command, timeout=15):
    """(exit code, stdout, stderr) of a command on the device, both as text."""
    end = time.monotonic() + timeout
    out = {1: bytearray(), 2: bytearray()}
    sock = stream(serial, "shell,v2,raw:" + command, min(timeout, 8))
    try:
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError
            sock.settimeout(left)
            kind, size = struct.unpack("<BI", _read(sock, 5))
            data = _read(sock, size)
            if kind == 3:
                return data[0], out[1].decode(errors="replace"), out[2].decode(errors="replace")
            if kind in out:
                out[kind] += data
    except (TimeoutError, ConnectionError):
        raise AdbError("gone", f"手表 {timeout} 秒没有答完") from None
    finally:
        sock.close()


def raw(serial, command, data=b"", timeout=30, progress=None):
    """Everything a command writes, as bytes; `data` goes to its input first."""
    end = time.monotonic() + timeout
    sock = stream(serial, "exec:" + command, min(timeout, 8))
    try:
        for at in range(0, len(data), 1 << 18):
            sock.settimeout(max(1, end - time.monotonic()))
            sock.sendall(data[at:at + (1 << 18)])
            if progress:
                progress(min(len(data), at + (1 << 18)), len(data))
        got = bytearray()
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError
            sock.settimeout(left)
            part = sock.recv(1 << 18)
            if not part:
                return bytes(got)
            got += part
    except (TimeoutError, ConnectionError):
        raise AdbError("gone", f"手表 {timeout} 秒没有答完") from None
    finally:
        sock.close()


def reachable():
    """Whether an adb server listens at all."""
    for port in ports():
        try:
            _host_on(port, "version", 3)
            return True
        except (AdbError, TimeoutError, OSError):
            continue
    return False


_own = None


def start_server():
    """Runs an adb server as a child of this process when none listens; it ends with this process. True when one listens now."""
    global _own
    if _own and _own.poll() is None:
        return True
    adb = shutil.which("adb") or next((p for p in map(os.path.expanduser, ("~/.local/opt/platform-tools/adb", "~/Android/Sdk/platform-tools/adb", "/usr/bin/adb")) if os.access(p, os.X_OK)), None)
    if not adb:
        return False
    _own = subprocess.Popen([adb, "-L", f"tcp:{PORT}", "server", "nodaemon"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        time.sleep(0.2)
        try:
            _host_on(PORT, "version", 2)
            return True
        except AdbError:
            if _own.poll() is not None:
                return False
    return False


def stop_own():
    if _own and _own.poll() is None:
        _own.terminate()
