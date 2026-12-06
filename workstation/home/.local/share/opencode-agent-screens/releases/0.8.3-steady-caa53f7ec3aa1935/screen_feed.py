#!/usr/bin/env python3
"""The agent screen (:418) as pictures and input over a local socket, for a view inside the OpenCode terminal
(2026-11-10, the user: put the whole screen into OpenCode's sidebar, enlarge it with a click, shrink it with Esc, "这样就能
同一个窗口", and "远程 ssh 到本机的也能同样使用这个显示").

The OpenCode terminal interface draws pictures itself in terminals that can (kitty graphics, sixel), also through an
SSH login to this machine. Its plugin (tui-plugin/tui.tsx) asks this service for the screen at the size it shows and
sends back what the user does there. The Agent 屏幕 window (x11vnc + TigerVNC) stays as it is.

One request per line (JSON), one answer line (JSON), followed by `bytes` bytes when the answer carries a picture:
  {"op": "hello"}                                       -> {"ok", "version", "screen": [w, h]}
  {"op": "frame", "max": [w, h], "since": n, "wait": s, "quality": q, "view": [w, h]}
        the whole screen scaled to fit max (never enlarged), as JPEG. `since` is the `stamp` of the picture the client
        has: while the screen has not changed since, the answer waits up to `wait` seconds and then says
        {"ok", "changed": false, "stamp"}. Else {"ok", "changed": true, "stamp", "width", "height", "screen", "bytes"}.
        `view` is the size in pixels the client shows the whole screen at (its full view): written to
        terminal-view.json beside the socket, where agent_screens.py reads it. With the resolution set to follow, the
        screen takes that size, so the picture is 1:1 (2026-11-10: the user chose 跟随窗口 while looking at the screen
        in the terminal; with no Agent 屏幕 window to follow the screen stayed 3840x2160, shown at a third of its
        size and slow to read).
  {"op": "pointer", "x", "y", "action": "move" | "down" | "up" | "click" | "scroll", "button": 1, "amount": n}
        in screen pixels; scroll: amount > 0 down, < 0 up
  {"op": "key", "key": "Return" | "a" | "ctrl+c" | ...}  one key or chord, in xdotool's names
  {"op": "text", "text": "..."}                         typed as text
  {"op": "state"}                                       -> {"ok", "stage": stage.json's content}
Input arrives on the screen exactly as the Agent 屏幕 window's does (XTEST): a window the agent holds is shielded from
it, the buttons on the bars and the side panel take it, and the screen journal sees it as the user's.

The socket is in the service's runtime directory (0700, this user only): <run dir>/feed.sock. agent_screens.py starts
this service and keeps it alive.

  screen_feed.py --display :418 --auth <Xauthority> --socket <path>
"""
import argparse
import io
import json
import os
import select
import signal
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import stage  # noqa: E402
from agent_screens import open_display, read_pixels  # noqa: E402
from Xlib.error import XError  # noqa: E402

VERSION = 1
MAX_WAIT = 30.0          # the longest a frame request waits for the screen to change
MIN_SIDE, MAX_SIDE = 64, 4096
VIEW_EVERY = 0.5         # how often a client's view size is written down again while it keeps looking
BUTTONS = {"scroll_up": 4, "scroll_down": 5}


