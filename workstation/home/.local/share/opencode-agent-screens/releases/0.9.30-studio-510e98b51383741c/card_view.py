#!/usr/bin/env python3
"""Pictures of one window of the agent screen: its own pixels, whole and current also while another window covers it,
with its dialogs and menus where they lie over it, and nothing of any other window (2026-11-24, the side panel of the
OpenCode terminal shows every page and program as a tab of its own).

Two kinds, never mixed up (2026-11-24, the user: 「给agent要看的准，清晰。」):
  the live view   for a person: encoded (JPEG), as large as asked for at most, only when the window changed
  a still         for a frozen page and everything that reaches an agent: the window's own pixels, one by one, lossless,
                  at the window's own size. A still never comes from an encoded picture and is never scaled.
A still is kept for a while under an id: a place on it (a mark, a click) is a place in exactly that picture, and
card_input.py acts there only when the window still shows the same thing at that place.
"""
import io
import json
import os
import select
import sys
import threading
import time
import zlib

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agent_screens import BAND, open_display  # noqa: E402
from cards import Refused  # noqa: E402

MAX_WAIT = 30.0
SETTLE = 0.004           # a picture is taken this long after the first sign of a change: a program draws in pieces
STILLS = 240             # stills kept, all cards together (as files are: a frozen page is marked on for a long time)...
STILL_AGE = 12 * 3600.0  # ...for how long
STILL_BYTES = 160 << 20  # ...and how much of them, what is on them included
UNPACKED = 3             # the latest of them also as they are...
UNPACKED_BYTES = 96 << 20        # ...as far as that is no more than this
DRAWN_WAIT = 1.0        # a viewer's picture waits this long for its host to draw it at its new size (drawn_whole)
LARGEST = 1 << 25        # pixels of a window that a picture is taken of (7680x4320 is less)


def union(a, b):
    if a is None:
        return b
    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
    return x0, y0, max(a[0] + a[2], b[0] + b[2]) - x0, max(a[1] + a[3], b[1] + b[3]) - y0


def clip(rect, size):
    x0, y0 = max(0, rect[0]), max(0, rect[1])
    x1, y1 = min(size[0], rect[0] + rect[2]), min(size[1], rect[1] + rect[3])
    return (x0, y0, x1 - x0, y1 - y0) if x1 > x0 and y1 > y0 else None


def over(base, image, at):
    """A window's picture over another's: one with an alpha channel (a menu with a shadow) lets the other through."""
    from PIL import Image, ImageChops
    if image.mode != "RGBA":
        base.paste(image, at)
        return
    alpha = image.getchannel("A")
    if not alpha.getextrema()[1]:                        # it draws no alpha at all: it is opaque
        base.paste(image.convert("RGB"), at)
        return
    box = clip((*at, *image.size), base.size)
    if box is None:
        return
    part = (box[0] - at[0], box[1] - at[1], box[0] - at[0] + box[2], box[1] - at[1] + box[3])
    top, alpha = image.crop(part).convert("RGB"), ImageChops.invert(alpha.crop(part))
    under = base.crop((box[0], box[1], box[0] + box[2], box[1] + box[3]))
    base.paste(ImageChops.add(top, ImageChops.multiply(under, Image.merge("RGB", (alpha, alpha, alpha)))), box[:2])


