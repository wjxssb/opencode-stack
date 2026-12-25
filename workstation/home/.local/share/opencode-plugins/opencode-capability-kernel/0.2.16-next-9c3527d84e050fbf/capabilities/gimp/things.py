"""Hills and trees as a brush makes them: from a few points to the washes and strokes of brushwork.py.

Why: left to give every point of a mountain itself, the model drew a triangle and filled it evenly with short strokes, which reads as fur (2026-12-23,
"paint me a landscape by hand"). It saw that, took it back and could do no better: what was missing was not sight but how such a thing is built. It says
where the crest runs or where the trunk stands; ridges, the side in shade, the way strokes hang on a slope and the way boughs divide come from here.
"""
from __future__ import annotations

import math

import numpy as np

import brushwork as bw
from animals import animal
from brushwork import line, wander
from flowers import flower
from faces import face
from people import figure, hand

LIGHT = {"left": 1.0, "right": -1.0}                  # the side that lies in shade


def crest_of(points, step: float, rough: float) -> np.ndarray:
    """The upper line of a hill from left to right: of an outline that comes back below, only the way over the top."""
    p = np.asarray(points, float)
    a, b = int(p[:, 0].argmin()), int(p[:, 0].argmax())
    if a > b:
        p, a, b = p[::-1], len(p) - 1 - a, len(p) - 1 - b
    over, back = p[a:b + 1], np.vstack([p[b:], p[:a + 1]])[::-1]
    top = back if len(back) > 2 and back[:, 1].mean() < over[:, 1].mean() else over
    path = line(top, step, rough=rough)
    # a line that hangs over itself has no height to hang strokes on
    return path[np.r_[True, path[1:, 0] > np.maximum.accumulate(path[:, 0])[:-1]]]


def ragged(points, step: float, amount: float, rng) -> np.ndarray:
    """A crest through the points with shoulders and notches of its own: three points become a mountain, thirty stay what they were."""
    path = crest_of(points, step, 0)
    run = np.r_[0, np.cumsum(np.hypot(*np.diff(path, axis=0).T))]
    for part in (0.16, 0.07, 0.03):
        knots = max(3, int(1 / part) + 1)
        at = np.sort(np.r_[0, rng.uniform(0, 1, knots), 1]) * run[-1]
        up = rng.uniform(-1, 1, knots + 2) * amount * (part / 0.16) ** 0.75
        up[[0, -1]] = 0
        path = path + np.stack([np.zeros(len(path)), np.interp(run, at, up)], 1)
    return crest_of(wander(path, 0.35 * amount), step, 0)


def hanging(crest, *, high, width, dense, shade, foot, floor, rng) -> list:
    """The strokes that hang from a crest on the slopes below it: [(points, strength)]. Close where the side lies in shade, few in the light; in
    bundles with paper between them; none where the foot goes into mist."""
    out = []
    run = np.r_[0, np.cumsum(np.hypot(*np.diff(crest, axis=0).T))]
    slope = np.gradient(crest[:, 1], np.maximum(crest[:, 0], np.arange(len(crest)) * 1e-6 + crest[0, 0]))
    at, wave, phase = 0.0, rng.uniform(2.5, 5) * 6.28 / max(run[-1], 1), rng.uniform(0, 6.28)
    while at < run[-1]:
        x, y, lean = (float(np.interp(at, run, v)) for v in (crest[:, 0], crest[:, 1], slope))
        dark = 0.5 + 0.5 * math.tanh(1.6 * lean * shade)                       # 1 on the side in shade, 0 in the light
        at += width * rng.uniform(0.9, 2.6) / max(0.15, dense * (0.35 + 0.9 * dark))
        if math.sin(at * wave + phase) + rng.normal(0, 0.35) < 0.35 - 1.1 * dark:
            continue
        side, down = math.copysign(1, lean) * min(1.0, 0.25 + 0.5 * abs(lean)), rng.exponential(0.16) * high
        long = high * rng.uniform(0.10, 0.30) * (0.7 + 0.5 * dark)
        u = np.linspace(0, 1, 5)
        mark = np.stack([x + side * (0.45 * down + long * (0.55 * u - 0.2 * u * u)), y + down + 0.02 * high + long * u], 1)
        d = (mark[2, 1] - y) / max(1.0, foot(x) - y)
        if d < 0.9 and rng.random() > d ** 1.4 and mark[0, 1] > floor(mark[0, 0]) + width:
            out.append((mark, float((1 - 0.7 * d) * rng.uniform(0.45, 1.0) * (0.55 + 0.5 * dark))))
    return out


