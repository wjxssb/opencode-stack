"""Capture wake-up: a recall that finds its session LAGGING asks capture to sync that session next (2026-10-19).

Capture is the only writer of admission; a recall can only wait for it. On 2026-10-19 the owner-to-capture latency
was p50 1.24 s, p90 3.5 s (692 records), because a session that changes while capture is in its ~1 s background
scope rotation waits for the next cycle; the automatic recall waits 0.65 s for admission, so 27 of 73 automatic
recalls ended LAGGING. The bridge sends the waiting session's id as one datagram to a socket capture owns; capture
drains it between background items and syncs those sessions next.

Advisory only: a lost or forged datagram costs latency at most. A session id grants nothing; sync() reads the owner
and decides admission exactly as before. The socket is private to the bank's user (mode 0600).
"""
import os
import re
import socket

SESSION_ID = re.compile(r"ses_[A-Za-z0-9_-]{1,120}")


class WakeListener:
    """Capture's end: bound once per capture process, drained without blocking."""

    def __init__(self, path):
        self.path = str(path)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        previous = os.umask(0o177)
        try:
            self.sock.bind(self.path)
        finally:
            os.umask(previous)
        self.sock.setblocking(False)

    def drain(self, limit=256):
        woken = []
        for _ in range(limit):
            try:
                data = self.sock.recv(256)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
            sid = data.decode("ascii", "replace").strip()
            if SESSION_ID.fullmatch(sid) and sid not in woken:
                woken.append(sid)
        return woken

    def close(self):
        try:
            self.sock.close()
        finally:
            try:
                os.unlink(self.path)
            except OSError:
                pass


def send(path, session_id):
    """The bridge's end: one non-blocking datagram; False when capture is not listening."""
    if not SESSION_ID.fullmatch(session_id or ""):
        return False
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            sock.setblocking(False)
            sock.sendto(session_id.encode("ascii"), str(path))
        finally:
            sock.close()
        return True
    except OSError:
        return False