class Watch:
    """One window (a card's, a dialog's, a menu's) with what of it is known and what changed since."""

    def __init__(self, view, wid, depth=24, alpha=False):
        from Xlib.ext import damage
        self.view, self.wid, self.alpha = view, wid, alpha and depth == 32
        self.window = view.d.create_resource_object("window", wid)
        self.damage = self.window.damage_create(damage.DamageReportBoundingBox)
        self.image, self.dirty = None, None

    def close(self):
        try:
            self.view.d.damage_destroy(self.damage)
        except Exception:  # noqa: BLE001 - it went with its window
            pass

    def picture(self):
        """Its pixels now. Only what changed is read again."""
        from PIL import Image
        from Xlib import X
        from Xlib.error import XError
        for attempt in range(4):
            try:
                # From here on a change is reported again, so nothing drawn while this is read is missed
                dirty, self.dirty = self.dirty, None
                self.view.d.damage_subtract(self.damage)
                at = self.window.get_attributes()
                if at.map_state != X.IsViewable:
                    return self.image            # hidden for a moment: what it last showed
                g = self.window.get_geometry()
                size = (g.width, g.height)
                if g.width * g.height > LARGEST:
                    self.image = None
                    raise Refused("TOO_LARGE", "这个窗口太大，画不出来", size=list(size))
                fresh = self.image is None or self.image.size != size
                rect = (0, 0, *size) if fresh else clip(dirty, size) if dirty else None
                if rect:
                    mode, order = ("RGBA", "BGRA") if self.alpha else ("RGB", "BGRX")
                    rows = max(1, BAND // rect[2])           # (in pieces: all of it at once is there three times)
                    image = None if fresh and rows >= size[1] else Image.new(mode, size) if fresh else self.image
                    for top in range(rect[1], rect[1] + rect[3], rows):
                        high = min(rows, rect[1] + rect[3] - top)
                        raw = self.window.get_image(rect[0], top, rect[2], high, X.ZPixmap, 0xFFFFFFFF).data
                        if len(raw) != rect[2] * high * 4:
                            raise ValueError("short")
                        part = Image.frombytes(mode, (rect[2], high), raw, "raw", order)
                        if image is None:
                            image = part
                        else:
                            image.paste(part, (rect[0], top))
                    self.image = image
                return self.image
            except (XError, ValueError, AttributeError):
                self.dirty = (0, 0, 1 << 15, 1 << 15)      # resized or closed while it was read
                self.image = None
                time.sleep(0.02 * (attempt + 1))
        return None


class View:
    """One client's eye on cards: its own X connection (python-xlib's are not shared between threads)."""

    def __init__(self, deck, display_name, auth):
        self.deck = deck
        self.d, _ = open_display(display_name, auth)
        self.d.set_error_handler(lambda *_: None)
        self.d.damage_query_version()
        self.bell = threading.Lock()         # the deck may be about to ring when this is closed: its pipe's number is
        self.r, self.w = os.pipe()           # another file's by then
        for fd in (self.r, self.w):
            os.set_blocking(fd, False)
        self.card_id, self.stop, self.main, self.extras = None, None, None, {}
        self.stamp, self.shape = int(time.time() * 1000), None
        self.d.sync()

    def close(self):
        self.follow(None)
        try:
            self.d.close()
        except Exception:  # noqa: BLE001
            pass
        with self.bell:
            for fd in (self.r, self.w):
                os.close(fd)
            self.r = self.w = None

    def wake(self):
        with self.bell:
            if self.w is not None:
                try:
                    os.write(self.w, b"x")
                except OSError:
                    pass

    def follow(self, card):
        """Look at this card from now on (one at a time; another one is another connection's)."""
        if card is not None and self.card_id == card.id and self.main is not None and self.main.wid == card.wid:
            return
        if self.stop:
            self.stop()
        for watch in [self.main, *self.extras.values()]:
            if watch is not None:
                watch.close()
        self.card_id, self.stop, self.main, self.extras, self.shape = None, None, None, {}, None
        if card is None:
            return
        self.card_id = card.id
        self.stop = self.deck.watch(card.id, self.wake)
        self.main = Watch(self, card.wid)
        self.stamp += 1

    def shape_of(self, card):
        """What else than its own drawing changes a card's picture: its size, and what lies over it."""
        return card.box[2:], tuple((e.wid, e.box[0] - card.box[0], e.box[1] - card.box[1], e.box[2], e.box[3])
                                   for e in card.extras)

    def drain(self):
        """Take in the X server's news; whether the picture may differ from the last one sent."""
        news = False
        watches = {self.main.wid: self.main, **{w.wid: w for w in self.extras.values()}} if self.main else {}
        while self.d.pending_events():
            event = self.d.next_event()
            if event.type == self.d.extension_event.DamageNotify:
                watch = watches.get(event.drawable.id)
                if watch is not None:
                    a = event.area
                    watch.dirty = union(watch.dirty, (a.x, a.y, a.width, a.height))
                    news = True
        return news

    def changed(self, wait, conn=None):
        """Wait for the card to change; False when it did not. Ends early when the client went away or asks again."""
        deadline = time.monotonic() + max(0.0, min(MAX_WAIT, wait))
        while True:
            news = self.drain()
            card = self.deck.find(self.card_id)                    # gone: Refused, in words
            if card.wid != self.main.wid or self.shape_of(card) != self.shape:
                return True
            if news:
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            ready, _, _ = select.select([self.d.fileno(), self.r, *([conn] if conn else [])], [], [], min(left, 1.0))
            if conn is not None and conn in ready and conn.interrupted():
                return False
            if self.r in ready:
                try:
                    while os.read(self.r, 4096):
                        pass
                except OSError:
                    pass

    def compose(self, card, with_extras=True):
        """The card's picture now: its window, with its dialogs and menus over it, cut to the window."""
        if self.main is None or self.main.wid != card.wid:
            self.follow(card)
        wanted = {e.wid: e for e in card.extras} if with_extras else {}
        for wid in [w for w in self.extras if w not in wanted]:
            self.extras.pop(wid).close()
        for wid, extra in wanted.items():
            if wid not in self.extras:
                try:
                    self.extras[wid] = Watch(self, wid, extra.depth, alpha=extra.what == "menu")
                except Exception:  # noqa: BLE001 - it closed
                    continue
        base = self.main.picture()
        if base is None:
            raise Refused("CARD_GONE", "这个窗口已经关掉了", card=card.id)
        if not wanted:
            return base
        order = {w.id: n for n, w in enumerate(self.d.screen().root.query_tree().children)}
        out = base.copy()
        for wid in sorted(wanted, key=lambda w: order.get(w, -1)):
            extra, watch = wanted[wid], self.extras.get(wid)
            try:
                image = watch.picture() if watch is not None else None
            except Refused:                     # larger than any picture: without it
                image = None
            if image is not None:
                over(out, image, (extra.box[0] - card.box[0], extra.box[1] - card.box[1]))
        return out

    def frame(self, card_id, since, wait, limit, quality, conn=None):
        """A live picture, once the card changed since the one the client has: (record, picture bytes)."""
        from PIL import Image
        from screen_feed import fitted
        card = self.deck.find(card_id)
        self.follow(card)
        if since == self.stamp and not self.changed(wait, conn):
            return {"ok": True, "changed": False, "stamp": self.stamp}, b""
        if since is not None:
            time.sleep(SETTLE)
        self.drain()
        card = self.deck.find(card_id)
        # Our own viewer window is given only once its host drew it at the size it has now (host.json "drawn"): between a
        # resize and its host's next drawing it holds the old picture in a corner (reviewer of PR 88). Not yet: no picture
        # this time (the client asks again), never a half-drawn one.
        if not self.drawn_whole(card):
            return {"ok": True, "changed": False, "stamp": self.stamp}, b""
        image = self.compose(card)
        self.shape = self.shape_of(card)
        self.stamp += 1
        size = image.size
        target = fitted(size, limit)
        if target != size:
            image = image.resize(target, Image.BILINEAR, reducing_gap=2.0)
        out = io.BytesIO()
        quality = max(30, min(95, int(quality)))
        image.save(out, "JPEG", quality=quality, subsampling=0 if quality >= 75 else 2)
        data = out.getvalue()
        return {"ok": True, "changed": True, "stamp": self.stamp, "width": target[0], "height": target[1],
                "size": list(size), "scale": round(target[0] / size[0], 6), "box": list(card.box),
                "on_stage": card.on_stage, "bytes": len(data)}, data

    def drawn_whole(self, card, wait=DRAWN_WAIT):
        """Whether a viewer card's host drew it at its current size (waiting up to `wait` for it): always for any other card,
        and for a host that does not say (before 0.9.17)."""
        import cards
        if not getattr(card, "viewer", False):
            return True
        deadline = time.monotonic() + wait
        while True:
            drawn = cards.drawn_at(card)
            if drawn is None or tuple(drawn) == tuple(card.size):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.03)
            try:
                card = self.deck.fresh(card.id, 0.05) or card
            except Exception:  # noqa: BLE001 - gone meanwhile: the caller finds out
                return False

    def raw(self, card_id):
        """The card's own pixels, whole, read anew: (card, image)."""
        card = self.deck.find(card_id)
        self.follow(card)
        self.drain()
        self.main.image = None                  # not what is remembered of it: all of it, now
        for watch in self.extras.values():
            watch.image = None
        return card, self.compose(card).copy()


