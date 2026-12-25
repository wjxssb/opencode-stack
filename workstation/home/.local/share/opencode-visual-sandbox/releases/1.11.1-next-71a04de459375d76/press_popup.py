"""Observe a native popup mapped by the active private X client during one button press."""
import io
import select
import shutil
import subprocess
import time

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps
from Xlib import X, display, error


def row_ink(image):
    """Contrast against each scanline's own margin; a highlighted row reverses ink and background."""
    gray = image.convert("L")
    w, h = gray.size
    left = gray.crop((2, 0, 3, h)).resize((w, h), Image.Resampling.NEAREST)
    ink = ImageChops.difference(gray, left).point(lambda v: 255 if v > 56 else 0)
    ink.paste(0, (0, 0, 3, h))
    ink.paste(0, (w - 3, 0, w, h))
    return ink


def items(image):
    ink = row_ink(image)
    w, h = ink.size
    data = ink.tobytes()
    runs = []
    for y in range(2, h - 2):
        row = data[y * w:(y + 1) * w]
        count = row.count(255)
        if 2 <= count < .76 * w:
            if runs and y - runs[-1][1] <= 2:
                runs[-1][1] = y
            else:
                runs.append([y, y])
    result = []
    for top, bottom in runs:
        if 4 <= bottom - top + 1 <= 65:
            box = ink.crop((0, top, w, bottom + 1)).getbbox()
            if box and box[2] - box[0] >= 6:
                result.append((box[0], top, box[2], bottom + 1))
    return result if 2 <= len(result) <= 35 else []


def words(image, rows):
    """Optional row transcription from the observed menu alone; never called while a button is down."""
    executable = shutil.which("tesseract")
    if not executable:
        return {}
    scale = min(3, 1400 / max(image.size))
    gray = image.convert("L")
    if gray.histogram().index(max(gray.histogram())) < 128:
        gray = ImageOps.invert(gray)
    page = ImageOps.expand(gray.resize((round(gray.width * scale), round(gray.height * scale))), 8, 255)
    buf = io.BytesIO()
    page.save(buf, "PNG")
    try:
        import os
        run = subprocess.run([executable, "stdin", "stdout", "--psm", "6", "tsv"], input=buf.getvalue(),
                             capture_output=True, timeout=.7, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    except (OSError, subprocess.TimeoutExpired):
        return {}
    grouped = {}
    for line in run.stdout.decode(errors="replace").splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 12 or not f[11].strip():
            continue
        try:
            y = (int(f[7]) + int(f[9]) / 2 - 8) / scale
            confidence = float(f[10])
        except ValueError:
            continue
        for i, (_, t, _, b) in enumerate(rows, 1):
            if t - 2 <= y < b + 2:
                grouped.setdefault(i, []).append((f[11].strip(), confidence))
                break
    return {i: " ".join(text for text, _ in parts)[:100] for i, parts in grouped.items()
            if parts and min(conf for _, conf in parts) >= 45}


def stamp_of(rect, screen):
    """The popup's stamp: rect [x, y, w, h] of the root, read 1:1 (Watcher.snapshot), on the screen of the stamp
    `screen` (the opener's view: its display and root); None when that is not known. Its moment is not kept."""
    import coordinate_mapping
    if not screen or not rect:
        return None
    try:
        return coordinate_mapping.screen_stamp(screen.get("display_fingerprint"), screen["root_size"], list(rect),
                                               [rect[2], rect[3]], basis="unknown")
    except (KeyError, ValueError):
        return None


def labelled(image, rows, stamp=None):
    """The popup enlarged with its row numbers beside it; its tile (stamp: the popup's own) placed where it is drawn."""
    import coordinate_mapping
    scale = min(3, 1024 / max(image.size))
    shown = image.resize((round(image.width * scale), round(image.height * scale)), Image.Resampling.NEAREST)
    result = Image.new("RGB", (shown.width + 49, shown.height), "#edf0f3")
    result.paste(shown, (49, 0))
    own = coordinate_mapping.stamped(image.copy(), stamp if stamp else {"unstamped": "the popup's screen was not said"})
    coordinate_mapping.stamped(result, {"tiles": coordinate_mapping.compose(result.size, [(own, (49, 0), shown.size, "popup")])})
    pen = ImageDraw.Draw(result)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 16)
    except OSError:
        font = ImageFont.load_default()
    for i, (_, t, _, b) in enumerate(rows, 1):
        pen.text((4, round((t + b) * scale / 2) - 9), str(i), fill="#16283b", font=font)
    return result


class ExistingHold(Exception):
    """The real button was already down; the observer must not consume someone else's release."""


