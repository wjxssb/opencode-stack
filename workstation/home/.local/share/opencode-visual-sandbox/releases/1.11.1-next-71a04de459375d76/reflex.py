"""The fast layer: a bounded local controller on the private display, for what a model cannot do frame by frame
(follow a moving target, click targets the moment they show, drag something to a place or onto a moving target,
draw a path at speed). The model sets the targets, the limits and when to stop; this loop sees and acts within them,
on the CPU, tens of times a second. It never waits for a model.

Targets are what the model points at, not a fixed test: a colour, or "the thing at [x, y]" (its colour and size are
learnt from the screen under that point). Several targets are taken in order or nearest first. A target is followed
with a constant-velocity prediction: hidden for a moment (occluded), it is looked for where it should be and taken
again when it shows (a thing of its colour but a very different size is not it); gone longer than lost_ms, the loop
stops safely ("target_lost") instead of acting on a guess.

It acts only:
- on the sandbox's own private display, through the native pointer the gestures use (pointer_gesture.PrivatePointer:
  attributable presses, a release that never releases somebody else's press);
- while the person's Live grant holds (checked every CHECK_S; a revoke ends the loop and releases what is held), the
  sandbox is the agent's (a take-over ends it), and the limits hold: seconds, region, input kinds, clicks; it pauses
  for the model to verify after pause_after actions, and stops when the picture cannot be read.

It reports what it did as measurements (loop rate, per-look time, reaction from first sight to first input, lag
between the target and the pointer, how often the target was hidden and taken again, the path drawn) and why it
stopped. PIL only (no numpy): the sandbox's own dependencies.
"""
from __future__ import annotations

import math
import re
import threading
import time

MAX_SECONDS = 30.0
DRAW_STEP_PX = 4.0
DRAW_WINDOW_PX = 14.5  # five merged moves plus up to sqrt(2) of endpoint rounding stay under 16 px
MAX_HZ = 120.0           # looks a second at most: faster than the screen changes only takes the display from the recording
TRACK = 96               # px: once seen, a target is looked for in a window this far around where it should be
CHECK_S = 0.05            # how often the grant is asked about while running
SIZE_FACTOR = 4.0        # a find this many times larger or smaller than the target's learnt area is something else
_RUN = re.compile(b"\xff+")
MODES = ("follow", "click", "drag", "draw")


def parse_color(value):
    v = str(value).strip().lstrip("#")
    if len(v) != 6:
        raise ValueError("color is #rrggbb")
    return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4))


class Target:
    """What to look for: a colour (with tolerance) and, once known, its size; where it was and how it moves."""

    def __init__(self, color, tol, area=None, label=None):
        self.color, self.tol, self.area, self.label = tuple(color), int(tol), area, label
        self.initial_area = area
        self.seed = None                  # exact foreground pixel picked by the caller, until acquired
        self.query = (self.color, self.tol, area)  # stable as the measured size adapts
        self.pos = None
        self.box = None
        self.initial_box = None
        self.acquired = False
        self.peers = []                   # distinct same-colour peers seen alongside this target
        self.v = (0.0, 0.0)
        self.t = None
        self.hidden_since = None
        self.reacquired = 0
        self.hidden = 0
        self.done = False

    def predict(self, now):
        if self.pos is None or self.t is None:
            return None
        dt = min(0.5, now - self.t)
        return (self.pos[0] + self.v[0] * dt, self.pos[1] + self.v[1] * dt)

    def seen(self, x, y, area, now, box=None):
        if self.pos is not None and self.t is not None and now > self.t:
            dt = now - self.t
            vx, vy = (x - self.pos[0]) / dt, (y - self.pos[1]) / dt
            self.v = (0.6 * vx + 0.4 * self.v[0], 0.6 * vy + 0.4 * self.v[1])
        self.pos, self.t = (x, y), now
        if box is not None:
            if self.initial_box is None:
                self.initial_box = box
            self.box = box
        if self.initial_area is None:
            self.initial_area = area
        self.area = area if self.area is None else 0.9 * self.area + 0.1 * area

    def fits(self, area):
        # Adapt to scale, but never learn our way from a small target to a
        # background panel through a sequence of progressively bigger crops.
        if self.initial_area is None:
            return area >= 9  # same minimum evidence as sampling a point
        return all(a is None or a / SIZE_FACTOR <= area <= a * SIZE_FACTOR
                   for a in (self.initial_area, self.area))

    def view(self):
        return {"color": "#%02x%02x%02x" % self.color, "tolerance": self.tol, "area": round(self.area) if self.area else None,
                "label": self.label, "hidden": self.hidden, "reacquired": self.reacquired, "done": self.done}


