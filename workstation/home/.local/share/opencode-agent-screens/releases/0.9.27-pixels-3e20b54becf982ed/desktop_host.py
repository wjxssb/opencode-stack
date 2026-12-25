#!/usr/bin/env python3
"""The 「整个桌面」 card's window (desktop_card.py): the user's whole desktop, scaled, in a window of the agent screen, and
under it a bar with the agent's step in progress on the desktop and 停止.

It only looks at the desktop: the root window's pixels are read (as the desktop tool's own look reads them), nothing is
sent there, no window there is raised, no accessibility bus is asked. The step comes from the desktop tool's acts.jsonl
(desktop_card.state). The one input it takes is a press on 停止, in its own window (a click in the Agent 屏幕 view); a
press through the feed is answered by the feed itself (desktop_card.guard), which tells this host by DIR/stopped.json.
Either way desktop_card.request_stop asks the desktop tool to stop as the user's own input would.

  desktop_host.py --dir DIR --title T --host-display :418 --host-xauthority FILE --source-display :1
                  [--source-xauthority FILE] --width W --height H

DIR/host.json {"pid", "start", "windows", "desktop": {"display"}, "stop": [x, y, w, h], "release"} is written for the
feed and the keeper; DIR/activity.json {"op", "ts", "running"} for the panel's list (cards.py).
"""
import argparse
import hashlib
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import card_marks  # noqa: E402
import card_watch  # noqa: E402
import desktop_card  # noqa: E402

LOOK_IDLE = 2.0                 # the desktop is looked at this often while the agent does nothing there...
LOOK_ACTING = 0.5               # ...and this often while it acts, and for AFTER seconds after its step ended
AFTER = 6.0
ACTS_EVERY = 0.25               # how often acts.jsonl is looked at (its time first)
PRESSED_SHOWN = 4.0             # how long 停止 says it was pressed
BACKDROP = (0x14, 0x18, 0x21)
BAR_BG = (0x1E, 0x24, 0x30)
TEXT = (0xEE, 0xF1, 0xF5)
DIM = (0x9A, 0xA4, 0xB2)
RED = (0xD6, 0x3E, 0x3E)
RED_IDLE = (0x6A, 0x3A, 0x40)
GREEN = (0x3F, 0xB9, 0x6B)
PUT_BYTES = 192 << 10


def connect(name, auth):
    from Xlib import display
    if auth:
        os.environ["XAUTHORITY"] = auth
    else:
        os.environ.pop("XAUTHORITY", None)
    return display.Display(name)


def start_of(pid):
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def font_file(bold=False):
    """A font that has Chinese: fontconfig's choice for Noto Sans CJK SC, as (file, index), else None."""
    try:
        out = subprocess.run(["fc-match", "-f", "%{file}:%{index}", f"Noto Sans CJK SC:style={'Bold' if bold else 'Regular'}"],
                             capture_output=True, text=True, timeout=5).stdout
        path, _, index = out.rpartition(":")
        return (path, int(index)) if path and os.path.exists(path) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class Fonts:
    def __init__(self):
        self.files, self.cache = {False: font_file(False), True: font_file(True)}, {}

    def get(self, size, bold=False):
        from PIL import ImageFont
        key = (size, bold)
        if key not in self.cache:
            found = self.files[bold] or self.files[False]
            try:
                self.cache[key] = ImageFont.truetype(found[0], size, index=found[1]) if found else ImageFont.load_default(size)
            except OSError:
                self.cache[key] = ImageFont.load_default(size)
        return self.cache[key]


def bar_height(width):
    return max(40, min(160, round(width * 0.055)))


