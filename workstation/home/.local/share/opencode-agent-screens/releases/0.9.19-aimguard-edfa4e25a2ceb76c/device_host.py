#!/usr/bin/env python3
"""An Android device's card window (device_card.py): the device's screen, live, in a window of the agent screen, and under
it a bar with what the device is and the agent's step there; where the agent taps, a ring.

The picture: `adb exec-out screenrecord --output-format=h264 -` decoded by ffmpeg into raw frames (about 25 a second from
a watch emulator, measured 2026-11-29); screenrecord stops by itself after three minutes and is started again. Where it
cannot run, `adb exec-out screencap -p` once a second.

What the user does in the window reaches the device (it gets here only when the card is theirs to use: the agent screen
keeps input off a window the agent holds until the user takes it over with the card's bar): a press is a tap, a drag a
swipe, the wheel a scroll, Esc back, Home the home key, Enter, Backspace and typed letters as keys and text.

  device_host.py --dir DIR --serial S --title T --host-display :418 --host-xauthority FILE --width W --height H

DIR/host.json {"pid", "start", "windows", "serial", "release"} is written for the feed. When the device has been gone for
GONE_AFTER, or the window is closed, the host ends and Android's "show touches" goes back to what it was.
"""
import argparse
import hashlib
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

import card_marks  # noqa: E402
import card_watch  # noqa: E402
import device_card  # noqa: E402
from desktop_host import Fonts, connect, ellipsize, fit, start_of  # noqa: E402

BACKDROP = (0x14, 0x18, 0x21)
BAR_BG = (0x1E, 0x24, 0x30)
TEXT = (0xEE, 0xF1, 0xF5)
DIM = (0x9A, 0xA4, 0xB2)
RED = (0xD6, 0x3E, 0x3E)
RING = (0xFF, 0xC4, 0x3D)
GREEN = (0x3F, 0xB9, 0x6B)
PUT_BYTES = 192 << 10
TICK = 0.04                     # the window is drawn again at most this often while frames come
ACTING = 6.0                    # a step this recent: the agent is at work here (red dot)
RING_SHOWN = 1.6                # a tap's ring fades over this long
GONE_AFTER = 600.0              # a device away this long ends the host
POLL = 1.0                      # screencap's pace when screenrecord cannot run
MOST = 720                      # screenrecord is asked for at most this many pixels on the long side
TAP_MOVE = 10                   # a press that moved less than this (window pixels) is a tap
STREAM_LAG = 0.4                # while the video runs, what it shows is at most this old: screenrecord sends every change


def device_size(serial):
    code, out = device_card.adb(serial, "shell", "wm", "size")
    size = None
    for line in out.splitlines():
        part = line.rsplit(":", 1)[-1].strip()
        if "x" in part:
            try:
                w, h = (int(v) for v in part.split("x", 1))
                size = (w, h)           # an Override size line comes after the Physical one and wins
            except ValueError:
                pass
    return size if code == 0 else None


