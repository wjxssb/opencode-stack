"""What on a private screen moves by itself, and whether the spot an input aims at is still what was seen.

Pixel arithmetic on PIL images only (no X server): the sandbox server feeds every capture to a Motion tracker and
asks it which grid cells are a playing video, an animation, a blinking caret, a progress bar or a clock. Those cells
never make a screen "unsettled" and never make a view stale; only a change at the spot an input aims at does.
"""
import math

CELL = 16
# Half the side of the square around a click that must still look as it did: the control under the pointer, not
# the progress bar 30 px above it.
KEY = 20


def grid_of(size, cell=CELL):
    return math.ceil(size[0] / cell), math.ceil(size[1] / cell)


def changed_cells(before, after, cell=CELL, within=None):
    """Indices (row-major, grid_of(size)) of the cells that hold at least one differing pixel; None when the two
    frames cannot be compared. Exact: one pixel one step brighter counts. within (x0, y0, x1, y1) limits the
    comparison to the pixels of that rectangle: a difference one pixel outside it is not seen."""
    from PIL import Image, ImageChops
    if before is None or after is None or before.size != after.size:
        return None
    if within is not None:
        within = (max(0, int(within[0])), max(0, int(within[1])), min(after.size[0], int(within[2])), min(after.size[1], int(within[3])))
        if within[2] <= within[0] or within[3] <= within[1]:
            return set()
        inner = ImageChops.difference(before.crop(within).convert("RGB"), after.crop(within).convert("RGB"))
        diff = Image.new("RGB", after.size)
        diff.paste(inner, within[:2])
    else:
        diff = ImageChops.difference(before.convert("RGB"), after.convert("RGB"))
    bbox = diff.getbbox()
    if bbox is None:
        return set()
    gw, _ = grid_of(after.size, cell)
    x0, y0 = bbox[0] // cell * cell, bbox[1] // cell * cell
    part = diff.crop((x0, y0, min(after.size[0], -(-bbox[2] // cell) * cell), min(after.size[1], -(-bbox[3] // cell) * cell)))
    r, g, b = part.split()
    # a float mean over the cell is above zero exactly when one of its pixels differs
    small = ImageChops.lighter(ImageChops.lighter(r, g), b).convert("F").reduce(cell)
    sw, cx, cy = small.size[0], x0 // cell, y0 // cell
    return {(cy + i // sw) * gw + cx + i % sw for i, v in enumerate(small.getdata()) if v > 0}


def cells_in(rect, size, cell=CELL):
    """The cells a rectangle (x0, y0, x1, y1; right and bottom exclusive) touches."""
    gw, gh = grid_of(size, cell)
    x0, y0 = max(0, int(rect[0])) // cell, max(0, int(rect[1])) // cell
    x1, y1 = min(gw, -(-min(size[0], int(math.ceil(rect[2]))) // cell)), min(gh, -(-min(size[1], int(math.ceil(rect[3]))) // cell))
    return {y * gw + x for y in range(y0, y1) for x in range(x0, x1)}


def dilate(cells, size, cell=CELL):
    """The cells and their eight neighbours: a moving edge crosses into the next cell between two looks."""
    gw, gh = grid_of(size, cell)
    out = set(cells)
    for i in cells:
        x, y = i % gw, i // gw
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if 0 <= x + dx < gw and 0 <= y + dy < gh:
                    out.add((y + dy) * gw + x + dx)
    return out


def merge(cells, size, cell=CELL):
    """Connected cells as rectangles [x, y, width, height, cells], largest first."""
    gw, gh = grid_of(size, cell)
    boxes, seen = [], set()
    for start in cells:
        if start in seen:
            continue
        stack, x0, y0, x1, y1, n = [start], gw, gh, 0, 0, 0
        seen.add(start)
        while stack:
            i = stack.pop()
            n += 1
            x, y = i % gw, i // gw
            x0, y0, x1, y1 = min(x0, x), min(y0, y), max(x1, x), max(y1, y)
            for near in ((i - 1) if x else None, (i + 1) if x + 1 < gw else None, i - gw if y else None,
                         i + gw if y + 1 < gh else None):
                if near is not None and near in cells and near not in seen:
                    seen.add(near)
                    stack.append(near)
        boxes.append([x0 * cell, y0 * cell, min(size[0], (x1 + 1) * cell) - x0 * cell,
                      min(size[1], (y1 + 1) * cell) - y0 * cell, n])
    boxes.sort(key=lambda b: -b[2] * b[3])
    return boxes


def regions(moving, recurring, size, cell=CELL, limit=6):
    """Screen rectangles that change by themselves, with what each one looks like:
    video      a filled block at least 160x90 that changes frame after frame
    animation  a smaller or sparser area that does (a spinner, a caret, an equalizer)
    changing   an area that keeps changing now and then (a progress bar, a clock, a counter)."""
    out = []
    for x, y, w, h, n in merge(moving, size, cell):
        filled = n / max(1, math.ceil(w / cell) * math.ceil(h / cell))
        out.append({"x": x, "y": y, "width": w, "height": h,
                    "kind": "video" if w >= 160 and h >= 90 and filled >= 0.5 else "animation"})
    for x, y, w, h, n in merge(set(recurring) - set(moving), size, cell):
        out.append({"x": x, "y": y, "width": w, "height": h, "kind": "changing"})
    out.sort(key=lambda r: -r["width"] * r["height"])
    return out[:limit]


def played(counts, size, cell=CELL, least=2, limit=6):
    """Where the picture kept changing while a screen was watched, one rectangle per area. counts: cell -> how many
    looks found it changed. A playing picture's flat parts (bars, a still background, a test card's solid fields) do
    not change, so cells are joined across gaps of up to two cells and an area is the rectangle around its cells.
    video      at least 160x90 with four in ten of its cells changing
    animation  anything smaller or sparser (a spinner, a progress bar, a caret)"""
    gw, gh = grid_of(size, cell)
    cells = {i for i, n in counts.items() if n >= least}
    grown, seen, out = dilate(cells, size, cell), set(), []
    for start in grown:
        if start in seen:
            continue
        stack, own = [start], []
        seen.add(start)
        while stack:
            i = stack.pop()
            if i in cells:
                own.append(i)
            x, y = i % gw, i // gw
            for near in ((i - 1) if x else None, (i + 1) if x + 1 < gw else None, i - gw if y else None,
                         i + gw if y + 1 < gh else None):
                if near is not None and near in grown and near not in seen:
                    seen.add(near)
                    stack.append(near)
        x0, y0 = min(i % gw for i in own), min(i // gw for i in own)
        x1, y1 = max(i % gw for i in own), max(i // gw for i in own)
        w, h = min(size[0], (x1 + 1) * cell) - x0 * cell, min(size[1], (y1 + 1) * cell) - y0 * cell
        filled = len(own) / ((x1 - x0 + 1) * (y1 - y0 + 1))
        out.append({"x": x0 * cell, "y": y0 * cell, "width": w, "height": h,
                    "kind": "video" if w >= 160 and h >= 90 and filled >= 0.4 else "animation"})
    out.sort(key=lambda r: -r["width"] * r["height"])
    return out[:limit]


def top_window(context, x, y):
    """The top-most viewable window of a captured stacking context that holds the point: what a click there reaches.
    A context that is not a capture's own tuples is returned whole, so it is compared as before."""
    if not context:
        return None
    rows = list(context)
    if not all(isinstance(w, tuple) and len(w) == 9 and all(isinstance(v, int) for v in w[4:8]) for w in rows):
        return tuple(rows)
    for w in reversed(rows):
        if w[8] == 2 and w[4] <= x < w[4] + w[6] and w[5] <= y < w[5] + w[7]:
            return w
    return None


def relaid(before, after):
    """The rectangles (x0, y0, x1, y1) of the windows that opened, closed, moved, were resized, shown, hidden or
    restacked between two captured stacking contexts: what is drawn there now is another thing than before."""
    def rows(context):
        return [w for w in (context or ()) if isinstance(w, tuple) and len(w) == 9 and all(isinstance(v, int) for v in w[4:8])]
    was, now = rows(before), rows(after)
    if was == now:
        return []
    old, new = {w[0]: (i, w) for i, w in enumerate(was)}, {w[0]: (i, w) for i, w in enumerate(now)}
    both = [k for k in old if k in new]
    # a window restacked is one whose order among the windows that stay differs
    rank_old = {k: n for n, k in enumerate(sorted(both, key=lambda k: old[k][0]))}
    rank_new = {k: n for n, k in enumerate(sorted(both, key=lambda k: new[k][0]))}
    out = []
    for k in set(old) | set(new):
        a, b = old.get(k), new.get(k)
        if a and b and a[1][4:9] == b[1][4:9] and rank_old[k] == rank_new[k]:
            continue
        out += [(w[4], w[5], w[4] + w[6], w[5] + w[7]) for w in (row[1] for row in (a, b) if row) if w[8] == 2]
    return sorted(set(out))


class Stay:
    """While a screen is watched: does the picture that plays still play where it played?

    feed(changed, elapsed) takes each look's changed cells (a watch looks twice a second) and answers None, or once
    per event:
      {"kind": "moved", "at_seconds", "kept"}    in one look the screen beside the picture changed (a page that
            scrolled, another page, a window over it) and in the three seconds after it less than three in ten of
            the picture's cells still change: it plays elsewhere, is cut off, is covered or is gone
      {"kind": "around", "at_seconds", "kept"}   the screen beside it changed and the picture plays on where it was
    The picture is the cells that changed in at least half of the looks, once `warm` looks have been taken. A look
    in which `least` cells outside it (and its edge) differ is a change beside it: a picture that merely pauses or
    ends changes nothing there, and is left to the watch's own "still". A recording that ran on over a page the
    user had scrolled the player out of was read as the whole video (2026-11-10)."""

    def __init__(self, size, inside=None, cell=CELL, warm=8, after=6, least=40):
        self.size, self.cell, self.warm, self.after, self.least = size, cell, warm, after, least
        self.counts, self.ticks, self.burst = {}, 0, None

    def picture(self):
        if self.ticks < self.warm:
            return set()
        return {i for i, n in self.counts.items() if n * 2 >= self.ticks}

    def feed(self, changed, elapsed):
        if self.burst is not None:
            self.burst["looks"].append(set(changed))
            if len(self.burst["looks"]) < self.after:
                return None
            burst, self.burst = self.burst, None
            seen = {}
            for look in burst["looks"]:
                for i in look:
                    seen[i] = seen.get(i, 0) + 1
            playing = {i for i, n in seen.items() if n * 2 >= self.after}
            kept = len(playing & burst["picture"]) / len(burst["picture"])
            event = {"kind": "moved" if kept < 0.3 else "around", "at_seconds": round(burst["at"], 1), "kept": round(kept, 2)}
            if event["kind"] == "moved":
                event["plays_now"] = bool(playing)
            return event
        picture = self.picture()
        if len(picture) >= self.least:
            # the picture's rectangles and one cell around them: its flat parts change seldom and are still the picture
            around = set()
            for area in played({i: 2 for i in picture}, self.size, self.cell):
                around |= cells_in((area["x"] - self.cell, area["y"] - self.cell, area["x"] + area["width"] + self.cell,
                                    area["y"] + area["height"] + self.cell), self.size, self.cell)
            if sum(1 for i in changed if i not in around) >= self.least:
                self.burst = {"at": elapsed, "picture": picture, "looks": []}
                return None
        self.ticks += 1
        for i in changed:
            self.counts[i] = self.counts.get(i, 0) + 1
        return None

class Motion:
    """Per sandbox: for every cell, when it last changed and whether it changes by itself."""
    GAP = 0.7           # a run of changes survives pauses this long (a caret blinks every half second)
    PROVEN = 1.2        # a run this long, with CHANGES changes, is the screen moving by itself, not an input's effect
    CHANGES = 3
    KNOWN_PROVEN = 0.3  # a cell proven moving in the last KNOWN_FOR seconds is believed again this fast
    KNOWN_FOR = 120.0
    RECUR_FOR = 60.0    # three changes nobody asked for, each at least RECUR_APART apart: recurring, for at most this long
    RECUR_APART = 0.5
    RECUR_QUIET = 6.0   # ... and only while it keeps to its rhythm: quiet for this long and three of its own gaps, it is still again
    AFTER_INPUT = 2.5   # a change this soon after an input may be that input's effect (a page loading), not the screen's own

    def __init__(self):
        self.image, self.at, self.epoch, self.epoch_at, self.cells, self.changed = None, None, None, 0.0, {}, set()

    def input(self, now):
        """An input was sent that the epoch does not count: one more wheel tick of a scroll, each of which moves the
        content again. What changes right after it is its effect, like after the first: a run of changes that was
        not yet proven to go by itself starts again, or three ticks in a row would look like an animation. A cell
        that is proven (a video beside the scrolled pane) keeps its run."""
        self.epoch_at = max(self.epoch_at, now)
        for c in self.cells.values():
            if c[3] is None or c[3] < c[0]:
                c[2] = 0

    def feed(self, image, now, epoch=0):
        """Take one capture; the cells that differ from the capture before it. epoch counts the agent's inputs: a
        change right after an input may be its effect, a change later in the same epoch happened by itself."""
        if epoch != self.epoch:
            self.epoch_at = now
        previous, was = self.image, self.at
        self.image, self.at, self.epoch = image, now, epoch
        changed = self.changed = changed_cells(previous, image) or set()
        if previous is None or previous.size != image.size:
            self.cells = {}
            return set()
        # A window that opened, closed or moved: what was known about the screen under it was about another thing,
        # and what it draws in its first moments is its arrival, not the screen changing by itself.
        for rect in relaid(previous.info.get("window_context"), image.info.get("window_context")):
            self.epoch_at = now
            for i in cells_in(rect, image.size):
                self.cells.pop(i, None)
        same = now - self.epoch_at >= self.AFTER_INPUT
        continuous = now - was <= self.GAP
        for i in changed:
            c = self.cells.get(i)
            if c is None:
                c = self.cells[i] = [now, now, 0, None, []]   # run start, last change, changes in the run, proven at, unasked
            if continuous and now - c[1] <= self.GAP and c[2]:
                c[2] += 1
            else:
                c[0], c[2] = (was if continuous else now), 1
            c[1] = now
            known = c[3] is not None and now - c[3] <= self.KNOWN_FOR
            if (now - c[0] >= self.PROVEN and c[2] >= self.CHANGES) or (known and now - c[0] >= self.KNOWN_PROVEN and c[2] >= 2):
                c[3] = now
            if same and (not c[4] or now - c[4][-1] >= self.RECUR_APART):
                c[4] = (c[4] + [now])[-3:]
        return changed

    def moving(self, now):
        """Cells in a proven run that is still going."""
        return {i for i, c in self.cells.items() if c[3] is not None and c[3] >= c[0] and now - c[1] <= self.GAP}

    def recurring(self, now):
        """Cells that keep changing now and then without being asked (a progress bar, a clock). A cell is one only
        while it keeps to its rhythm: a page that drew itself for five seconds is still again soon after, and one
        late change after a long rest is one change."""
        out = set()
        for i, c in self.cells.items():
            t = c[4]
            if len(t) < 3 or t[-1] - t[-2] > self.RECUR_FOR:
                continue
            if now - t[-1] <= min(self.RECUR_FOR, max(self.RECUR_QUIET, 3 * max(t[-1] - t[-2], t[-2] - t[-3]))):
                out.add(i)
        return out

    def lately(self, now, within, seconds=10.0):
        """The cells of a rectangle (x0, y0, x1, y1) that were seen moving by themselves in the last seconds: a
        playing picture's parts that hold still for a moment. A cell that never moved by itself is not one of them,
        however much moves around it: a button over a moving background is still a button, and its own answer to a
        press (a hover or pressed look) is one change, not motion."""
        if self.image is None:
            return set()
        return {i for i in cells_in(within, self.image.size)
                if i in self.cells and self.cells[i][3] is not None and now - self.cells[i][3] <= seconds}

    def unsettled(self, now, quiet):
        """Cells that changed within the last `quiet` seconds and are not known to move by themselves."""
        moving = self.moving(now)
        return {i for i, c in self.cells.items() if now - c[1] < quiet and i not in moving}

    def ignorable(self, now, size):
        """Cells whose pixels say nothing about whether a view is still current."""
        return dilate(self.moving(now), size) | self.recurring(now)


def strip(images, height=160, gap=6):
    """Frames side by side at one height: consecutive looks at one spot, for the model to judge."""
    from PIL import Image
    scaled = [im.convert("RGB").resize((max(1, round(im.width * height / im.height)), height)) for im in images if im.height]
    if not scaled:
        return None
    sheet = Image.new("RGB", (sum(im.width for im in scaled) + gap * (len(scaled) - 1), height), (24, 24, 24))
    x = 0
    for im in scaled:
        sheet.paste(im, (x, 0))
        x += im.width + gap
    return sheet
