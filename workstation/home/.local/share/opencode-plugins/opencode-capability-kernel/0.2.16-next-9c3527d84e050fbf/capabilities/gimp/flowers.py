"""Flowers from the line of their stem, as trees are made from their trunk (things.py): petals stand in rings round a middle, overlap, are darker where
they join, and leaves are pointed, two-toned and veined. Left to say it petal by petal, a model lays round spots about a point (2026-12-24)."""
from __future__ import annotations

import math

import numpy as np

from brushwork import SKETCH, line
from faces import mixed

# rings, from the back: how many petals, how long, how wide (in halves of the bloom), how much darker, turned by; tilt: how flat the bloom is seen.
FLOWERS = {
    "peony": {"rings": [(9, 1.0, 0.62, 0.0, 0.0), (8, 0.80, 0.54, 0.10, 0.35), (7, 0.60, 0.46, 0.22, 0.1), (6, 0.42, 0.36, 0.38, 0.5)], "tip": "ruffled", "tilt": 0.82, "core": 0.13, "leaf": "three"},
    "lotus": {"rings": [(8, 1.0, 0.40, 0.0, 0.2), (7, 0.88, 0.40, 0.06, 0.0), (6, 0.66, 0.38, 0.14, 0.3)], "tip": "pointed", "tilt": 0.62, "core": 0.16, "leaf": "pad"},
    "daisy": {"rings": [(17, 1.0, 0.19, 0.0, 0.0), (15, 0.90, 0.18, 0.08, 0.1)], "tip": "round", "tilt": 0.9, "core": 0.30, "leaf": "long"},
    "chrysanthemum": {"rings": [(26, 1.0, 0.13, 0.0, 0.0), (22, 0.84, 0.13, 0.08, 0.1), (18, 0.66, 0.12, 0.16, 0.0), (13, 0.46, 0.11, 0.28, 0.1), (8, 0.27, 0.10, 0.4, 0.0)], "tip": "curled", "tilt": 0.92, "core": 0.0, "leaf": "long"},
    "plum": {"rings": [(5, 1.0, 0.92, 0.0, 0.3)], "tip": "round", "tilt": 0.95, "core": 0.10, "leaf": None},
}