def _components(mask, *, aim=False, seed=None, strict=False):
    """4-connected foreground runs, measured at native resolution.

    Join overlapping runs on adjacent rows. The work in Python scales with
    edges, not painted area (a large solid panel is one run per row).
    """
    bounds = mask.getbbox()
    if not bounds:
        return []
    x0, y0, right, bottom = bounds
    w = right - x0
    pixels = mask.crop(bounds).tobytes()
    parents, runs, previous = [], [], []

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    for y in range(y0, bottom):
        start = (y - y0) * w
        current = []
        first = 0
        for span in _RUN.finditer(pixels, start, start + w):
            a, b = span.start() - start + x0, span.end() - start + x0
            i = len(runs)
            if i >= 16384:  # bound memory and latency on noisy screens, never act on a partial scan
                if strict:
                    raise ValueError("too many foreground runs for a reliable observation")
                return []
            parents.append(i)
            runs.append((a, b, y))
            current.append(i)
            while first < len(previous) and runs[previous[first]][1] <= a:
                first += 1
            j = first
            while j < len(previous) and runs[previous[j]][0] < b:
                parents[root(previous[j])] = i
                j += 1
        previous = current

    # The selected pixel, not the centre of its bounding rectangle, names
    # the component. A separate same-colour button may sit inside a ring.
    selected = None
    if seed is not None:
        sx, sy = seed
        selected = next((root(i) for i, (a, b, y) in enumerate(runs) if y == sy and a <= sx < b), None)
        if selected is None:
            return []
    boxes = {}
    for i, (a, b, y) in enumerate(runs):
        label = root(i)
        if selected is not None and label != selected:
            continue
        left, top, right, _, area = boxes.get(label, (a, y, b, y, 0))
        boxes[label] = (min(left, a), top, max(right, b), y + 1, area + b - a)
    if not aim:
        return boxes.values()
    # A bounding-box centre can lie in a hole, or even in another object.
    # Find a foreground pixel of this exact label nearest its centre.
    points = {}
    for i, (a, b, y) in enumerate(runs):
        label = root(i)
        if label not in boxes:
            continue
        left, top, right, bottom, _ = boxes[label]
        cx, cy = (left + right) // 2, (top + bottom) // 2
        x = min(max(cx, a), b - 1)
        point = ((x - cx) ** 2 + (y - cy) ** 2, x, y)
        if label not in points or point < points[label]:
            points[label] = point
    return [box + points[label][1:] for label, box in boxes.items()]


class Eye:
    """Reads one region of the private display (XGetImage, BGRX) and finds a target colour in it."""

    def __init__(self, xdisplay, root, region):
        self.d, self.root = xdisplay, root
        self.x, self.y, self.w, self.h = (int(v) for v in region)

    def grab(self, win=None):
        """The region's pixels, or only `win` (x, y, w, h inside it): a small window is read far faster, and leaves
        the display free for the recording and the preview."""
        from Xlib import X
        x, y, w, h = win or (self.x, self.y, self.w, self.h)
        img = self.root.get_image(x, y, w, h, X.ZPixmap, 0xFFFFFFFF)
        return img.data, (x, y, w, h)

    def look(self, color, tol, win=None):
        data, at = self.grab(win)
        return self.find(data, color, tol, at)

    @staticmethod
    def mask(data, color, tol, w, h, k=1):
        from PIL import Image, ImageChops
        img = Image.frombytes("RGB", (w, h), bytes(data), "raw", "BGRX")
        if k > 1:
            img = img.reduce(k)
        bands = []
        for band, c in zip(img.split(), color):
            lo, hi = max(0, c - tol), min(255, c + tol)
            bands.append(band.point(lambda v, lo=lo, hi=hi: 255 if lo <= v <= hi else 0))
        return ImageChops.multiply(ImageChops.multiply(bands[0], bands[1]), bands[2])

    def find(self, data, color, tol, at=None):
        """Largest visible part, including a crop edge (used to wait for a clicked target to leave)."""
        grabbed = data, at or (self.x, self.y, self.w, self.h)
        parts = self.parts(color, tol, grabbed=grabbed, most=1)
        return parts[0] if parts else None

    def parts(self, color, tol, win=None, most=8, grabbed=None, *, complete=False, aim=False, seed=None,
              clipped=None, clipped_boxes=None):
        """Separate things of one colour, largest first: (cx, cy, count, box)."""
        data, (ox, oy, w, h) = grabbed or self.grab(win)
        mask = self.mask(data, color, tol, w, h)
        out = []
        local = (seed[0] - ox, seed[1] - oy) if seed is not None else None
        for x0, y0, x1, y1, n, *point in _components(mask, aim=aim, seed=local, strict=complete):
            # Either a local search edge or the grant itself can cut a large
            # panel down to target size. Never read beyond the grant to check.
            if complete and (x0 == 0 or y0 == 0 or x1 == w or y1 == h):
                if clipped is not None:
                    clipped.append(n)
                if clipped_boxes is not None:
                    clipped_boxes.append((ox + x0, oy + y0, x1 - x0, y1 - y0, n))
                continue
            x, y = point or ((x0 + x1) / 2, (y0 + y1) / 2)
            out.append((ox + x, oy + y, n, (ox + x0, oy + y0, x1 - x0, y1 - y0)))
        return sorted(out, key=lambda p: -p[2])[:most]

    def around(self, x, y, margin):
        """A window of +-margin around (x, y), inside the region."""
        x0, y0 = max(self.x, int(x - margin)), max(self.y, int(y - margin))
        x1, y1 = min(self.x + self.w, int(x + margin)), min(self.y + self.h, int(y + margin))
        return (x0, y0, max(8, x1 - x0), max(8, y1 - y0)) if x1 - x0 >= 8 and y1 - y0 >= 8 else None

    def sample(self, x, y, reach=120, thresh=28):
        """The thing under (x, y): its colour (mean of what a flood fill from the point reaches), a tolerance from its
        spread, its pixel count and box; None when the point is on the background (the fill runs everywhere)."""
        from PIL import Image, ImageChops, ImageDraw, ImageStat
        win = self.around(x, y, reach) or (self.x, self.y, self.w, self.h)
        data, (ox, oy, w, h) = self.grab(win)
        img = Image.frombytes("RGB", (w, h), bytes(data), "raw", "BGRX")
        filled = img.copy()
        px = (int(x) - ox, int(y) - oy)
        if not (0 <= px[0] < w and 0 <= px[1] < h):
            return None
        here = img.getpixel(px)
        # The inverse of middle grey can be within the fill tolerance.
        marker = (0, 0, 0) if sum(here) >= 383 else (255, 255, 255)
        ImageDraw.floodfill(filled, px, marker, thresh=thresh)
        diff = ImageChops.difference(img, filled).convert("L").point(lambda v: 255 if v else 0)
        box = diff.getbbox()
        count = diff.histogram()[255]
        if not box or count < 9:
            return None
        if ((box[0] == 0 and ox == self.x) or (box[1] == 0 and oy == self.y)
                or (box[2] == w and ox + w == self.x + self.w)
                or (box[3] == h and oy + h == self.y + self.h)):
            return None
        if box[0] == 0 or box[1] == 0 or box[2] == w or box[3] == h:
            if box == (0, 0, w, h):
                return None
            return self.sample(x, y, max(8, reach * 2), thresh)
        st = ImageStat.Stat(img, mask=diff)
        tol = int(min(90, max(24, 2.5 * max(st.stddev[:3]))))
        return (tuple(int(round(v)) for v in st.mean[:3]), tol, count,
                (ox + box[0], oy + box[1], box[2] - box[0], box[3] - box[1]))


