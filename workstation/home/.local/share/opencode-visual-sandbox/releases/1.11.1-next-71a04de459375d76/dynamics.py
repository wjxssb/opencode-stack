"""What happened on a sandbox's screen in the seconds after an input, beyond the settled screenshot.

A step's result is the screen once it is quiet for a moment. What appears and goes again after that moment (an error
dialog shown for 200 ms, a toast, a loading state that ends) is in no screenshot the agent sees: 2026-12-09, the
target picture "click Submit → Loading at 0.2 s → an error dialog at 0.5 s → gone at 0.7 s → page as before at 1.0 s":
the settle loop is quiet after Loading and returns at ~0.45 s, the dialog comes later, the next screenshot shows the
page as before, and the step reads as a success.

The frames are the session recording's own (replay.seal decodes the seconds around a step, small and grey: no
second capture of the screen). `events()` reads them per tile as a run of stable states; a state that comes back to the one before it is something
that appeared and vanished (A B A), one that keeps alternating blinks (reported apart, never as an event), and a
change at the very end means something is still moving (an animation, a long load, a video).

Nothing here decides what the agent does: it says what happened, when, where (source pixels), with the original
pixels of the moment, and whether the time course itself needs continuous perception (`temporal_reasons`).
"""
from __future__ import annotations

import math

REDUCE = 8              # small frames are the screen / 8 (1600x1000 -> 200x125)
TILE = 6                # small-frame pixels per tile side (48 source px)
PIX = 14                # grey levels for one small pixel to count as changed (the recording is crf 20 4:4:4:
                        # a pale loading box on a pale page differs by ~12-20)
SHARE = 0.12            # share of a tile's small pixels changed: the tile changed
BLINK_S = 1.5           # alternation that goes on this long is blinking; shorter is a sequence of states
SAME_S = 0.07           # two changes this close in time are the same moment (two frames at 30 fps)
MOVING_S = 1.5          # the last seconds of a span in which repeated change means: still moving
MAX_S = 6.0             # a step's span after its input that is read (replay.POST after it returned)


def small(image):
    """The small colour frame the analysis reads (colour: a pale blue banner on a pale grey page is all but equal in
    grey, 12 levels, and 22 apart in red)."""
    g = image.convert("RGB")
    return g.reduce(REDUCE) if REDUCE > 1 else g


def delta(a, b):
    """Per small pixel, the largest of the three channel differences (one band)."""
    from PIL import ImageChops
    r, g, b2 = ImageChops.difference(a, b).split()
    return ImageChops.lighter(ImageChops.lighter(r, g), b2)


def tile_grid(size):
    w, h = size
    return (w + TILE - 1) // TILE, (h + TILE - 1) // TILE


def differs(a, b, tile, grid_w):
    """Whether two small frames differ in one tile."""
    tx, ty = tile % grid_w, tile // grid_w
    box = (tx * TILE, ty * TILE, min(a.width, (tx + 1) * TILE), min(a.height, (ty + 1) * TILE))
    d = delta(a.crop(box), b.crop(box)).tobytes()
    n = len(d)
    if not n:
        return False
    changed = sum(1 for v in d if v > PIX)
    return changed >= max(1, SHARE * n)


def changed_tiles(a, b):
    """The tiles where two small frames differ (fast path: the whole-frame difference first)."""
    diff = delta(a, b).point(lambda v: 255 if v > PIX else 0)
    if not diff.getbbox():
        return set()
    gw, gh = tile_grid(a.size)
    counts = diff.reduce(TILE) if TILE > 1 else diff      # mean of 0/255 per tile = share * 255
    out = set()
    for i, v in enumerate(counts.getdata()):
        if v >= SHARE * 255:
            out.add(i)
    return out


def states_of(frames, tile, grid_w):
    """A tile's history as stable states: [(first frame, last frame, representative frame index)]."""
    runs = [[0, 0, 0]]
    for k in range(1, len(frames)):
        rep = runs[-1][2]
        if differs(frames[rep], frames[k], tile, grid_w):
            runs.append([k, k, k])
        else:
            runs[-1][1] = k
    return runs


def boxes_touch(a, b):
    """Whether two tile sets' bounding boxes overlap or touch: a dialog's text and its border are one appearance."""
    ax0, ax1 = min(x for x, _ in a), max(x for x, _ in a)
    ay0, ay1 = min(y for _, y in a), max(y for _, y in a)
    bx0, bx1 = min(x for x, _ in b), max(x for x, _ in b)
    by0, by1 = min(y for _, y in b), max(y for _, y in b)
    return ax0 <= bx1 + 1 and bx0 <= ax1 + 1 and ay0 <= by1 + 1 and by0 <= ay1 + 1