class Still:
    """A still: its pixels and, once asked for, what is on it (card_about.py). Both packed, unless it is one of the latest."""
    __slots__ = ("id", "card", "wid", "size", "at", "box", "png", "pixels", "told", "packed")

    def __init__(self, ident, card, image, at, png=None):
        self.id, self.card, self.wid, self.at, self.box = ident, card.id, card.wid, at, card.box
        self.size, self.png, self.pixels, self.told, self.packed = image.size, png, image, None, None

    @property
    def image(self):
        from PIL import Image
        pixels = self.pixels
        return pixels if pixels is not None else Image.open(io.BytesIO(self.png)).convert("RGB")

    @property
    def page(self):
        """What is on it, element by element, as it was then; None while nobody asked."""
        told = self.told
        return told if told is not None or self.packed is None else json.loads(zlib.decompress(self.packed))

    @page.setter
    def page(self, page):
        self.told = page
        self.packed = None if page is None else zlib.compress(json.dumps(page).encode(), 1)
        if self.pixels is None:             # one of the older ones already
            self.told = None

    @property
    def bytes(self):
        return len(self.png or b"") + len(self.packed or b"")

    def pack(self):
        if self.pixels is not None:
            self.png = self.png or lossless(self.pixels)
            self.pixels = None
        if self.packed is not None:
            self.told = None


