#!/usr/bin/env python3
"""The 「Blender 后台」 card's window (blender_card.py): the newest picture Blender made for the session's agent (a render, a
look of the scene loop, a contact sheet), and under it the work: what runs now first, with its progress and time, then what
ended in the last minutes.

  blender_host.py --dir DIR --title T --host-display :418 --host-xauthority FILE --width W --height H

Reads DIR/work.json (the feed's watcher writes it every two seconds); writes DIR/host.json {"pid", "start", "windows",
"release"} and DIR/activity.json {"op", "ts"} (the step line of the panel's tab). Closing the window ends the host and
writes card.json's "closed_at": the card comes again only for work started after that.
"""
import argparse
import hashlib
import json
import os
import select
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

import blender_card  # noqa: E402
import card_marks  # noqa: E402
import card_watch  # noqa: E402
from desktop_host import Fonts, connect, ellipsize, fit, start_of  # noqa: E402

BACKDROP = (0x14, 0x18, 0x21)
ROW_BG = (0x1E, 0x24, 0x30)
TEXT = (0xEE, 0xF1, 0xF5)
DIM = (0x9A, 0xA4, 0xB2)
RED = (0xD6, 0x3E, 0x3E)
GREEN = (0x3F, 0xB9, 0x6B)
AMBER = (0xE0, 0xA0, 0x30)
PUT_BYTES = 192 << 10
TICK = 0.5


def clock(seconds_):
    seconds_ = max(0, int(seconds_))
    return f"{seconds_ // 60}:{seconds_ % 60:02d}" if seconds_ < 3600 else f"{seconds_ // 3600}:{seconds_ // 60 % 60:02d}:{seconds_ % 60:02d}"


def ago(seconds_):
    seconds_ = max(0, int(seconds_))
    return "刚才" if seconds_ < 60 else f"{seconds_ // 60} 分钟前" if seconds_ < 3600 else f"{seconds_ // 3600} 小时前"


def line_of(item, now):
    """(dot colour, words) of one piece of work."""
    what = item.get("what") or "任务"
    if item.get("state") == "running":
        bits = [what, "正在进行", item.get("progress"), clock(now - (item.get("started") or now))]
        return RED, " · ".join(b for b in bits if b)
    took = (item.get("ended") or now) - (item.get("started") or item.get("ended") or now)
    ok = item.get("state") in ("succeeded", "done")
    state = "完成" if ok else {"failed": "失败", "cancelled": "取消", "timeout": "超时"}.get(item.get("state"), item.get("state") or "结束")
    return (GREEN if ok else AMBER), " · ".join([what, state, f"用时 {clock(took)}", ago(now - (item.get("ended") or now))])


def summary(work, now):
    """The step line of the panel's tab: what runs now, else the last thing that ended."""
    items = work.get("items") or []
    if not items:
        return None
    return line_of(items[0], now)[1]


def item_row(item, now):
    """(state, words, right, done) of one piece of work, as card_marks.row draws it."""
    what = item.get("what") or "任务"
    if item.get("state") == "running":
        done, rest = card_marks.fraction(item.get("progress"))
        return "working", " · ".join(b for b in (what, rest) if b), card_marks.clock(now - (item.get("started") or now)), done
    ok = item.get("state") in ("succeeded", "done")
    return ("done" if ok else "failed"), what, card_marks.ago(now - (item.get("ended") or now)), None


