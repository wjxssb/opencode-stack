"""One decision for every pointer input aimed by sight (2026-12-06, round 3). Canonical copy: opencode-qa; desktop and
visual-sandbox carry byte-identical copies (their tests compare the bytes), so a click, a hover, a drag end and a wheel
aimed by a cell, by [x, y] or by "the whole cell" are judged by the same rule in every tool, whatever form the call took.

What a visual aim stands on:
  - the picture it was read from, and how much that picture was reduced on its way to the model: `f` = screen pixels
    per pixel the model received (the tool's own reduction times the host's, from the model's image limits);
  - the size of what is aimed at, measured on the screen's own pixels around the target (text height, else the size of
    the mark under or next to the point), not one constant for every target;
  - for a reduced picture, a canary pass (vision_gate / acuity: random digits on a test copy, read by the model) for
    exactly these viewing conditions, no older than PASS_TTL.

The rule: a point read off a picture is about half the finest detail the model resolves there off (a model pixel at
full size). Acting needs that detail to be no larger than what is aimed at, so the error stays inside half the target:
  full size or enlarged (f <= FULL)        -> legible, nothing to prove;
  reduced, fresh pass with acuity <= need  -> legible;
  reduced, pass with acuity > need         -> VIEW_NOT_CLEAR_ENOUGH (zoom by the factor given);
  reduced, no fresh pass                   -> VISION_CHECK_NEEDED (check, or zoom: an enlarged view needs no check).
Exact, non-visual aims (an accessibility element, a DOM ref, an object API) never come here.
Nothing in this file sends input; the caller refuses before any input when `judge` says no.
"""
from __future__ import annotations

import time

FULL = 1.05            # a picture reduced by at most this is read pixel for pixel
DEFAULT_NEED = 12.0    # screen px: ordinary UI text, when nothing can be measured around the target
SMALLEST = 3.0         # no target is treated as finer than this (a 1-2 px line is aimed at by its surroundings)
PASS_TTL = 600         # seconds a pass holds, for the same viewing conditions only
TEXT_BOX = (180, 45)   # half width, half height of the crop that text around a target is measured in
MARK_REACH = 24        # screen px: a mark this close to the point is what the point is aimed at


def _ink(img, box):
    """Binary ink mask of a grey crop (Otsu; the minority side is the ink) as (mask, w, h), or None when flat."""
    crop = img.crop(box)
    w, h = crop.size
    if w < 8 or h < 8:
        return None
    px = list(crop.getdata())
    hist = [0] * 256
    for v in px:
        hist[v] += 1
    total, sumall = len(px), sum(i * c for i, c in enumerate(hist))
    best, thr, wb, sb = -1.0, None, 0, 0
    for t in range(256):
        wb += hist[t]
        if wb == 0 or wb == total:
            continue
        sb += t * hist[t]
        mb, mf = sb / wb, (sumall - sb) / (total - wb)
        between = wb * (total - wb) * (mb - mf) ** 2
        if between > best:
            best, thr = between, t
    if thr is None:
        return None
    dark = sum(1 for v in px if v <= thr)
    ink = [(v <= thr) == (dark < total / 2) for v in px]
    return ink, w, h


def _components(ink, w, h, most=4000):
    """Connected ink components: [(x0, y0, x1, y1, n)] in crop pixels."""
    seen = bytearray(w * h)
    out = []
    for start in range(w * h):
        if not ink[start] or seen[start]:
            continue
        stack, seen[start] = [start], 1
        y0 = y1 = start // w
        x0 = x1 = start % w
        n = 0
        while stack:
            i = stack.pop()
            n += 1
            y, x = divmod(i, w)
            y0, y1, x0, x1 = min(y0, y), max(y1, y), min(x0, x), max(x1, x)
            for j in (i - 1 if x else -1, i + 1 if x < w - 1 else -1, i - w, i + w):
                if 0 <= j < w * h and ink[j] and not seen[j]:
                    seen[j] = 1
                    stack.append(j)
            if n > most:
                break
        out.append((x0, y0, x1, y1, n))
    return out


def text_height(gray, x, y):
    """Cap/ascender height (screen px) of the text drawn around (x, y) of a grey picture, or None (no text there)."""
    hx, hy = TEXT_BOX
    got = _ink(gray, (max(0, int(x) - hx), max(0, int(y) - hy), min(gray.width, int(x) + hx), min(gray.height, int(y) + hy)))
    if not got:
        return None
    heights = []
    for x0, y0, x1, y1, n in _components(*got):
        ch, cw = y1 - y0 + 1, x1 - x0 + 1
        if 4 <= ch <= 48 and cw <= 2 * ch and n >= 6:
            heights.append(ch)
    if len(heights) < 3:
        return None
    heights.sort()
    return heights[int(len(heights) * 0.8)]