class Stills:
    """The stills handed out lately, by id; the latest as they are, the others packed (lossless)."""

    def __init__(self):
        self.lock, self.kept = threading.Lock(), {}

    def keep(self, card, image, png=None, page=None):
        still = Still(f"still-{os.urandom(5).hex()}", card, image, time.time(), png)
        still.page = page
        with self.lock:
            self.trim([s for s in self.kept.values() if still.at - s.at <= STILL_AGE] + [still])        # oldest first
        return still

    def describe(self, still, page):
        """What is on one, asked for later."""
        with self.lock:
            still.page = page
            self.trim(list(self.kept.values()))

    def trim(self, rows):
        room = UNPACKED_BYTES
        for n, still in enumerate(reversed(rows)):
            room -= still.size[0] * still.size[1] * 3
            if n >= UNPACKED or room < 0 and n:
                still.pack()
        rows, size = rows[-STILLS:], sum(s.bytes for s in rows[-STILLS:])
        while size > STILL_BYTES and len(rows) > 1:
            size -= rows.pop(0).bytes
        self.kept = {s.id: s for s in rows}

    def find(self, ident, card_id=None):
        with self.lock:
            still = self.kept.get(ident) if isinstance(ident, str) else None
        if still is None:
            raise Refused("NO_STILL", "这张定格的画面已经不在了，请重新定格", still=ident)
        if card_id is not None and still.card != card_id:
            raise Refused("NO_STILL", "这张定格的画面是另一个窗口的", still=ident, card=still.card)
        return still


def alike(a, b, share=0.03):
    """Whether two pictures of a window are the same but for a small spot (a caret, a clock)."""
    from PIL import ImageChops
    if a.size != b.size:
        return False
    box = ImageChops.difference(a, b).getbbox()
    return box is None or (box[2] - box[0]) * (box[3] - box[1]) <= share * a.width * a.height


def lossless(image, form="png"):
    """An image's pixels, every one as it is: PNG, or raw RGB rows."""
    if form == "raw":
        return image.tobytes()
    out = io.BytesIO()
    image.save(out, "PNG", compress_level=1)
    return out.getvalue()


