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


def channel_difference(before,after):
    """The largest RGB change at each pixel. A blue-only or red-only change remains measurable."""
    from PIL import ImageChops
    r,g,b = ImageChops.difference(before.convert("RGB"),after.convert("RGB")).split()
    return ImageChops.lighter(ImageChops.lighter(r,g),b)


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
        self.provisional = set()
        self.recent = ()
        self.inside = frozenset(inside) if inside is not None else None
        self.viewport = len(self.inside) if self.inside is not None else math.prod(grid_of(size, cell))

    def picture(self):
        if self.ticks < self.warm:
            # A click may start a countdown before the watch is called. Do not
            # fold a single early scroll into the baseline. Require four or more
            # consecutive changes in the *same* cells for this provisional view.
            # Keep the regular edge, area and six-look disappearance checks.
            if self.ticks < 4:
                return set()
            stable = {i for i, n in self.counts.items() if n == self.ticks}
            # A progress strip vanishing when loading completes is not a player.
            videos = set()
            for area in played({i: 2 for i in stable}, self.size, self.cell):
                if area["kind"] == "video":
                    videos.update(cells_in((area["x"], area["y"], area["x"] + area["width"],
                                            area["y"] + area["height"]), self.size, self.cell))
            return self.provisional | (stable & videos)
        return {i for i, n in self.counts.items() if n * 2 >= self.ticks}

    def _attached(self, core, observed):
        """Only connected growth can extend a playing surface.

        played() bridges blank lines within a player. Applying it to an
        unrelated moving status bar can hide every future page scroll.
        Require adjacency for learning and for extensions of a mature baseline.
        """
        pending = observed - core
        if not pending:
            return observed
        width, _ = grid_of(self.size, self.cell)
        stack = list(pending & dilate(core, self.size, self.cell))
        while stack:
            i = stack.pop()
            if i not in pending:
                continue
            pending.remove(i)
            for j in (i - width, i + width, i - 1, i + 1,
                      i - width - 1, i - width + 1, i + width - 1, i + width + 1):
                if j in pending and abs(i % width - j % width) <= 1:
                    stack.append(j)
        return observed - pending

    def _early_regions(self, picture, growth):
        """Bridge flat gaps inside a new video without absorbing docked UI."""
        if self.ticks >= self.warm:
            return set()
        # Only detached regions need an exception to normal adjacency.
        pending = growth - self._attached(picture, growth)
        if not pending:
            return set()
        gw, gh = grid_of(self.size, self.cell)
        left, top, right, bottom = 0, 0, gw - 1, gh - 1
        if self.inside:
            left, right = min(i % gw for i in self.inside), max(i % gw for i in self.inside)
            top, bottom = min(self.inside) // gw, max(self.inside) // gw
        result = set()
        while pending:
            first = pending.pop()
            block, stack = {first}, [first]
            while stack:
                i = stack.pop()
                for j in (i - gw, i + gw, i - 1, i + 1):
                    if j in pending and abs(i % gw - j % gw) <= 1:
                        pending.remove(j)
                        block.add(j)
                        stack.append(j)
            x0, x1 = min(i % gw for i in block), max(i % gw for i in block)
            y0, y1 = min(block) // gw, max(block) // gw
            # A detached dock touching the observed boundary can connect
            # unrelated regions even when its ends stay still.
            if x0 == x1 or y0 == y1 or x0 <= left or x1 >= right or y0 <= top or y1 >= bottom:
                continue
            result.update(block)
        return result

    def _confirm(self, changed, elapsed):
        # A side change and a scroll can occur less than three seconds apart.
        # Keep the same pre-change picture, but test every qualifying start
        # against its own subsequent looks. Retain at most "after" cell sets.
        burst = self.burst
        looks = burst["looks"]
        picture = burst["picture"]
        outside = len(changed - burst["around"])
        looks.append((elapsed, outside, set(changed)))
        if len(looks) < self.after:
            return None
        seen = {}
        for _, _, look in looks:
            for i in look:
                seen[i] = seen.get(i, 0) + 1
        playing = {i for i, n in seen.items() if n * 2 >= self.after}
        kept = len(playing & picture) / len(picture)
        event = {"kind": "moved" if kept < 0.3 else "around",
                 "at_seconds": round(burst["at"], 1), "kept": round(kept, 2)}
        self.burst = None
        if kept >= 0.3:
            # A confirmed continuation settles only the first observation.
            # Advance the learner by that one look, then replay the pending
            # window in order. Each later burst sees only its own past.
            # Otherwise a provisional four-look mask can remain frozen for
            # the entire recording, mistaking a pan's last frame for a scroll.
            start = burst["start"]
            # Preserve the already confirmed provisional core until the
            # regular half-window test takes over. One partial frame must
            # not erase the only evidence of a player during warmup.
            if self.ticks < self.warm:
                self.provisional = picture
            # A single viewport flash is weak evidence. Measure the actual
            # margin after adding the same one-cell edge used for detection,
            # including for cropped watches. Admit a pan to the edge only
            # when the new motion persists in consecutive observations.
            border = dilate(start, self.size, self.cell)
            if self.inside is not None:
                border &= self.inside
            if self.viewport - len(border) >= self.least:
                self._learn(self._attached(picture, start))
            elif len(looks) >= 2:
                continuing = start & looks[0][2] & looks[1][2]
                if len(continuing - burst["around"]) >= self.least:
                    self._learn(self._attached(picture, continuing))
            for at, _, look in looks:
                self.feed(look, at)
            return event

        # After a confirmed loss, move the boundary only along a continuous
        # run of visible playback. A remnant or a growing margin must never
        # keep restarting the confirmation clock.
        next_start = None
        if not burst.get("deferred"):
            for index, (at, amount, look) in enumerate(looks):
                if len(look & picture) / len(picture) < 0.3:
                    break
                if amount >= self.least:
                    next_start = index, at
        if next_start is not None:
            index, at = next_start
            self.burst = {**burst, "at": at, "start": looks[index][2], "looks": looks[index + 1:], "deferred": True}
            return None
        event["plays_now"] = bool(playing)
        # A caller recording through the transition needs a new baseline.
        self.counts, self.ticks = {}, 0
        self.provisional = set()
        self.recent = ()
        return event

    def feed(self, changed, elapsed):
        recent = self.recent
        if self.burst is not None:
            return self._confirm(changed, elapsed)
        picture = self.picture()
        if len(picture) >= self.least:
            # the picture's rectangles and one cell around them: its flat parts change seldom and are still the picture
            around = set()
            # Distinguish evidence of continuing play from the footprint
            # of the player. Alternating flanks are inside the video even
            # when only its center changes on every look. Include a flank
            # only when it recurs and touches an established playing area.
            # Do not turn an earlier full-page load into a permanent border.
            # Only the added flanks need recent motion, never the known core.
            growth = {i for i in set().union(*recent[-2:])
                      if self.counts.get(i, 0) >= max(2, self.ticks // 2)}
            # While picture() still requires every look, separated regions
            # of the same player can recur before the stable core reaches
            # them. Let played() bridge its normal small gaps for these
            # frequent cells only. Never train on this estimate of extent.
            prewarm = self._early_regions(picture, growth)
            # Consecutive motion may have filled a previously static part
            # of the player long before it reaches half the whole recording.
            if len(recent) >= 3:
                sustained = recent[-1] & recent[-2] & recent[-3]
                if not picture.isdisjoint(sustained):
                    growth.update(sustained)
            # A pan can revisit the same patch less often than the active
            # center. Require motion in both halves of the last warm window,
            # twice in the latter half. A departed loading screen or a single
            # scroll cannot supply those observations. This only informs
            # extent, never the cells used to confirm continued play.
            if len(recent) == 8:
                early = set().union(*recent[:4])
                late = {}
                for look in recent[4:]:
                    for i in look & early:
                        late[i] = late.get(i, 0) + 1
                growth.update(i for i, n in late.items() if n >= 2)
            extent = dict.fromkeys(picture | prewarm | self._attached(picture, growth), 2)
            for area in played(extent, self.size, self.cell):
                rect = (area["x"], area["y"], area["x"] + area["width"], area["y"] + area["height"])
                if picture.isdisjoint(cells_in(rect, self.size, self.cell)):
                    continue
                around |= cells_in((rect[0] - self.cell, rect[1] - self.cell, rect[2] + self.cell,
                                    rect[3] + self.cell), self.size, self.cell)
            outside = len(changed - around)
            if outside >= self.least:
                self.burst = {"at": elapsed, "start": set(changed), "picture": picture, "around": around, "looks": []}
                return None
        self._learn(changed)
        return None

    def _learn(self, changed):
        self.recent = (*self.recent[-7:], set(changed))
        self.ticks += 1
        if self.ticks >= self.warm:
            self.provisional.clear()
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
    import coordinate_mapping
    sheet = Image.new("RGB", (sum(im.width for im in scaled) + gap * (len(scaled) - 1), height), (24, 24, 24))
    x, placed = 0, []
    for n, (im, own) in enumerate(zip(scaled, [im for im in images if im.height])):
        sheet.paste(im, (x, 0))
        placed.append((own, (x, 0), im.size, f"look {n + 1}"))
        x += im.width + gap
    # each look's tile: its own stamp (where the spot is on the screen, when it was seen), drawn where it is
    return coordinate_mapping.stamped(sheet, {"tiles": coordinate_mapping.compose(sheet.size, placed)})