def layout(room, size=None):
    """(the picture's area (w, h), the bar's top, 停止's rect) for a window of this size. With the desktop's `size`: the picture
    and the bar right under it in the middle of the height (no empty band between or under them); without, the bar at the foot."""
    width, height = room
    bar = min(bar_height(width), max(24, height // 2))
    top = height - bar
    if size is not None:
        _, h, _, _ = fit(size, (width, top))
        top = max(0, (height - h - bar) // 2) + h
    bw, bh = round(bar * 2.2), round(bar * 0.7)
    return (width, top), top, (width - bw - round(bar * 0.2), top + (bar - bh) // 2, bw, bh)


def fit(size, room):
    scale = min(room[0] / size[0], room[1] / size[1])
    w, h = max(1, round(size[0] * scale)), max(1, round(size[1] * scale))
    return w, h, (room[0] - w) // 2, (room[1] - h) // 2


def ellipsize(draw, text, font, most):
    if draw.textlength(text, font=font) <= most:
        return text
    while text and draw.textlength(text + "…", font=font) > most:
        text = text[:-1]
    return text + "…"


def scaled(desktop, room):
    """The desktop's picture fitted into the area above the bar: (image, x, y), or None."""
    area, top, _ = layout(room, desktop.size if desktop is not None else None)
    if desktop is None or area[1] <= 0:
        return None
    from agent_screens import shrunk
    w, h, ox, _ = fit(desktop.size, area)
    return shrunk(desktop, (w, h)), ox, top - h


def outcome_row(last):
    """(state, words) of the step that ended, by its outcome: done (a green check), stopped by the user (their hand, 「被你停下」),
    called off (「取消了」), another outcome (amber, 「没做成」), none said (a quiet mark: not a claim that it was done). The words
    are desktop_card.OUTCOMES' (reviewer of PR 88)."""
    outcome = str(last.get("outcome") or "")
    action = desktop_card.action_words(last)
    state = {"done": "done", "USER_ACTIVE": "stopped", "CANCELLED": "cancelled", "": "unknown"}.get(outcome, "failed")
    said = desktop_card.OUTCOMES.get(outcome, "没做成" if outcome else "")
    return state, f"{said}：{action}" if said else action


def bar_shown(now_state, pressed, now):
    """What the bar says now, all of it: (the row's mark, its words, its time, bold, 停止's colour, 停止's words, whether
    the agent is on the desktop now). compose() draws the bar from this and from nothing else of the state or the time,
    so two moments that give the same give the same picture (Host.paint draws only when it changed).
    The step as symbols (side-panel audit 2026-12-04 B2): a thin bar and the time while the agent acts, a mark for the
    step that ended, a quiet mark and 「上次 · n 分钟前」 otherwise; what a press on 停止 did stays in words."""
    first, _, running = desktop_card.lines(now_state, now)
    if pressed:                     # ("left": no desktop tool reads the request, desktop_card.stop_words)
        row = ("done" if pressed != "left" else "idle", desktop_card.stop_words(pressed != "left")[0], "", False)
    elif running:
        at = now_state.get("running_at")
        row = ("working", first, card_marks.clock(now - at) if at else "", True)
    elif now_state.get("last") is not None and now - (now_state.get("last_at") or 0) < desktop_card.DONE_SHOWN:
        state, words = outcome_row(now_state["last"])
        row = (state, words, card_marks.ago(now - (now_state.get("last_at") or now)), False)
    else:
        last_at = now_state.get("last_at")
        row = ("idle", "上次" if last_at else "", card_marks.ago(now - last_at) if last_at else "", False)
    return (*row, RED if running and not pressed else RED_IDLE,
            "已请求" if pressed == "left" else "已停止" if pressed else "■ 停止", bool(running))


def compose(room, picture, now_state, pressed, blind, fonts, now=None):
    """The card's picture: the desktop (scaled()) above the bar, the bar with the step and 停止."""
    from PIL import Image, ImageDraw
    now = time.time() if now is None else now
    area, top, (sx, sy, sw, sh) = layout(room, picture[0].size if picture is not None else None)
    canvas = Image.new("RGB", room, BACKDROP)
    mark, words, when, bold, stop_fill, stop_words, running = bar_shown(now_state, pressed, now)
    if picture is not None:
        image, ox, oy = picture
        w, h = image.size
        canvas.paste(image, (ox, oy))
        if running:                 # the agent is on the desktop now: a frame round the picture says so at a glance
            ImageDraw.Draw(canvas).rectangle((ox, oy, ox + w - 1, oy + h - 1), outline=RED, width=max(2, room[0] // 320))
    draw = ImageDraw.Draw(canvas)
    if picture is None and not blind:
        card_marks.placeholder(canvas, (0, 0, room[0], top), "screen")      # no picture yet: a calm symbol (B2)
    elif blind:                     # it cannot be read: an amber mark, and why in a few words
        side = max(16, min(64, room[0] // 10, max(1, top) // 4))
        card_marks.symbol(canvas, "decline", side, card_marks.AMBER, ((room[0] - side) // 2, max(0, top) // 2 - side))
        font = fonts.get(max(12, top // 28))
        draw.text((room[0] // 2, max(0, top) // 2 + side // 2), ellipsize(draw, blind, font, room[0] - 20), fill=DIM, font=font, anchor="mm")
    bar = min(bar_height(room[0]), max(24, room[1] // 2))
    draw.rectangle((0, top, room[0], top + bar), fill=BAR_BG)
    h = min(bar, card_marks.row_height(room[0]) + 8)
    box = (0, top + (bar - h) // 2, sx - round(bar * 0.1), top + (bar - h) // 2 + h)
    card_marks.row(canvas, draw, fonts, box, mark, words, when, bold=bold)
    draw.rounded_rectangle((sx, sy, sx + sw - 1, sy + sh - 1), radius=max(3, sh // 4), fill=stop_fill)
    label = fonts.get(max(12, round(sh * 0.48)), bold=True)
    draw.text((sx + sw // 2, sy + sh // 2), stop_words, fill=TEXT, font=label, anchor="mm")
    return canvas


class Host:
    def __init__(self, a):
        from Xlib import X, Xatom
        self.a, self.dir = a, Path(a.dir)
        self.src = connect(a.source_display, a.source_xauthority)
        self.dst = connect(a.host_display, a.host_xauthority)
        self.root = self.src.screen().root
        atom = self.dst.intern_atom
        screen = self.dst.screen()
        self.room = (max(160, a.width), max(120, a.height))
        self.window = screen.root.create_window(
            0, 0, self.room[0], self.room[1], 0, screen.root_depth, X.InputOutput, X.CopyFromParent,
            # Our own colour under what is drawn: a window made larger never shows what was there before (the feed gives
            # a picture of it only once the host drew it at that size: host.json "drawn", card_view); kept on a resize.
            background_pixel=(BACKDROP[0] << 16) | (BACKDROP[1] << 8) | BACKDROP[2], bit_gravity=X.NorthWestGravity,
            event_mask=X.ButtonPressMask | X.StructureNotifyMask | X.ExposureMask)
        title = a.title.encode()
        self.window.change_property(atom("_NET_WM_NAME"), atom("UTF8_STRING"), 8, title)
        self.window.change_property(Xatom.WM_NAME, Xatom.STRING, 8, title)
        self.window.set_wm_class("opencode-desktop", "OpenCode-Desktop")
        self.window.change_property(atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
        self.delete = atom("WM_DELETE_WINDOW")
        self.window.set_wm_protocols([self.delete])
        utf8 = atom("UTF8_STRING")
        # Tagged before it is shown: the tiler and the list know it as the user's card from the start.
        self.window.change_property(atom("_OPENCODE_CONTROL_DIR"), utf8, 8, str(self.dir).encode())
        self.window.change_property(atom("_OPENCODE_CARD"), utf8, 8, self.dir.name.encode())
        # Said before it shows (and before the fonts are looked up): the card list knows it as our viewer from its first pass.
        self.desktop, self.drawn_size = None, None
        self.tell()
        self.window.map()
        self.gc = self.window.create_gc()
        self.fonts = Fonts()
        self.desktop, self.picture, self.blind, self.looked, self.lost = None, None, "", 0.0, False
        self.seen = False               # whether the card was watched at the last pass (card_watch.py)
        self.tool = None                # the desktop tool call in progress, as the feed was told (tool.json)
        self.first, self.stamped, self.unstamped, self.captured, self.probed = False, 0.0, False, 0.0, 0.0
        self.state, self.acts_mtime, self.acts_read = desktop_card.state([]), None, 0.0
        self.pressed_at, self.stopped_mtime = 0.0, None
        self.pressed_read = False       # whether a desktop tool read the request of the last press (desktop_card.stop_reader)
        self.canvas, self.digest, self.activity = None, None, None
        # looks: how many pictures of the desktop were made. shown: what the card was last composed from (paint()).
        # loose: pictures were made since memory was last given back (agent_screens.trim_memory).
        self.looks, self.shown, self.loose = 0, None, False

    # ---- what is shown -----------------------------------------------------------------------------------------------
    def look(self):
        """Reads the desktop. True when it was read now (not the last picture kept); self.captured is when it began."""
        fresh = False
        self.captured = time.time()
        from PIL import Image
        from Xlib.error import ConnectionClosedError
        from agent_screens import read_into
        try:
            g = self.root.get_geometry()
            size = (g.width, g.height)
            # Read into the picture kept of it, strip by strip (2026-12-22, a 3840x3240 desktop: all of it joined and a
            # picture made of that took 260 ms of every look and 87 MB beside the picture). One of another size is kept
            # only once all of it was read.
            image = self.desktop if self.desktop is not None and self.desktop.size == size else Image.new("RGB", size)
            read_into(image, self.root, 0, 0, g.width, g.height)
            self.desktop = image
            self.blind = ""
            self.picture = scaled(self.desktop, self.room)
            self.looks, self.loose = self.looks + 1, True
            fresh = True
            if self.desktop.size != getattr(self, "told_size", None):      # 停止 moves with the picture (layout): said again
                self.told_size = self.desktop.size
                self.tell()
        except ConnectionClosedError:
            # The desktop's X server is gone (the user logged out): this host ends, and the keeper starts one for the
            # session there is then (its own display and Xauthority).
            self.lost = True
        except Exception as error:  # noqa: BLE001 - the desktop changed size meanwhile: the last picture stays
            self.blind = type(error).__name__
        self.looked = time.monotonic()
        return fresh

    def read_acts(self, now):
        """The desktop tool's rows, when they changed (their file's time and size first), and the time the panel's
        step ends being shown."""
        path = desktop_card.acts_path()
        try:
            st = path.stat()
            mark = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            mark = None
        # a desktop tool call the feed was told of (desktop_card.feed_tool): the step in progress until its row is written
        tool = desktop_card.tool_running(self.dir, now)
        if mark != self.acts_mtime or now - self.acts_read > 5 or (tool or {}).get("call") != (self.tool or {}).get("call"):
            self.acts_mtime, self.acts_read, self.tool = mark, now, tool
            self.state = desktop_card.with_tool(desktop_card.state(), tool)
        stopped = self.dir / "stopped.json"
        try:
            st = stopped.stat()
            if st.st_mtime_ns != self.stopped_mtime:
                self.stopped_mtime = st.st_mtime_ns
                told = desktop_card.read_json(stopped)
                at = told.get("at")
                if isinstance(at, (int, float)) and now - at < PRESSED_SHOWN:
                    self.pressed_at, self.pressed_read = at, told.get("reader") is True
        except OSError:
            pass

    def acting(self, now):
        if self.state["running"] is not None:
            return True
        return self.state["last_at"] is not None and now - self.state["last_at"] < AFTER

    def paint(self, force=False):
        now = time.time()
        pressed = now - self.pressed_at < PRESSED_SHOWN and (True if self.pressed_read else "left")
        # Made of the same as at the last pass, it is the same picture: not composed and compared again (it was, four
        # times a second: 12 ms each at 1600x1000, 4 % of a core for a card that stands still).
        shown = (self.room, self.looks, self.blind, bar_shown(self.state, pressed, now))
        if shown == self.shown and not force:
            return
        self.shown = shown
        canvas = compose(self.room, self.picture, self.state, pressed, self.blind, self.fonts, now)
        digest = hashlib.blake2b(canvas.tobytes(), digest_size=16).digest()
        self.canvas = canvas
        if digest == self.digest and not force:
            return
        self.digest = digest
        card_marks.put(self.dst, self.window, canvas, PUT_BYTES)
        if canvas.size != self.drawn_size:          # the size it is drawn at, for the feed (card_view: no half-drawn picture)
            self.drawn_size = canvas.size
            self.tell()

    def tell(self):
        """host.json: who this is and where 停止 is; activity.json: the step for the panel's list."""
        _, _, rect = layout(self.room, self.desktop.size if self.desktop is not None else None)
        desktop_card.write_json(self.dir / "host.json", {
            "pid": os.getpid(), "start": start_of(os.getpid()), "windows": [self.window.id],
            "desktop": {"display": self.a.source_display}, "stop": list(rect), "release": str(desktop_card.HERE),
            **({"drawn": list(self.drawn_size)} if self.drawn_size else {})})

    def tell_activity(self):
        record = desktop_card.activity(self.state)
        if record != self.activity:
            self.activity = record
            try:
                desktop_card.write_json(self.dir / "activity.json", record)
            except OSError:
                pass

    # ---- the loop ----------------------------------------------------------------------------------------------------
    def probe(self):
        """One round trip to the desktop's X server: self.lost when it is gone."""
        from Xlib.error import ConnectionClosedError
        try:
            self.root.get_geometry()
        except ConnectionClosedError:
            self.lost = True
        except Exception:  # noqa: BLE001 - anything else: the next look says
            pass

    def stamp(self, force=False):
        """The picture is fresh now: said to the feed (card_watch.stamp_refresh), at most every REFRESH_STAMP seconds."""
        mono = time.monotonic()
        if force or mono - self.stamped >= card_watch.REFRESH_STAMP:
            self.stamped = mono
            card_watch.stamp_refresh(self.dir, self.captured)

    def every(self, now):
        """How often the desktop is looked at now: only while someone looks at the card (card_watch.py: each look reads
        the whole desktop, about 0.14 s of a core at 4K); unwatched, once in UNWATCHED_LOOK seconds. A viewer who comes
        is noticed within ACTS_EVERY and gets a look at once (the last one is long past)."""
        # (a desktop tool call in progress is followed whether or not anyone has the card open: what the agent does there
        # is in the card while it happens)
        watched = card_watch.watched(self.dir, now)
        seen = watched or self.tool is not None
        if seen and not self.seen:
            self.looked = float("-inf")     # someone came: the desktop as it is now, at once (not after the rest of 2 s)
            self.first = True               # ...and its picture is stamped fresh at once (card_watch.await_fresh)
        self.seen = seen
        if not seen:
            return card_watch.UNWATCHED_LOOK
        # (a call nobody watches is followed at the idle pace: it may wait ten minutes for the user's permission; whoever
        # opens the card gets the desktop as it is at once, and the acting pace from then on)
        return LOOK_ACTING if watched and self.acting(now) else LOOK_IDLE

    def run(self, stop):
        from Xlib import X
        self.tell()
        fresh = self.look()
        self.read_acts(time.time())
        self.paint(force=True)
        if fresh:
            self.dst.sync()
            self.stamp(force=True)
        first = False
        while not stop:
            now, mono = time.time(), time.monotonic()
            every = self.every(now)
            wait = max(0.0, min(ACTS_EVERY, every - (mono - self.looked)))
            if self.dst.pending_events() == 0:
                select.select([self.dst.fileno()], [], [], wait)
            while self.dst.pending_events():
                e = self.dst.next_event()
                if e.type == X.Expose and e.count == 0:
                    self.paint(force=True)
                elif e.type == X.ConfigureNotify and e.window.id == self.window.id:
                    room = (e.width, e.height)
                    if room != self.room and room[0] > 0 and room[1] > 0:
                        self.room = room
                        self.picture, self.loose = scaled(self.desktop, room), True
                        self.tell()
                        self.digest = None
                        self.paint(force=True)          # at the new size at once (B1)
                elif e.type == X.ButtonPress and e.detail == 1:
                    sx, sy, sw, sh = layout(self.room, self.desktop.size if self.desktop is not None else None)[2]
                    if sx <= e.event_x < sx + sw and sy <= e.event_y < sy + sh:
                        told = desktop_card.request_stop("card", self.state)
                        self.pressed_at, self.pressed_read = told["at"], desktop_card.stop_reader()
                        print(json.dumps({"event": "stop", "session": told["session"]}), flush=True)
                elif e.type == X.DestroyNotify and e.window.id == self.window.id:
                    return 0
                # WM_DELETE_WINDOW is not obeyed: the card is always there (the keeper would start it again anyway)
            now, mono = time.time(), time.monotonic()
            self.read_acts(now)
            if mono - self.looked >= self.every(now):
                if self.look():
                    self.unstamped = True       # said to be fresh once it is drawn (below)
                self.first, first = False, self.first
            elif not self.seen and mono - self.probed >= LOOK_IDLE:
                # Unwatched it looks seldom: whether the desktop's X server is still there (the user logged out) is asked
                # as often as before, with one round trip instead of a look, so the keeper starts the next session's
                # card as soon as before.
                self.probed = mono
                self.probe()
            if self.lost:                       # from a look or a probe
                print(json.dumps({"event": "desktop_gone"}), flush=True)
                return 3
            if self.pressed_at and now - self.pressed_at >= PRESSED_SHOWN:
                self.pressed_at = 0.0
            # Every pass: what the bar says also changes with time alone (a step that ended stops being shown); a picture
            # like the last one is not sent again.
            self.tell_activity()
            self.paint()
            if self.loose:                      # what the look and its picture took goes back to the system
                from agent_screens import trim_memory
                trim_memory()
                self.loose = False
            if self.unstamped:
                self.dst.sync()                 # drawn on the agent screen before it is said to be fresh
                self.stamp(force=first)
                self.unstamped, first = False, False
        return 0

    def close(self):
        try:
            self.window.destroy()
            self.dst.flush()
        except Exception:  # noqa: BLE001
            pass


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--host-display", required=True)
    ap.add_argument("--host-xauthority", default="")
    ap.add_argument("--source-display", required=True)
    ap.add_argument("--source-xauthority", default="")
    ap.add_argument("--width", type=int, default=desktop_card.SIZE[0])
    ap.add_argument("--height", type=int, default=desktop_card.SIZE[1])
    a = ap.parse_args(argv)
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