def flower(o: dict, rng) -> list:
    """points: the stem from its foot to the middle of the bloom (plum: a branch from its root to its tip, with blossoms along it)."""
    kind = o.get("kind") or "peony"
    f = FLOWERS[kind]
    p = np.asarray(o["points"], float)
    stem = line(p if len(p) > 2 else [p[0], (p[0] + p[-1]) / 2 + 0.05 * np.array([p[-1][1] - p[0][1], p[0][0] - p[-1][0]]), p[-1]], 3.0)
    long = float(np.hypot(*np.diff(stem, axis=0).T).sum())
    brush, ground = o.get("brush") or "watercolor", o.get("ground") or "#f5f0e6"
    dry = brush in SKETCH
    colour = o.get("color") or {"peony": "#e58aa5", "lotus": "#f0a6bd", "daisy": "#fdfbf2", "chrysanthemum": "#e9b63e", "plum": "#d9486a"}[kind]
    strong, bare = float(o.get("opacity", 0.95)), o.get("leaf") == "none"
    green = o.get("leaf") if o.get("leaf") and not bare else colour if dry else "#4f7d4c"
    pen = brush if dry else "ink-pen"
    deep = colour if dry else o.get("color_to") or mixed(colour, "#7a1030" if kind in ("peony", "lotus", "plum") else "#8a5a20", 0.62)
    half = float(o.get("size") or (0.14 if kind == "plum" else 0.55) * long) / 2
    fine = max(0.8, 0.012 * half)
    ops: list = []

    def fill(points, c, much=1.0, edge="hard", **more):
        ops.append({"do": "wash", "points": [list(map(float, q)) for q in points], "color": c, "opacity": min(1.0, much * strong), "edge": edge, "mottle": 0.3 if much < 1 else 0.12, **more})

    def draw(points, size, much=1.0, press="taper", c=None, brush=None):
        ops.append({"do": "stroke", "points": [list(map(float, q)) for q in points], "brush": brush or pen, "color": c or deep, "size": max(0.8, size), "opacity": min(1.0, much * strong), "pressure": press})

    def petal(root, way, out, wide, dark, tip, tilt, scale):
        """From its root outwards: covered, tinted, darker at the root, veined."""
        ahead, side = np.array([math.cos(way), math.sin(way) * tilt]), np.array([-math.sin(way), math.cos(way) * tilt])
        put = lambda u, v: root + (ahead * u * out + side * v * wide) * scale
        w = {"ruffled": [(0.0, 0.10), (0.30, 0.34), (0.62, 0.50), (0.86, 0.46), (0.97, 0.27)], "pointed": [(0.0, 0.12), (0.30, 0.42), (0.58, 0.50), (0.82, 0.30), (0.94, 0.11)],
             "round": [(0.0, 0.10), (0.30, 0.36), (0.62, 0.50), (0.84, 0.42), (0.97, 0.20)], "curled": [(0.0, 0.16), (0.35, 0.40), (0.70, 0.50), (0.90, 0.40), (0.98, 0.18)]}[tip]
        shake = lambda k: 1 + k * rng.normal()
        head = [put(1.0 + (0.05 * rng.normal() if tip == "ruffled" else 0), v) for v in ((0.12, -0.02, -0.14) if tip == "ruffled" else (0.0,))]
        if tip == "ruffled":
            head[1] = put(0.93 + 0.03 * rng.normal(), 0.0)                      # a notch in its edge
        rim = [*[put(u, v * shake(0.08)) for u, v in w], *head, *[put(u, -v * shake(0.08)) for u, v in w[::-1]]]
        body = colour if dry else mixed(colour, deep, dark)
        fill(rim, ground, 1.0)
        fill(rim, body if dry else mixed(body, "#ffffff", 0.30), 0.10 if dry else 0.92)
        inner = [put(u * 0.72, v * 0.80) for u, v in w] + [put(u * 0.72, -v * 0.80) for u, v in w[::-1]]
        fill(inner, deep, (0.05 if dry else 0.20) + 0.4 * dark * (0.8 if dry else 1), "soft", edge_width=0.10 * out * scale)
        if wide > 0.3:
            for v in (-0.26, -0.13, 0.0, 0.13, 0.26):
                draw([put(0.12, 0.35 * v), put(0.45, 0.85 * v), put(0.80 - 0.4 * abs(v), v)], 0.8 * fine, 0.30, "taper")
        else:
            draw([put(0.1, 0), put(0.55, 0.03), put(0.92, 0)], 0.8 * fine, 0.35, "taper")
        draw([*rim[1:-1]], 1.05 * fine, 0.70, "wave")

    def leaf(root, way, out, wide, dark=0.0):
        ahead, side = np.array([math.cos(way), math.sin(way)]), np.array([-math.sin(way), math.cos(way)])
        bend = 0.10 * rng.choice((-1, 1))
        put = lambda u, v: root + (ahead * u + side * (v * wide + bend * math.sin(math.pi * u))) * out
        edge = [(0.0, 0.0), (0.16, 0.30), (0.42, 0.50), (0.70, 0.34), (0.90, 0.12), (1.0, 0.0)]
        shade = green if dry else mixed(green, "#16301c", 0.45)
        fill([*[put(u, v) for u, v in edge], *[put(u, -v) for u, v in edge[-2:0:-1]]], ground, 1.0)
        fill([*[put(u, v) for u, v in edge], put(0.5, 0.0)], green if dry else mixed(green, "#dfe8a8", 0.22 - dark), 0.16 if dry else 0.92)
        fill([*[put(u, -v) for u, v in edge], put(0.5, 0.0)], shade if dry else mixed(green, "#16301c", 0.18 + dark), 0.32 if dry else 0.92)
        draw([put(-0.06, 0), put(0.5, 0), put(0.97, 0)], 1.5 * fine, 0.8, [1.0, 0.7, 0.1], shade)
        for u in (0.16, 0.32, 0.48, 0.64):
            for s in (-1, 1):
                draw([put(u, 0), put(u + 0.10, s * 0.20), put(u + 0.19, s * 0.36 * (1 - 0.5 * u))], 0.75 * fine, 0.5, "taper", shade)
        draw([put(u, v) for u, v in edge], 0.9 * fine, 0.55, "wave", shade)
        draw([put(u, -v) for u, v in edge], 0.9 * fine, 0.55, "wave", shade)

    def bloom(at, r, tilt, face=0.0):
        for k, (many, out, wide, dark, turned) in enumerate(f["rings"]):
            ways = np.arange(many) * 2 * math.pi / many + turned + rng.normal(0, 0.05, many) + face
            for way in ways[np.argsort(np.sin(ways))]:                          # the far ones first, the near ones stand before them
                grown = out * (1 + 0.05 * rng.normal()) * (0.86 if math.sin(way) > 0 and f["tip"] == "pointed" else 1)
                petal(np.asarray(at) - np.array([0, 0.03 * k * r]), way, grown, wide * (1 + 0.06 * rng.normal()), dark, f["tip"], tilt, r)
        if core := f["core"]:
            gold = "#e8b93a" if not dry else colour
            if kind in ("daisy", "lotus"):
                ring = [np.asarray(at) + np.array([math.cos(t), math.sin(t) * tilt]) * core * r for t in np.linspace(0, 2 * math.pi, 16, endpoint=False)]
                fill(ring, gold if kind == "daisy" else mixed(gold, "#8aa04a", 0.4) if not dry else gold, 0.95 if not dry else 0.5)
                draw([*ring, ring[0]], fine, 0.7, "wave", "#8a5a20" if not dry else None)
            spots = [np.asarray(at) + np.array([math.cos(t), math.sin(t) * tilt]) * d * r for t, d in zip(rng.uniform(0, 2 * math.pi, 34), core * np.sqrt(rng.uniform(0, 1.0, 34)) * (1.0 if kind == "daisy" else 1.7))]
            if kind in ("plum", "peony", "lotus"):
                for q in spots[:16 if kind != "peony" else 24]:                  # stamens: a thread and its head
                    draw([at, (np.asarray(at) + q) / 2, q], 0.7 * fine, 0.6, "even", gold if not dry else None)
            ops.append({"do": "dots", "points": [list(map(float, q)) for q in spots], "brush": pen, "color": mixed(gold, "#7a4a10", 0.25 if kind != "daisy" else 0.45) if not dry else deep, "size": max(1.2, 0.045 * r), "opacity": strong, "vary": 0.4})

    run = lambda u: stem[int(min(max(u, 0), 1) * (len(stem) - 1))]
    if kind == "plum":                                                         # a dry old branch, twigs, blossoms and buds
        bark = "#3a2c26" if not dry else colour
        old = line(stem[::12], 3.0, rough=0.012 * long)                         # knotty, and thinner towards its tip
        across = np.stack([-np.gradient(old[:, 1]), np.gradient(old[:, 0])], 1)
        across /= np.maximum(np.hypot(*across.T), 1e-6)[:, None]
        thick = 0.021 * long * np.linspace(1, 0.16, len(old)) * (1 + 0.22 * np.sin(np.linspace(0, 23, len(old))) * np.linspace(1, 0.2, len(old)))
        sides = [*(old + across * thick[:, None])[::3], *(old - across * thick[:, None])[::-3]]
        fill(sides, ground, 1.0, straight=True)
        fill(sides, bark, 0.5 if dry else 0.9, straight=True)
        for _ in range(26):                                                    # its bark lies along it
            i, v = rng.integers(0, max(1, len(old) - 14)), rng.uniform(-0.8, 0.8)
            draw((old + across * (thick * v)[:, None])[i:i + 14:4], 0.006 * long, 0.5, "taper", "#8a7468" if not dry else bark)
        ends = [(run(1.0), half)]
        for i, u in enumerate(np.linspace(0.28, 0.9, 6)):
            root, d = run(u), run(min(1.0, u + 0.03)) - run(max(0.0, u - 0.03))
            way = math.atan2(d[1], d[0]) + (-1) ** i * rng.uniform(0.6, 1.05)
            reach = long * rng.uniform(0.16, 0.30) * (1.15 - 0.5 * u)
            tip = root + np.array([math.cos(way), math.sin(way)]) * reach
            bend = (root + tip) / 2 + np.array([-math.sin(way), math.cos(way)]) * 0.10 * reach * (-1) ** i
            draw([root, bend, tip], 0.016 * long, 0.95, [1.0, 0.7, 0.4, 0.15], bark, "ink-brush" if not dry else None)
            ends += [(tip, half * rng.uniform(0.75, 1.0)), (bend + rng.normal(0, 0.15 * half, 2), half * rng.uniform(0.6, 0.95))]
        for i, (q, r) in enumerate(ends):
            if i % 4 == 3:                                                     # some are still closed
                fill([q + np.array([math.cos(t), math.sin(t)]) * 0.34 * r for t in np.linspace(0, 2 * math.pi, 12, endpoint=False)], mixed(colour, deep, 0.6) if not dry else colour, 0.9 if not dry else 0.5)
                continue
            bloom(q, r, f["tilt"] * rng.uniform(0.75, 1.0), rng.uniform(0, 2))
        return ops
    thick = max(2.0, 0.055 * half)
    shade = green if dry else mixed(green, "#16301c", 0.35)

    def stalk(path, size):
        draw(path[:: max(1, len(path) // 24)], size, 0.95, "even", green if not dry else green, "ink-brush" if not dry else None)
        draw(path[:: max(1, len(path) // 24)] + np.array([0.28 * size, 0]), 0.3 * size, 0.7, "even", shade, "ink-brush" if not dry else None)
    if f["leaf"] == "pad" and not bare:                                                      # lotus leaves stand on stalks of their own
        for s, u, r in ((-1, 0.36, 1.25), (1, 0.20, 1.0)):
            c = run(u) + np.array([s * 1.45 * half, 0.0])
            stalk(line([run(0.0) + np.array([s * 0.2 * half, 0]), (run(0.0) + c) / 2 + np.array([s * 0.2 * half, 0]), c], 3.0), 0.8 * thick)
            rim = [c + np.array([math.cos(t), 0.42 * math.sin(t)]) * r * half * (1 + 0.05 * math.sin(5 * t + s)) for t in np.linspace(0, 2 * math.pi, 22, endpoint=False)]
            fill(rim, ground, 1.0)
            fill(rim, green, 0.16 if dry else 0.92)
            fill([c + (q - c) * 0.55 for q in rim], shade, 0.25 if dry else 0.5, "soft", edge_width=0.25 * half)
            for q in rim[::2]:
                draw([c, (c + q) / 2 + np.array([0, -0.03 * half]), c + (q - c) * 0.93], 1.1 * fine, 0.6, "taper", shade)
            draw([*rim, rim[0]], 1.3 * fine, 0.7, "wave", shade)
    stalk(stem, thick)
    for i, u in enumerate((0.18, 0.36, 0.52, 0.66) if f["leaf"] in ("long", "three") and not bare else ()):
        s, root = -1 if i % 2 else 1, run(u)
        way = -math.pi / 2 + s * rng.uniform(0.85, 1.2)
        if f["leaf"] == "long":
            leaf(root, way, half * rng.uniform(0.75, 1.0), 0.42, 0.10 * (i % 2))
            continue
        hub = root + np.array([math.cos(way), math.sin(way)]) * 0.42 * half
        stalk(line([root, (root + hub) / 2 + np.array([0, 0.04 * half]), hub], 3.0), 0.55 * thick)
        for turn, k in ((0.75, 0.62), (-0.75, 0.62), (0.0, 0.85)):
            leaf(hub, way + turn, half * k * rng.uniform(0.9, 1.1), 0.62, 0.10 * (i % 2))
    bloom(stem[-1], half, f["tilt"])
    return ops
