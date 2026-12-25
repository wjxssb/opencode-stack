"""Measured motion: what moves on a picture, where, how fast, and where it jumps — measured, not inferred by a model.

One tracker for the live stream (attend.Watcher feeds it each frame it looks at) and for recordings (``from_clip``
decodes a span at its own frame rate and feeds the same tracker), so live events and history agree.

How it works, with nothing specific to any one test: a background model (OpenCV MOG2, learning slowly) separates what
moves from what stays; connected regions of the foreground are the objects of a frame; tracks follow them with a
constant-velocity prediction. An object found far from where its track predicted, while a track of similar size went
missing in the same frame, is a jump (a teleport), not a new object; a track that is not found coasts on its prediction
for a while (occlusion) and is reacquired when an object shows up on its path. Every event carries its times, positions
and the numbers that decided it, in source pixels, marked ``measured``.
"""
from __future__ import annotations

import math
import subprocess
import time

try:
    import cv2
    import numpy as np
except ImportError:  # the gateway's own python has both; a host without them gets episodes without tracks
    cv2 = np = None

WIDTH = 320                  # working width (px); positions are reported in the source's own pixels
MIN_AREA = 0.0006            # an object covers at least this share of the picture
MAX_AREA = 0.5               # ... and at most this (more is a scene change, not an object)
LOST_S = 1.2                 # a track not found this long is lost (until then it coasts: occlusion)
GATE = 0.09                  # a match is within this share of the picture's diagonal of the prediction (or 3 steps)
JUMP_STEPS = 4.0             # a move this many times the track's usual step (and past the gate) is a jump
SIZE_RATIO = 1.8             # areas within this ratio are "the same size" for a jump or a reacquisition
COLOUR_DE = 28.0             # a mean colour change this large (Lab distance) is an appearance change
HISTORY_S = 30.0             # a track's path is kept this long
CONFIRM = 4                  # a track speaks (appeared, occluded, lost, jumped) once seen in this many frames
ABS_MIN = 20                 # ... and differs from the background by at least this much (0-255, any channel): a
                             # drifting low-contrast texture is not an object
RATE, RATE_WARM = 0.003, 0.01   # background learning per frame (normal; during the first WARM_S)
WARM_S = 3.0                 # the background is learnt faster for this long (a starting picture's objects fade out)
MERGE = 1.4                  # a centre that moves with the area changing this much is a merge or split, not a move
FLICKER_N, FLICKER_S = 3, 1.0     # this many short-lived appearances at one spot within this long is a flicker
SPAN = 0.9                   # a region spanning this share of the picture's width or height is structure, not an object
FROZEN_DIFF = 8              # a frame none of whose pixels (working size, grey) differ by more than this from the one
                             # before repeats it: nothing was drawn (a repeat grabbed or encoded twice is pixel-identical)
STALL_S = 0.2                # a picture with moving things that repeats itself this long, then moves on, is a stall
HELD_PX = 1.0                # a moving thing whose matched centre moves less than this (working px) is held still
CATCH_UP = 1.5               # ... and, held, then found as far as its own speed over the hold (times this): it caught up
COAST_JUMP_S = 0.5           # a track hidden this long or less can still be found to have jumped
OCCUPIED = 0.3               # a track's predicted box this full of foreground: it is still there (merged), not gone
SHAPE_RATIO = 1.5            # a jump keeps its shape: box width and height each within this ratio (a progress ring that
                             # empties, or a blob that splits off another, changes shape; a teleported thing does not)
REPRIME_AT = (1.0, 2.0, 4.0, 8.0) # seconds after the first look: the background is learnt again from the median of frames
SAMPLE_S = 0.2               # ... sampled this often since the start. A first second's median keeps a big, slow thing
                             # (a 3D object crossing a third of the screen in a second) as background: its ghost was
                             # then "occluded" and "reacquired" over and over, and a jump during that went unseen
                             # (2026-12-10, WebGL cube 0/3 on the live path, 3/3 on the recording)
STILL_PX_S = 20.0            # a track that never moved faster than this (source px/s) is still: after a re-learnt
                             # background it is dropped silently when it is no longer there (it was the ghost)


def available():
    return cv2 is not None