def hill(o: dict, rng) -> list:
    """Far to near within itself: the body, then block before block down its ridges (a painter's piled rocks), each hiding what is behind it, dark under its
    own crest and paper at its foot."""
    p = np.asarray(o["points"], float)
    wide = float(np.ptp(p[:, 0]))
    foot = float(o["foot"]) if o.get("foot") is not None else max(float(p[:, 1].max()), float(p[:, 1].min()) + 0.35 * wide)
    high = max(8.0, foot - float(p[:, 1].min()))
    unit = min(high, 0.8 * wide)
    rough = float(o["rough"]) if o.get("rough") is not None else 0.07 * unit
    crest = ragged(p, max(2.0, wide / 400), rough, rng)
    ink, ground, strong, detail = o.get("color") or "#33343a", o.get("ground") or "#f3ecdc", float(o.get("opacity", 0.8)), float(o.get("detail", 0.7))
    shade = LIGHT[o.get("light") or "left"]
    width = float(o.get("size") or max(1.3, 0.0065 * unit))
    over = lambda x: float(np.interp(x, crest[:, 0], crest[:, 1]))
    ends = (float(crest[0, 0]), 0, float(crest[-1, 0]), 1e9, 0.10 * wide)            # its two ends go into mist as its foot does
    ops = []

    def block(top, base, k, whole=False):
        """One mass: what it hides, its tone, its side in shade, the strokes on it and its line."""
        tall, broad = base - float(top[:, 1].min()), float(np.ptp(top[:, 0]))
        here = {"do": "wash", "straight": True, "edge": "soft", "edge_width": 1.2, "fade": "down", "fade_to": 0.0, "within": ends}
        around = [*top[::2].tolist(), [float(top[-1, 0]) - 0.3 * broad * (not whole), base], [float(top[0, 0]) + 0.3 * broad * (not whole), base]]
        ops.append({**here, "points": around, "color": ground, "opacity": 1.0 if whole else 0.92, "mottle": 0.0})
        ops.append({**here, "points": around, "color": ink, "opacity": (0.34 if whole else 0.30) * strong * k, "mottle": 0.5})
        # dark under the crest on the side away from the light, so that the mass turns
        i = int(top[:, 1].argmin())
        dark = top[max(0, i - len(top) // 10):] if shade > 0 else top[:min(len(top), i + len(top) // 10) + 1]
        if len(dark) > 6:
            deep = 0.42 * tall * np.sin(np.linspace(0.5, 2.9, len(dark)))
            low = dark + np.stack([-0.25 * shade * deep, deep], 1)
            ops.append({**here, "points": [*dark[::2].tolist(), *low[::-2].tolist()], "color": ink, "opacity": 0.36 * strong * k, "edge_width": max(2.0, 0.045 * tall), "fade_to": 0.15, "mottle": 0.6})
        if detail > 0:
            for mark, f in hanging(top, high=tall, width=width, dense=detail * (0.5 if whole else 0.9), shade=shade, foot=lambda x: base, floor=over, rng=rng):
                ops.append({"do": "stroke", "points": mark.tolist(), "color": ink, "brush": "ink-brush" if rng.random() < 0.6 else "dry-brush",
                            "size": width * rng.uniform(0.7, 1.4), "opacity": float(np.clip(0.75 * strong * k * f, 0.05, 1)), "pressure": [0.1, 0.8, 0.75, 0.5, 0.25, 0.03]})
        if not whole and detail < 0.25:                # far away nothing is drawn, it is only laid in
            return
        held = np.clip(0.45 + 0.2 * np.interp(np.linspace(0, 1, 40), np.linspace(0, 1, 17), rng.standard_normal(17)), 0.05, 0.85)
        held *= np.interp(np.linspace(0, 1, 40), [0, 0.15, 0.8, 1], [0, 1, 1, 0] if not whole else [0.1, 1, 1, 0.1])
        ops.append({"do": "stroke", "points": top[::2].tolist(), "straight": True, "color": ink, "size": width * (1.3 + 1.5 * detail) * (1.2 if whole else 1.0),
                    "opacity": float(strong * (0.35 + 0.6 * detail) * (1 if whole else k)), "pressure": held.tolist()})

    block(crest, foot, 1.0, True)

    # Blocks down from each peak, turn by turn to the left and to the right, larger and lower as they come nearer.
    y = crest[:, 1]
    span = max(3, len(y) // 12)
    peaks = [i for i in range(span // 2, len(y) - span // 2) if y[i] == y[max(0, i - span):i + span + 1].min()] or [int(y.argmin())]
    blocks = []
    for i in sorted(peaks, key=lambda i: y[i])[:6]:
        drop, side = foot - y[i], rng.choice((-1.0, 1.0))
        x, at = float(crest[i, 0]), float(y[i]) + 0.10 * drop
        while at < y[i] + 0.72 * drop:
            u = (at - y[i]) / drop
            b = unit * (0.16 + 0.34 * u) * rng.uniform(0.7, 1.25)
            t = b * rng.uniform(0.7, 1.15) * (1.15 - 0.5 * u)
            cx = x + side * (0.35 + 0.5 * u) * b * rng.uniform(0.5, 1.2) + rng.normal(0, 0.05 * unit)
            if over(cx) + 0.03 * unit < at and crest[0, 0] + 0.3 * b < cx < crest[-1, 0] - 0.3 * b:
                lean = rng.uniform(-0.2, 0.2)
                blocks.append((at, cx, b, t, lean, u))
            side, at = -side, at + t * rng.uniform(0.32, 0.6)
    for at, cx, b, t, lean, u in sorted(blocks)[:26]:
        top = ragged([[cx - 0.5 * b, at + 0.62 * t], [cx - 0.33 * b, at + 0.25 * t], [cx + lean * b, at], [cx + 0.30 * b, at + 0.2 * t], [cx + 0.5 * b, at + 0.7 * t]],
                     max(1.5, b / 120), 0.10 * min(b, t), rng)
        top = top[[over(x) <= y for x, y in top]]
        if len(top) > 20:
            block(top, min(foot, at + 1.35 * t), float(np.clip(1.0 - 0.75 * u, 0.15, 1)))
    if detail >= 0.5:                                  # moss: in families along the crest
        for c in rng.integers(0, len(crest), max(3, int(9 * detail))):
            near = crest[np.clip(c + rng.normal(0, 7, rng.integers(3, 8)).astype(int), 0, len(crest) - 1)] + rng.normal(0, width, (1, 2)) - [0, 0.8 * width]
            ops.append({"do": "dots", "points": near.tolist(), "brush": "ink-rough", "color": ink, "size": width * 2.6, "opacity": strong, "vary": 0.7})
    return ops


def bough(root, way: float, long: float, thick: float, rng, *, bend=0.5, lift=0.0, joints=5) -> np.ndarray:
    """One limb from its root: it goes on in short pieces, each a little off the last, as wood that sought the light."""
    at, out = np.array(root, float), [np.array(root, float)]
    for k in range(joints):
        way = way + rng.normal(0, 0.42 * bend) + lift * (-math.pi / 2 - way) / joints
        at = at + np.array([math.cos(way), math.sin(way)]) * long / joints * rng.uniform(0.8, 1.2)
        out.append(at.copy())
    return line(np.array(out), max(1.5, thick / 3))


def tree(o: dict, rng) -> list:
    """Points: where the trunk runs, from the root up. The crown goes a little beyond its last point."""
    kind = o.get("kind") or "pine"
    p = np.asarray(o["points"], float)
    p = p if p[0, 1] >= p[-1, 1] else p[::-1]                              # a tree stands on its root
    tall = float(np.hypot(*(p[-1] - p[0]))) or 60.0
    ink, ground = o.get("color") or "#24231f", o.get("ground") or "#f3ecdc"
    green, strong, thick = o.get("color_to") or ink, float(o.get("opacity", 0.9)), float(o.get("size") or (0.02 if kind == "bamboo" else 0.075) * tall)
    ops: list = []

    def limb(path, a, b, tone=1.0):
        ops.append({"do": "stroke", "points": path[::2].tolist(), "straight": True, "color": ink, "size": a, "opacity": strong * tone,
                    "pressure": np.linspace(0.85, max(0.1, 0.85 * b / a), 8).tolist()})

    if kind == "bamboo":
        stalk = line(p, 3.0)
        run = np.r_[0, np.cumsum(np.hypot(*np.diff(stalk, axis=0).T))]
        cut = np.arange(0, run[-1], tall / rng.integers(7, 11))
        for a, b in zip(cut, cut[1:]):
            piece = stalk[(run >= a + 0.12 * thick) & (run <= b - 0.12 * thick)]
            if len(piece) > 3:
                ops.append({"do": "stroke", "points": piece.tolist(), "color": ink, "size": thick, "opacity": 0.55 * strong, "pressure": [0.85, 0.66, 0.62, 0.66, 0.85]})
        limb(stalk[run >= cut[-1]], 0.6 * thick, 1.0, 0.7)
        for a in cut[2:]:
            knot = np.array([np.interp(a, run, stalk[:, k]) for k in (0, 1)])
            side = rng.choice((-1, 1))
            twig = bough(knot, -math.pi / 2 + side * rng.uniform(0.5, 1.0), tall * rng.uniform(0.12, 0.26), thick / 4, rng, bend=0.3)
            limb(twig, max(1.2, 0.22 * thick), 0.8, 0.8)
            for q in (0.45, 0.7, 1.0):
                root = twig[min(len(twig) - 1, int(q * len(twig)))]
                for way in np.linspace(-0.7, 0.7, rng.integers(2, 5)) + math.pi / 2 - side * 0.45 + rng.normal(0, 0.15):       # leaves hang, point first
                    long = tall * rng.uniform(0.09, 0.16)
                    tip = root + np.array([math.cos(way), math.sin(way)]) * long
                    ops.append({"do": "stroke", "points": [root.tolist(), ((root + tip) / 2 + [0, -0.05 * long]).tolist(), tip.tolist()], "color": green, "size": long * 0.12,
                                "opacity": strong * rng.choice((0.45, 0.7, 1.0)), "pressure": [0.15, 0.9, 0.8, 0.45, 0.03]})
        return ops

    trunk = line(p if len(p) > 2 else bough(p[0], math.atan2(*(p[-1] - p[0])[::-1]), tall, thick, rng, bend=0.55 if kind == "pine" else 0.3)[::12], 3.0, rough=0.25 * thick)
    n = len(trunk)
    half = thick / 2 * np.linspace(1.0, 0.28, n) * (1 + 0.5 * np.exp(-np.linspace(0, 14, n)))
    along = np.gradient(trunk, axis=0)
    across = np.stack([-along[:, 1], along[:, 0]], 1) / np.maximum(np.hypot(*along.T), 1e-6)[:, None]
    left, right = trunk + across * half[:, None], trunk - across * half[:, None]

    # it holds on to the ground with roots, not with a straight cut
    toes = right[0] + (left[0] - right[0]) * np.linspace(-0.12, 1.12, 8)[:, None] - along[0] / max(np.hypot(*along[0]), 1e-6) * (thick * np.array([0.3, 0, 0.22, -0.05, 0.3, 0.02, 0.2, 0.35]) * rng.uniform(0.6, 1.2, 8))[:, None]

    def stem():
        round_ = {"do": "wash", "points": [*left[::3].tolist(), *right[::-3].tolist(), *toes.tolist()], "straight": True, "edge": "hard", "mottle": 0.5}
        ops.append({**round_, "color": ground, "opacity": 1.0, "mottle": 0})
        ops.append({**round_, "color": ink, "opacity": (0.8 if thick < 8 else 0.45) * strong})
        if thick < 8:
            return
        for edge, k in ((left, 1.0), (right, 0.8)):
            ops.append({"do": "stroke", "points": edge[::3].tolist(), "straight": True, "color": ink, "size": max(1.5, 0.13 * thick), "opacity": strong * k, "pressure": "wave"})
        for _ in range(int(2.2 * tall / thick)):                          # bark: short bent strokes, more of them on one side
            i, u = rng.integers(0, n - 1), rng.beta(2.2, 1.3)
            c, r = left[i] * u + right[i] * (1 - u), half[i] * rng.uniform(0.25, 0.6)
            a = np.linspace(0.3, 2.8, 5) + rng.normal(0, 0.3)
            ops.append({"do": "stroke", "points": (c + np.stack([np.cos(a) * r, np.sin(a) * r * 0.8], 1)).tolist(), "color": ink, "brush": "dry-brush" if rng.random() < 0.4 else "ink-brush",
                        "size": max(1.2, 0.07 * thick), "opacity": strong * rng.uniform(0.4, 0.9), "pressure": "taper"})

    if kind == "pine":
        pads, limbs = [], []
        side = rng.choice((-1, 1))
        for u in np.sort(np.r_[np.linspace(0.42, 0.92, 6) + rng.normal(0, 0.03, 6), 0.98]):
            i, side = min(n - 1, int(u * n)), -side
            long = tall * (0.52 - 0.3 * u) * rng.uniform(0.7, 1.2)
            # a pine's boughs reach out level or a little down, and turn up at the end
            path = bough(trunk[i], (0.15 if side > 0 else math.pi - 0.15) - side * rng.uniform(0.0, 0.5), long, thick / 4, rng, bend=0.4)
            limbs.append((path, 2 * half[i] * 0.55))
            for q in np.linspace(0.45, 1.0, 3 if long > 0.2 * tall else 2):
                c = path[min(len(path) - 1, int(q * (len(path) - 1)))]
                pads.append((c + [rng.normal(0, 0.02 * tall), -0.02 * tall], tall * rng.uniform(0.10, 0.16)))
        pads.append((trunk[-1] + [0, -0.03 * tall], 0.15 * tall))
        for path, a in limbs:
            limb(path, max(2.0, a), max(1.2, 0.25 * a))
        stem()
        for c, r in sorted(pads, key=lambda q: q[0][1]):                    # upper ones first: the lower stand before them
            a = np.linspace(0, 2 * math.pi, 14, endpoint=False)
            flat = np.stack([np.cos(a) * r, np.where(np.sin(a) > 0, 0.16, 0.42) * np.sin(a) * r], 1)
            ops.append({"do": "wash", "points": (c + flat).tolist(), "rough": 0.08 * r, "color": green, "opacity": 0.42 * strong, "edge": "soft", "edge_width": 0.07 * r, "mottle": 0.5})
            for row, (lift, tone) in enumerate(((0.30, 0.55), (0.12, 0.85), (-0.02, 1.0))):
                for x in np.linspace(-0.85, 0.85, 7 - row) + rng.normal(0, 0.05, 7 - row):
                    y = -lift * math.sqrt(max(0.05, 1 - x * x))
                    root = c + np.array([x * r, (y + 0.1) * r])
                    ops.append({"do": "stroke", "points": [root.tolist(), (root + [0.04 * r * x, -0.07 * r]).tolist()], "brush": "needles", "color": green,
                                "size": r * rng.uniform(0.42, 0.6), "opacity": strong * tone * rng.uniform(0.75, 1), "pressure": "even"})
        return ops

    tips = []

    def grow(root, way, long, a, depth):
        path = bough(root, way, long, a, rng, bend=0.32, lift=0.25 if kind != "willow" else 0.1)
        limb(path, max(1.0, a), max(0.8, 0.55 * a), 1.0 if a > 2 else 0.85)
        if depth == 0 or a < 0.9:
            tips.append(path[-1])
            return
        end = math.atan2(*(path[-1] - path[-4])[::-1])
        for k, turn in enumerate(rng.permutation([-1, 1]) * rng.uniform(0.3, 0.75, 2)):
            grow(path[-1] if k == 0 else path[int(len(path) * rng.uniform(0.55, 0.9))], end + turn, long * rng.uniform(0.62, 0.84), a * 0.62, depth - 1)
        if depth < 3:
            tips.append(path[len(path) // 2])

    first = 0.30 if kind == "bare" else 0.26
    for u, side in zip((0.55, 0.72, 0.86, 0.995, 0.995), (-1, 1, -1, 1, -0.4)):
        i = int(u * (n - 1))
        grow(trunk[i], -math.pi / 2 + side * rng.uniform(0.45, 0.95), tall * first * rng.uniform(0.8, 1.15), 2 * half[i] * 0.6, 4 if kind == "bare" else 3)
    stem()
    tips = np.array(tips)
    if kind == "willow":
        for t in tips[rng.permutation(len(tips))[:70]]:
            for _ in range(2):
                long, side = tall * rng.uniform(0.25, 0.55), rng.normal(0, 0.05 * tall)
                u = np.linspace(0, 1, 6)
                strand = t + np.stack([side * np.sqrt(u) + 0.03 * tall * u * u, long * u * u * 0.3 + long * u * 0.7], 1)
                strand = strand[strand[:, 1] < p[0, 1]]
                if len(strand) > 2:
                    ops.append({"do": "stroke", "points": strand.tolist(), "color": green, "brush": "ink-fine", "size": max(1.0, 0.004 * tall), "opacity": strong * 0.7, "pressure": "press"})
                    for q in np.vstack([strand[1:], (strand[1:] + strand[:-1]) / 2]):
                        leaf = np.array([rng.normal(0, 0.012), rng.uniform(0.02, 0.035)]) * tall
                        ops.append({"do": "stroke", "points": [q.tolist(), (q + leaf).tolist()], "color": green, "size": max(1.2, 0.008 * tall), "opacity": strong * rng.uniform(0.4, 0.9), "pressure": "taper"})
    if kind == "leafy":
        order = tips[np.argsort(tips[:, 1])]
        for t in order[::3]:                                               # masses first, light above and dark beneath, then leaf by leaf
            r, a = tall * rng.uniform(0.07, 0.12), np.linspace(0, 2 * math.pi, 10, endpoint=False)
            ops.append({"do": "wash", "points": (t + np.stack([np.cos(a) * r, 0.75 * np.sin(a) * r], 1)).tolist(), "rough": 0.2 * r, "color": green, "opacity": 0.22 * strong,
                        "edge": "soft", "edge_width": 0.15 * r, "mottle": 0.6})
        for t in order:
            for tone, low, m in ((0.45, -0.02, 9), (0.9, 0.02, 7)):
                near = t + rng.normal(0, 0.036 * tall, (m, 2)) * [1.15, 0.8] + [0, low * tall]
                ops.append({"do": "dots", "points": near.tolist(), "brush": "ink-rough" if tall > 150 else "ink-brush", "color": green, "size": max(2.0, 0.022 * tall), "opacity": strong * tone, "vary": 0.8})
    return ops


SUN = {"left": (-0.52, -0.62, 0.58), "right": (0.52, -0.62, 0.58)}


def runs(parts) -> list:
    """Every part as a run of circles. Told singly, a circle is a ball by itself, as two wheels were written five times; but haunch, belly and chest told one
    after another, each in the last, are one body: as balls they made a snowman of a cat (both 2026-12-24)."""
    out, single = [], False
    for part in parts:
        alone = isinstance(part, list) and len(part) == 3 and all(isinstance(v, (int, float)) for v in part)
        last = out[-1][-1] if single and alone else None
        if last and math.hypot(part[0] - last[0], part[1] - last[1]) < max(part[2], last[2]):
            out[-1].append(part)
        else:
            out.append([part] if alone else part)
        single = alone
    return out


def strung(part) -> np.ndarray:
    """The circles [x, y, r] of one part as a close row of them along a smooth line."""
    p = np.asarray(part, float).reshape(-1, 3)
    if len(p) == 1:
        return p
    run = np.r_[0, np.cumsum(np.hypot(*np.diff(p[:, :2], axis=0).T))]
    n = int(np.clip(run[-1] / max(1.0, 0.10 * max(4.0, p[:, 2].mean())), 2, 160))
    path = bw.spline(p[:, :2], max(1.0, run[-1] / n))
    at = np.r_[0, np.cumsum(np.hypot(*np.diff(path, axis=0).T))]
    near = [int(((path - q) ** 2).sum(1).argmin()) for q in p[:, :2]]
    near[0], near[-1] = 0, len(path) - 1
    return np.c_[path, np.interp(at, np.maximum.accumulate(at[near]) + np.arange(len(p)) * 1e-6, p[:, 2])]


def raised(o: dict, box) -> list:
    """How far each part stands out of the sheet, over the box: [(height, where its first circle joins what is there already, 0..1)], back to front."""
    x0, y0, x1, y1 = box
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
    out = []
    for part in o.get("parts") or []:
        row = strung(part)
        z = np.zeros(xx.shape, np.float32)
        for cx, cy, r in row:
            ax0, ay0, ax1, ay1 = (int(max(0, min(m, v))) for v, m in ((cx - r - x0, x1 - x0), (cy - r - y0, y1 - y0), (cx + r + 2 - x0, x1 - x0), (cy + r + 2 - y0, y1 - y0)))
            if ax1 > ax0 and ay1 > ay0:
                cut = np.s_[ay0:ay1, ax0:ax1]
                z[cut] = np.maximum(z[cut], np.sqrt(np.maximum(0, r * r - (xx[cut] - cx) ** 2 - (yy[cut] - cy) ** 2)))
        cx, cy, r = row[0]
        join = np.clip((np.hypot(xx - cx, yy - cy) - 0.75 * r) / max(1.0, 0.8 * r), 0, 1) if len(row) > 1 else np.ones_like(z)
        out.append((z, join))
    if o.get("points"):                                    # an outline swells between its edges
        m = bw.mask_of(line(o["points"], 2.0, rough=float(o.get("rough") or 0), straight=bool(o.get("straight")), closed=True), box)
        thick = math.sqrt(float(m.sum()) / math.pi)
        steps = [thick * k for k in (0.08, 0.16, 0.3, 0.5, 0.8)]
        d = sum(np.clip(2 * bw.blurred(m, r) - 1, 0, 1) for r in steps) / len(steps)
        out.insert(0, (np.sqrt(np.clip(1 - (1 - d) ** 2, 0, 1)) * thick * 0.8 * (m > 0.5), np.ones_like(m)))
    return out


def form(o: dict, rng) -> list:
    """A solid thing in the light, worked out as tones first and then painted with the brush that was asked for: washes over washes, dabs of oil, hatching.
    What gives a drawing of an apple, an arm or a horse its body is that one light falls on all of it; a model that sets every highlight and shadow itself
    has them come from everywhere, or leaves them out (2026-12-24: the cat, the girl and the pot asked for by hand)."""
    every = np.array([[c[0] + s * c[2], c[1] + t * c[2]] for part in o.get("parts") or [] for c in part for s in (-1, 1) for t in (-1, 1)] + [list(p) for p in o.get("points") or []], float)
    w, h = o["canvas"]
    pad = 6 + 0.03 * float(np.ptp(every, axis=0).max())
    box = (int(max(0, every[:, 0].min() - pad)), int(max(0, every[:, 1].min() - pad)), int(min(w, every[:, 0].max() + pad)), int(min(h, every[:, 1].max() + pad)))
    if box[2] - box[0] < 8 or box[3] - box[1] < 8:
        return []
    size = max(box[2] - box[0], box[3] - box[1])
    sun = np.array(SUN[o.get("light") or "left"])
    tone, cover, edges = None, np.zeros((box[3] - box[1], box[2] - box[0]), np.float32), []
    layers = raised(o, box)
    for z, join in layers:
        body = z > 0
        if not body.any():
            continue
        r = float(z.max())
        soft = bw.blurred(z, max(0.8, 0.05 * r))
        gy, gx = np.gradient(soft)
        long = np.sqrt(gx * gx + gy * gy + 1)
        lit = np.clip((-gx * sun[0] - gy * sun[1] + sun[2]) / long, 0, 1)
        back = np.clip((gx * sun[0] + gy * sun[1]) / long, 0, 1)                    # a little light comes back from the ground
        own = 0.10 + 0.90 * lit + 0.16 * back ** 2
        alpha = np.clip(bw.blurred(body.astype(np.float32), 0.7), 0, 1)
        if tone is None:
            tone = own
        else:
            here = alpha * join
            # its shadow on what is behind it, away from the light
            sx, sy = (int(round(-sun[k] * 0.22 * r)) for k in (0, 1))
            cast = np.roll(np.roll(bw.blurred(body.astype(np.float32), 0.14 * r), sy, 0), sx, 1) * np.clip(join.max(), 0, 1)
            tone = np.where(cover > 0.02, tone * (1 - 0.38 * cast * (1 - alpha)), own)
            tone = tone * (1 - here) + own * here + (own - tone) * (cover < 0.5) * (1 - here) * alpha
        cover = np.maximum(cover, alpha)
        edges.append((body, join, own))
    if tone is None:
        return []
    c = np.array(bw.rgb(o.get("color") or "#b9a58c"), np.float32)
    dark = np.array(bw.rgb(o["color_to"]), np.float32) if o.get("color_to") else c * np.array([0.40, 0.36, 0.46], np.float32)
    light = c + (1 - c) * 0.5
    t = tone[..., None]
    colours = np.where(t < 0.62, dark + (c - dark) * np.clip(t / 0.62, 0, 1) ** 0.9, c + (light - c) * np.clip((t - 0.62) / 0.38, 0, 1) ** 1.4).astype(np.float32)
    brush, strong, ops = o.get("brush") or "watercolor", float(o.get("opacity", 1.0)), []
    wet = brush in ("watercolor", "wash", "soft", "marker", "ink-brush", "ink-rough")                       # a loaded ink brush shades in washes and draws the contour; a pen hatches
    whole = np.zeros((h, w), np.float32)
    whole[box[1]:box[3], box[0]:box[2]] = cover
    if brush in bw.SKETCH:
        ops.append({"do": "tones", "box": box, "dark": (np.clip(1.02 - tone, 0, 1) ** 1.15 * 1.05 * cover).astype(np.float32), "color": o.get("color") or "#2b2927",
                    "brush": brush, "size": o.get("size"), "opacity": strong, "long": size})
    elif wet:
        # Water: a pale wash of the whole, then glaze over glaze where less light falls, the paper shining through. A marker: flat, with one hard shadow.
        flat = brush == "marker"
        seen, fine = whole > 0.5, 0.012 * size
        glaze = {"do": "wash", "straight": True, "shown": seen, "mottle": 0.0 if flat else 0.45}
        frame = [[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]]
        ops.append({**glaze, "points": frame, "edge": "hard", "color": o["ground"], "opacity": 1.0, "mottle": 0})      # nothing behind it shines through it
        ops.append({**glaze, "points": frame, "edge": "hard", "color": hexed(c), "opacity": strong if flat else 0.42 * strong})
        calm = bw.blurred(np.where(cover > 0.5, tone, 1).astype(np.float32), 0.006 * size)
        for least, colour, k in ([(0.44, c + (dark - c) * 0.55, 1.0)] if flat else [(0.86, c, 0.45), (0.66, c, 0.5), (0.47, c + (dark - c) * 0.6, 0.5), (0.30, dark, 0.5)]):
            ids = bw.patches(((calm < least) & (cover > 0.5)).astype(np.int32))
            for n in np.unique(ids):
                own = ids == n
                if own.sum() < 0.0015 * size * size or calm[own].mean() >= least:
                    continue
                way = bw.simpler(bw.rim(own), 0.8)
                if len(way) > 3:
                    ops.append({**glaze, "points": (way + box[:2]).round(1).tolist(), "color": hexed(colour), "opacity": k * strong, "edge": "hard" if flat else "soft", "edge_width": 0 if flat else fine})
    else:                                                                       # paint that covers: from broad dabs to fine ones
        ops.append({"do": "wash", "points": [[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]], "straight": True, "edge": "hard", "shown": whole > 0.5, "color": hexed(c), "opacity": strong, "mottle": 0.2})
        ops.append({"do": "tones", "box": box, "target": colours, "allowed": np.clip(3 * bw.blurred(cover, 0.012 * size) - 2, 0, 1).astype(np.float32), "cover": cover, "brush": brush, "size": o.get("size"), "opacity": o.get("opacity"), "long": size})
    # Its line: heavier on the side in shade, open towards the light, gone where a part grows out of another or another stands before it.
    much = float(o.get("outline", 0.8 if brush in bw.SKETCH or brush.startswith("ink") or brush == "marker" else 0.3 if brush in ("watercolor", "wash") else 0))
    if much > 0:
        for i, (body, join, own) in enumerate(edges):
            hidden = np.zeros(body.shape, bool)
            for later, _, _ in edges[i + 1:]:
                hidden |= later
            way = bw.rim(body)
            way = way[:: max(1, len(way) // 500)]
            way = np.stack([(way[:, k] + np.roll(way[:, k], 1) + np.roll(way[:, k], -1)) / 3 for k in (0, 1)], 1)
            if len(way) < 12:
                continue
            xi, yi = (np.clip(way[:, k].astype(int), 0, body.shape[1 - k] - 1) for k in (0, 1))
            dim = bw.blurred(own.astype(np.float32), 2.0)[yi, xi]
            press = np.clip(0.95 - 0.75 * dim, 0.12, 0.95) * join[yi, xi] * ~hidden[yi, xi]
            start = int(press.argmin())
            way, press = np.roll(way, -start, 0), np.roll(press, -start)
            ops.append({"do": "stroke", "points": [*(way + box[:2]).round(1).tolist()], "straight": True, "color": o["color"] if brush in bw.SKETCH and o.get("color") else hexed(dark * 0.75),
                        "brush": brush if brush in bw.SKETCH else "ink-brush", "size": max(1.4, (0.007 if brush not in bw.SKETCH else 0.006) * size), "opacity": much * strong,
                        "pressure": np.interp(np.linspace(0, 1, 120), np.linspace(0, 1, len(press)), press).round(2).tolist()})
    return ops


def hexed(c) -> str:
    return "#%02x%02x%02x" % tuple(int(round(max(0.0, min(1.0, float(v))) * 255)) for v in c)


GROWN = {"hill": hill, "tree": tree, "form": form, "face": face, "hand": hand, "figure": figure, "animal": animal, "flower": flower}


def grown(ops: list, ground: str, canvas) -> list:
    """The ops with every hill, tree, form and face as the washes and strokes it is made of. One place gives one thing: painted again there it is the same, and beside
    it another. ground: the paper's colour, which hides what stands behind."""
    out, whole = [], []
    for o in ops:                                                 # legs told after the body, of its colour, grow out of it as if told with it
        last = whole[-1] if whole else {}
        if o["do"] == last.get("do") == "form" and o.get("parts") and not o.get("points") and all(o.get(k) == last.get(k) for k in ("color", "color_to", "brush", "light")):
            whole[-1] = {**last, "parts": [*(last.get("parts") or []), *o["parts"]]}
        else:
            whole.append(o)
    for o in whole:
        make = GROWN.get(o["do"])
        out += [{**m, "made": True} for m in make({**o, "ground": ground, "canvas": canvas}, np.random.default_rng([abs(int(v)) for p in [*(o.get("points") or []), *(c for part in o.get("parts") or [] for c in part)][:12] for v in p]))] if make else [o]
    return out