def fitted(size, limit):
    """size scaled to fit limit, keeping its shape; never enlarged."""
    width, height = size
    scale = min(1.0, limit[0] / width, limit[1] / height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def clean_limit(value, screen):
    """A client's largest picture size: two sane integers, else the screen's own size."""
    try:
        width, height = int(value[0]), int(value[1])
    except (TypeError, ValueError, IndexError):
        return screen
    return max(MIN_SIDE, min(MAX_SIDE, width)), max(MIN_SIDE, min(MAX_SIDE, height))


class Screen:
    """One client's view of the X screen: its own connection (python-xlib connections are not shared between
    threads), DAMAGE to know when the screen changed, XTEST to put input in."""

    def __init__(self, display_name, auth):
        from Xlib.ext import damage
        self.d, _ = open_display(display_name, auth)
        self.d.set_error_handler(lambda *_: None)
        self.root = self.d.screen().root
        self.d.damage_query_version()
        self.damage = self.root.damage_create(damage.DamageReportNonEmpty)
        self.stamp = 1                       # counts up when the screen changed since the last picture
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "DISPLAY": display_name, "LC_ALL": "C.UTF-8",
                    **({"XAUTHORITY": auth} if auth else {})}        # UTF-8: xdotool types any character
        self.d.sync()

    def close(self):
        try:
            self.d.close()
        except Exception:  # noqa: BLE001
            pass

    def size(self):
        g = self.root.get_geometry()
        return g.width, g.height

    def changed(self, wait):
        """Whether the screen changed since the last picture, waiting up to `wait` seconds for it to."""
        deadline = time.monotonic() + max(0.0, min(MAX_WAIT, wait))
        while True:
            seen = False
            while self.d.pending_events():
                event = self.d.next_event()
                if event.type == self.d.extension_event.DamageNotify:
                    seen = True
            if seen:
                self.d.damage_subtract(self.damage)      # report the next change again
                self.d.flush()
                self.stamp += 1
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            select.select([self.d.fileno()], [], [], min(left, 1.0))

    def picture(self, limit, quality):
        """The whole screen now, fitted to limit. A screen that changes its size while it is read (the X server
        refuses a rectangle that no longer fits) is read again at its new size."""
        from PIL import Image
        from Xlib.error import XError
        for attempt in range(4):
            width, height = self.size()
            try:
                raw = read_pixels(self.root, 0, 0, width, height)
                if len(raw) == width * height * 4 and (width, height) == self.size():
                    break
            except XError:
                pass
            time.sleep(0.05 * (attempt + 1))
        else:
            raise ValueError("the screen is changing its size")
        image = Image.frombytes("RGB", (width, height), raw, "raw", "BGRX")
        target = fitted((width, height), limit)
        if target != (width, height):
            image = image.resize(target, Image.BILINEAR, reducing_gap=2.0)
        out = io.BytesIO()
        image.save(out, "JPEG", quality=max(30, min(95, int(quality))))
        return out.getvalue(), target, (width, height)

    def pointer(self, request):
        from Xlib import X
        from Xlib.ext import xtest
        width, height = self.size()
        x = max(0, min(width - 1, int(request.get("x", 0))))
        y = max(0, min(height - 1, int(request.get("y", 0))))
        action = request.get("action")
        button = int(request.get("button", 1))
        if button not in (1, 2, 3):
            raise ValueError("button")
        xtest.fake_input(self.d, X.MotionNotify, x=x, y=y)
        if action in ("down", "click"):
            xtest.fake_input(self.d, X.ButtonPress, button)
        if action in ("up", "click"):
            xtest.fake_input(self.d, X.ButtonRelease, button)
        if action == "scroll":
            amount = max(-20, min(20, int(request.get("amount", 1))))
            wheel = BUTTONS["scroll_down"] if amount > 0 else BUTTONS["scroll_up"]
            for _ in range(abs(amount)):
                xtest.fake_input(self.d, X.ButtonPress, wheel)
                xtest.fake_input(self.d, X.ButtonRelease, wheel)
        elif action not in ("move", "down", "up", "click"):
            raise ValueError("action")
        self.d.sync()

    def keys(self, request):
        """Keys go through xdotool: it finds the key for any character (also ones the keyboard map lacks)."""
        if request["op"] == "text":
            text = str(request.get("text", ""))[:2000]
            argv = ["xdotool", "type", "--clearmodifiers", "--delay", "8", "--", text]
        else:
            key = str(request.get("key", ""))
            if not key or len(key) > 64 or any(c.isspace() for c in key):
                raise ValueError("key")
            argv = ["xdotool", "key", "--clearmodifiers", "--", key]
        done = subprocess.run(argv, env=self.env, capture_output=True, timeout=20)
        if done.returncode:
            raise ValueError(done.stderr.decode("utf-8", "replace").strip()[:200] or "xdotool failed")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            screen = Screen(self.server.display_name, self.server.auth)
        except Exception as error:  # noqa: BLE001 - the screen is not running
            self.answer({"ok": False, "error": f"{type(error).__name__}: {error}"[:200]})
            return
        try:
            for line in self.rfile:
                try:
                    request = json.loads(line)
                    if not isinstance(request, dict):
                        raise ValueError("not an object")
                    self.act(screen, request)
                except (ValueError, KeyError, TypeError, subprocess.SubprocessError, XError) as error:
                    # said in words, and the connection stays: a client that lost it would wait before asking again
                    self.answer({"ok": False, "error": f"{type(error).__name__}: {error}"[:200]})
        except (OSError, ConnectionError):
            pass                            # the client went away, or the screen did: it connects again
        finally:
            screen.close()

    def answer(self, record, payload=b""):
        self.wfile.write(json.dumps(record, ensure_ascii=False).encode() + b"\n" + payload)
        self.wfile.flush()

    def act(self, screen, request):
        op = request.get("op")
        if op == "hello":
            self.answer({"ok": True, "version": VERSION, "screen": list(screen.size())})
        elif op == "frame":
            if request.get("view") is not None:
                self.server.viewed(clean_limit(request["view"], screen.size()))
            since = request.get("since")
            wait = float(request.get("wait", 0) or 0)
            if since == screen.stamp and not screen.changed(wait):
                self.answer({"ok": True, "changed": False, "stamp": screen.stamp})
                return
            screen.changed(0)               # what is drawn up to now is in this picture
            data, size, whole = screen.picture(clean_limit(request.get("max"), screen.size()), request.get("quality", 70))
            self.answer({"ok": True, "changed": True, "stamp": screen.stamp, "width": size[0], "height": size[1],
                         "screen": list(whole), "bytes": len(data)}, data)
        elif op == "pointer":
            screen.pointer(request)
            self.answer({"ok": True})
        elif op in ("key", "text"):
            screen.keys(request)
            self.answer({"ok": True})
        elif op == "state":
            self.answer({"ok": True, "stage": stage.read_state()})
        else:
            raise ValueError(f"unknown op {op!r}")


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True
    view_file, view_written = None, 0.0

    def viewed(self, size):
        """A client shows the whole screen at this size now (its full view): for agent_screens.py's follow()."""
        now = time.time()
        if self.view_file is None or now - self.view_written < VIEW_EVERY:
            return
        self.view_written = now
        try:
            stage.write_json(self.view_file, {"size": list(size), "ts": now})
        except OSError:
            pass


def serve(display_name, auth, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    if path.exists() or path.is_symlink():
        path.unlink()                       # a socket left by a service that was killed
    before = os.umask(0o177)
    try:
        server = Server(str(path), Handler)
    finally:
        os.umask(before)
    server.display_name, server.auth = display_name, auth
    server.view_file = path.with_name("terminal-view.json")
    return server


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--display", default=os.environ.get("OPENCODE_AGENT_DISPLAY", ":418"))
    ap.add_argument("--auth", default=os.environ.get(
        "OPENCODE_AGENT_XAUTHORITY", str(Path.home() / ".local/state/opencode-browser-private-display/Xauthority")))
    ap.add_argument("--socket", default=str(Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
                                            / "opencode-agent-screens" / "feed.sock"))
    a = ap.parse_args(argv)
    server = serve(a.display, a.auth, a.socket)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        try:
            os.unlink(a.socket)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