class Track:
    __slots__ = ("id", "mask", "box", "c", "v", "area", "lab", "first", "last", "path", "steps", "coasting", "events", "hits", "said", "speed_said", "blinks", "lab_jitter", "relearnt", "held_since", "held_speed", "held_v", "moves", "dts")

    def __init__(self, tid, ob, t):
        self.id, self.box, self.c, self.area, self.lab = tid, ob["box"], ob["c"], ob["area"], ob["lab"]
        self.mask = ob.get("mask")
        self.v = (0.0, 0.0)
        self.first = self.last = t
        self.path = [(t, *ob["c"], False)]
        self.steps = []          # recent per-second speeds while matched (px/s, working pixels)
        self.moves = []          # ... and per drawn frame (px): free of how the frames were stamped
        self.dts = []            # ... and the time between them (s)
        self.coasting = False
        self.events = 0
        self.hits = 1
        self.speed_said = -1e9
        self.blinks = []         # times it was found again after missing a frame or a few (a flicker)
        self.said = False        # its occlusion was reported (so its reacquisition is)
        self.lab_jitter = 0.0    # how much its own colour changes frame to frame (a rotating, many-coloured thing: a lot)
        self.relearnt = False    # the background was learnt again while it lived
        self.held_since = None   # a moving thing standing still since (its renderer stalled while others drew)
        self.held_speed = self.held_v = None    # its usual speed and velocity when it stopped

    @property
    def confirmed(self):
        return self.hits >= CONFIRM

    def predict(self, t):
        dt = t - self.last
        return (self.c[0] + self.v[0] * dt, self.c[1] + self.v[1] * dt)

    def still(self, scale):
        """Never seen moving (its fastest matched step, in source px/s, under STILL_PX_S)."""
        return not self.steps or max(self.steps) * scale < STILL_PX_S

    def usual_move(self):
        """Median displacement per drawn frame (working px), or None before there are enough."""
        if len(self.moves) < 3:
            return None
        s = sorted(self.moves[-30:])
        return s[len(s) // 2]

    def usual_dt(self):
        if len(self.dts) < 3:
            return None
        s = sorted(self.dts[-30:])
        return s[len(s) // 2]

    def usual_speed(self):
        if len(self.steps) < 3:
            return None
        s = sorted(self.steps[-30:])
        return s[len(s) // 2]


def _background_median(frames):
    """Exact uint8 temporal median. Limit the stack to a strip of rows,
    skipping the per-channel sort entirely where the screen didn't change."""
    first = frames[0]
    rows = max(1, (512 * 1024) // (first[0].nbytes * len(frames)))
    out = np.empty_like(first)
    for y in range(0, len(first), rows):
        block = np.stack([frame[y:y + rows] for frame in frames])
        low = block.min(axis=0)
        changed = low != block.max(axis=0)
        if changed.any():
            low[changed] = np.median(block[:, changed], axis=0, overwrite_input=True).astype(np.uint8)
        out[y:y + rows] = low
    return out


def _anchored(tr, ob):
    """A shrinking outline can move its centroid without its pixels moving.
    Compare coincidence in place with coincidence under the proposed move.
    Only the preceding visible track has a corresponding previous mask."""
    x, y, w, h = ob["box"]
    ox, oy, ow, oh = tr.box
    if tr.coasting or x >= ox + ow or ox >= x + w or y >= oy + oh or oy >= y + h:
        return False

    # The background inside a ring can itself contain a moving object.
    # Compare the connected components, never the whole boxes.
    prev, fg = tr.mask, ob.get("mask")
    if prev is None or fg is None:
        return False

    def common(dx, dy):
        left, top = max(x, ox + dx), max(y, oy + dy)
        right, bottom = min(x + w, ox + ow + dx), min(y + h, oy + oh + dy)
        if left >= right or top >= bottom:
            return 0
        current = fg[top - y:bottom - y, left - x:right - x]
        earlier = prev[top - oy - dy:bottom - oy - dy, left - ox - dx:right - ox - dx]
        return np.count_nonzero(current & earlier)

    kept = common(0, 0)
    smaller = min(np.count_nonzero(fg), np.count_nonzero(prev))
    if not kept or kept < 0.65 * smaller:
        return False
    dx, dy = (round(b - a) for a, b in zip(tr.c, ob["c"]))
    return kept > common(dx, dy)


class Tracker:
    """Feed frames in time order: ``step(rgb, t)`` returns the events of that frame."""

    def __init__(self, size, source=None):
        self.size = tuple(size)                    # the source's own (w, h)
        self.source = source
        self.bg = cv2.createBackgroundSubtractorMOG2(history=240, varThreshold=24, detectShadows=False)
        # an object becomes background only once its own mode holds 30% of the weight: ~3 s still at the normal rate
        # (at the default 90% a thing still for a fifth of a second, a ball at the top of its bounce, was absorbed)
        self.bg.setBackgroundRatio(0.7)
        self.tracks = {}
        self.next_id = 1
        self.scale = None                          # source px per working px
        self.frames = 0
        self.kernel = np.ones((3, 3), np.uint8)
        self.ms = []
        self.t_first, self.warm = None, True
        self.primed = False
        self.prime_frames = []
        self._owned_prime = False
        self.t_prev, self.dt = None, None
        self.births = []                           # (t, x, y) of new, short-lived objects: flicker
        self.flicker_said = []
        self.bgi = None
        self.born = None                           # objects there from the first look are not "appeared"
        self.samples = []                          # (t, frame) every SAMPLE_S since the first look, for re-learning
        self.reprimed = 0                          # how many of REPRIME_AT have been done
        self.prev_fg = None                        # the previous frame's foreground (a jump lands on empty ground)
        self.fg = None
        self.thumb = None                          # the previous frame, small and grey: is this one a repeat?
        self.frozen_since = None                   # the time of the first repeated frame of a freeze
        self.drawn_prev = None                     # the time of the previous frame that was drawn (not a repeat)

    def prime(self, frames):
        """Start the background from the per-pixel median of frames spread over time, so that nothing that moves
        is taken for background (learnt from a first frame, every object's starting place became a phantom that
        later 'vanished')."""
        if not frames:
            return
        self._owned_prime = False
        self.prime_frames = list(frames)[::max(1, len(frames) // 8)]
        med = _background_median(frames)
        for _ in range(3):
            self.bg.apply(med, learningRate=1.0 if _ == 0 else 0.5)
        self.frames = max(self.frames, 2)
        self.bgi = None
        self.primed = True

    def _freeze(self, rgb, t):
        """False for a frame that repeats the previous one; a 'stall' event when a freeze of moving things ends
        (the renderer stopped drawing, then went on: a visible hitch, measured); else None."""
        # every channel, not luminance: red (255,0,0) and green (0,130,0) are one grey, and a thing that changed colour
        # was drawn (Codex round 32 on #101: the colour change was taken for a repeat and never measured)
        # Against the last frame that was drawn, not the last one seen: a slow fade changes a few levels a frame, and
        # compared frame to frame it would never be drawn at all (Codex round 36 on #101). A repeat keeps the reference.
        g = np.array(rgb, copy=True)
        prev = self.thumb
        if prev is None or prev.shape != g.shape or self.frames < 2:
            self.thumb = g
            return None
        if int(cv2.absdiff(g, prev).max()) <= FROZEN_DIFF:
            if self.frozen_since is None:
                self.frozen_since = t
            return False
        self.thumb = g
        if self.frozen_since is None:
            return None
        since, self.frozen_since = self.frozen_since, None
        moving = [tr for tr in self.tracks.values() if tr.confirmed and not tr.still(self.scale)]
        last = max((tr.last for tr in self.tracks.values()), default=since)
        if not moving or t - last < STALL_S:
            return None
        return {"type": "stall", "track": None, "t": round(t, 3), "source": self.source, "basis": "measured",
                "from": round(last, 3), "duration_s": round(t - last, 3), "moving_tracks": [tr.id for tr in moving],
                "note": "the picture did not change while things were moving, then went on (frames repeated)"}

    def _clear_vacated(self, med, recent, rgb):
        """A first-frame object can leave a static foreground hole. Repair only
        holes where independent later samples show the surrounding surface
        continuously across the entire old object. A new stationary foreground,
        a textured surface or an occlusion is not evidence of such a hole.
        """
        if len(recent) < 3:
            return
        h, w = med.shape[:2]
        for tr in self.tracks.values():
            if not tr.confirmed or tr.coasting or tr.mask is None or not tr.still(self.scale):
                continue
            x, y, bw, bh = tr.box
            if x + bw > w or y + bh > h or tr.mask.shape != (bh, bw):
                continue
            box = np.s_[y:y + bh, x:x + bw]
            # At an edge use only complete sides, with supporting pixels on
            # both axes. Never treat the clipped side as background evidence.
            left, right = x >= 2, x + bw + 2 <= w
            top, bottom = y >= 2, y + bh + 2 <= h
            if not ((left or right) and (top or bottom)):
                continue
            area = np.s_[max(0, y - 2):y + bh + 2, max(0, x - 2):x + bw + 2]
            last = rgb[area]
            surface = np.broadcast_to(last[0, 0], last.shape)
            if cv2.norm(last, surface, cv2.NORM_INF) >= ABS_MIN:
                continue
            # Keep the pre-existing surround. A whole panel changing colour
            # does not establish that a particular object has disappeared.
            old = med[area]
            if any(ok and cv2.norm(a, b, cv2.NORM_INF) >= ABS_MIN for ok, a, b in (
                    (top, old[0], last[0]), (bottom, old[-1], last[-1]),
                    (left, old[:, 0], last[:, 0]), (right, old[:, -1], last[:, -1]))):
                continue
            if any(cv2.norm(f[area], surface, cv2.NORM_INF) >= ABS_MIN for f in recent[-3:]):
                continue
            if cv2.norm(med[box], rgb[box], cv2.NORM_INF) < ABS_MIN:
                continue
            replacement = rgb[box][tr.mask]
            med[box][tr.mask] = replacement
            # The old track will be gone next time. Carry this correction
            # through every later relearn, without altering caller-owned pixels.
            if not self._owned_prime:
                self.prime_frames = [f.copy() for f in self.prime_frames]
                self._owned_prime = True
            for frame in self.prime_frames:
                if frame.shape == rgb.shape:
                    frame[box][tr.mask] = replacement

    def _relearn(self, rgb, t):
        """Learn the background again from a longer stretch (REPRIME_AT): the median of frames sampled since the
        start, so a big, slow thing that sat in the first second's median is not kept as a ghost. Tracks that never
        moved and are not there any more after it were that ghost: they go without an event."""
        if not self.primed or self.reprimed >= len(REPRIME_AT):
            return
        since = t - self.t_first
        if not self.samples or t - self.samples[-1][0] >= SAMPLE_S:
            self.samples.append((t, rgb))
        if since < REPRIME_AT[self.reprimed]:
            return
        # After a freeze, one new estimate covers every missed deadline.
        while self.reprimed < len(REPRIME_AT) and since >= REPRIME_AT[self.reprimed]:
            self.reprimed += 1
        recent = [f for _, f in self.samples if f.shape == rgb.shape]
        frames = [f for f in getattr(self, "prime_frames", []) if f.shape == rgb.shape] + recent
        if self.reprimed >= len(REPRIME_AT):
            self.samples = []
            self.prime_frames = []
        if len(frames) < 5:
            return
        med = _background_median(frames[::max(1, len(frames) // 40)])
        self._clear_vacated(med, recent, rgb)
        self.bg.apply(med, learningRate=1.0)
        for _ in range(2):
            self.bg.apply(med, learningRate=0.5)
        self.bgi = None
        for tr in self.tracks.values():
            tr.relearnt = True

    # ------------------------------------------------------------ objects of one frame
    def objects(self, rgb):
        h, w = rgb.shape[:2]
        if self.frames < 2:
            self.bg.apply(rgb, learningRate=1.0 if self.frames == 0 else 0.5)
            return []
        fg = self.bg.apply(rgb, learningRate=RATE_WARM if self.warm else RATE)
        if self.bgi is None or self.frames % 4 == 0:
            self.bgi = self.bg.getBackgroundImage()
        bgi = self.bgi
        if bgi is not None and bgi.shape == rgb.shape:
            fg[cv2.absdiff(rgb, bgi).max(axis=2) < ABS_MIN] = 0
        fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, self.kernel)
        fg = cv2.dilate(fg, self.kernel, iterations=2)
        self.fg = fg
        n, labels, stats, cents = cv2.connectedComponentsWithStats(fg, connectivity=8)
        total = float(w * h)
        lab = None
        out = []
        for i in range(1, n):
            x, y, bw, bh, area = stats[i]
            if area < MIN_AREA * total or area > MAX_AREA * total or bw >= SPAN * w or bh >= SPAN * h:
                continue
            if lab is None:
                lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
            mask = labels[y:y + bh, x:x + bw] == i
            col = lab[y:y + bh, x:x + bw][mask].mean(axis=0)
            out.append({"box": (int(x), int(y), int(bw), int(bh)), "c": (float(cents[i][0]), float(cents[i][1])),
                        "area": float(area), "mask": mask, "lab": tuple(float(v) for v in col)})
        return out

    # ------------------------------------------------------------ one frame
    def step(self, rgb, t):
        t0 = time.perf_counter()
        if self.t_first is None:
            self.t_first = t
        if self.t_prev is not None and t > self.t_prev:
            d = t - self.t_prev
            self.dt = d if self.dt is None else 0.9 * self.dt + 0.1 * d
        self.t_prev = t
        self.warm = t - self.t_first < WARM_S and not self.primed
        h, w = rgb.shape[:2]
        self.scale = self.size[0] / float(w)
        stall = self._freeze(rgb, t)
        if stall is False:
            return self._repeated(t)    # nothing was drawn, so nothing moved (the next drawn frame's time step spans
                                        # the freeze, and a thing that moved on meanwhile is not taken for a jump)
        self._relearn(rgb, t)
        obs = self.objects(rgb)
        self.frames += 1
        diag = math.hypot(w, h)
        events = [stall] if stall else []
        live = [tr for tr in self.tracks.values()]
        # 1. match by distance to the prediction (gated), similar size
        pairs = []
        for ti, tr in enumerate(live):
            p = tr.predict(t)
            us = tr.usual_speed() or 0.0
            gate = max(GATE * diag, 3.0 * us * max(t - tr.last, 1e-3))
            for oi, ob in enumerate(obs):
                d = math.hypot(ob["c"][0] - p[0], ob["c"][1] - p[1])
                if d <= gate and _ratio(ob["area"], tr.area) <= SIZE_RATIO * 1.5:
                    de = _de(ob["lab"], tr.lab)
                    if tr.coasting and de > max(COLOUR_DE, 3.0 * tr.lab_jitter):
                        continue        # a hidden thing of a steady colour is taken again only by something of that colour
                    pairs.append((d / gate + 0.3 * math.log(_ratio(ob["area"], tr.area)) + 0.2 * de / COLOUR_DE, ti, oi))
        pairs.sort()
        used_t, used_o, matched = set(), set(), []
        for _, ti, oi in pairs:
            if ti in used_t or oi in used_o:
                continue
            used_t.add(ti)
            used_o.add(oi)
            matched.append((live[ti], obs[oi]))
        missing = [tr for i, tr in enumerate(live) if i not in used_t]
        new = [ob for i, ob in enumerate(obs) if i not in used_o]
        # 2. a track gone and an object of its size far away, in the same frame: a jump
        jumps = []
        for tr in sorted(missing, key=lambda tr: -tr.area):
            # a hidden track (merged with another thing, or behind one) can still be sent away: within COAST_JUMP_S
            # of going missing it is judged like a visible one (2026-12-10: a disc merged with a progress ring was
            # teleported while hidden, and its jump went unseen)
            if not tr.confirmed or (tr.coasting and t - tr.last > COAST_JUMP_S):
                continue
            # still something where it should be (merged with, or split by, another object): not gone, not a jump.
            # Judged on the foreground itself, not on boxes (a ring's box covers its empty middle)
            p = tr.predict(t)
            if self._occupied(p, tr.box) > OCCUPIED:
                continue
            best = None
            # beyond where it could have got to (the matching gate): a thing found inside it was not matched only
            # for its size, or was another thing passing (a still ghost "jumping" onto a disc going by, 114 px off)
            reach = max(GATE * diag, 3.0 * (tr.usual_speed() or 0.0) * max(t - tr.last, tr.usual_dt() or 0.0, 1e-3))
            for ob in new:
                r = _ratio(ob["area"], tr.area)
                # far from where it was too: a prediction thrown off (a merged blob's centroid) is no teleport
                # (2026-12-10, WebGL clean under CPU load: re-finds 20-37 px from the last place, 660 px off a
                # velocity learnt from a merge, were told as four jumps)
                if (r <= SIZE_RATIO and (best is None or r < best[0]) and math.hypot(ob["c"][0] - p[0], ob["c"][1] - p[1]) > reach
                        and math.hypot(ob["c"][0] - tr.c[0], ob["c"][1] - tr.c[1]) > reach and self._same_thing(tr, ob)):
                    best = (r, ob)
            if best is not None:
                new.remove(best[1])
                jumps.append((tr, best[1]))
        for tr, ob in jumps:
            missing.remove(tr)
            events.append(self._jump(tr, ob, t))
            self._update(tr, ob, t, jumped=True)
        # 3. matched: update; a step far beyond the usual is a jump too (an object that moves in the gate's range)
        for tr, ob in matched:
            dt = max(t - tr.last, 1e-3)
            # missing from the previous DRAWN frame (a repeated frame shows nothing new, so it is no absence)
            if self.drawn_prev is not None and tr.last < self.drawn_prev - 1e-6 and dt <= 0.2:
                tr.blinks = [b for b in tr.blinks if t - b <= FLICKER_S] + [t]
                said = any(math.hypot(x - ob["c"][0], y - ob["c"][1]) <= 0.04 * diag and t - ts < 1.5 for ts, x, y in self.flicker_said)
                if len(tr.blinks) >= FLICKER_N and not said:
                    self.flicker_said.append((t, ob["c"][0], ob["c"][1]))
                    events.append({"type": "flicker", "track": tr.id, "t": round(t, 3), "source": self.source,
                                   "basis": "measured", "at": self.px(ob["c"]), "box": self.box(ob["box"]),
                                   "since": round(tr.blinks[0], 3), "appearances": len(tr.blinks)})
            d = math.hypot(ob["c"][0] - tr.c[0], ob["c"][1] - tr.c[1])
            us = tr.usual_speed()
            if tr.coasting and tr.said:
                events.append(self._event("reacquired", tr, t, at=self.px(ob["c"]), gap_s=round(t - tr.last, 3),
                                          predicted=self.px(tr.predict(t)),
                                          off_prediction_px=round(self.scale * math.hypot(ob["c"][0] - tr.predict(t)[0],
                                                                                         ob["c"][1] - tr.predict(t)[1]), 1)))
            caught = self._caught_up(tr, ob, t, d, diag)
            if tr.coasting:
                tr.coasting = tr.said = False
            elif caught is not None:
                events.append(caught)
            elif (tr.confirmed and len(tr.steps) >= 6 and us is not None
                  # a frame stamped sooner than this thing's usual frame interval is a timing artefact (frames
                  # captured unevenly under load), not faster motion; and the move itself must be far beyond its
                  # usual move per drawn frame, whatever the stamps say (2026-12-10: 63-81 px moves 26-43 ms apart
                  # were told as jumps; the teleports were 356-360 px)
                  and d / max(dt, tr.usual_dt() or 0.0) > JUMP_STEPS * max(us, 8.0)
                  and d > JUMP_STEPS * max(tr.usual_move() or 0.0, 1.0)
                  and not tr.still(self.scale)          # a still thing "moving" at once onto a passing one is that one
                  and d > 0.04 * diag and _ratio(ob["area"], tr.area) <= MERGE and self._same_thing(tr, ob)):
                events.append(self._jump(tr, ob, t))
            de = _de(ob["lab"], tr.lab)
            if de > COLOUR_DE and tr.confirmed and t - tr.first >= 0.5:     # a colour of its own first
                events.append(self._event("appearance", tr, t, at=self.px(ob["c"]), colour_change=round(de, 1),
                                          lab_before=[round(v) for v in tr.lab], lab_after=[round(v) for v in ob["lab"]]))
            self._update(tr, ob, t)
            sc = self._speed_change(tr, t) if tr.confirmed else None
            if sc:
                events.append(sc)
            if tr.hits == CONFIRM and tr.first > self.born:
                events.append(self._event("appeared", tr, t, since=round(tr.first, 3), at=self.px(ob["c"]), box=self.box(ob["box"])))
        # 4. missing: coast (occlusion) or lose; an unconfirmed speck just goes
        for tr in missing:
            self._missing(tr, t, events)
        # 5. new objects (a spot where short-lived things keep appearing is a flicker)
        for ob in new:
            self.births.append((t, ob["c"][0], ob["c"][1]))
        self.births = [b for b in self.births if t - b[0] <= FLICKER_S]
        for ob in new:
            near = [b for b in self.births if math.hypot(b[1] - ob["c"][0], b[2] - ob["c"][1]) <= 0.04 * diag]
            said = any(math.hypot(x - ob["c"][0], y - ob["c"][1]) <= 0.04 * diag and t - ts < 1.5 for ts, x, y in self.flicker_said)
            if len(near) >= FLICKER_N and not said:
                self.flicker_said.append((t, ob["c"][0], ob["c"][1]))
                events.append({"type": "flicker", "track": None, "t": round(t, 3), "source": self.source, "basis": "measured",
                               "at": self.px(ob["c"]), "box": self.box(ob["box"]), "since": round(near[0][0], 3),
                               "appearances": len(near)})
        self.flicker_said = [f for f in self.flicker_said if t - f[0] < 5]
        for ob in new:
            tr = Track(self.next_id, ob, t)
            self.next_id += 1
            self.tracks[tr.id] = tr
            if self.born is None:
                self.born = t
        self.prev_fg = self.fg
        self.drawn_prev = t
        self.ms.append((time.perf_counter() - t0) * 1000)
        del self.ms[:-200]
        return events

    def _missing(self, tr, t, events):
        """A track not found: coast (occlusion) or lose; an unconfirmed speck just goes."""
        if tr.relearnt and tr.still(self.scale) and not tr.coasting:
            del self.tracks[tr.id]          # the ghost of a first background, gone with the re-learnt one
            return
        if not tr.confirmed:
            if t - tr.last > 0.2:
                del self.tracks[tr.id]
            return
        tr.coasting = True
        if not tr.said and t - tr.last >= 0.1:
            tr.said = True
            events.append(self._event("occluded", tr, t, since=round(tr.last, 3), predicted=self.px(tr.predict(t))))
        elif t - tr.last > LOST_S:
            events.append(self._event("lost", tr, t, last_seen=round(tr.last, 3), at=self.px(tr.c)))
            del self.tracks[tr.id]

    def _repeated(self, t):
        """A repeated frame shows what the last drawn one showed: no motion is measured, but time goes on for what it
        shows (Codex round 32 on #101: on a screen that then stood still a new thing never confirmed, and a thing gone
        just before never became lost). A thing in that frame is seen again: an unconfirmed one gains a sighting and,
        confirmed, is said to appear (its place and time stay those of the drawn frame). One missing from it goes on
        coasting toward lost."""
        events = []
        shown = self.drawn_prev
        for tr in list(self.tracks.values()):
            if shown is not None and abs(tr.last - shown) < 1e-6 and not tr.coasting:
                if not tr.confirmed:
                    tr.hits += 1
                    if tr.hits == CONFIRM and self.born is not None and tr.first > self.born:
                        events.append(self._event("appeared", tr, t, since=round(tr.first, 3), at=self.px(tr.c), box=self.box(tr.box)))
            else:
                self._missing(tr, t, events)
        return events

    def _occupied(self, p, box):
        """Share of foreground in a box of the track's size centred on p (this frame)."""
        if self.fg is None:
            return 0.0
        h, w = self.fg.shape[:2]
        bw, bh = max(2, box[2]), max(2, box[3])
        x0, y0 = int(max(0, p[0] - bw / 2)), int(max(0, p[1] - bh / 2))
        x1, y1 = int(min(w, p[0] + bw / 2)), int(min(h, p[1] + bh / 2))
        if x1 <= x0 or y1 <= y0:
            return 0.0
        return float(np.count_nonzero(self.fg[y0:y1, x0:x1])) / ((x1 - x0) * (y1 - y0))

    def _same_thing(self, tr, ob):
        """Could this object be the track's own thing, moved at once? Its shape (box width and height) and its colour
        (beyond what the track's own colour does from frame to frame) are kept, and it lands where nothing was in
        the previous frame other than the track itself: otherwise it is another thing (a ghost of the first
        background meeting a real object, a ring that empties, a blob split from a merge), not a jump."""
        if _shape(ob["box"], tr.box) > SHAPE_RATIO:
            return False
        if _de(ob["lab"], tr.lab) > max(COLOUR_DE, 3.0 * tr.lab_jitter):
            return False
        if self.prev_fg is None or self.prev_fg.shape[:2] != (self.fg.shape[:2] if self.fg is not None else None):
            return True
        x, y, w, h = ob["box"]
        if _anchored(tr, ob):
            return False
        land = self.prev_fg[y:y + h, x:x + w].copy()
        ox, oy, ow, oh = tr.box                           # the track's own pixels last frame do not count
        ax, ay = max(ox - x, 0), max(oy - y, 0)
        land[ay:max(ay, oy + oh - y), ax:max(ax, ox + ow - x)] = 0
        return land.size == 0 or np.count_nonzero(land) <= 0.25 * land.size

    def _caught_up(self, tr, ob, t, d, diag):
        """A moving thing held still for a while that then moves on by about what its own speed covers over the hold,
        the way it was going: its drawing stalled while the rest of the picture went on (2026-12-10, WebGL and GTK
        under CPU load: the canvas stopped for 0.3-0.9 s and caught up 82-108 px, told as a jump). A local stall,
        measured; never a jump."""
        if tr.held_since is None or not tr.held_speed or tr.held_v is None or t - tr.held_since < STALL_S / 2:
            return None
        span = t - tr.held_since
        dx, dy = ob["c"][0] - tr.c[0], ob["c"][1] - tr.c[1]
        if d > CATCH_UP * tr.held_speed * span + GATE * diag or dx * tr.held_v[0] + dy * tr.held_v[1] <= 0:
            return None
        return self._event("stall", tr, t, at=self.px(ob["c"]), frm=self.px(tr.c), held_from=round(tr.held_since, 3),
                           duration_s=round(span, 3), caught_up_px=round(self.scale * d, 1),
                           note="this thing stood still while the rest of the picture went on, then caught up the "
                                "way it was going (its drawing stalled: a visible hitch, measured; not a jump)")

    def _update(self, tr, ob, t, jumped=False):
        dt = max(t - tr.last, 1e-3)
        moved = math.hypot(ob["c"][0] - tr.c[0], ob["c"][1] - tr.c[1])
        if jumped or moved >= HELD_PX or tr.still(self.scale):
            tr.held_since = None
        elif tr.held_since is None:
            tr.held_since, tr.held_speed, tr.held_v = tr.last, tr.usual_speed(), tr.v
        if not jumped:
            vx, vy = (ob["c"][0] - tr.c[0]) / dt, (ob["c"][1] - tr.c[1]) / dt
            us = tr.usual_speed()
            # a step far beyond the usual that was no jump (a merge or split moved the centroid, two frames stamped
            # close together under load) is no motion to predict with; it is still counted as a step
            if us is None or math.hypot(vx, vy) <= JUMP_STEPS * max(us, 8.0):
                tr.v = (0.5 * tr.v[0] + 0.5 * vx, 0.5 * tr.v[1] + 0.5 * vy)
            tr.steps.append(math.hypot(vx, vy))
            del tr.steps[:-60]
            tr.moves.append(moved)
            del tr.moves[:-60]
            tr.dts.append(dt)
            del tr.dts[:-60]
        tr.box, tr.c, tr.area = ob["box"], ob["c"], 0.7 * tr.area + 0.3 * ob["area"]
        tr.mask = ob.get("mask")
        tr.lab_jitter = 0.8 * tr.lab_jitter + 0.2 * _de(ob["lab"], tr.lab)
        tr.lab = ob["lab"]
        tr.last = t
        tr.hits += 1
        tr.path.append((t, *ob["c"], jumped))
        while tr.path and t - tr.path[0][0] > HISTORY_S:
            tr.path.pop(0)

    def _speed_change(self, tr, t, recent_s=1.0, base_s=2.0, factor=2.0):
        """A sustained change of speed: the last second against the two before (path speeds, jumps left out): a
        ball slowing at the top of its bounce is not one, an animation now running three times as fast is."""
        if t - tr.speed_said < 1.0 or t - tr.first < recent_s + base_s:
            return None
        def speed(a, b):
            pts = [p for p in tr.path if a <= p[0] <= b]
            if len(pts) < 4:
                return None
            moved = sum(math.hypot(q[1] - p[1], q[2] - p[2]) for p, q in zip(pts, pts[1:]) if not q[3])
            return moved / max(pts[-1][0] - pts[0][0], 1e-3)
        now, before = speed(t - recent_s, t), speed(t - recent_s - base_s, t - recent_s)
        if not now or not before or max(now, before) * self.scale < 30:
            return None
        ratio = now / before
        if ratio >= factor or ratio <= 1 / factor:
            tr.speed_said = t
            return self._event("speed_change", tr, t, at=self.px(tr.c), window=[round(t - recent_s - base_s, 3), round(t, 3)], speed_before_px_s=round(self.scale * before, 1),
                               speed_now_px_s=round(self.scale * now, 1), ratio=round(ratio, 2))
        return None

    def _jump(self, tr, ob, t):
        p = tr.predict(t)
        d = math.hypot(ob["c"][0] - tr.c[0], ob["c"][1] - tr.c[1])
        us = tr.usual_speed()
        return self._event("jump", tr, t, frm=self.px(tr.c), to=self.px(ob["c"]), predicted=self.px(p),
                           distance_px=round(self.scale * d, 1), dt_s=round(t - tr.last, 3),
                           usual_speed_px_s=round(self.scale * us, 1) if us is not None else None,
                           direction_deg=round(math.degrees(math.atan2(ob["c"][1] - tr.c[1], ob["c"][0] - tr.c[0])), 1),
                           colour_change=round(_de(ob["lab"], tr.lab), 1), box=self.box(ob["box"]),
                           area_ratio=round(_ratio(ob["area"], tr.area), 2), shape_ratio=round(_shape(ob["box"], tr.box), 2),
                           box_before=self.box(tr.box), colour_jitter=round(tr.lab_jitter, 1), hits=tr.hits)

    def _event(self, kind, tr, t, **data):
        tr.events += 1
        return {"type": kind, "track": tr.id, "t": round(t, 3), "source": self.source, "basis": "measured", **data}

    def px(self, c):
        return [round(c[0] * self.scale), round(c[1] * self.scale)]

    def box(self, b):
        s = self.scale
        return [round(b[0] * s), round(b[1] * s), round(b[2] * s), round(b[3] * s)]

    # ------------------------------------------------------------ summaries
    def summary(self, t0, t1, max_points=12):
        """The tracks seen in [t0, t1]: path (thinned), speed, direction, in source pixels."""
        out = []
        for tr in self.tracks.values():
            pts = [p for p in tr.path if t0 <= p[0] <= t1]
            if len(pts) < 2:
                continue
            step = max(1, len(pts) // max_points)
            thin = pts[::step] + ([pts[-1]] if (len(pts) - 1) % step else [])
            dist = sum(math.hypot(b[1] - a[1], b[2] - a[2]) for a, b in zip(pts, pts[1:]) if not b[3])
            span = pts[-1][0] - pts[0][0]
            turns = []
            for a, b, c in zip(pts, pts[3:], pts[6:]):
                v1, v2 = (b[1] - a[1], b[2] - a[2]), (c[1] - b[1], c[2] - b[2])
                n1, n2 = math.hypot(*v1), math.hypot(*v2)
                if n1 > 2 and n2 > 2 and (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2) < -0.5:
                    if not turns or b[0] - turns[-1] > 0.4:
                        turns.append(round(b[0], 2))
            out.append({"track": tr.id, "from": round(pts[0][0], 3), "to": round(pts[-1][0], 3), "turns_at": turns[:12],
                        "path": [[round(p[0], 2), *self.px(p[1:3])] for p in thin],
                        "jumps_at": [round(p[0], 3) for p in pts if p[3]],
                        "speed_px_s": round(self.scale * dist / span, 1) if span > 0 else 0.0,
                        "net_direction_deg": round(math.degrees(math.atan2(pts[-1][2] - pts[0][2], pts[-1][1] - pts[0][1])), 1),
                        "box": self.box(tr.box), "basis": "measured"})
        return out


def _inside(p, box, pad):
    x, y, w, h = box
    return x - pad <= p[0] <= x + w + pad and y - pad <= p[1] <= y + h + pad


def _shape(a, b):
    """How different two boxes' shapes are: the larger of the width and height ratios (1 = same shape and size)."""
    return max(_ratio(a[2], b[2]), _ratio(a[3], b[3]))


def _ratio(a, b):
    return max(a, b) / max(min(a, b), 1e-6)


def _de(a, b):
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def rgb_of_jpeg(jpeg, width=WIDTH):
    """A JPEG at about the working width as an RGB array (decoded at a reduced scale: ~1 ms for 1280 px)."""
    from PIL import Image
    import io
    img = Image.open(io.BytesIO(jpeg))
    size = img.size
    img.draft("RGB", (width, max(1, width * size[1] // size[0])))
    img = img.convert("RGB")
    if img.size[0] > width * 1.5:
        img = img.resize((width, max(1, width * img.size[1] // img.size[0])))
    return size, np.asarray(img)


def from_clip(path, t0=0.0, fps=None, width=WIDTH, max_s=120.0, timeout=300):
    """Run the tracker over a recording at its own frame rate (or fps): events and track summaries, times as
    t0 + the frame's own time in the file."""
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height,avg_frame_rate", "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=60).stdout.strip().split(",")
    W, H = int(probe[0]), int(probe[1])
    num, _, den = probe[2].partition("/")
    rate = float(num) / float(den or 1) if float(num or 0) else 30.0
    rate = min(rate, fps) if fps else rate
    if not available():          # as promised above: episodes without tracks, said so, instead of a crash
        return {"events": [], "tracks": [], "frames": 0, "rate": rate, "size": [W, H], "ms_p50": None,
                "tracker": "unavailable: OpenCV (cv2) is not installed for the gateway's python"}
    h = max(2, int(round(width * H / W / 2)) * 2)
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-t", str(max_s), "-vf", f"fps={rate},scale={width}:{h}",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.run(cmd, capture_output=True, timeout=timeout).stdout
    n = len(raw) // (width * h * 3)
    tr = Tracker((W, H))
    events = []
    frame = lambda k: np.frombuffer(raw, np.uint8, width * h * 3, k * width * h * 3).reshape(h, width, 3)
    if n >= 5:
        tr.prime([frame(k) for k in range(0, n, max(1, n // 15))])
    for k in range(n):
        frame = np.frombuffer(raw, np.uint8, width * h * 3, k * width * h * 3).reshape(h, width, 3)
        events.extend(tr.step(frame, t0 + k / rate))
    return {"events": events, "tracks": tr.summary(t0, t0 + n / rate + 1), "frames": n, "rate": rate,
            "size": [W, H], "ms_p50": sorted(tr.ms)[len(tr.ms) // 2] if tr.ms else None}
