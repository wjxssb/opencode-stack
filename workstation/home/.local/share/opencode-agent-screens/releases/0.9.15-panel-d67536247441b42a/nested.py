"""The X servers inside windows of the agent screen (Xephyr: every program the user opens, the sandboxes, the capability
kernel's), as this service speaks to them: never for longer than ANSWER.

A program can hold its own X server (XGrabServer), its server can stand still, and it can send every other client of that
server more news than anybody reads (a keyboard map changed all the time). Whoever asked such a server something waited for
the answer without an end, and whoever needed the same lock waited with them (2026-11-24, the review of the side panel: the
user moved the pointer over such a program's tab and the whole panel stood still).

  connect()  a connection whose every answer has an end (Silent). It is made by a thread of its own: one that is never
             accepted keeps nobody but that thread, and serves whoever asks next once the server goes on.
  pointer()  one question over a connection that lives for this question only: nothing can pile up in it.
"""
import fcntl
import os
import re
import select
import socket
import struct
import termios
import threading
import time

from Xlib import display as xdisplay

ANSWER = 1.0             # seconds an X server may take to answer
NEWS = 64 << 10          # bytes of news that nobody has read yet: more is a flood, and the connection is given up
GLANCE = 0.3             # seconds for where a pointer is
SETUP = 1 << 20          # the longest answer to a connection's first words


class Silent(Exception):
    """An X server that does not answer in time."""


class Limited(xdisplay._BaseDisplay):
    """python-xlib waits for an answer for ever; this waits `limit` seconds for it, and for room to ask in."""
    limit, asked = ANSWER, (None, 0.0)

    def send_and_recv(self, flush=False, event=False, request=None, recv=False):
        """Called until the answer to `request` is there (rq.ReplyRequest.reply): each time what is to be sent and what has
        come goes as far as it goes without waiting, then the wait for more has an end."""
        if request is None or request < 0:
            return super().send_and_recv(flush=flush, event=event, request=request, recv=recv)
        now = time.monotonic()
        if self.asked[0] != request:
            self.asked = request, now
        super().send_and_recv(recv=True)
        if any(sent._serial == request for sent in self.sent_requests):
            left = self.asked[1] + self.limit - now
            if left <= 0:
                raise Silent(self.display_name)
            select.select([self.socket], [self.socket] if self.data_send else [], [], left)


class Making(threading.Thread):
    """A connection on its way."""

    def __init__(self, name):
        super().__init__(daemon=True, name=f"connects to {name}")
        self.display_name, self.over, self.wanted, self.d, self.error = name, threading.Event(), 0, None, None

    def run(self):
        d = None
        try:
            d = xdisplay.Display(self.display_name)
        except Exception as error:  # noqa: BLE001 - it went away, or takes no clients: said to whoever waits
            self.error = error
        with lock:
            if making.get(self.display_name) is self:
                del making[self.display_name]
            if self.wanted:
                self.d, d = d, None
        self.over.set()
        if d is not None:                   # nobody waits for it any more
            close(d)


lock, making = threading.Lock(), {}         # connections on their way, by display


def connect(name, seconds=ANSWER):
    """A connection to a nested X server, each of its answers limited to ANSWER; Silent when there is none in `seconds`."""
    deadline = time.monotonic() + seconds
    while True:
        with lock:
            job = making.get(name)
            if job is None:
                job = making[name] = Making(name)
                job.start()
            job.wanted += 1
        over = job.over.wait(max(0.0, deadline - time.monotonic()))
        with lock:
            job.wanted -= 1
            d, job.d = job.d, None              # it is one caller's; another one makes its own
        if d is not None:
            d.display.__class__ = Limited
            d.set_error_handler(lambda *_: None)
            return d
        if job.error is not None:
            raise job.error
        if not over or time.monotonic() > deadline:
            raise Silent(name)


def close(d):
    try:
        d.close()
    except Exception:  # noqa: BLE001 - gone already
        pass


def flooded(d):
    """Whether more news waits on a connection than its owner reads."""
    waiting = struct.unpack("i", fcntl.ioctl(d.display.socket.fileno(), termios.FIONREAD, b"\0" * 4))[0]
    return waiting > NEWS or len(d.display.event_queue) * 32 > NEWS


# ---- one question -------------------------------------------------------------------------------------------------------
def pointer(name, seconds=GLANCE):
    """Where the pointer of a nested screen rests, as fractions of the screen; Silent when that is not said in time, None when
    there is no such screen or it takes no clients."""
    number = re.fullmatch(r":(\d+)(?:\.\d+)?", name or "")
    if not number:
        return None
    path = f"/tmp/.X11-unix/X{number.group(1)}"
    deadline = time.monotonic() + seconds
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            sock.setblocking(False)
            sock.connect(path if os.path.exists(path) else "\0" + path)
            root = greeting(sock, deadline)
            if root is None:
                return None
            sock.send(struct.pack("<BxHI", 38, 2, root) + struct.pack("<BxHI", 14, 2, root))     # QueryPointer, GetGeometry
            at, size = reply(sock, deadline), reply(sock, deadline)
        except BlockingIOError:                 # as many wait to be accepted as may
            raise Silent(name) from None
        except TimeoutError:
            raise Silent(name) from None
        except OSError:
            return None
    if at is None or size is None:
        return None
    (x, y), (width, height) = struct.unpack_from("<hh", at, 16), struct.unpack_from("<HH", size, 16)
    return {"x": round(x / max(1, width), 4), "y": round(y / max(1, height), 4)}


def greeting(sock, deadline):
    """The first words of an X client (X11 protocol, "Connection Setup"): the root window, or None when it is not let in."""
    sock.send(struct.pack("<BxHHHHxx", 0x6C, 11, 0, 0, 0))
    status, _, _, _, length = struct.unpack("<BBHHH", take(sock, 8, deadline))
    if length * 4 > SETUP:
        return None
    told = take(sock, length * 4, deadline)
    if status != 1:
        return None
    vendor, formats = struct.unpack_from("<H", told, 16)[0], told[21]
    return struct.unpack_from("<I", told, 32 + (vendor + 3) // 4 * 4 + formats * 8)[0]


def reply(sock, deadline):
    """The next answer; news in between is left unread. None when the request failed."""
    while True:
        head = take(sock, 32, deadline)
        if head[0] == 0:
            return None
        if head[0] == 1:
            return head + take(sock, min(SETUP, struct.unpack_from("<I", head, 4)[0] * 4), deadline)


def take(sock, size, deadline):
    out = b""
    while len(out) < size:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        if select.select([sock], [], [], left)[0]:
            more = sock.recv(size - len(out))
            if not more:
                raise ConnectionError("it closed")
            out += more
    return out