def granted_area(screen, grant, request):
    """A caller can narrow the Live region, never widen it by clipping or rounding."""
    bounds = (0, 0, *screen)
    for area in (grant, request):
        if area is None:
            continue
        if not isinstance(area, (list, tuple)) or len(area) != 4 or not all(type(n) is int for n in area):
            raise ValueError("Expected [left, top, width, height] in integer screen pixels.")
        x, y, w, h = area
        a, b, u, v = bounds
        if w < 8 or h < 8 or x < a or y < b or x + w > a + u or y + h > b + v:
            raise ValueError("Choose at least 8 × 8 pixels entirely inside the granted screen region.")
        bounds = tuple(area)
    return bounds


def _boxes_overlap(a, b):
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def _box_covers(outer, inner):
    return (outer[0] <= inner[0] and outer[1] <= inner[1]
            and outer[0] + outer[2] >= inner[0] + inner[2]
            and outer[1] + outer[3] >= inner[1] + inner[3])


def _box_iou(a, b):
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def _colors_match(c1, tol1, c2, tol2):
    limit = max(tol1, tol2)
    return all(abs(a - b) <= limit for a, b in zip(c1, c2))


class _Stopped(Exception):
    """A grant or a limit stopped the loop between observation and input."""


class Reflex:
    def __init__(self, pointer, eye, *, targets=None, color=None, tolerance=40, mode="follow", seconds=10,
                 max_clicks=20, lost_ms=600, max_speed=60, allowed=("move", "click"), region=None, max_hz=MAX_HZ,
                 order="sequence", to=None, path=None, speed=600.0, until=None, pause_after=None, local_guard=None,
                 before_press=None, ready=lambda: True):
        self.p, self.eye = pointer, eye
        self.local_guard = local_guard
        self.before_press = before_press          # why what is under the pointer is not to be pressed fast, or None
        self.ready = ready                        # whether that is known yet: until then a target is only followed by the eye
        if targets is None:
            targets = [Target(color, tolerance)] if color is not None else []
        self.targets = list(targets)
        self.anchored = {t for t in self.targets if t.pos is not None}
        self.clicked = {}
        self.clicked_objects = []
        self.offered = {}
        self.consumed = set()
        self.drag_source = None
        self.drag_source_origin = None
        self.mode = mode
        self.order = order                     # sequence: one after another; nearest: whichever is nearest the pointer
        self.seconds = min(MAX_SECONDS, float(seconds))
        self.max_clicks, self.lost_s = int(max_clicks), float(lost_ms) / 1000.0
        self.max_speed = float(max_speed)        # px per look (follow, drag)
        self.period = 1.0 / max(1.0, float(max_hz))
        self.allowed, self.region = set(allowed), region
        self.to, self.path, self.speed = to, path, float(speed)
        self.until = until or {}
        self.pause_after = int(pause_after) if pause_after else None
        self.stop_reason = None
        self.prefound = None
        self.ok = threading.Event()
        self.ok.set()
        self.interrupted = threading.Event()
        self.why_not = None

    def revoke(self, why):
        self.why_not = why
        self.ok.clear()
        self.interrupted.set()

    def inside(self, x, y, region=None):
        rx, ry, rw, rh = region or self.region
        return rx <= x < rx + rw and ry <= y < ry + rh

    # ------------------------------------------------------------ seeing
    def _margin(self, tg):
        return max(TRACK, 2 * self.max_speed, 1.5 * math.sqrt(tg.area or 0))

    def locate(self, tg, now, stats):
        """Where target tg is now: in a window around where it should be, else the whole region; None if hidden."""
        pred = tg.predict(now)
        hit = None
        if pred is not None:
            margin = self._margin(tg)
            win = self.eye.around(pred[0], pred[1], margin)
            if win:
                hit = self._match(tg, pred, stats, win=win)
        if hit is None:
            stats["wide"] += 1
            hit = self._match(tg, pred, stats)
        return hit

    def _update_clicked(self, grabbed):
        """Retire clicked components only once they genuinely disappear from screen."""
        if not self.clicked_objects:
            return
        step = max(24.0, self.max_speed)
        kept = []
        for c in self.clicked_objects:
            clipped_boxes = []
            parts = self.eye.parts(c["color"], c["tol"], grabbed=grabbed, complete=True,
                                   clipped_boxes=clipped_boxes)
            fit = [p for p in parts if c["fits"](p[2])]
            cands = []
            for p in fit:
                if p[3] == c["box"]:
                    cands = [p]
                    break
                if p[3] in c["siblings"]:
                    continue
                if _boxes_overlap(p[3], c["box"]):
                    cands.append(p)
                else:
                    lim = step + max(c["box"][2], c["box"][3], p[3][2], p[3][3]) / 2.0
                    if math.hypot(p[0] - c["pos"][0], p[1] - c["pos"][1]) <= lim:
                        cands.append(p)
            if cands:
                best = min(cands, key=lambda p: math.hypot(p[0] - c["pos"][0], p[1] - c["pos"][1]))
                c["box"] = best[3]
                c["pos"] = (best[0], best[1])
                c["siblings"] = {q[3] for q in fit if q[3] != best[3]}
                kept.append(c)
                continue
            cx0, cy0, cw, ch = c["box"]
            ex, ey, ew, eh = self.eye.x, self.eye.y, self.eye.w, self.eye.h
            edge_hit = None
            for sx, sy, sw, sh, sn in clipped_boxes:
                sbox = (sx, sy, sw, sh)
                if sbox in c["edge_noise"]:
                    continue
                if sn < 2 or sn > c["initial_area"] * SIZE_FACTOR:
                    continue
                horiz = (sx == ex or sx + sw == ex + ew) and (sy < cy0 + ch and cy0 < sy + sh)
                vert = (sy == ey or sy + sh == ey + eh) and (sx < cx0 + cw and cx0 < sx + sw)
                if horiz or vert:
                    scx, scy = sx + sw / 2.0, sy + sh / 2.0
                    if math.hypot(scx - c["pos"][0], scy - c["pos"][1]) <= step + max(cw, ch, sw, sh):
                        edge_hit = (sbox, (scx, scy))
                        break
            if edge_hit is not None:
                c["box"], c["pos"] = edge_hit
                c["siblings"] = {q[3] for q in fit}
                kept.append(c)
        self.clicked_objects = kept

    def _record_clicked(self, tg, hit, grabbed=None):
        x, y, area, box = hit
        if box is None:
            return
        if grabbed is None and hasattr(self.eye, "grab"):
            grabbed = self.eye.grab()
        siblings = set()
        edge_noise = set()
        if grabbed is not None:
            clipped_boxes = []
            parts = self.eye.parts(tg.color, tg.tol, grabbed=grabbed, complete=True, clipped_boxes=clipped_boxes)
            siblings = {p[3] for p in parts if tg.fits(p[2]) and p[3] != box}
            bx, by, bw, bh = box
            for sx, sy, sw, sh, _ in clipped_boxes:
                if not (sx < bx + bw and bx < sx + sw and sy < by + bh and by < sy + sh):
                    edge_noise.add((sx, sy, sw, sh))
        init_area = tg.initial_area or area
        self.clicked_objects.append({
            "box": box,
            "color": tg.color,
            "tol": tg.tol,
            "area": area,
            "initial_area": init_area,
            "fits": lambda a, ia=init_area, la=area: (ia / SIZE_FACTOR <= a <= ia * SIZE_FACTOR
                                                      and la / SIZE_FACTOR <= a <= la * SIZE_FACTOR),
            "pos": (x, y),
            "siblings": siblings,
            "edge_noise": edge_noise,
        })

    def _match(self, tg, near, stats=None, *, win=None, grabbed=None):
        aim = self.mode in ("click", "drag")
        clipped = []
        seed = None if tg.acquired else tg.seed
        parts = self.eye.parts(tg.color, tg.tol, win, most=None, grabbed=grabbed, complete=True,
                               aim=aim, seed=seed, clipped=clipped)
        if not parts and seed is not None and (
                self.mode == "follow" or (self.mode == "drag" and tg not in self.targets)):
            parts = self.eye.parts(tg.color, tg.tol, win, most=None, grabbed=grabbed, complete=True,
                                   aim=aim, seed=None, clipped=clipped)
        if self.mode == "drag" and tg not in self.targets:
            # A dragged source cannot certify a drop. Require continuity of
            # the destination itself, including after the pointer moved.
            filtered = []
            for p in parts:
                pbox = p[3]
                if pbox == self.drag_source:
                    # Only accept a merged component if the destination was
                    # already independently seen outside the initial source
                    # and the merged box now covers that destination box.
                    if not (tg.acquired and tg.box is not None and _box_covers(pbox, tg.box)
                            and (self.drag_source_origin is None or not _boxes_overlap(self.drag_source_origin, tg.box))):
                        continue
                if tg.pos is not None:
                    cur = self.p.position
                    near_occluded = (tg.initial_box is not None and cur is not None
                                     and _boxes_overlap(pbox, tg.initial_box)
                                     and math.hypot(tg.pos[0] - cur[0], tg.pos[1] - cur[1]) <= 2 * self.max_speed)
                    if not (self.inside(*tg.pos, pbox)
                            or (tg.box is not None and _boxes_overlap(pbox, tg.box))
                            or near_occluded):
                        continue
                filtered.append(p)
            parts = filtered
        if tg.pos is not None:
            # Widening the read to measure an edge object is not permission to
            # jump to a remote same-colour object. It must intersect the track.
            margin = self._margin(tg)
            centers = [tg.pos, near]
            if self.mode == "drag" and tg in self.targets and self.p.owned and self.p.position is not None:
                centers.append(self.p.position)
            parts = [p for p in parts if any(abs(p[0] - center[0]) <= margin + p[3][2] / 2
                                             and abs(p[1] - center[1]) <= margin + p[3][3] / 2
                                             for center in centers)]
        raw_parts = parts
        if self.mode == "follow" and tg.peers:
            parts = [p for p in parts if not any(
                (_boxes_overlap(p[3], pb) and (p[3] == pb or math.hypot(p[0] - (pb[0] + pb[2] / 2), p[1] - (pb[1] + pb[3] / 2))
                                               < math.hypot(p[0] - (near[0] if near else p[0]), p[1] - (near[1] if near else p[1]))))
                for pb in tg.peers)]
        if self.mode == "click" and self.clicked_objects:
            parts = [p for p in parts if not any(
                _colors_match(c["color"], c["tol"], tg.color, tg.tol)
                and (p[3] == c["box"] or (_boxes_overlap(p[3], c["box"]) and p[3] not in c["siblings"]))
                for c in self.clicked_objects)]
        if stats is not None and len(parts) > 1:
            stats["split"] = stats.get("split", 0) + 1
        chosen = self.choose(tg, parts, near)
        if chosen is not None and self.mode == "follow":
            peer_parts = raw_parts
            if tg.seed is not None:
                all_parts = self.eye.parts(tg.color, tg.tol, win, most=None, grabbed=grabbed, complete=True)
                if tg.pos is not None:
                    margin = self._margin(tg)
                    all_parts = [p for p in all_parts if any(
                        abs(p[0] - center[0]) <= margin + p[3][2] / 2
                        and abs(p[1] - center[1]) <= margin + p[3][3] / 2
                        for center in (tg.pos, near))]
                peer_parts = all_parts
            tg.peers = [p[3] for p in peer_parts if tg.fits(p[2]) and p[3] != chosen[3]]
        return chosen

    def choose(self, tg, parts, near=None):
        """Of the parts of the target's colour, the one of its size; of several, the nearest to where it should be."""
        fit = [p for p in parts if tg.fits(p[2])]
        if not fit:
            return None
        if near is None:
            near = self.p.position or (fit[0][0], fit[0][1])
        if self.mode == "drag" and tg not in self.targets and tg.box is not None and len(fit) > 1:
            return min(fit, key=lambda p: (-_box_iou(p[3], tg.box), math.hypot(p[0] - near[0], p[1] - near[1])))
        return min(fit, key=lambda p: math.hypot(p[0] - near[0], p[1] - near[1]))

    # ------------------------------------------------------------ the loop
    def run(self, guard):
        """guard() -> None while allowed, else the reason; asked by a side thread every CHECK_S."""
        stats = {"frames": 0, "wide": 0, "seen": 0, "moves": 0, "clicks": 0, "see_ms": [], "react_ms": [], "lost": 0,
                 "lag_px": [], "trail": [], "switches": 0, "actions": 0}
        alive = threading.Event()

        def check():
            try:
                why = guard()
            except Exception:
                why = "grant_revoked"
            if why:
                self.revoke(why)
            else:
                self.checked = time.monotonic()
            return not why

        def watch():
            while not alive.wait(CHECK_S):
                if not check():
                    return

        t0 = self.started = time.monotonic()
        try:
            if not check():
                raise _Stopped(self.why_not)
            threading.Thread(target=watch, name="reflex-guard", daemon=True).start()
            if self.mode == "draw":
                self._draw(t0, stats)
            else:
                self._targets_loop(t0, stats)
        except _Stopped as stop:
            self.stop_reason = str(stop)
        except Exception as err:  # noqa: BLE001
            if type(err).__name__ != "Changed":
                raise
            # the pointer refused an act (the point is not on the visible, focused app): stop, nothing on a guess
            self.stop_reason = "outside_app"
            stats["refused"] = str(err)[:200]
        finally:
            alive.set()
            if self.p.owned:
                stats["released_on_stop"] = self._release(stats)
                if not stats["released_on_stop"]:
                    self.stop_reason = "release_unconfirmed"
            else:
                stats["released_on_stop"] = False
        elapsed = time.monotonic() - t0
        see = sorted(stats.pop("see_ms"))
        react = sorted(stats.pop("react_ms"))
        lag = sorted(stats.pop("lag_px"))
        pct = lambda xs, q: round(xs[min(len(xs) - 1, int(q * len(xs)))], 2) if xs else None
        stats.update(seconds=round(elapsed, 3), loop_hz=round(stats["frames"] / elapsed, 1) if elapsed else 0,
                     see_ms={"p50": pct(see, 0.5), "p95": pct(see, 0.95), "max": see[-1] if see else None},
                     react_ms={"p50": pct(react, 0.5), "p95": pct(react, 0.95), "max": react[-1] if react else None,
                               "n": len(react)},
                     lag_px={"p50": pct(lag, 0.5), "p95": pct(lag, 0.95), "max": round(lag[-1], 1) if lag else None},
                     targets=[t.view() for t in self.targets], stopped=self.stop_reason)
        return stats

    def _limits(self, now, t0, stats):
        if not self.ok.is_set():
            return self.why_not
        # The network watcher can lag a local takeover. Also check synchronously
        # at each native transition, and after cleanup before crediting an act.
        if self.local_guard is not None:
            reason = self.local_guard()
            if reason:
                return reason
            now = time.monotonic()
        if now - t0 >= self.seconds:
            return "time"
        if now - self.checked > 4 * CHECK_S:
            return "grant_revoked"
        if self.mode == "click" and stats["clicks"] >= self.max_clicks:
            return "clicks"
        if self.pause_after and stats["actions"] >= self.pause_after:
            return "verify"                       # the model asked to look before more is done
        return None

    def _act(self, stats, fn, *args):
        # Each X11 transition owns only its check and dispatch. Never hold the
        # display across the observation, target search or a timer.
        with self.p.locked():
            why = self._limits(time.monotonic(), self.started, stats)
            if why:
                raise _Stopped(why)
            if args and not self.inside(*args[0]):
                raise _Stopped("outside_region")
            fn(*args)

    def _release(self, stats):
        try:
            return self.p.release_observed()
        except Exception as err:
            if type(err).__name__ != "Changed":
                raise
            stats["release_error"] = str(err)[:200]
            return False

    def _finish(self, stats, settle=0):
        # Let the client and WM process a press before its release. Cancellation
        # and the wall-clock deadline can only shorten this interval.
        if settle:
            remaining = self.seconds - (time.monotonic() - self.started)
            self.interrupted.wait(max(0.0, min(remaining, settle)))
        if not self._release(stats):
            raise _Stopped("release_unconfirmed")
        why = self._limits(time.monotonic(), self.started, stats)
        if why:
            raise _Stopped(why)

    def _pick(self):
        live = [t for t in self.targets if not t.done]
        if not live:
            return None
        if self.mode == "click" and self.clicked_objects and hasattr(self.eye, "grab"):
            grabbed = self.eye.grab()
            self._update_clicked(grabbed)
            if self.order == "nearest" and len(live) > 1:
                cur = self.p.position or (0, 0)
                seen = []
                for t in live:
                    hit = self._match(t, t.predict(time.monotonic()) or cur, grabbed=grabbed)
                    if hit is not None:
                        seen.append((t, hit))
                if seen:
                    t, hit = min(seen, key=lambda th: math.hypot(th[1][0] - cur[0], th[1][1] - cur[1]))
                    self.prefound = (t, hit)
                    return t
                self.prefound = (live[0], None)
                return live[0]
            if len(live) == 1:
                t = live[0]
                self.prefound = (t, self._match(t, t.predict(time.monotonic()), grabbed=grabbed))
            return live[0]
        if self.order == "nearest" and len(live) > 1:
            # one look at the whole region for all of them (one grab, not one per target)
            cur = self.p.position or (0, 0)
            grabbed = self.eye.grab()
            seen = []
            for t in live:
                hit = self._match(t, t.predict(time.monotonic()) or cur, grabbed=grabbed)
                if hit is not None:
                    seen.append((t, hit))
            if seen:
                t, hit = min(seen, key=lambda th: math.hypot(th[1][0] - cur[0], th[1][1] - cur[1]))
                self.prefound = (t, hit)
                return t
            # A second, later grab for just the first target would bypass
            # the comparison with its peers and add a full-screen read.
            self.prefound = (live[0], None)
        return live[0]

    def _targets_loop(self, t0, stats):
        next_at = t0
        current, appeared = None, None
        holding = False
        while True:
            now = time.monotonic()
            why = self._limits(now, t0, stats)
            if why:
                self.stop_reason = why
                break
            if next_at > now:
                time.sleep(min(t0 + self.seconds, next_at) - now)
                why = self._limits(time.monotonic(), t0, stats)
                if why:
                    self.stop_reason = why
                    break
            next_at = max(now, next_at) + self.period
            a = time.perf_counter()
            try:
                tg = self._pick()
                if tg is None:
                    self.stop_reason = "all_done"
                    break
                if tg is not current:
                    if current is not None:
                        stats["switches"] += 1
                    current, appeared = tg, None
                pre, self.prefound = self.prefound, None
                hit = pre[1] if pre is not None and pre[0] is tg else self.locate(tg, time.monotonic(), stats)
            except Exception:  # noqa: BLE001 - the picture cannot be read: stop rather than act blind
                self.stop_reason = "no_picture"
                break
            stats["see_ms"].append((time.perf_counter() - a) * 1000)
            stats["frames"] += 1
            now = time.monotonic()
            # The first sample past the deadline can already show a new
            # object. Expire the old track before accepting any such match.
            repeat = self.mode == "click" and tg not in self.anchored
            if not repeat and tg.hidden_since is not None and now - tg.hidden_since > self.lost_s:
                hit = None
            if hit is None:
                if tg.hidden_since is None:
                    tg.hidden_since = now
                    tg.hidden += 1
                    stats["lost"] += 1
                if now - tg.hidden_since > self.lost_s:
                    if repeat:
                        tg.hidden_since = None           # a click target may show again
                        continue
                    if holding:
                        self.stop_reason = "target_lost"  # what is dragged is not seen: drop it (finally releases)
                        break
                    if tg not in self.anchored and len([t for t in self.targets if not t.done]) > 1:
                        tg.done = True                   # on to the next target
                        continue
                    self.stop_reason = "target_lost"
                    break
                if self.mode == "follow" and appeared is not None and tg.predict(now) is not None and "move" in self.allowed:
                    self._move_toward(tg.predict(now), stats, now - t0)   # hidden: keep to where it should be
                continue
            if tg.hidden_since is not None:
                if tg.pos is not None:
                    tg.reacquired += 1
                tg.hidden_since = None
            x, y, area, box = hit
            tg.acquired = True
            tg.seen(x, y, area, now, box=box)
            stats["seen"] += 1
            if appeared is None:
                appeared = now
            if not self.inside(x, y):
                continue
            if self.until.get("region") and self.inside(x, y, self.until["region"]):
                self.stop_reason = "reached"
                break
            if self.mode != "follow" and not holding and not self.ready():
                continue
            if self.mode == "follow":
                tg.seed = None
                moved = self._move_toward((x, y), stats, now - t0)
                if moved and stats["moves"] == 1:
                    stats["react_ms"].append((time.monotonic() - appeared) * 1000)
                cur = self.p.position
                if cur:
                    stats["lag_px"].append(math.hypot(x - cur[0], y - cur[1]))
            elif self.mode == "click" and "click" in self.allowed:
                to = (int(round(x)), int(round(y)))
                self._act(stats, self.p.move, to)
                if not self._confirm(tg, to, stats):
                    continue                                 # it went on meanwhile: aim again
                self._may_press(to, stats)
                pre_grab = self.eye.grab() if hasattr(self.eye, "grab") else None
                self._act(stats, self.p.press)
                self._finish(stats, settle=0.008)
                stats["clicks"] += 1
                stats["actions"] += 1
                stats["react_ms"].append((time.monotonic() - appeared) * 1000)
                if len(stats["trail"]) < 400:
                    stats["trail"].append([round(now - t0, 3), to[0], to[1]])
                if tg in self.anchored or (self.order == "sequence" and len(self.targets) > 1):
                    tg.done = True
                self._record_clicked(tg, hit, grabbed=pre_grab)
                appeared, tg.pos, tg.t, tg.v = None, None, None, (0., 0.)
            elif self.mode == "drag" and "drag" in self.allowed:
                self.drag_source = box
                if self.drag_source_origin is None:
                    self.drag_source_origin = box
                dest = self._dest(stats)
                if dest is None:
                    continue
                if not holding:
                    point = (int(round(x)), int(round(y)))
                    self._may_press((round(dest[0]), round(dest[1])), stats, drop=True)
                    self._act(stats, self.p.move, point)
                    if not self._confirm(tg, point, stats):
                        continue
                    if isinstance(self.to, dict):
                        dest = self._dest(stats)
                        if dest is None:
                            raise _Stopped("target_lost")
                        self.to["target"].seed = None
                    self._may_press(point, stats)
                    self._act(stats, self.p.press)
                    tg.seed = None
                    holding = True
                    stats["react_ms"].append((time.monotonic() - appeared) * 1000)
                    stats["grabbed_at"] = [round(x), round(y)]
                cur = self.p.position or (x, y)
                if math.hypot(dest[0] - cur[0], dest[1] - cur[1]) <= 2.0:
                    if isinstance(self.to, dict):
                        # A prediction is useful for finding a moving zone,
                        # never as evidence that we can drop there.
                        dest = self._dest(stats)
                        if dest is None or math.dist(cur, dest) > 2.0:
                            continue
                    self._finish(stats, settle=0 if isinstance(self.to, dict) else 0.05)
                    holding = False
                    stats["actions"] += 1
                    stats["dropped_at"] = [round(cur[0]), round(cur[1])]
                    time.sleep(0.05)
                    after = self._observe(tg, stats)
                    stats["object_after_drop"] = [round(after[0]), round(after[1])] if after else None
                    self.stop_reason = "dropped"
                    break
                self._move_toward(dest, stats, now - t0)
                cur = self.p.position or cur
                stats["lag_px"].append(math.hypot(x - cur[0], y - cur[1]))

    def _observe(self, tg, stats):
        why = self._limits(time.monotonic(), self.started, stats)
        if why:
            raise _Stopped(why)
        try:
            return self.locate(tg, time.monotonic(), stats)
        except Exception as err:
            raise _Stopped("no_picture") from err

    def _confirm(self, tg, point, stats):
        """Movement may change the UI. Never press on a stale observation: whether what was aimed at is under the pointer still. (What moves by itself
        is a pixel further by then: asking for the very same one ended every fourth run on a slow thing as lost, 2026-12-23.)"""
        fresh = self._observe(tg, stats)
        if fresh is None:
            raise _Stopped("target_lost")
        return self.inside(*point, fresh[3])

    def _may_press(self, point, stats, drop=False):
        why = self.before_press(*point, **({"drop": True} if drop else {})) if self.before_press else None
        if why:
            stats["refused"] = why
            raise _Stopped("asks_first")

    def _dest(self, stats):
        """Where a drag goes: a fixed point, or onto another target (followed while it moves)."""
        if isinstance(self.to, dict) and self.to.get("target") is not None:
            other = self.to["target"]
            hit = self._observe(other, stats)
            now = time.monotonic()
            if other.hidden_since is not None and now - other.hidden_since > self.lost_s:
                raise _Stopped("target_lost")
            if hit is None:
                if other.hidden_since is None:
                    other.hidden_since = now
                return None
            other.hidden_since = None
            prev_pos, prev_box = other.pos, other.box
            other.acquired = True
            other.seed = None
            merged = (hit[3] == self.drag_source and prev_pos is not None and prev_box is not None
                      and _box_covers(hit[3], prev_box))
            if merged:
                return prev_pos
            cur = self.p.position
            if (cur is not None and prev_pos is not None and prev_box is not None
                    and math.dist(cur, prev_pos) <= 2.0 and self.inside(*cur, prev_box)):
                # The dragged card is occluding the previously verified drop
                # point while the drop zone itself remains visibly present.
                other.seen(prev_pos[0], prev_pos[1], hit[2], now, box=prev_box)
                return prev_pos
            other.seen(hit[0], hit[1], hit[2], now, box=hit[3])
            return (hit[0], hit[1])
        if not self.to or not self.inside(*self.to):
            raise _Stopped("outside_region")
        return tuple(self.to)

    def _move_toward(self, at, stats, t):
        if self.p.position is None:
            q = self.p.root.query_pointer()
            self.p.position = (q.root_x, q.root_y)
        cur = self.p.position
        dx, dy = at[0] - cur[0], at[1] - cur[1]
        d = math.hypot(dx, dy)
        if d < 1.5:
            return False
        k = min(1.0, self.max_speed / d) if d else 1.0
        to = (int(round(cur[0] + dx * k)), int(round(cur[1] + dy * k)))
        if not self.inside(*to):
            return False
        try:
            self._act(stats, self.p.move, to)
        except Exception as err:  # noqa: BLE001 - the pointer refuses a point outside the visible app (Changed)
            if self.mode != "follow" or type(err).__name__ != "Changed":
                raise
            stats["refused_moves"] = stats.get("refused_moves", 0) + 1
            return False
        stats["moves"] += 1
        if len(stats["trail"]) < 400:
            stats["trail"].append([round(t, 3), to[0], to[1], round(at[0]), round(at[1])])
        return True

    def _draw(self, t0, stats):
        """Press at the path's start, move at most `speed` px/s without cutting corners, release at its
        end; stops at once (releasing) when a limit or the grant says so."""
        if "draw" not in self.allowed and "drag" not in self.allowed:
            self.stop_reason = "not_granted"
            return
        pts = [tuple(p) for p in self.path or []]
        if len(pts) < 2 or not all(self.inside(*p) for p in pts):
            self.stop_reason = "path_outside"
            return
        segs = [(a, b, math.dist(a, b)) for a, b in zip(pts, pts[1:]) if a != b]
        while not self.ready():
            why = self._limits(time.monotonic(), t0, stats)
            if why:
                self.stop_reason = why
                return
            time.sleep(self.period)
        self._act(stats, self.p.move, (int(pts[0][0]), int(pts[0][1])))
        self._may_press(pts[0], stats)
        self._may_press(pts[-1], stats, drop=True)          # what the path begins on is dropped where it ends
        self._act(stats, self.p.press)
        last = next_at = time.monotonic()
        i, along = 0, 0.0
        recent = []
        while True:
            now = time.monotonic()
            why = self._limits(now, t0, stats)
            if why:
                self.stop_reason = why
                return
            # Never repay missed ticks with one long pointer jump. A corner gets
            # its own event even when a delayed tick could cross several edges.
            elapsed = min(self.period, now - last)
            last = now
            if i == len(segs):
                to = tuple(map(round, pts[-1]))
            else:
                a, b, length = segs[i]
                # Slow paints can merge up to five consecutive moves. Bound total
                # path length across corners, not just one event or one segment.
                step = min(DRAW_STEP_PX, elapsed * self.speed, length - along,
                           max(0.0, DRAW_WINDOW_PX - sum(recent)))
                recent = [*recent[-3:], step]
                along = min(length, along + step)
                f = along / length
                to = (round(a[0] + (b[0] - a[0]) * f), round(a[1] + (b[1] - a[1]) * f))
                if along >= length:
                    i += 1
                    along = 0.0
            self._act(stats, self.p.move, to)
            stats["moves"] += 1
            stats["frames"] += 1
            if len(stats["trail"]) < 400:
                stats["trail"].append([round(now - t0, 3), int(to[0]), int(to[1])])
            if i == len(segs):
                self._finish(stats)
                stats["actions"] += 1
                stats["drawn_px"] = round(sum(d for _, _, d in segs))
                self.stop_reason = "drawn"
                return
            next_at = max(now, next_at) + self.period
            time.sleep(max(0.0, next_at - time.monotonic()))
