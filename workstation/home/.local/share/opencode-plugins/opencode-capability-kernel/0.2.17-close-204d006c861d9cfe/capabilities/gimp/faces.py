"""A person's head from two points, as hills and trees are made (things.py): where the eyes, nose, mouth and hair stand is known, and a model that places
them from memory gets a mask in a hood (2026-12-24: twelve calls of erasing and painting eyes again). Portraits start from it; the hand goes on over it.

The head is a stack of flat ovals; its outline and every feature are turned together, so a head that looks aside has its far cheek and eye narrower."""
from __future__ import annotations

import math

import numpy as np

from brushwork import SKETCH, spline

# Down the head, 0 its top and 1 the chin: half the width, half the depth, and how far the oval lies to the front, in heads.
DOWN = np.array([0.0, 0.04, 0.12, 0.25, 0.38, 0.46, 0.55, 0.65, 0.75, 0.84, 0.92, 0.97, 1.0])
WIDE = np.array([0.0, 0.16, 0.25, 0.312, 0.328, 0.322, 0.320, 0.306, 0.277, 0.232, 0.166, 0.106, 0.0])
DEEP = np.array([0.0, 0.20, 0.32, 0.39, 0.40, 0.375, 0.36, 0.33, 0.29, 0.24, 0.17, 0.10, 0.0])
FORE = np.array([0.0, 0.00, 0.01, 0.02, 0.03, 0.030, 0.05, 0.08, 0.11, 0.14, 0.18, 0.21, 0.23])