def events(frames, times, size, t0=None):
    """What appeared and vanished, what blinks, what is still moving, and what changed for good, from small frames and
    their times. size: the source screen (w, h). Regions are [x, y, w, h] in source pixels; times in seconds from t0
    (the input), or from the first frame."""
    if len(frames) < 3:
        return {"frames": len(frames), "events": [], "blinking": [], "lasting": [], "still_moving": False, "moving": []}
    t0 = times[0] if t0 is None else t0
    gw, gh = tile_grid(frames[0].size)
    sx, sy = size[0] / frames[0].width, size[1] / frames[0].height
    # only tiles that changed at all are read state by state
    touched = set()
    for k in range(1, len(frames)):
        touched |= changed_tiles(frames[k - 1], frames[k])
    flashes, blinks, lasting, moving, late_times = [], set(), set(), set(), {}
    last = len(frames) - 1
    for tile in touched:
        runs = states_of(frames, tile, gw)
        if len(runs) < 2:
            continue
        tail = times[-1] - MOVING_S
        late = [times[r[0]] for r in runs[1:] if times[r[0]] >= tail]
        if late:
            moving.add(tile)                        # changed in the last MOVING_S; judged as a whole below
            late_times[tile] = late
        returns = [i for i in range(1, len(runs) - 1)
                   if not differs(frames[runs[i - 1][2]], frames[runs[i + 1][2]], tile, gw)]
        if len(returns) >= 3 and times[runs[returns[-1]][0]] - times[runs[returns[0]][0]] >= BLINK_S:
            blinks.add(tile)                        # A B A B A B going on: a caret, a spinner, a clock colon
            continue
        # A B C B A: the dialog over the loading state. Each B that came back is folded into the state around it and
        # the history read again, so the loading state that ended is found too (nested, never double-counted).
        runs = [list(r) for r in runs]
        while True:
            i = next((i for i in range(1, len(runs) - 1)
                      if not differs(frames[runs[i - 1][2]], frames[runs[i + 1][2]], tile, gw)), None)
            if i is None:
                break
            flashes.append((tile, runs[i][0], runs[i][1]))
            runs[i - 1][1] = runs[i + 1][1]
            del runs[i:i + 2]
        if not differs(frames[0], frames[-1], tile, gw):
            continue
        lasting.add(tile)
    # still moving: change kept coming over the last MOVING_S somewhere (a thing that moves crosses each tile in a
    # moment), not a single short fade or a toast that appeared at the end; blinking is not motion
    lt = sorted(t for tile, ts in late_times.items() if tile not in blinks for t in ts)
    if not (len(lt) >= 3 and lt[-1] - lt[0] >= MOVING_S / 2):
        moving = set()

    # times, not frame counts: a recording that drops repeated frames has frames up to a second apart
    def st(i):
        return times[i]

    def en(i):
        return times[min(i + 1, len(times) - 1)]

    def near(x, y):
        return abs(x - y) <= SAME_S

    # tiles that flashed together (overlapping in time, touching in space) are one event
    flashes.sort(key=lambda f: (f[1], f[0]))
    groups = []
    for tile, a, b in flashes:
        tx, ty = tile % gw, tile // gw
        for g in groups:
            # the same appearance: begins and ends with the group (one frame either way), and touches it
            if near(st(a), st(g["a"])) and near(en(b), en(g["b"])) and any(abs(tx - x) <= 1 and abs(ty - y) <= 1 for x, y in g["tiles"]):
                g["tiles"].add((tx, ty)); g["a"], g["b"] = min(g["a"], a), max(g["b"], b)
                break
        else:
            groups.append({"tiles": {(tx, ty)}, "a": a, "b": b})
    # groups that touch after growing are merged once more
    merged = True
    while merged:
        merged = False
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                g, h = groups[i], groups[j]
                if near(st(g["a"]), st(h["a"])) and near(en(g["b"]), en(h["b"])) and boxes_touch(g["tiles"], h["tiles"]):
                    g["tiles"] |= h["tiles"]; g["a"], g["b"] = min(g["a"], h["a"]), max(g["b"], h["b"])
                    del groups[j]; merged = True
                    break
            if merged:
                break

    # one appearance seen in pieces: the same place before and after something covered it for a moment (the loading
    # banner under the dialog: 0.2-0.5 and 0.7-1.0), and its stray tiles over the same span
    def bbox(g):
        xs, ys = [x for x, _ in g["tiles"]], [y for _, y in g["tiles"]]
        return min(xs), min(ys), max(xs), max(ys)
    merged = True
    while merged:
        merged = False
        for i in range(len(groups)):
            for j in range(len(groups)):
                if i == j:
                    continue
                g, h = groups[i], groups[j]
                same_place = bbox(g) == bbox(h) and g["b"] < h["a"] and any(
                    o is not g and o is not h and st(o["a"]) <= en(g["b"]) + SAME_S and en(o["b"]) >= st(h["a"]) - SAME_S
                    for o in groups)
                stray = len(h["tiles"]) <= 2 and len(g["tiles"]) > len(h["tiles"]) and boxes_touch(g["tiles"], h["tiles"]) \
                    and st(h["a"]) >= st(g["a"]) - SAME_S and en(h["b"]) <= en(g["b"]) + SAME_S
                if same_place or stray:
                    g["tiles"] |= h["tiles"]; g["a"], g["b"] = min(g["a"], h["a"]), max(g["b"], h["b"])
                    del groups[j]; merged = True
                    break
            if merged:
                break

    def region(tiles):
        xs, ys = [x for x, _ in tiles], [y for _, y in tiles]
        x0, y0 = min(xs) * TILE * sx, min(ys) * TILE * sy
        x1, y1 = min(size[0], (max(xs) + 1) * TILE * sx), min(size[1], (max(ys) + 1) * TILE * sy)
        return [round(x0), round(y0), round(x1 - x0), round(y1 - y0)]

    def spans(tileset):
        out, seen = [], set()
        for t in tileset:
            if t in seen:
                continue
            stack, comp = [t], set()
            seen.add(t)
            while stack:
                c = stack.pop(); comp.add((c % gw, c // gw))
                for n in (c - 1, c + 1, c - gw, c + gw, c - gw - 1, c - gw + 1, c + gw - 1, c + gw + 1):
                    if n in tileset and n not in seen and abs(n % gw - c % gw) <= 1:
                        seen.add(n); stack.append(n)
            out.append(region(comp))
        return sorted(out, key=lambda r: -r[2] * r[3])

    ev = []
    for g in groups:
        if len(g["tiles"]) < 2 and (g["b"] - g["a"]) < 1 and en(g["b"]) - st(g["a"]) < 0.1:
            continue                                # one tile for one frame: noise, not an event
        a, b = g["a"], g["b"]
        shown_from, shown_to = times[a] - t0, (times[b + 1] if b + 1 < len(times) else times[b]) - t0
        peak = (a + b) // 2
        ev.append({"kind": "appeared_and_vanished", "from_s": round(shown_from, 2), "to_s": round(shown_to, 2),
                   "shown_ms": round((shown_to - shown_from) * 1000), "region": region(g["tiles"]),
                   "tiles": len(g["tiles"]), "frame": peak})
    ev.sort(key=lambda e: (-e["tiles"], e["from_s"]))
    return {"frames": len(frames), "seconds": round(times[-1] - t0, 2), "events": ev[:6],
            "blinking": spans(blinks)[:4], "lasting": spans(lasting - blinks)[:4],
            "still_moving": bool(moving - blinks), "moving": spans(moving - blinks)[:3]}


def records(value):
    return value if isinstance(value, (tuple, list)) else ()


def pixel_box(value):
    return (isinstance(value, (tuple, list)) and len(value) == 4
            and all(type(v) in (int, float) and -(2**31) <= v < 2**31 and math.isfinite(v) for v in value)
            and value[2] > 0 and value[3] > 0)


def journal_summary(value):
    """Read current and legacy summaries without treating a flag as a list of boxes."""
    d = value if isinstance(value, dict) else {}
    def boxes(key):
        for item in records(d.get(key)):
            box = item.get("region") if isinstance(item, dict) else item
            if pixel_box(box):
                yield box
    moving = list(boxes("moving")) + list(boxes("still_moving"))
    flag = d.get("still_moving")
    state = True if moving else flag if isinstance(flag, bool) else None
    events = []
    for raw in records(d.get("events")):
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        crop = item.get("crop")
        if (not isinstance(crop, dict) or not isinstance(crop.get("sha256"), str)
                or (crop.get("geometry") and not isinstance(crop["geometry"], dict))):
            item.pop("crop", None)
        events.append(item)
    return {**d, "moving": moving, "still_moving": state, "events": events,
            "blinking": list(boxes("blinking")), "lasting": list(boxes("lasting"))}


def has_event(clip):
    d = journal_summary(clip.get("dynamics"))
    return bool(d["events"] or d["still_moving"] or d["blinking"] or d.get("error")
                or clip.get("temporal") or clip.get("error"))


def timed_event(e):
    return (all(type(e.get(k)) in (int, float) and abs(e[k]) < 2**31 for k in ("from_s", "to_s"))
            and e["from_s"] <= e["to_s"])


def temporal_reasons(summary, tool=None, sound=False):
    """Why the time course itself (not one picture) needs a continuous look, from what was measured, never from the
    model's say-so. Empty: the settled screenshot and the crops of what flashed are enough (Qwen's own sight)."""
    out = []
    if summary.get("still_moving") and summary.get("seconds", 0) >= MAX_S - 0.5:
        out.append("the picture was still moving when the watch ended (an animation, a long load or a video)")
    if len(summary.get("events") or []) >= 2:
        out.append(f"{len(summary['events'])} short-lived changes in a row")
    if tool in ("sandbox_drag",) and (summary.get("events") or summary.get("still_moving")):
        out.append("a drag whose course changed the picture")
    if sound:
        out.append("the program made a sound")
    return out