def recorded_size(size):
    """The size screenrecord is asked for: the device's, or scaled to MOST on the long side, even numbers."""
    w, h = size
    scale = min(1.0, MOST / max(w, h))
    if scale >= 1.0:
        return None
    return max(16, int(w * scale) // 16 * 16), max(16, int(h * scale) // 16 * 16)


class Screen(threading.Thread):
    """The device's latest frame (PIL image) and when it came. Video only while someone looks at the card (card_watch.py,
    the 0.9.12 rule for every card host): unwatched, one still every UNWATCHED_LOOK seconds, so a viewer who comes finds a
    recent picture and the live one a moment later."""

    def __init__(self, serial, directory=None):
        super().__init__(daemon=True, name="device-screen")
        self.serial, self.frame, self.at, self.lock = serial, None, 0.0, threading.Lock()
        self.dir = directory
        self.stopped, self.procs, self.size, self.gone_since, self.error = threading.Event(), [], None, None, ""
        self.streaming = False          # the video runs and has sent a frame: the picture is the screen now (STREAM_LAG)
        self.changed = threading.Event()

    def stop(self):
        self.stopped.set()
        for p in self.procs:
            try:
                p.kill()
            except OSError:
                pass

    def put(self, image):
        with self.lock:
            self.frame, self.at = image, time.time()
        self.gone_since = None
        self.changed.set()

    def watched(self):
        return self.dir is None or card_watch.watched(self.dir)

    def run(self):
        while not self.stopped.is_set():
            if not self.watched():
                self.poll_for(0.0)                      # one still now, the next after UNWATCHED_LOOK or when watched
                waited = 0.0
                while not self.stopped.is_set() and not self.watched() and waited < card_watch.UNWATCHED_LOOK:
                    self.stopped.wait(0.5)
                    waited += 0.5
                continue
            size = device_size(self.serial)
            if size is None:
                self.gone_since = self.gone_since or time.time()
                self.error = "设备没有连着"
                self.stopped.wait(3.0)
                continue
            self.size, self.error = size, ""
            started = time.monotonic()
            got = self.record(size)
            if self.stopped.is_set():
                return
            if not got and time.monotonic() - started < 5:
                self.poll_for(30.0)         # screenrecord does not run here (or not now): stills for a while
            # screenrecord's three minutes are over (or it ended): again

    def record(self, size):
        from PIL import Image
        asked = recorded_size(size)
        w, h = asked or size
        rec = ["adb", "-s", self.serial, "exec-out", "screenrecord", "--output-format=h264", "--bit-rate", "4000000",
               *(["--size", f"{w}x{h}"] if asked else []), "-"]
        dec = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer", "-flags", "low_delay",
               "-f", "h264", "-i", "-", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        got = False
        try:
            r = subprocess.Popen(rec, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            d = subprocess.Popen(dec, stdin=r.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            r.stdout.close()
        except OSError as error:
            self.error = f"看不到画面：{error.strerror or error}"
            return False
        self.procs = [r, d]
        need = w * h * 3
        try:
            while not self.stopped.is_set() and self.watched():
                chunk = d.stdout.read(need)
                if not chunk or len(chunk) < need:
                    break
                self.put(Image.frombytes("RGB", (w, h), chunk))
                got = self.streaming = True
        finally:
            self.streaming = False
            for p in (r, d):
                try:
                    p.kill()
                    p.wait(timeout=2)
                except (OSError, subprocess.SubprocessError):
                    pass
            self.procs = []
        return got

    def poll_for(self, seconds):
        import io
        from PIL import Image
        end = time.monotonic() + seconds
        while not self.stopped.is_set():
            try:
                raw = subprocess.run(["adb", "-s", self.serial, "exec-out", "screencap", "-p"], capture_output=True,
                                     timeout=8, stdin=subprocess.DEVNULL).stdout
                if raw.startswith(b"\x89PNG"):
                    self.put(Image.open(io.BytesIO(raw)).convert("RGB"))
                else:
                    self.gone_since = self.gone_since or time.time()
            except (OSError, subprocess.SubprocessError, ValueError):
                self.gone_since = self.gone_since or time.time()
            if time.monotonic() >= end:
                return
            self.stopped.wait(POLL)


def bar_height(width):
    return max(44, min(96, round(width * 0.12)))


def layout(room, size=None):
    """(picture area (w, h), the bar's top). With the device screen's `size`: the picture and the bar right under it, the two
    in the middle of the height (no empty half under them); without, the bar at the foot (the calm symbol above it)."""
    bar = min(bar_height(room[0]), max(30, room[1] // 3))
    area = (room[0], room[1] - bar)
    if size is None:
        return area, room[1] - bar
    w, h, x, y = place(size, room)
    return area, y + h + _pad(area)


def _pad(area):
    return max(6, round(min(area) * 0.03))


def place(size, room):
    """Where the device's picture stands in the window: (w, h, x, y) for a device screen of `size`; the picture with the bar
    under it in the middle of the height."""
    bar = min(bar_height(room[0]), max(30, room[1] // 3))
    area = (room[0], room[1] - bar)
    pad = _pad(area)
    w, h, x, _ = fit(size, (max(1, area[0] - 2 * pad), max(1, area[1] - 2 * pad)))
    return w, h, x + pad, max(0, (room[1] - (h + 2 * pad + bar)) // 2) + pad


def to_device(point, size, room):
    """A point of the window as a point of the device's screen, or None outside the picture."""
    w, h, x, y = place(size, room)
    px, py = point[0] - x, point[1] - y
    if not (0 <= px < w and 0 <= py < h):
        return None
    return round(px * size[0] / w), round(py * size[1] / h)


def to_window(point, size, room):
    w, h, x, y = place(size, room)
    return x + point[0] * w / size[0], y + point[1] * h / size[1]


def lines(info, activity, now, error, holder_user):
    """(first line, second line, the agent is at it) of the bar."""
    title = info.get("title") or info.get("serial") or "Android 设备"
    ts = activity.get("ts") if isinstance(activity.get("ts"), (int, float)) else None
    if error:
        return title, error, False
    if ts is not None and now - ts < device_card.STEP_SHOWN:
        acting = now - ts < ACTING
        return title, ("Agent 正在" if acting else "Agent 刚才") + "：" + str(activity.get("op") or "操作"), acting
    if holder_user:
        return title, "你在操作：点画面是点按，拖动是滑动，Esc 返回", False
    return title, "Agent 用 adb 操作这台设备时，每一步都会显示在这里", False


def compose(room, frame, size, info, activity, error, round_face, fonts, holder_user=False, now=None):
    from PIL import Image, ImageDraw
    now = time.time() if now is None else now
    area, top = layout(room, frame.size if frame is not None and size else None)
    canvas = Image.new("RGB", room, BACKDROP)
    draw = ImageDraw.Draw(canvas)
    first, second, acting = lines(info, activity, now, error, holder_user)
    if frame is not None and size:
        w, h, x, y = place(frame.size, room)
        picture = frame.resize((w, h), 2, reducing_gap=3.0)
        if round_face:
            mask = Image.new("L", (w, h), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, w - 1, h - 1), fill=255)
            canvas.paste(picture, (x, y), mask)
            outline = (x - 2, y - 2, x + w + 1, y + h + 1)
            draw.ellipse(outline, outline=RED if acting else (0x3A, 0x42, 0x52), width=3 if acting else 2)
        else:
            canvas.paste(picture, (x, y))
            draw.rectangle((x - 2, y - 2, x + w + 1, y + h + 1), outline=RED if acting else (0x3A, 0x42, 0x52),
                           width=3 if acting else 2)
        ts = activity.get("ts") if isinstance(activity.get("ts"), (int, float)) else None
        if ts is not None and now - ts < RING_SHOWN:
            fade = 1 - (now - ts) / RING_SHOWN
            r = max(8, round(min(w, h) * (0.05 + 0.04 * (1 - fade))))
            dev = frame.size if frame is not None else size
            for key in ("tap", "swipe"):
                pts = activity.get(key)
                if isinstance(pts, list) and len(pts) >= 2 and all(isinstance(v, (int, float)) for v in pts):
                    real = size or dev
                    a = to_window((pts[0] * dev[0] / real[0], pts[1] * dev[1] / real[1]), dev, room)
                    draw.ellipse((a[0] - r, a[1] - r, a[0] + r, a[1] + r), outline=RING, width=max(2, r // 4))
                    if key == "swipe" and len(pts) >= 4:
                        b = to_window((pts[2] * dev[0] / real[0], pts[3] * dev[1] / real[1]), dev, room)
                        draw.line((a[0], a[1], b[0], b[1]), fill=RING, width=max(2, r // 4))
                        draw.ellipse((b[0] - r // 2, b[1] - r // 2, b[0] + r // 2, b[1] + r // 2), fill=RING)
    elif error:                     # it cannot show the device: an amber mark, and why in a few words
        side = max(16, min(64, room[0] // 8, max(1, top) // 4))
        card_marks.symbol(canvas, "decline", side, card_marks.AMBER, ((room[0] - side) // 2, max(0, top) // 2 - side))
        font = fonts.get(max(12, top // 26))
        draw.text((room[0] // 2, max(0, top) // 2 + side // 2), ellipsize(draw, error, font, room[0] - 24), fill=DIM, font=font, anchor="mm")
    else:                           # no picture yet: a calm symbol (B2), not 「正在连接设备的画面…」
        card_marks.placeholder(canvas, (0, 0, room[0], top), "screen")
    bar = min(bar_height(room[0]), max(30, room[1] // 3))
    draw.rectangle((0, top, room[0], top + bar), fill=BAR_BG)
    # The device's name, then its state as symbols (side-panel audit 2026-12-04 B2): the step and a thin bar with the time
    # while the agent acts, a mark for the step it just did, the hand while the user has it, a quiet mark otherwise.
    h = min(bar, card_marks.row_height(room[0]) + 8)
    y = top + (bar - h) // 2
    big = fonts.get(max(12, round(h * 0.42)), bold=True)
    pad = max(8, round(h * 0.4))
    name = ellipsize(draw, first, big, max(40, room[0] // 3))
    draw.text((pad, y + h // 2), name, fill=TEXT, font=big, anchor="lm")
    box = (pad + round(draw.textlength(name, font=big)), y, room[0], y + h)
    ts = activity.get("ts") if isinstance(activity.get("ts"), (int, float)) else None
    if error:
        card_marks.row(canvas, draw, fonts, box, "failed", "")
    elif acting:
        card_marks.row(canvas, draw, fonts, box, "working", str(activity.get("op") or ""), card_marks.clock(now - ts) if ts else "", bold=True)
    elif ts is not None and now - ts < device_card.STEP_SHOWN:
        card_marks.row(canvas, draw, fonts, box, "done", str(activity.get("op") or ""), card_marks.ago(now - ts))
    elif holder_user:
        card_marks.row(canvas, draw, fonts, box, "yours", "")
    else:
        card_marks.row(canvas, draw, fonts, box, "idle", "上次" if ts else "", card_marks.ago(now - ts) if ts else "")
    return canvas


def remote_text(text):
    """`input text`'s argument as the device's shell must get it: adb joins the words of a command without quoting them
    (as ssh does), so ' ; & | $ and the like would be the shell's, not text (Codex on #69). A space is %s to `input text`."""
    import shlex
    return shlex.quote(text.replace(" ", "%s"))


KEYS = {"Escape": "4", "Home": "3", "Return": "66", "KP_Enter": "66", "BackSpace": "67", "Delete": "112", "Left": "21",
        "Right": "22", "Up": "19", "Down": "20", "Tab": "61"}


class Host:
    def __init__(self, a):
        from Xlib import X, Xatom
        self.a, self.dir, self.serial = a, Path(a.dir), a.serial
        self.dst = connect(a.host_display, a.host_xauthority)
        atom = self.dst.intern_atom
        screen = self.dst.screen()
        self.room = (max(200, a.width), max(200, a.height))
        self.window = screen.root.create_window(
            0, 0, self.room[0], self.room[1], 0, screen.root_depth, X.InputOutput, X.CopyFromParent,
            # Our own colour under what is drawn: a window made larger never shows what was there before (the feed gives
            # a picture of it only once the host drew it at that size: host.json "drawn", card_view); kept on a resize.
            background_pixel=(BACKDROP[0] << 16) | (BACKDROP[1] << 8) | BACKDROP[2], bit_gravity=X.NorthWestGravity,
            event_mask=X.ButtonPressMask | X.ButtonReleaseMask | X.KeyPressMask | X.StructureNotifyMask | X.ExposureMask)
        title = a.title.encode()
        self.window.change_property(atom("_NET_WM_NAME"), atom("UTF8_STRING"), 8, title)
        self.window.change_property(Xatom.WM_NAME, Xatom.STRING, 8, title)
        self.window.set_wm_class("opencode-device", "OpenCode-Device")
        self.window.change_property(atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
        self.delete = atom("WM_DELETE_WINDOW")
        self.protocols = atom("WM_PROTOCOLS")
        self.window.set_wm_protocols([self.delete])
        utf8 = atom("UTF8_STRING")
        self.window.change_property(atom("_OPENCODE_CONTROL_DIR"), utf8, 8, str(self.dir).encode())
        self.window.change_property(atom("_OPENCODE_CARD"), utf8, 8, self.dir.name.encode())
        # Said before it shows (and before the fonts are looked up): the card list knows it as our viewer from its first pass.
        self.drawn_size = None
        self.tell()
        self.window.map()
        self.gc = self.window.create_gc()
        self.fonts = Fonts()
        self.screen = Screen(self.serial, self.dir)
        self.info, self.activity, self.read_at = {}, {}, 0.0
        self.digest, self.down, self.drawn, self.stamped = None, None, 0.0, 0.0
        chars = device_card.adb(self.serial, "shell", "getprop", "ro.build.characteristics")[1]
        self.round_face = "watch" in chars
        import queue
        self.inputs = queue.Queue()
        threading.Thread(target=self.sending, daemon=True, name="device-input").start()

    def tell(self):
        device_card.write_json(self.dir / "host.json", {
            "pid": os.getpid(), "start": start_of(os.getpid()), "windows": [self.window.id], "serial": self.serial,
            "release": str(device_card.HERE), **({"drawn": list(self.drawn_size)} if self.drawn_size else {})})

    def read(self, now):
        if now - self.read_at >= 0.2:
            self.read_at = now
            self.info = device_card.read_json(self.dir / "card.json")
            self.activity = device_card.read_json(self.dir / "activity.json")

    def holder_user(self):
        control = device_card.read_json(self.dir / "control.json")
        return control.get("mode") == "human"

    def paint(self, force=False):
        from Xlib import X
        now = time.time()
        with self.screen.lock:
            frame = self.screen.frame
        canvas = compose(self.room, frame, self.screen.size, self.info, self.activity, self.screen.error, self.round_face,
                         self.fonts, self.holder_user(), now)
        digest = hashlib.blake2b(canvas.tobytes(), digest_size=16).digest()
        if digest == self.digest and not force:
            return
        self.digest = digest
        card_marks.put(self.dst, self.window, canvas, PUT_BYTES)
        if canvas.size != self.drawn_size:          # the size it is drawn at, for the feed (card_view: no half-drawn picture)
            self.drawn_size = canvas.size
            self.tell()
        self.drawn = time.monotonic()

    def captured(self, now):
        """When the picture shown now was true of the device: while the video runs, a moment ago (a screen that does not
        change sends no frames, and is current all the same); otherwise the time of the last still."""
        return now - STREAM_LAG if self.screen.streaming else self.screen.at

    def stamp(self, now):
        """The feed gives out a picture, and checks still-based input, only once it is fresh (card_watch.await_fresh): said
        every REFRESH_STAMP seconds, and at once for a newer still (Codex on #70: a static screen was never fresh)."""
        at = self.captured(now)
        if at and at > self.stamped and (at - self.stamped >= card_watch.REFRESH_STAMP or not self.screen.streaming):
            card_watch.stamp_refresh(self.dir, at)
            self.stamped = at

    def send(self, *args):
        """In the order the window had them: one sender, one adb call at a time (Codex on #69: typed text overtaken by the
        Enter after it)."""
        self.inputs.put(args)

    def sending(self):
        while True:
            args = self.inputs.get()
            if args is None:
                return
            device_card.adb(self.serial, "shell", "input", *args)

    def on_press(self, e):
        if e.detail == 1:
            self.down = (e.event_x, e.event_y, time.monotonic())
        elif e.detail in (4, 5) and self.screen.size:
            at = to_device((e.event_x, e.event_y), self.screen.size, self.room)
            if at:
                dy = round(self.screen.size[1] * 0.25) * (1 if e.detail == 4 else -1)
                self.send("swipe", str(at[0]), str(at[1]), str(at[0]), str(max(0, at[1] + dy)), "150")

    def on_release(self, e):
        if e.detail != 1 or self.down is None or not self.screen.size:
            return
        x0, y0, t0 = self.down
        self.down = None
        start = to_device((x0, y0), self.screen.size, self.room)
        end = to_device((e.event_x, e.event_y), self.screen.size, self.room) or start
        if start is None:
            return
        if abs(e.event_x - x0) < TAP_MOVE and abs(e.event_y - y0) < TAP_MOVE:
            held = time.monotonic() - t0
            if held > 0.6:
                self.send("swipe", str(start[0]), str(start[1]), str(start[0]), str(start[1]), str(round(held * 1000)))
            else:
                self.send("tap", str(start[0]), str(start[1]))
        else:
            self.send("swipe", str(start[0]), str(start[1]), str(end[0]), str(end[1]),
                      str(max(80, min(1500, round((time.monotonic() - t0) * 1000)))))

    def on_key(self, e):
        from Xlib import XK
        sym = self.dst.keycode_to_keysym(e.detail, 1 if e.state & 1 else 0)
        name = XK.keysym_to_string(sym)
        key = None
        for label, code in KEYS.items():
            if sym == XK.string_to_keysym(label):
                key = code
        if key:
            self.send("keyevent", key)
        elif name and len(name) == 1 and name.isprintable():
            self.send("text", remote_text(name))

    def run(self, stop):
        from Xlib import X
        self.tell()
        self.screen.start()
        self.read(time.time())
        self.paint(force=True)
        try:
            while not stop:
                if self.dst.pending_events() == 0:
                    select.select([self.dst.fileno()], [], [], TICK)
                while self.dst.pending_events():
                    e = self.dst.next_event()
                    if e.type == X.Expose and e.count == 0:
                        self.paint(force=True)
                    elif e.type == X.ConfigureNotify and e.window.id == self.window.id:
                        if (e.width, e.height) != self.room and e.width > 0 and e.height > 0:
                            self.room = (e.width, e.height)
                            self.digest = None
                            self.paint(force=True)          # at the new size at once (B1)
                    elif e.type == X.ButtonPress:
                        self.on_press(e)
                    elif e.type == X.ButtonRelease:
                        self.on_release(e)
                    elif e.type == X.KeyPress:
                        self.on_key(e)
                    elif e.type == X.ClientMessage and e.client_type == self.protocols:
                        if e.data[1][0] == self.delete:
                            return 0
                    elif e.type == X.DestroyNotify and e.window.id == self.window.id:
                        return 0
                now = time.time()
                self.read(now)
                gone = self.screen.gone_since
                if gone and now - gone > GONE_AFTER:
                    print(json.dumps({"event": "device_gone", "serial": self.serial}), flush=True)
                    return 3
                if self.screen.changed.is_set() or time.monotonic() - self.drawn > 0.25:
                    self.screen.changed.clear()
                    self.paint()
                self.stamp(time.time())
        finally:
            self.screen.stop()
        return 0

    def close(self):
        self.inputs.put(None)
        info = device_card.read_json(self.dir / "card.json")
        before = info.get("touches_before")
        # Put back now if the device is there; else the feed's janitor does it when it is (the saved value stays).
        if before is not None and device_card.show_touches(self.serial, False, before):
            info.pop("touches_before", None)
            try:
                device_card.write_json(self.dir / "card.json", info)
            except OSError:
                pass
        try:
            (self.dir / "host.json").unlink()
        except OSError:
            pass
        try:
            self.window.destroy()
            self.dst.flush()
        except Exception:  # noqa: BLE001
            pass


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--serial", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--host-display", required=True)
    ap.add_argument("--host-xauthority", default="")
    ap.add_argument("--width", type=int, default=device_card.SIZE[0])
    ap.add_argument("--height", type=int, default=device_card.SIZE[1])
    a = ap.parse_args(argv)
    if not device_card.SERIAL_SAFE.fullmatch(a.serial):
        print(json.dumps({"event": "bad_serial"}), flush=True)
        return 2
    os.nice(5)
    host = Host(a)
    stop = []
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.append(1))
    try:
        return host.run(stop)
    finally:
        host.close()


if __name__ == "__main__":
    sys.exit(main())