class Watcher:
    def __init__(self, number, at, connection=None):
        self.d = connection if connection is not None else display.Display(f":{number}")
        self.root, self.at = self.d.screen().root, at
        self.mapped = None

    def state(self):
        p = self.root.query_pointer()
        active = self.root.get_full_property(self.d.intern_atom("_NET_ACTIVE_WINDOW"), X.AnyPropertyType)
        focus = self.d.get_input_focus().focus
        return ((int(active.value[0]) if active is not None and len(active.value) else 0, getattr(focus, "id", focus)),
                bool(p.mask & X.Button1Mask), (p.root_x, p.root_y))

    def start(self):
        self.owner, down, xy = self.state()
        if down:
            raise ExistingHold()
        if not all(self.owner) or xy != self.at or not self.d.has_extension("X-Resource"):
            return False
        # The active client must actually contain the pointer, including through
        # a reparenting window manager's frame. Focus alone is insufficient.
        window = self.root.query_pointer().child
        for _ in range(24):
            if not window:
                return False
            if window.id == self.owner[0]:
                break
            window = window.query_pointer().child
        else:
            return False
        self.root.change_attributes(event_mask=X.SubstructureNotifyMask)
        self.d.sync()
        return True

    def snapshot(self, win):
        if win.get_attributes().map_state != X.IsViewable:
            return None
        g = win.get_geometry()
        if not (16 <= g.width <= 768 and 14 <= g.height <= 1000 and g.width * g.height <= 320_000):
            return None
        pos = self.root.translate_coords(win, 0, 0)
        x, y = pos.x, pos.y
        atx, aty = self.at
        if max(x - atx, atx - x - g.width, y - aty, aty - y - g.height) > 48:
            return None
        # Read only actual composed desktop pixels. An overlapping window is
        # neither the popup's content nor evidence for a future menu selection.
        screen = self.d.screen()
        if x < 0 or y < 0 or x + g.width > screen.width_in_pixels or y + g.height > screen.height_in_pixels:
            return None
        for front in reversed(self.root.query_tree().children):
            if front.id == win.id:
                break
            if front.get_attributes().map_state == X.IsViewable:
                fg = front.get_geometry()
                if x < fg.x + fg.width and fg.x < x + g.width and y < fg.y + fg.height and fg.y < y + g.height:
                    return None
        else:
            return None
        raw = self.root.get_image(x, y, g.width, g.height, X.ZPixmap, 0xffffffff)
        if raw is None or len(raw.data) != 4 * g.width * g.height:
            return None
        image = Image.frombytes("RGB", (g.width, g.height), raw.data, "raw", "BGRX")
        return (x, y, g.width, g.height), image

    def find(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.mapped is None and not self.d.pending_events():
                select.select([self.d.fileno()], [], [], max(0, deadline - time.monotonic()))
            while self.d.pending_events():
                evt = self.d.next_event()
                if evt.type != X.MapNotify or not evt.override:
                    continue
                # X-Resource identifies the actual X client that allocated a resource.
                # A coincident overlay from a manager or a different app is never used.
                clients = self.d.res_query_clients().clients
                owned = any((self.owner[0] & ~c.resource_mask) == c.resource_base
                            and (evt.window.id & ~c.resource_mask) == c.resource_base for c in clients)
                if owned:
                    self.mapped = evt.window
            if self.mapped is None:
                continue
            owner, down, xy = self.state()
            if owner != self.owner or not down or xy != self.at:
                return None
            snap = self.snapshot(self.mapped)
            if snap and (rows := items(snap[1])):
                return {"rect": snap[0], "image": snap[1], "rows": rows, "owner": owner}
            time.sleep(.003)
        return None

    def disappeared(self):
        owner, down, xy = self.state()
        if owner != self.owner or down or xy != self.at:
            return False
        try:
            return self.mapped is not None and self.mapped.get_attributes().map_state != X.IsViewable
        except error.BadWindow:
            return True

    def release_matches(self, frame, index):
        owner, down, xy = self.state()
        if owner != frame["owner"] or not down or self.mapped is None:
            return False
        p = self.root.query_pointer()
        if not p.child or p.child.id != self.mapped.id:
            return False
        snap = self.snapshot(self.mapped)
        if not snap or snap[0] != frame["rect"]:
            return False
        r = frame["rows"][index - 1]
        expected = (snap[0][0] + (r[0] + r[2]) // 2, snap[0][1] + (r[1] + r[3]) // 2)
        if xy != expected:
            return False
        before, after = row_ink(frame["image"]).crop(r), row_ink(snap[1]).crop(r)
        return before.tobytes() == after.tobytes()

    def close(self):
        self.d.close()


def listen(box, at):
    if not isinstance(getattr(box, "display", None), int):
        return None
    watcher = None
    try:
        watcher = Watcher(box.display, at)
        if watcher.start():
            return watcher
    except ExistingHold:
        watcher.close()
        raise
    except (OSError, error.XError, error.DisplayError):
        pass
    if watcher is not None:
        watcher.close()
    return None