def block(room, picture_size, rows):
    """Where the picture and the list under it stand: (picture (w, h, x), the block's top, the list's height, a row's height).
    The picture as wide as the window (as high as the list leaves at most), the list right under it, the two together in the
    middle of the height (the coordinator on the 2026-12-04 screens: no empty half under them). `rows`: 0 for no list."""
    width, height = room
    row = card_marks.row_height(width)
    list_h = row * rows + row // 3 if rows else 0
    if picture_size is None:
        return None, max(0, height - list_h), list_h, row          # no picture: the calm symbol above, the list at the foot
    most = max(40, height - list_h)
    w, h = width, max(1, round(picture_size[1] * width / picture_size[0]))
    if h > most:
        w, h = max(1, round(picture_size[0] * most / picture_size[1])), most
    return (w, h, (width - w) // 2), max(0, (height - h - list_h) // 2), list_h, row


def rows_of(work, last):
    items = (work.get("items") or [])[:4]
    return len(items) if items else (1 if last else 0)


def compose(room, picture, work, fonts, now=None, last=None, top=None):
    """The picture across the whole width, the work under it in calm rows, the two in the middle of the height
    (side-panel audit 2026-12-04 B1, B2): a thin bar for what runs, a mark for what ended, a quiet mark and 「上次 · n 分钟前」
    when nothing runs, a calm symbol where no picture is yet. `last`: when the last piece of work ended (the host remembers it
    after the list forgets it). `top`: where the block stands, when the host moves it there a step at a time (Host.top)."""
    from PIL import Image, ImageDraw
    now = time.time() if now is None else now
    width, height = room
    items = (work.get("items") or [])[:4]
    shape, y0, list_h, row = block(room, picture.size if picture is not None else None, rows_of(work, last))
    if top is not None and shape is not None:
        y0 = max(0, min(height - shape[1] - list_h, top))
    canvas = Image.new("RGB", room, BACKDROP)
    draw = ImageDraw.Draw(canvas)
    if shape is not None:
        w, h, x = shape
        canvas.paste(picture.resize((w, h), 2, reducing_gap=3.0), (x, y0))
        if work.get("running"):
            draw.rectangle((x, y0, x + w - 1, y0 + h - 1), outline=RED, width=2)
        under = y0 + h
    else:
        under = y0
        card_marks.placeholder(canvas, (0, 0, width, under), "screen")
    if not list_h:
        return canvas
    draw.rectangle((0, under, width, under + list_h), fill=ROW_BG)
    y = under + row // 6
    if not items:
        card_marks.row(canvas, draw, fonts, (0, y, width, y + row), "idle", "上次", card_marks.ago(now - last))
    for n, item in enumerate(items):
        state, words, right, done = item_row(item, now)
        card_marks.row(canvas, draw, fonts, (0, y + n * row, width, y + (n + 1) * row), state, words, right, done, bold=state == "working")
    return canvas


class Host:
    def __init__(self, a):
        from Xlib import X, Xatom
        self.a, self.dir = a, Path(a.dir)
        self.dst = connect(a.host_display, a.host_xauthority)
        atom = self.dst.intern_atom
        screen = self.dst.screen()
        self.room = (max(240, a.width), max(200, a.height))
        self.window = screen.root.create_window(
            0, 0, self.room[0], self.room[1], 0, screen.root_depth, X.InputOutput, X.CopyFromParent,
            # Our own colour under what is drawn: a window made larger never shows what was there before (the feed gives
            # a picture of it only once the host drew it at that size: host.json "drawn", card_view); kept on a resize.
            background_pixel=(BACKDROP[0] << 16) | (BACKDROP[1] << 8) | BACKDROP[2], bit_gravity=X.NorthWestGravity,
            event_mask=X.StructureNotifyMask | X.ExposureMask)
        title = a.title.encode()
        self.window.change_property(atom("_NET_WM_NAME"), atom("UTF8_STRING"), 8, title)
        self.window.change_property(Xatom.WM_NAME, Xatom.STRING, 8, title)
        self.window.set_wm_class("opencode-blender-work", "OpenCode-Blender-Work")
        self.window.change_property(atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
        self.delete, self.protocols = atom("WM_DELETE_WINDOW"), atom("WM_PROTOCOLS")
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
        self.work, self.work_mark, self.picture, self.picture_key, self.digest, self.activity = {}, None, None, None, None, None
        self.last = None             # when the last piece of work ended: the idle row says how long ago
        self.top = None              # where the picture and its list stand now: moved a row at most per picture (no jump)

    def tell(self):
        blender_card.write_json(self.dir / "host.json", {"pid": os.getpid(), "start": start_of(os.getpid()), "windows": [self.window.id],
                                                         "release": str(blender_card.HERE),
                                                         **({"drawn": list(self.drawn_size)} if self.drawn_size else {})})

    def read(self):
        path = self.dir / "work.json"
        try:
            st = path.stat()
            mark = (st.st_mtime_ns, st.st_size)
        except OSError:
            return
        if mark == self.work_mark:
            return
        self.work_mark, self.work = mark, blender_card.read_json(path)
        ended = [i.get("ended") for i in self.work.get("items") or [] if isinstance(i.get("ended"), (int, float))]
        if ended:
            self.last = max([*ended, self.last or 0])
        found = self.work.get("picture")
        key = None
        if isinstance(found, str):
            try:
                key = (found, os.stat(found).st_mtime_ns)
            except OSError:
                key = None
        if key != self.picture_key:
            self.picture_key, self.picture = key, None
            if key:
                try:
                    from PIL import Image
                    with Image.open(found) as image:
                        image.thumbnail((2400, 2400))
                        self.picture = image.convert("RGB")
                except (OSError, ValueError):
                    self.picture = None

    def tell_activity(self, now):
        words = summary(self.work, now)
        record = {"op": words, "ts": now} if words and self.work.get("running") else None
        if record and (self.activity is None or self.activity["op"] != record["op"] or now - self.activity["ts"] > 5):
            self.activity = record
            blender_card.write_json(self.dir / "activity.json", record)

    def place(self):
        """The block's top for this picture: toward where it belongs, never more than half a row at once (a row that comes or
        goes moves it by half a row, so at most one step), at once for another window size or another picture."""
        size = self.picture.size if self.picture is not None else None
        shape, goal, list_h, row = block(self.room, size, rows_of(self.work, self.last))
        if shape is None or self.top is None or getattr(self, "shaped", None) != (self.room, size):
            self.top, self.shaped = goal, (self.room, size)          # another window size or picture: where it belongs at once
        else:
            self.top += max(-(row // 2), min(row // 2, goal - self.top))
        return self.top

    def paint(self, force=False):
        now = time.time()
        canvas = compose(self.room, self.picture, self.work, self.fonts, now, self.last, self.place())
        digest = hashlib.blake2b(canvas.tobytes(), digest_size=16).digest()
        if digest == self.digest and not force:
            return
        self.digest = digest
        card_marks.put(self.dst, self.window, canvas, PUT_BYTES)
        if canvas.size != self.drawn_size:          # the size it is drawn at, for the feed (card_view: no half-drawn picture)
            self.drawn_size = canvas.size
            self.tell()
        card_watch.stamp_refresh(self.dir, now)          # drawn from the files as they are now: fresh for the feed

    def run(self, stop):
        from Xlib import X
        self.tell()
        self.read()
        self.paint(force=True)
        while not stop:
            if self.dst.pending_events() == 0:
                select.select([self.dst.fileno()], [], [], TICK)
            # Consume one bounded X burst first. A render for every intermediate geometry
            # delays WM_DELETE_WINDOW and lets an expose storm starve the file watcher.
            repaint = False
            for _ in range(min(128, self.dst.pending_events())):
                e = self.dst.next_event()
                if e.type == X.Expose and e.count == 0:
                    repaint = True
                elif e.type == X.ConfigureNotify and e.window.id == self.window.id:
                    if (e.width, e.height) != self.room and e.width > 0 and e.height > 0:
                        # Drawn at the new size at once (B1: the panel's size); the old picture stays until then.
                        self.room, self.digest, self.top = (e.width, e.height), None, None
                        repaint = True
                elif e.type == X.ClientMessage and e.client_type == self.protocols and e.data[1][0] == self.delete:
                    try:
                        blender_card.mark_closed(self.dir)
                    except Exception as error:  # noqa: BLE001 - without a close record the watcher could reopen it
                        print(f"Blender card remains open: could not record its close: {error}", file=sys.stderr, flush=True)
                        continue
                    return 0
                elif e.type == X.DestroyNotify and e.window.id == self.window.id:
                    return 0
            self.read()
            self.tell_activity(time.time())
            self.paint(force=repaint)
        return 0

    def close(self):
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
    ap.add_argument("--title", required=True)
    ap.add_argument("--host-display", required=True)
    ap.add_argument("--host-xauthority", default="")
    ap.add_argument("--width", type=int, default=blender_card.SIZE[0])
    ap.add_argument("--height", type=int, default=blender_card.SIZE[1])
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