def mark_size(gray, x, y):
    """The smaller side (screen px) of the mark under the point or nearest to it within MARK_REACH (an icon, a small
    box, a handle), or None when nothing is drawn that close."""
    r = MARK_REACH
    box = (max(0, int(x) - r), max(0, int(y) - r), min(gray.width, int(x) + r + 1), min(gray.height, int(y) + r + 1))
    got = _ink(gray, box)
    if not got:
        return None
    lx, ly = int(x) - box[0], int(y) - box[1]
    best = None
    for x0, y0, x1, y1, n in _components(*got):
        if n < 4:
            continue
        dx = 0 if x0 <= lx <= x1 else min(abs(lx - x0), abs(lx - x1))
        dy = 0 if y0 <= ly <= y1 else min(abs(ly - y0), abs(ly - y1))
        d = (dx * dx + dy * dy) ** 0.5
        if d <= r and (best is None or d < best[0]):
            best = (d, min(x1 - x0 + 1, y1 - y0 + 1))
    return best[1] if best else None


def target_detail(picture, x, y):
    """What must be resolved to act at (x, y) of `picture` (a PIL image at screen scale, (x, y) in its pixels):
    {"need_px", "text_px", "mark_px", "basis"}. The height of the text there, else the size of the mark at the point;
    DEFAULT_NEED when neither can be measured (a flat area, a photograph)."""
    gray = picture.convert("L")
    text = text_height(gray, x, y)
    mark = mark_size(gray, x, y)
    # a label is aimed at as a whole: its glyphs' strokes are no target of their own; a mark counts where no text is
    found = text or mark
    need = max(SMALLEST, float(found)) if found else DEFAULT_NEED
    if text:
        basis = f"the text around the target is {text} screen px tall"
    elif mark:
        basis = f"the mark at the target is {mark} screen px across"
    else:
        basis = f"nothing measurable at the target: {DEFAULT_NEED:g} screen px (ordinary UI text) is assumed"
    return {"need_px": need, "text_px": text, "mark_px": mark, "basis": basis}


def host_fit(size, vision):
    """Scale (<= 1) the host applies to a picture of `size` for a model with these image limits."""
    if not vision:
        return 1.0
    w, h = size
    s = 1.0
    side, pixels = vision.get("maxSide"), vision.get("maxPixels")
    if isinstance(side, (int, float)) and side > 0:          # a zero or negative limit is no limit (never "enlarged")
        s = min(s, side / max(w, h))
    if isinstance(pixels, (int, float)) and pixels > 0:
        s = min(s, (pixels / (w * h)) ** 0.5)
    return s


class Passes:
    """Canary passes of one tool process, by viewing conditions. Memory only: a restart forgets them (check again)."""

    def __init__(self):
        self.by = {}

    def record(self, cond, acuity, where=""):
        self.by[cond] = {"at": time.time(), "acuity": acuity, "where": where}

    def fresh(self, cond, now=None):
        now = time.time() if now is None else now
        for k in [k for k, v in self.by.items() if now - v["at"] > PASS_TTL]:
            self.by.pop(k, None)
        return self.by.get(cond)


def judge(f, need, passed):
    """Whether a visual aim may be acted on. f: screen px per model px of the picture it was read from; need: screen
    px to resolve (target_detail); passed: the fresh pass for these conditions or None. Returns
    {"ok": True, "how": words} or {"ok": False, "code", "why", "zoom"}."""
    if f <= FULL:
        return {"ok": True, "how": f"read at full size or larger ({f:.2f} screen px per picture px)"}
    if passed:
        a = passed["acuity"]
        if a is not None and a <= need:
            return {"ok": True, "how": f"checked: at this scale you read {a:g} screen-px detail, the target needs {need:g}"}
        zoom = max(1.2, (a or f * 16 * 1.5) / need)
        return {"ok": False, "code": "VIEW_NOT_CLEAR_ENOUGH", "zoom": round(zoom, 2),
                "why": (f"at this view ({f:.2f} screen px per picture px) you read only details of {a} screen px"
                        if a is not None else f"at this view ({f:.2f} screen px per picture px) you could not read the check")
                       + f"; the target needs {need:g}"}
    return {"ok": False, "code": "VISION_CHECK_NEEDED", "zoom": round(max(1.2, f), 2),
            "why": f"this picture reached you reduced ({f:.2f} screen px per picture px) and no fresh check shows you can read {need:g}-px detail at this scale"}