def patch(image, x, y, half=28):
    """The square of an image around a point (cut off at its edges)."""
    box = clip((int(x) - half, int(y) - half, 2 * half, 2 * half), image.size)
    return image.crop((box[0], box[1], box[0] + box[2], box[1] + box[3])) if box else None


def edges(image, level=28):
    """Where an image has lines: the strokes of its letters, the rims of its parts. A light behind a button that came on
    changes none of them."""
    from PIL import ImageFilter
    lines = image.convert("L").filter(ImageFilter.FIND_EDGES).point(lambda v: 255 if v > level else 0)
    return lines.crop((1, 1, max(2, image.width - 1), max(2, image.height - 1)))         # its rim is not filtered


def differs(a, b, share=0.12, few=30, colour=22):
    """Whether two squares show something else: lines of one that the other has not (another word, another row, another
    page), or, where there are hardly any lines, another colour. Nobody's caret, lit button or focus ring is something
    else. (Measured 2026-11-24 on a labelled button: hover 0.2 % of its lines, half a pixel off 2 %, a caret 6 %, another
    label 25 to 33 %, gone 58 %. Two labels that differ in one digit, 5 %, are told apart only by their elements.)"""
    from PIL import ImageChops, ImageStat
    if a is None or b is None or a.size != b.size:
        return True
    ea, eb = edges(a), edges(b)
    na, nb = ea.histogram()[255], eb.histogram()[255]
    if max(na, nb) < few:
        return max(abs(x - y) for x, y in zip(ImageStat.Stat(a).mean, ImageStat.Stat(b).mean)) > colour
    lost, new = ImageChops.subtract(ea, eb).histogram()[255], ImageChops.subtract(eb, ea).histogram()[255]
    return lost > max(few, share * na) or new > max(few, share * nb)


def kept(a, b, share=0.12, few=30, colour=22):
    """Whether what one square shows is still there in another, under what came over it since: its lines are (as differs
    tells them), or, where it has hardly any, its colour. New lines do not count: at the end of a drag the pointer's load,
    a stroke or the rim of a lit target lie over the place, and none of them takes the place's own lines away."""
    from PIL import ImageChops, ImageStat
    if a is None or b is None or a.size != b.size:
        return False
    ea, eb = edges(a), edges(b)
    na = ea.histogram()[255]
    if na < few:
        return max(abs(x - y) for x, y in zip(ImageStat.Stat(a).mean, ImageStat.Stat(b).mean)) <= colour
    return ImageChops.subtract(ea, eb).histogram()[255] <= max(few, share * na)


def encode_patches(specs):
    """Serialize [(box, image, mode)] for host commit-point verification."""
    import base64
    out = []
    for box, img, mode in specs:
        if img is None:
            continue
        x0, y0, w, h = [int(v) for v in box]
        out.append({"box": [x0, y0, w, h], "mode": mode, "rgb_b64": base64.b64encode(img.convert("RGB").tobytes()).decode("ascii")})
    return out


def verify_patches(canvas, exp):
    """Verify the current operation’s patches against a live canvas (RGB PIL image in card coordinates)."""
    import base64
    from PIL import Image
    patches = (exp or {}).get("patches") or []
    if not patches:
        return True
    if canvas is None:
        return False
    for p in patches:
        box = p.get("box")
        rgb_b64 = p.get("rgb_b64")
        mode = p.get("mode", "same")
        if not (isinstance(box, list) and len(box) == 4 and isinstance(rgb_b64, str)):
            return False
        x0, y0, w, h = [int(v) for v in box]
        if w <= 0 or h <= 0 or x0 < 0 or y0 < 0 or x0 + w > canvas.width or y0 + h > canvas.height:
            return False
        try:
            expected = Image.frombytes("RGB", (w, h), base64.b64decode(rgb_b64))
        except Exception:  # noqa: BLE001
            return False
        actual = canvas.crop((x0, y0, x0 + w, y0 + h))
        if mode == "kept":
            if not kept(expected, actual):
                return False
        elif differs(expected, actual):
            return False
    return True