def face(o: dict, rng) -> list:
    """points: the top of the head and the chin."""
    if o.get("style") == "anime":
        return anime(o, rng)
    top, chin = np.asarray(o["points"][0], float), np.asarray(o["points"][-1], float)
    down = chin - top
    tall = float(np.hypot(*down)) or 100.0
    down = down / tall if np.hypot(*down) else np.array([0.0, 1.0])
    across = np.array([down[1], -down[0]]) if down[1] >= 0 else np.array([-down[1], down[0]])
    turn = math.radians(max(-50.0, min(50.0, float(o.get("turn") or 0))))
    jaw, age, smile = float(o.get("jaw", 0.3)), float(o.get("age", 25)), float(o.get("mouth") or 0)
    child = float(np.clip((15 - age) / 12, 0, 1))
    old = float(np.clip((age - 40) / 35, 0, 1))
    hair, brush = o.get("hair") or "long", o.get("brush") or "pencil"
    dry = brush in SKETCH                                                     # a pencil shades by hatching, a wet brush by washes
    ink, locks, ground = o.get("color") or "#2b2623", o.get("color_to") or o.get("color") or "#2b2623", o.get("ground") or "#f5f0e6"
    wear = o.get("clothes") if o.get("clothes") != "none" else None
    skin, strong, lit = o.get("skin"), float(o.get("opacity", 0.9)), -1.0 if o.get("light") != "right" else 1.0
    hand = brush if dry else "ink-brush"
    fine = max(0.9, float(o.get("size") or 0.008 * tall))
    ops: list = []

    wide = WIDE * np.interp(DOWN, [0, 0.55, 0.85, 1], [1, 1, 1 + 0.22 * (jaw - 0.3) - 0.04 * child, 1 + 0.6 * (jaw - 0.3)]) * (1 + 0.05 * child)
    # A child's face lies low in a large skull, a grown one's eyes in the middle.
    low = lambda y: y + child * 0.055 * math.sin(math.pi * min(1.0, max(0.0, y))) if y > 0.2 else y

    eye, brow, base, lips = low(0.500), low(0.415), low(0.700) - 0.02 * child, low(0.800) - 0.01 * child

    def at(x, y, out=0.0):
        """A place on the front of the head: x across (heads, 0 the middle of the face), y down; out: how far before the skin."""
        w, d, f = (float(np.interp(y, DOWN, v)) for v in (wide, DEEP, FORE))
        z = f + d * math.sqrt(max(0.0, 1 - (x / max(w, 1e-6)) ** 2)) + out
        z -= 0.33 * abs(x) * math.exp(-((y - eye) / 0.09) ** 2)                # the eyes lie back in their hollows
        return top + (across * (x * math.cos(turn) + z * math.sin(turn) - 0.10 * math.sin(turn)) + down * y) * tall

    def edge(side, y, more=0.0):
        """The outline at this height, on the side the person looks from (-1 left, 1 right)."""
        w, d, f = (float(np.interp(y, DOWN, v)) for v in (wide, DEEP, FORE))
        dent = 0.030 * abs(math.sin(turn)) * math.exp(-((y - 0.47) / 0.05) ** 2) if side * turn > 0 else 0.0      # the far eye's hollow
        half = math.sqrt((w * math.cos(turn)) ** 2 + (d * math.sin(turn)) ** 2) - dent + more
        return top + (across * (side * half + (f - 0.10) * math.sin(turn)) + down * y) * tall

    def stroke(points, size=1.0, tone=1.0, press="wave", colour=None, brush=None):
        ops.append({"do": "stroke", "points": [list(map(float, p)) for p in points], "brush": brush or hand, "color": colour or ink, "size": max(0.8, fine * size), "opacity": min(1.0, strong * tone), "pressure": press})

    def shade(points, tone, colour=None, way=-50):
        """A soft tone: hatched, or washed."""
        points = [list(map(float, p)) for p in points]
        if dry:
            ops.append({"do": "texture", "points": points, "brush": brush, "color": colour or ink, "size": max(0.8, 0.7 * fine), "length": 0.09 * tall, "spacing": max(2.0, 1.6 * fine),
                        "direction": way, "vary": 0.15, "opacity": min(1.0, 0.75 * tone * strong), "pressure": "lift"})
        else:
            ops.append({"do": "wash", "points": points, "color": colour or ink, "opacity": 0.6 * tone * strong, "edge": "soft", "edge_width": 0.025 * tall, "mottle": 0.15})

    def cover(points, colour, opacity=1.0, edge="hard"):
        ops.append({"do": "wash", "points": [list(map(float, p)) for p in points], "color": colour, "opacity": opacity, "edge": edge, "mottle": 0})

    def ring(c, rx, ry, n=16, a=0.0, b=2 * math.pi):
        return [c + across * rx * math.cos(t) * tall + down * ry * math.sin(t) * tall for t in np.linspace(a, b, n)]

    heights = np.linspace(0.02, 1.0, 26)
    outline = [edge(-1, y) for y in heights] + [edge(1, y) for y in heights[::-1]]
    warm = bool(skin) and not dry
    shadow, line = (mixed(skin, "#7a3b2e", 0.55), mixed(skin, "#4a241c", 0.75)) if warm else (ink, ink)      # on painted skin a contour is a darker skin

    def bust(colour):
        """Shoulders, chest and upper arms in a plain garment with a round neck, down to where the sheet or two and a half heads end."""
        broad, foot = (0.84 + 0.28 * jaw) * (1 - 0.15 * child), 2.75
        place = lambda x, y: top + (across * (x - 0.05 * math.sin(turn)) + np.array([0.0, 1.0]) * (y - 1.0) + down) * tall
        side = lambda s, more=0.0: [place(s * x, y) for x, y in ((slim + 0.035, 1.155), (0.30, 1.235), (0.62 * broad, 1.30), (0.86 * broad, 1.40), (0.98 * broad, 1.60), (1.03 * broad, 2.0), (1.05 * broad, foot))]
        neckline = [place(x, y) for x, y in ((slim + 0.035, 1.155), (0.155, 1.27), (0.09, 1.335), (0, 1.36), (-0.09, 1.335), (-0.155, 1.27), (-slim - 0.035, 1.155))]
        cloth = [*side(-1), *side(1)[::-1], *neckline]
        tint(cloth, colour, None if dry else {"mottle": 0.15})
        deep = ink if dry else mixed(colour, "#1a1420", 0.55)
        away = 1.0 if lit < 0 else -1.0
        for wide_, tone in ((0.42, 0.26), (0.22, 0.34)):
            shade([place(away * x, y) for x, y in ((0.70 * broad, 1.36), (0.90 * broad, 1.48), (1.0 * broad, 1.8), (1.04 * broad, foot), ((1.04 - wide_) * broad, foot), ((1.0 - wide_) * broad, 1.9), ((0.98 - wide_) * broad, 1.55))], tone, deep)
        shade([place(x, y) for x, y in ((-0.30, 1.27), (-0.15, 1.36), (0, 1.40), (0.15, 1.36), (0.30, 1.27), (0.24, 1.42), (0, 1.52), (-0.24, 1.42))], 0.3, deep)
        for s in (-1, 1):
            stroke(side(s), 1.2, 0.9, "wave", deep)
            stroke([place(s * x, y) for x, y in ((0.74 * broad, 1.62), (0.77 * broad, 1.95), (0.75 * broad, 2.35), (0.77 * broad, foot))], 1.0, 0.7, [0.2, 0.9, 0.8, 0.5], deep)       # the arm beside the chest
            for run in (((0.745, 1.66), (0.62, 1.60), (0.46, 1.59)), ((0.75, 1.76), (0.64, 1.75), (0.53, 1.80)), ((1.02, 2.12), (0.93, 2.16), (0.85, 2.13))):       # folds gather at the armpit and the elbow
                stroke([place(s * (x + 0.02 * rng.normal()) * broad, y + 0.015 * rng.normal()) for x, y in run], 0.9, 0.5, [0.9, 0.6, 0.05], deep)
        stroke(neckline, 1.1, 0.9, "even", deep)
        stroke([q + np.array([0.0, 0.035 * tall]) for q in neckline[1:-1]], 0.7, 0.55, "even", deep)

    # --- the hair behind, the neck ---
    ends = {"long": 1.62, "bob": 1.06, "short": 0.56, "tied": 0.60}.get(hair, 0.0)
    part = 0.06 * lit                                                          # it is parted a little to the side of the light

    def lock(side, k, n=24):
        """One line of hair from the parting: k 0 along the face, 1 the outline of it all."""
        root = np.array([part * (1 - 0.5 * k) - side * 0.014, -0.050 * k + 0.165 * (1 - k)])
        w = lambda y: math.sqrt((float(np.interp(min(y, 0.45 if hair != "short" else 0.4), DOWN, wide)) * math.cos(turn)) ** 2 + (float(np.interp(min(y, 0.45), DOWN, DEEP)) * math.sin(turn)) ** 2)
        shift = lambda y: (float(np.interp(min(y, 1), DOWN, FORE)) - 0.10) * math.sin(turn)
        if hair == "tied":
            marks = [root, [side * (0.11 + 0.05 * k), 0.13 - 0.155 * k], [side * w(0.25) * (0.90 + 0.17 * k), 0.24 - 0.05 * k], [side * w(0.45) * (1.0 + 0.05 * k), 0.40 + 0.05 * k], [side * w(0.45) * 0.97, 0.56]]
        elif hair == "short":
            marks = [root, [side * (0.14 + 0.03 * k), 0.15 - 0.185 * k], [side * w(0.25) * (0.88 + 0.22 * k), 0.25 - 0.13 * k], [side * w(0.4) * (0.98 + 0.11 * k), 0.37], [side * w(0.45) * (0.99 + 0.05 * k), 0.50 + 0.04 * k]]
        else:
            full = 0.05 + 0.13 * k
            sway = 0.022 * math.sin(2.2 * k + (0 if side > 0 else 2))
            marks = [root, [side * (0.13 + 0.03 * k), 0.17 - 0.205 * k], [side * (w(0.25) * 0.86 + 0.45 * full), 0.27 - 0.15 * k], [side * (w(0.45) * 0.93 + full), 0.50],
                     [side * (w(0.45) * 0.86 + 1.1 * full + sway), 0.78]]
            marks += [[side * (w(0.45) * (0.80 if hair == "long" else 0.70) + 1.15 * full - sway), 0.78 + 0.55 * (ends - 0.78)], [side * (w(0.45) * (0.72 if hair == "long" else 0.52) + 1.1 * full + 2 * sway), ends - 0.05 * k]]
        marks = [np.asarray(m, float) for m in marks]
        return np.array([top + (across * (m[0] + shift(m[1])) + down * m[1]) * tall for m in spline(marks, 0.02)])

    if hair in ("long", "bob"):                                               # behind the neck it goes down to the shoulders, in locks
        foot = min(ends, 1.36 if wear else 1.20)                               # its ends lie under the garment's collar
        sides = [[q for q in lock(s, 0.8) if (q - top) @ down < (foot - 0.10) * tall][::3] for s in (-1, 1)]
        hem = [top + (across * x + down * (foot - (0.03 if i % 2 else 0.11) - 0.02 * rng.random())) * tall for i, x in enumerate(np.linspace(-0.27, 0.27, 13))]
        cover([*sides[0], *hem, *sides[1][::-1]], locks if dry else mixed(locks, "#000000", 0.35), 0.45 if dry else 1.0)
        if not wear:
            ops[-1].update({"fade": "down", "fade_to": 0.0})                     # without shoulders under them its ends are a saw's edge
        for x in rng.uniform(-0.3, 0.3, 26 if dry else 14):
            stroke([top + (across * (x + 0.02 * rng.normal()) + down * y) * tall for y in (0.70, 0.9, foot - rng.uniform(0.03, 0.14))], 1.3, rng.uniform(0.4, 0.8), "taper", locks)
    elif hair == "tied":
        knot = top + (across * (-0.30 * math.sin(turn)) + down * -0.045) * tall
        cover(ring(knot, 0.135, 0.115), locks, 0.95 if not dry else 0.5)
        for r in (1.0, 0.72, 0.42):
            stroke(ring(knot, 0.135 * r, 0.115 * r, 12, 0.4, 5.6), 1.3, 0.8, "wave", locks)
    def tint(points, colour, end=None):
        """Covered, so that nothing behind shows; a pencil only tints the paper there."""
        cover(points, ground if dry else colour)
        if dry and colour != ground:
            cover(points, colour, 0.5)
        if end:
            ops[-1].update(end)

    slim = 0.150 + 0.05 * jaw - 0.02 * child
    neck = lambda side, y: top + (across * (side * (slim + 0.55 * max(0.0, y - 1.08) ** 1.5) - 0.05 * math.sin(turn)) + down * y) * tall
    foot = 1.42 if wear else 1.26
    collar = [neck(-1, y) for y in np.linspace(0.78, foot, 9)] + [neck(1, y) for y in np.linspace(foot, 0.78, 9)]
    tint(collar, skin or ground, None if wear else {"fade": "down", "fade_to": 0.0})
    shade([neck(-1, 0.86), neck(1, 0.86), neck(1, 1.10), neck(0.2 * lit, 1.16), neck(-1, 1.04)], 0.55, shadow)
    for side in (-1, 1):
        stroke([neck(side, y) for y in np.linspace(0.88, 1.26, 7)], 0.9, 0.7, [0.9, 0.8, 0.6, 0.3, 0.05], line)

    if wear:
        bust(wear)

    # --- the face ---
    ears = [s for s in (-1, 1) if s * turn <= 0.12]
    if hair in ("short", "tied", "none"):
        for s in ears:
            lobe = [edge(s, y, 0.045 * math.sin(math.pi * (y - 0.44) / 0.24) ** 0.7 - 0.012) for y in np.linspace(0.445, 0.675, 9)]
            tint([*lobe, edge(s, 0.6, -0.03)], skin or ground)
            stroke(lobe, 0.9, 0.8, "wave", line)
            stroke([edge(s, y, 0.022 * math.sin(math.pi * (y - 0.47) / 0.15)) for y in np.linspace(0.48, 0.61, 5)], 0.6, 0.6, "taper", line)
    tint(outline, skin or ground)
    dark = 1.0 if lit < 0 else -1.0                                            # the side away from the light
    narrow = max(0.3, 1 - 1.4 * abs(math.sin(turn))) if dark * turn > 0 else 1.0
    for deep, tone in ((0.13 * narrow, 0.22), (0.07 * narrow, 0.32)):
        shade([*(edge(dark, y, -0.006) for y in (0.36, 0.52, 0.68, 0.82, 0.94)), *(edge(dark, y, -deep * k) for y, k in ((0.92, 1.3), (0.80, 1.0), (0.66, 0.75), (0.52, 0.7), (0.40, 0.5)))], tone, shadow)
    if skin and not dry:
        for s in (-1, 1):
            shade(ring(at(s * 0.185, low(0.66)), 0.075, 0.050), 0.32, "#d8604c")
    jawline = [edge(-1, y) for y in np.linspace(0.40, 0.985, 16)] + [edge(1, y) for y in np.linspace(0.985, 0.40, 16)]
    stroke(jawline, 1.05, 0.9, "wave", line)

    big = 1 + 0.28 * child - 0.12 * jaw
    for s in (-1, 1):
        mid, half, open_ = s * 0.150, 0.066 * (1 + 0.1 * child), 0.030 * big * (1 - 0.25 * old - 0.2 * max(0.0, smile))
        shade([at(mid + dx, eye + dy) for dx, dy in ((-half, -0.012), (-0.5 * half, -0.045), (0.5 * half, -0.047), (half, -0.015), (0.3 * half, -0.022), (-0.3 * half, -0.022))], 0.42, shadow, -35)
        inner, outer = at(mid - s * half, eye + 0.008), at(mid + s * half, eye - 0.004)
        upper = [inner, at(mid - s * 0.45 * half, eye - 0.75 * open_), at(mid + s * 0.1 * half, eye - open_), at(mid + s * 0.62 * half, eye - 0.68 * open_), outer]
        lower = [outer, at(mid + s * 0.4 * half, eye + 0.62 * open_), at(mid - s * 0.2 * half, eye + 0.72 * open_), inner]
        lids = [list(map(float, p)) for p in (*spline([np.asarray(p) for p in upper], 1.0), *spline([np.asarray(p) for p in lower], 1.0))]
        cover(lids, "#fdfbf7" if not dry else ground)
        # The iris stands behind the upper lid; its light is where the light comes from.
        look = mid + 0.012 * math.sin(turn)
        r = 0.0265 * big
        iris = [p for p in ring(at(look, eye - 0.10 * open_), r, r, 30) if (p - at(look, eye - 0.92 * open_)) @ down > 0]
        cover(iris, o.get("eyes") or ("#5a3d2b" if skin and not dry else ink), 0.72 if dry else 0.95)
        cover(ring(at(look, eye - 0.10 * open_), 0.45 * r, 0.45 * r, 12), "#171210", 0.95)
        stroke(upper, (1.9 if dry else 1.5) - 0.5 * jaw, 1.0, [0.35, 0.75, 1.0, 0.95, 0.55])
        stroke(lower, 0.7, 0.6, [0.8, 0.5, 0.3, 0.2])
        stroke([at(mid - s * 0.8 * half, eye - 0.022), at(mid, eye - 1.55 * open_), at(mid + s * 0.9 * half, eye - 0.022)], 0.6, 0.55 + 0.3 * old, "taper", line)
        cover(ring(at(look + 0.35 * r * lit, eye - 0.10 * open_ - 0.38 * r), 0.24 * r, 0.24 * r, 9), "#ffffff" if not dry else ground, 1.0)
        if jaw < 0.5 and not child:
            for k in (0.55, 0.78, 1.0):
                p = at(mid + s * k * half, eye - open_ * (1 - k ** 3))
                stroke([p, p + (across * s * 0.014 - down * 0.012) * tall * k], 0.6, 0.8, [0.8, 0.4, 0.05])
        # Brows: hairs that lie along the arch, dense where it starts.
        arch = lambda u: at(mid + s * (-0.082 + 0.176 * u), brow + 0.014 - 0.030 * math.sin(math.pi * min(1.0, 0.18 + 0.72 * u)) + 0.012 * u * jaw - 0.010 * smile * (1 - u))
        for lift in np.linspace(0, 0.009 + 0.010 * jaw, 3 + int(3 * jaw)):
            stroke([arch(u) + down * (lift * (1 - 0.75 * u)) * tall for u in (0.02, 0.25, 0.5, 0.75, 1.0)], 0.95 + 0.5 * jaw, 0.62, [0.5, 0.9, 0.9, 0.6, 0.1], locks if hair != "none" else ink)
        if old > 0.1:
            stroke([at(s * 0.075, base - 0.005), at(s * 0.108, base + 0.05), at(s * 0.112, lips + 0.005)], 0.8, 0.7 * old, "taper", line)
            stroke([at(mid - s * 0.7 * half, eye + 0.045), at(mid, eye + 0.058), at(mid + s * 0.7 * half, eye + 0.045)], 0.6, 0.6 * old, "taper", line)
            stroke([at(-0.13, 0.27 + 0.04 * (s > 0)), at(0, 0.262 + 0.04 * (s > 0)), at(0.13, 0.27 + 0.04 * (s > 0))], 0.6, 0.45 * old, "taper", line)

    # The nose is told by its shade and wings, not by an outline; turned, its ridge stands before the far cheek.
    out, wing = 0.085 * (1 - 0.35 * child), 0.047 * (1 + 0.15 * jaw)
    aside = 1.0 if turn > 0 else -1.0
    if abs(turn) > 0.2:
        stroke([at(aside * 0.028, eye - 0.045), at(aside * 0.020, eye + 0.03, 0.25 * out), at(aside * 0.012, base - 0.07, 0.75 * out), at(aside * 0.010, base - 0.022, 1.05 * out), at(0, base - 0.002, 0.9 * out)], 0.8, 0.8, "lift" if abs(turn) < 0.5 else "wave", line)
    else:
        shade([at(dark * 0.030, eye - 0.01), at(dark * 0.050, base - 0.05), at(dark * 0.052, base - 0.01), at(dark * 0.024, base - 0.03, out * 0.7), at(dark * 0.018, eye + 0.04)], 0.34, shadow, 75)
    shade([at(-0.036, base - 0.006, 0.4 * out), at(0, base - 0.012, 0.9 * out), at(0.036, base - 0.006, 0.4 * out), at(0.024, base + 0.020), at(-0.024, base + 0.020)], 0.5, shadow, -20)
    for s in (-1, 1):
        stroke([at(s * (wing - 0.004), base - 0.036), at(s * (wing + 0.004), base - 0.016), at(s * (wing - 0.008), base + 0.001)], 0.75, 0.8 if s * turn <= 0.2 else 0.4, "taper", line)
        stroke([at(s * 0.030, base - 0.004, 0.3 * out), at(s * 0.017, base - 0.009, 0.6 * out), at(s * 0.008, base + 0.002, 0.7 * out)], 0.95, 0.9, "taper", line)
    # The mouth: the dark line between the lips, the upper one in shade, the lower told by the shadow under it.
    m = (0.088 + 0.014 * max(0.0, smile)) * (1 - 0.14 * child)
    corner = lips - 0.017 * smile
    between = [at(-m, corner), at(-0.45 * m, lips + 0.001 + 0.005 * smile), at(0, lips + 0.005 + 0.006 * smile, 0.012), at(0.45 * m, lips + 0.001 + 0.005 * smile), at(m, corner)]
    full = (1 - 0.45 * jaw - 0.35 * old) * (1 + 0.1 * child)
    upper = [at(-m, corner), at(-0.42 * m, lips - 0.019 * full), at(-0.13 * m, lips - 0.027 * full, 0.01), at(0, lips - 0.021 * full, 0.012), at(0.13 * m, lips - 0.027 * full, 0.01), at(0.42 * m, lips - 0.019 * full), at(m, corner)]
    under = [at(0.9 * m, corner + 0.004), at(0.5 * m, lips + 0.031 * full), at(0, lips + 0.041 * full, 0.014), at(-0.5 * m, lips + 0.031 * full), at(-0.9 * m, corner + 0.004)]
    rose = o.get("lips") or ("#b4514a" if skin and not dry else None)
    if rose:
        cover([*upper, *under], rose, 0.55 * strong, "wet")
        cover([*upper, *between[::-1][1:-1]], rose, 0.45 * strong, "wet")
    else:
        shade([*upper, *between[::-1][1:-1]], 0.75, None, -15)
        shade([*between[1:-1], *under[1:-1]], 0.3, None, -15)
    stroke(between, 1.15, 0.95, [0.7, 0.5, 0.8, 0.5, 0.7], mixed(rose, "#2a0f0c", 0.7) if rose else ink)
    stroke(under[1:-1], 0.7, 0.4, "taper", line)
    shade([at(-0.045, lips + 0.052), at(0, lips + 0.048), at(0.045, lips + 0.052), at(0.025, lips + 0.070), at(-0.025, lips + 0.070)], 0.4, shadow, -15)

    # --- the hair before it ---
    if hair == "none":
        stroke([edge(-1, y) for y in np.linspace(0.42, 0.0, 14)] + [edge(1, y) for y in np.linspace(0.0, 0.42, 14)], 1.1, 0.8)
        return ops
    for s in (-1, 1):
        near, far = lock(s, 0.0), lock(s, 1.0)
        cuts = np.linspace(0, 1, 6)
        body = int(0.80 * len(near))                                           # it ends in locks, each at its own length, not along a cut
        hem = [q for a, b in zip(cuts, cuts[1:]) for q in (lock(s, a)[body], lock(s, (a + b) / 2)[int(len(near) * rng.uniform(0.90, 0.98))])] + [far[body]]
        for colour, much in ((ground, 1.0), (locks, 0.24)) if dry else ((locks, 1.0),):
            cover([*near[:body:2], *hem, *far[:body][::-2]], colour, much)
        n = int(np.clip(tall * 0.55 / max(2.0, 1.6 * fine), 16, 60))
        for k in np.sort(np.r_[0.0, rng.uniform(0, 1, n), 1.0]):
            path = lock(s, float(k))
            keep = path[rng.integers(0, 4): max(9, int(len(path) * (1 if k in (0.0, 1.0) else rng.uniform(0.85, 1.0))))]
            # Light lies as a band over the crown: there the strands thin out.
            glow = 0.35 if (s < 0) == (lit < 0) else 0.6
            if dry:
                stroke(keep[::3], rng.uniform(1.0, 1.9), rng.uniform(0.55, 1.0), [0.0, 0.45, 0.8, glow, 0.5 * glow + 0.3, 0.85, 0.9, 0.6, 0.1], locks)
            else:
                pale = rng.random() < 0.35
                stroke(keep[::3], rng.uniform(1.0, 2.2), 0.35 if pale else 0.55, [0.1, 0.5, 0.9, 0.8, 0.3, 0.1] if pale else "taper", mixed(locks, "#ffffff", 0.35) if pale else mixed(locks, "#000000", 0.45))
    return ops


