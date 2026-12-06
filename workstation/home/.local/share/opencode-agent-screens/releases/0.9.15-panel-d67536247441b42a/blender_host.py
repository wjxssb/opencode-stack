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


def compose(room, picture, work, fonts, now=None):
    from PIL import Image, ImageDraw
    now = time.time() if now is None else now
    items = (work.get("items") or [])[:6]
    row = max(30, min(56, room[1] // 16))
    list_h = row * max(1, len(items)) + row // 2
    area = (room[0], max(40, room[1] - list_h))
    canvas = Image.new("RGB", room, BACKDROP)
    draw = ImageDraw.Draw(canvas)
    if picture is not None:
        pad = max(6, area[1] // 40)
        w, h, x, y = fit(picture.size, (max(1, area[0] - 2 * pad), max(1, area[1] - 2 * pad)))
        canvas.paste(picture.resize((w, h), 2, reducing_gap=3.0), (x + pad, y + pad))
        if work.get("running"):
            draw.rectangle((x + pad - 2, y + pad - 2, x + pad + w + 1, y + pad + h + 1), outline=RED, width=3)
    else:
        font = fonts.get(max(14, area[1] // 18))
        words = "Blender 正在后台工作，做好的画面会出现在这里" if work.get("running") else "这里会显示 Blender 为 Agent 做的画面"
        draw.text((room[0] // 2, area[1] // 2), ellipsize(draw, words, font, room[0] - 24), fill=DIM, font=font, anchor="mm")
    top = area[1]
    draw.rectangle((0, top, room[0], room[1]), fill=ROW_BG)
    font = fonts.get(max(12, round(row * 0.42)))
    bold = fonts.get(max(12, round(row * 0.42)), bold=True)
    pad = round(row * 0.4)
    dot = round(row * 0.28)
    if not items:
        draw.text((pad, top + row // 2), "没有正在进行的工作", fill=DIM, font=font, anchor="lm")
    for n, item in enumerate(items):
        cy = top + row // 4 + n * row + row // 2
        colour, words = line_of(item, now)
        draw.ellipse((pad, cy - dot // 2, pad + dot, cy + dot // 2), fill=colour)
        running = item.get("state") == "running"
        draw.text((pad * 2 + dot, cy), ellipsize(draw, words, bold if running else font, room[0] - pad * 3 - dot), fill=TEXT if running else DIM,
                  font=bold if running else font, anchor="lm")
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
            background_pixel=(BACKDROP[0] << 16) | (BACKDROP[1] << 8) | BACKDROP[2],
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
        self.window.map()
        self.gc = self.window.create_gc()
        self.fonts = Fonts()
        self.work, self.work_mark, self.picture, self.picture_key, self.digest, self.activity = {}, None, None, None, None, None

    def tell(self):
        blender_card.write_json(self.dir / "host.json", {"pid": os.getpid(), "start": start_of(os.getpid()), "windows": [self.window.id],
                                                         "release": str(blender_card.HERE)})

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

    def paint(self, force=False):
        from Xlib import X
        now = time.time()
        canvas = compose(self.room, self.picture, self.work, self.fonts, now)
        data = canvas.tobytes("raw", "BGRX")
        digest = hashlib.blake2b(data, digest_size=16).digest()
        if digest == self.digest and not force:
            return
        self.digest = digest
        w, h = canvas.size
        rows = max(1, PUT_BYTES // (w * 4))
        for top in range(0, h, rows):
            n = min(rows, h - top)
            self.window.put_image(self.gc, 0, top, w, n, X.ZPixmap, self.dst.screen().root_depth, 0, data[top * w * 4:(top + n) * w * 4])
        self.dst.flush()
        card_watch.stamp_refresh(self.dir, now)          # drawn from the files as they are now: fresh for the feed

    def run(self, stop):
        from Xlib import X
        self.tell()
        self.read()
        self.paint(force=True)
        while not stop:
            if self.dst.pending_events() == 0:
                select.select([self.dst.fileno()], [], [], TICK)
            while self.dst.pending_events():
                e = self.dst.next_event()
                if e.type == X.Expose and e.count == 0:
                    self.paint(force=True)
                elif e.type == X.ConfigureNotify and e.window.id == self.window.id:
                    if (e.width, e.height) != self.room and e.width > 0 and e.height > 0:
                        self.room, self.digest = (e.width, e.height), None
                elif e.type == X.ClientMessage and e.client_type == self.protocols and e.data[1][0] == self.delete:
                    info = blender_card.read_json(self.dir / "card.json")
                    if info:
                        blender_card.write_json(self.dir / "card.json", {**info, "closed_at": time.time()})
                    return 0
                elif e.type == X.DestroyNotify and e.window.id == self.window.id:
                    return 0
            self.read()
            self.tell_activity(time.time())
            self.paint()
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