def dressed(ops: list, size) -> tuple[list, bool]:
    """A portrait with nothing said of clothes gets its shoulders. Without them it ended in the tips of its hair, and fifteen calls went into making a neck and a
    bust by hand (2026-12-24). A head small on the sheet belongs to a figure that is painted under it."""
    bare = lambda o: (o["do"] == "face" and o.get("clothes") is None and len(o.get("points") or []) > 1
                      and math.dist(o["points"][0], o["points"][-1]) > size[1] / 5 and max(p[1] for p in o["points"]) < 0.8 * size[1])
    plain = lambda o: "#cfccc6" if (o.get("brush") or "watercolor") in SKETCH else "#8796a5"
    return [{**o, "clothes": plain(o)} if bare(o) else o for o in ops], any(map(bare, ops))


def anime(o: dict, rng) -> list:
    """The same person as a cartoon in flat colours: large eyes low in a round head, locks for hair, one hard shadow."""
    top, chin = np.asarray(o["points"][0], float), np.asarray(o["points"][-1], float)
    down = chin - top
    tall = float(np.hypot(*down)) or 100.0
    down = down / tall if np.hypot(*down) else np.array([0.0, 1.0])
    across = np.array([down[1], -down[0]]) if down[1] >= 0 else np.array([-down[1], down[0]])
    t = math.radians(max(-40.0, min(40.0, float(o.get("turn") or 0))))
    hair, smile, jaw, wear = o.get("hair") or "long", float(o.get("mouth") or 0), float(o.get("jaw", 0.2)), o.get("clothes") if o.get("clothes") != "none" else None
    line, locks, skin = o.get("color") or "#3b2a35", o.get("color_to") or "#4b3a5a", o.get("skin") or "#ffe6d6"
    iris, away = o.get("eyes") or "#4a78c8", 1.0 if o.get("light") != "right" else -1.0
    dim, lit, blush = mixed(locks, "#1a1030", 0.32), mixed(locks, "#ffffff", 0.45), mixed(skin, "#c8685a", 0.42)
    fine, strong = max(0.9, float(o.get("size") or 0.0085 * tall)), float(o.get("opacity", 1.0))
    ops: list = []

    def at(x, y, deep=0.0):
        """deep: how far a place on the head moves with the turn; the far side is narrower."""
        far = 1 - 0.55 * abs(math.sin(t)) * deep if x * t > 0 else 1 + 0.10 * abs(math.sin(t)) * deep
        return top + (across * (x * far + 0.36 * math.sin(t) * deep) + down * y) * tall

    def fill(points, colour, much=1.0, edge="hard", **more):
        ops.append({"do": "wash", "points": [list(map(float, p)) for p in points], "color": colour, "opacity": much * strong, "edge": edge, "mottle": 0, **more})

    def draw(points, size=1.0, press="taper", colour=None, much=1.0):
        ops.append({"do": "stroke", "points": [list(map(float, p)) for p in points], "brush": "ink-pen", "color": colour or line, "size": max(0.8, size * fine), "opacity": much * strong, "pressure": press})

    def shape(points, colour, size=1.0):
        fill(points, colour)
        draw([*points, points[0]], size, "wave")

    place = lambda points, deep=0.0: [at(x, y, deep) for x, y in points]

    # --- behind: hair, neck, body ---
    if hair in ("long", "bob"):
        low = 1.62 if hair == "long" else 1.05
        flare = 0.60 if hair == "long" else 0.53
        hem = [(x, low - (0.0 if i % 2 else 0.11) - 0.05 * abs(x) * (hair == "long")) for i, x in enumerate(np.linspace(-flare, flare, 11))]
        back = place([(-0.30, 0.02), (-0.47, 0.25), (-0.51, 0.62), (-flare, low - 0.30), *hem, (flare, low - 0.30), (0.51, 0.62), (0.47, 0.25), (0.30, 0.02)])
        shape(back, dim)
    if hair == "tied":                                                         # two tails
        for s in (-1, 1):
            tail = place([(s * 0.36, 0.10), (s * 0.60, 0.16), (s * 0.80, 0.50), (s * 0.82, 0.95), (s * 0.66, 1.42), (s * 0.67, 1.10), (s * 0.58, 1.22), (s * 0.57, 0.80), (s * 0.44, 0.34)])
            shape(tail, locks)
            fill(place([(s * 0.52, 0.42), (s * 0.60, 0.80), (s * 0.60, 1.18), (s * 0.67, 1.10), (s * 0.67, 1.34), (s * 0.71, 0.95), (s * 0.64, 0.5)]), dim, 0.8)
            draw(place([(s * 0.50, 0.22), (s * 0.70, 0.55), (s * 0.72, 1.10)]), 0.8, "taper", dim)
            shape(place([(s * 0.36, 0.09), (s * 0.45, 0.05), (s * 0.49, 0.19), (s * 0.41, 0.25)]), wear or "#d8485a", 0.8)
    slim = 0.095 + 0.04 * jaw
    neck = [(-slim, 0.82), (-slim, 1.10), (-slim - 0.05, 1.26), *([(0, 1.44)] if wear else []), (slim + 0.05, 1.26), (slim, 1.10), (slim, 0.82)]
    fill(place(neck, 0.15), skin)
    fill(place([(-slim, 0.84), (-slim, 1.06), (0.3 * slim * away, 1.13), (slim, 1.07), (slim, 0.84)], 0.15), blush)
    for s in (-1, 1):
        draw(place([(s * slim, 0.90), (s * slim, 1.10), (s * (slim + 0.05), 1.25)], 0.15), 0.8, "even")
    if wear:
        broad, foot = 0.60 + 0.22 * jaw, 2.6
        side = [(slim + 0.03, 1.17), (0.30, 1.25), (0.86 * broad, 1.36), (broad, 1.56), (1.06 * broad, 2.0), (1.08 * broad, foot)]
        cloth = [*[(-x, y) for x, y in side], *side[::-1], (0.10, 1.33), (0, 1.40), (-0.10, 1.33)]
        shape(place(cloth), wear)
        deep = mixed(wear, "#1a1030", 0.30)
        fill(place([(away * x, y) for x, y in ((0.74 * broad, 1.36), (0.99 * broad, 1.56), (1.05 * broad, 2.0), (1.07 * broad, foot), (0.70 * broad, foot), (0.78 * broad, 1.95), (0.66 * broad, 1.6))]), deep, 0.9)
        for s in (-1, 1):
            draw(place([(s * 0.72 * broad, 1.66), (s * 0.77 * broad, 2.05), (s * 0.74 * broad, foot)]), 0.9, [0.1, 0.8, 0.8])
            draw(place([(s * 0.72 * broad, 1.70), (s * 0.55 * broad, 1.66)]), 0.8)
            shape(place([(s * (slim + 0.02), 1.15), (s * 0.27, 1.27), (s * 0.20, 1.46), (s * 0.01, 1.41), (s * 0.075, 1.30)]), mixed(wear, "#ffffff", 0.85), 0.8)      # a collar

    # --- the face ---
    cheek = 0.395 + 0.03 * jaw
    half = [(0.30, 0.10), (cheek - 0.005, 0.34), (cheek, 0.56), (cheek - 0.045, 0.72), (cheek - 0.150 + 0.05 * jaw, 0.86), (0.095 + 0.07 * jaw, 0.965)]
    outline = place([*half, (0.0, 1.0), *[(-x, y) for x, y in half[::-1]]], 0.42)
    for s in (-1, 1):
        if s * t <= 0.12 and hair in ("short", "tied", "none"):
            shape(place([(s * (cheek - 0.01), 0.50), (s * (cheek + 0.065), 0.49), (s * (cheek + 0.055), 0.62), (s * (cheek - 0.02), 0.68)], 0.3), skin, 0.9)
    fill(outline, skin)
    draw([p for p in outline[1:-1]], 1.05, "wave")
    heads = {"short": 0.055, "none": 0.0}.get(hair, 0.075)
    tips = np.array([-0.35, -0.24, -0.09, 0.04, 0.20, 0.34])
    # Locks over the brow, each of its own width and length: root, a bulging side, the tip, back up. They fall away from a parting beside the middle.
    fringe = [(-0.455, 0.52), (-0.42, 0.40), (-0.385, 0.35), (-0.375, 0.44), (-0.365, 0.545), (-0.315, 0.46), (-0.275, 0.345), (-0.265, 0.42), (-0.245, 0.475), (-0.19, 0.41), (-0.15, 0.32),
              (-0.115, 0.43), (-0.075, 0.545), (-0.035, 0.43), (-0.01, 0.31), (0.015, 0.40), (0.05, 0.465), (0.075, 0.38), (0.095, 0.30), (0.14, 0.42), (0.205, 0.53), (0.235, 0.43), (0.255, 0.34),
              (0.29, 0.43), (0.335, 0.50), (0.365, 0.43), (0.38, 0.35), (0.42, 0.42), (0.455, 0.54)]
    crown = [(0.475, 0.32), (0.42, 0.10), (0.27, -0.035), (0.0, -heads), (-0.27, -0.035), (-0.42, 0.10), (-0.475, 0.32)]
    if hair != "none":
        fill([q + (across * 0.012 * away + down * 0.040) * tall for q in place([*fringe, (0.40, 0.25), (-0.40, 0.25)], 0.30)], blush, 0.85)
    for s in (-1, 1):
        fill([at(s * 0.255 + 0.075 * math.cos(a), 0.735 + 0.035 * math.sin(a), 0.75) for a in np.linspace(0, 2 * math.pi, 14)], "#ff8f86", 0.45, "soft", edge_width=0.03 * tall)

    # --- eyes, nose, mouth ---
    big = 1 - 0.22 * jaw
    for s in (-1, 1):
        x0, y0 = s * 0.185, 0.615
        wide, high = 0.090, 0.090 * big
        put = lambda x, y: at(x0 + s * x, y0 + y, 0.80)                         # x away from the nose
        white = [put(-wide, 0.012), put(-0.7 * wide, -0.70 * high), put(0.1 * wide, -high), put(0.8 * wide, -0.70 * high), put(1.02 * wide, 0.0), put(0.62 * wide, 0.82 * high), put(-0.45 * wide, 0.86 * high)]
        fill(white, "#ffffff")
        fill([put(-wide, 0.0), put(-0.7 * wide, -0.70 * high), put(0.1 * wide, -high), put(0.8 * wide, -0.70 * high), put(1.02 * wide, 0.0), put(0.6 * wide, -0.42 * high), put(-0.5 * wide, -0.42 * high)], "#c9cfe4", 0.8)
        rx, ry = 0.062, 0.084 * big
        look = lambda dx, dy: at(x0 - s * 0.008 + 0.012 * math.sin(t) + dx, y0 + 0.004 + dy, 0.80)
        oval = lambda dx, dy, a, b, n=18: [look(dx + a * math.cos(u), dy + b * math.sin(u)) for u in np.linspace(0, 2 * math.pi, n, endpoint=False)]
        fill(oval(0, 0, rx, ry), iris)
        fill([look(rx * 0.98 * math.cos(u), ry * 0.98 * math.sin(u)) for u in np.linspace(math.pi, 2 * math.pi, 10)] + [look(0, 0.12 * ry)], mixed(iris, "#120a28", 0.62), 0.95)
        fill(oval(0, 0.56 * ry, 0.60 * rx, 0.30 * ry), mixed(iris, "#ffffff", 0.5), 0.85)
        fill(oval(0, 0.02, 0.40 * rx, 0.44 * ry), "#1a1228")
        draw([*oval(0, 0, rx, ry), look(rx, 0)], 0.7, "even", mixed(iris, "#120a28", 0.8))
        fill(oval(-0.36 * rx * away, -0.42 * ry, 0.34 * rx, 0.26 * ry, 12), "#ffffff")
        fill(oval(0.42 * rx * away, 0.46 * ry, 0.16 * rx, 0.12 * ry, 9), "#ffffff")
        draw([put(-1.02 * wide, 0.018), put(-0.72 * wide, -0.72 * high), put(0.1 * wide, -1.04 * high), put(0.82 * wide, -0.74 * high), put(1.16 * wide, 0.10 * high)], 3.3 - jaw, [0.25, 0.75, 1.0, 1.0, 0.35])
        if jaw < 0.5:
            draw([put(0.86 * wide, -0.66 * high), put(1.25 * wide, -0.92 * high)], 1.6, [1.0, 0.1])
        draw([put(-0.35 * wide, 0.93 * high), put(0.25 * wide, 0.98 * high), put(0.78 * wide, 0.72 * high)], 1.0)
        draw([put(-0.62 * wide, -1.18 * high), put(0.1 * wide, -1.42 * high), put(0.8 * wide, -1.14 * high)], 0.7, "taper", mixed(line, skin, 0.25))
        draw([put(-0.85 * wide, -1.98 * high + 0.012 * smile), put(0.1 * wide, -2.28 * high), put(1.05 * wide, -1.95 * high)], 1.3 + 1.2 * jaw, "taper", mixed(locks, line, 0.5))
    draw([at(0.006, 0.775, 1.0), at(0.016 * (1 if t >= 0 else -1), 0.790, 1.05), at(0.002, 0.797, 1.0)], 0.8, "taper", mixed(line, skin, 0.2))
    m = 0.055 + 0.012 * max(0.0, smile)
    if smile > 0.55:                                                           # laughing, the mouth is open
        lips = [at(-m, 0.862, 0.9), at(0, 0.872, 0.95), at(m, 0.862, 0.9), at(0.6 * m, 0.905, 0.9), at(0, 0.920, 0.95), at(-0.6 * m, 0.905, 0.9)]
        shape(lips, "#b8434f", 0.8)
        fill([at(-0.5 * m, 0.902, 0.9), at(0, 0.892, 0.95), at(0.5 * m, 0.902, 0.9), at(0, 0.917, 0.95)], "#f08a8a")
    else:
        draw([at(-m, 0.882 - 0.016 * smile, 0.9), at(-0.4 * m, 0.884 + 0.004 * smile, 0.95), at(0.4 * m, 0.884 + 0.004 * smile, 0.95), at(m, 0.882 - 0.016 * smile, 0.9)], 1.0, "wave")
        draw([at(-0.25 * m, 0.912, 0.95), at(0.25 * m, 0.912, 0.95)], 0.6, "taper", blush)

    # --- the hair before it ---
    if hair == "none":
        draw(place([(cheek - 0.005, 0.34), (0.30, 0.09), (0, 0.0), (-0.30, 0.09), (-cheek + 0.005, 0.34)], 0.3), 1.05, "wave")
        return ops
    length = {"long": 1.18, "bob": 1.02, "short": 0.72, "tied": 1.02}[hair]
    for s in (-1, 1):                                                          # a lock before each ear
        strand = [at(s * x, y, 0.2) for x, y in ((0.47, 0.28), (0.475, 0.62), (0.44, length), (0.395, 0.80), (0.385, 0.45), (0.40, 0.30))]
        shape(strand, locks, 0.9)
        if s == away:
            fill([at(s * x, y, 0.2) for x, y in ((0.470, 0.42), (0.470, 0.64), (0.44, length - 0.02), (0.432, 0.70), (0.44, 0.44))], dim, 0.9)
    cap = place([*fringe], 0.30) + place(crown, 0.12)
    ops.append({"do": "wash", "points": [list(map(float, p)) for p in cap], "color": locks, "opacity": strong, "edge": "hard", "mottle": 0})
    draw([*cap, cap[0]], 1.0, "wave")
    fill(place([(away * x, y) for x, y in ((0.47, 0.33), (0.415, 0.11), (0.30, 0.0), (0.36, 0.16), (0.39, 0.34), (0.42, 0.44))], 0.15), dim, 0.85)
    # The light lies on the crown as a band with a jagged lower edge.
    ring = [(x, 0.145 - 0.10 * (1 - (x / 0.40) ** 2)) for x in np.linspace(-0.34, 0.34, 15)]
    fill(place([*ring, *[(x, y + (0.075 if i % 2 else 0.035)) for i, (x, y) in enumerate(ring)][::-1]], 0.2), lit, 0.75, straight=True)
    for i, x in enumerate(tips):
        draw(place([(0.10 * x, -0.03), (0.72 * x, 0.12), (x * 0.98 - 0.03, 0.34)], 0.25), 0.7, "taper", mixed(locks, "#1a1030", 0.6), 0.9)
    return ops


def mixed(a: str, b: str, k: float) -> str:
    from brushwork import rgb
    p, q = np.array(rgb(a)[:3]), np.array(rgb(b)[:3])
    return "#%02x%02x%02x" % tuple(int(round(255 * float(v))) for v in p + (q - p) * k)
