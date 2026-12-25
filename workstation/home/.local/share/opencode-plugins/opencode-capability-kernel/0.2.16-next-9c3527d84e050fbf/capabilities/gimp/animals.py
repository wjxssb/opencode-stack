"""Animals as solid shapes with known proportions, painted by the same `form` as everything else. A model that places the masses of a cat from memory
gets a snowman or a bottle and takes it back four times (2026-12-24); it knows what a cat looks like once it stands there. A table, not a drawing: to add
an animal, give the circles its body is strung on, far parts first, facing right, the ground at the lower edge of its box."""
from __future__ import annotations

import numpy as np

from brushwork import SKETCH, rgb

# size: the box the numbers are told in; parts as in form; ground: where it stands. The marks are painted over the form, see `animal`.
ANIMALS = {
    "cat": {"size": (76, 100), "parts": [
        [[56, 90, 5.5], [68, 93, 5.2], [75, 87, 4.6], [74, 79, 3.8], [69, 76, 2.4]],                                     # tail
        [[38, 80, 19], [38, 66, 16.5], [37.5, 53, 13.5], [37, 42, 10.5]],                                                # body
        [[20, 85, 10], [17, 94, 5]], [[56, 85, 10], [59, 94, 5]],                                                        # thighs and hind paws
        [[32, 58, 6.5], [31.5, 76, 4.8], [31, 91, 4.4], [30, 95.5, 4.6]], [[43, 58, 6.5], [44, 76, 4.8], [44.5, 91, 4.4], [45.5, 95.5, 4.6]],
        [[27, 17, 6.5], [22.5, 4, 1.2]], [[48, 17, 6.5], [52.5, 4, 1.2]],                                                # ears
        [[31.5, 27, 12.6], [37.5, 25, 14], [43.5, 27, 12.6]]],
        "eyes": [(31.2, 25.5, 2.9), (43.8, 25.5, 2.9)], "iris": "#a8b545", "slit": True},
    "dog": {"size": (106, 100), "parts": [
        [[16, 38, 4.6], [6, 28, 3.6], [3, 15, 1.6]],
        [[32, 52, 10], [32, 66, 5], [27, 78, 3.6], [31, 92, 3.0], [34, 96, 3.4]], [[70, 54, 7], [71, 70, 4.2], [70, 90, 3.3], [73, 96, 3.6]],
        [[24, 46, 13], [42, 46, 11.5], [62, 46, 14.5]], [[65, 41, 11], [75, 27, 9.5]],
        [[81, 19, 10.8], [82, 22, 9.5], [93, 26, 5.6], [99, 26.5, 4.6]], [[75, 13, 5], [70.5, 23, 5], [71, 31, 3]],
        [[24, 50, 12], [20, 66, 6], [15, 78, 3.9], [19, 92, 3.3], [22.5, 96, 3.8]], [[62, 53, 9], [62.5, 69, 4.9], [61, 90, 3.7], [64.5, 96, 4.1]]],
        "eyes": [(86.5, 18, 1.7)], "iris": "#4a2f1c", "nose": (102, 23.5, 2.5), "mouth": [(101, 29.2), (95, 30.2), (89.5, 29)]},
    "horse": {"size": (172, 112), "parts": [
        [[53, 55, 11], [46, 70, 6.4], [27, 81, 4.2], [11, 93, 2.9], [4, 98, 3.0]], [[112, 56, 10], [137, 66, 5.0], [156, 70, 3.2], [165, 77, 3.0]],          # the far legs: thigh, hock, cannon, hoof
        [[135.5, 1, 2.3], [138, -7, 0.7]],
        [[51, 47, 18], [68, 46.5, 16.2], [88, 49, 17.4], [105, 49, 17.6]], [[108, 43, 15.4], [121, 25.5, 11.2], [132, 10.5, 8.2]],
        [[133, 9, 8.2], [141.5, 16, 6.2], [150.5, 26, 4.4], [154, 30.5, 4.1]], [[130, 1.5, 2.7], [130, -8, 0.7]],
        [[50, 51, 16.5], [55.5, 67, 9.0], [41, 84, 5.0], [31, 100, 3.2], [25, 106, 3.4]], [[107, 55, 12], [125, 72, 5.6], [114, 87, 3.4], [105, 86, 3.4]]],
        "hooves": [((9, 94.5), (1.5, 100)), ((159, 72.5), (167, 80)), ((29.5, 102), (22, 108.5)), ((111, 87.5), (102.5, 85.5))],
        "eyes": [(137.5, 9.5, 1.5)], "iris": "#2a1c14", "nostril": (154.5, 29.5),
        "hair": [((131, 0), (-16, 1)), ((126, 5), (-19, 3)), ((121, 11), (-20, 6)), ((115.5, 17.5), (-20, 8)), ((110, 24), (-19, 10)), ((104.5, 31), (-16, 10)),
                 ((37, 36), (-34, -7)), ((35, 38), (-39, 2)), ((35, 41), (-37, 11)), ((35, 44), (-30, 19))]},
    "bird": {"size": (100, 100), "parts": [
        [[28, 66, 7], [10, 84, 4.4], [2, 92, 2.6]], [[38, 60, 16], [52, 48, 19], [62, 36, 15], [69, 23, 12.5]], [[54, 44, 12], [40, 58, 9.5], [20, 76, 3]]],
        "eyes": [(73, 20, 2.2)], "iris": "#1c1512", "beak": [(80, 18.5), (92, 23.5), (80, 26.5)], "legs": [((46, 74), (47, 96)), ((54, 70), (56, 96))], "plumes": True},
    "fish": {"size": (140, 74), "parts": [[[12, 37, 3.6], [30, 37, 9.5], [58, 36, 18], [88, 37, 17.5], [112, 40, 10], [124, 42, 5]]],
        "eyes": [(112, 36.5, 2.6)], "iris": "#1c1512", "gill": [(101, 25), (96.5, 37), (100, 51)], "scales": [(28, 98), 37],
        "fins": [[(16, 36), (4, 18), (-6, 14), (0, 34), (-8, 62), (4, 56), (16, 40)], [(48, 20), (56, 4), (74, 3), (92, 20), (70, 17)], [(76, 54), (66, 68), (60, 70), (64, 54)], [(92, 44), (78, 56), (72, 54), (84, 42)]]},
}


def animal(o: dict, rng) -> list:
    """points: two corners of the box it fills; it keeps its proportions and stands on the lower edge."""
    from things import form, hexed
    a = ANIMALS[o.get("kind") or "cat"]
    p = np.asarray(o["points"], float)
    lo, hi = p.min(0), p.max(0)
    unit = min((hi[0] - lo[0]) / a["size"][0], (hi[1] - lo[1]) / a["size"][1])
    way = -1 if float(o.get("turn") or 0) < 0 else 1                         # told facing right
    left, top = (lo[0] + hi[0]) / 2 - way * unit * a["size"][0] / 2, hi[1] - unit * a["size"][1]
    at = lambda x, y: [float(left + way * unit * x), float(top + unit * y)]
    dry, brush = (o.get("brush") or "watercolor") in SKETCH, o.get("brush") or "watercolor"
    coat, strong = o.get("color") or "#c98a4b", float(o.get("opacity", 0.95))
    deep = o.get("color_to") or hexed(np.array(rgb(coat)[:3]) * 0.42)
    ink = coat if dry else hexed(np.array(rgb(coat)[:3]) * 0.2)                 # its dark places are of its colour: brown hooves on a horse in black ink were painted over by hand (2026-12-24)
    fine = "ink-pen" if brush not in SKETCH else brush
    body = {k: o[k] for k in ("color_to", "light", "outline", "ground", "canvas") if o.get(k) is not None}
    ops: list = []

    def stroke(points, size, tone=1.0, press="taper", colour=None, brush=None):
        ops.append({"do": "stroke", "points": [at(*q) for q in points], "brush": brush or fine, "color": colour or ink, "size": max(0.8, size * unit), "opacity": strong * tone, "pressure": press})

    def lock(points, size):                                                  # hair: a brush lays it in one touch, a point strand by strand
        for _ in range(1 if not dry else 7):
            by = rng.uniform(-0.45, 0.45, 2) * size if dry else np.zeros(2)
            stroke([np.asarray(q) + by * k for q, k in zip(points, (0.6, 1.0, 1.5))], size if not dry else 0.55, 0.85, "taper", deep if not dry else ink, "ink-brush" if not dry else None)

    def fill(points, colour, tone=1.0, edge="hard"):
        ops.append({"do": "wash", "points": [at(*q) for q in points], "color": colour, "opacity": strong * tone, "edge": edge, "mottle": 0})

    ring = lambda x, y, rx, ry, n=16: [(x + rx * np.cos(t), y + ry * np.sin(t)) for t in np.linspace(0, 2 * np.pi, n, endpoint=False)]
    for fin in a.get("fins", []):
        fill(fin, coat, 0.6 if not dry else 0.3, "wet")
        root = np.mean([fin[0], fin[-1]], 0)
        for q in fin[1:-1]:
            stroke([root, (np.asarray(q) + root) / 2 + rng.normal(0, 0.6, 2), q], 0.8, 0.6, "taper", deep)
    for s, e in a.get("legs", []):
        stroke([s, e], 2.0, 0.9, "even", "#7a5a3a" if not dry else ink)
        for toe in (-5, 3, 7):
            stroke([e, (e[0] + toe, e[1] + 2.5)], 1.3, 0.9, "taper", "#7a5a3a" if not dry else ink)
    for (x, y), (dx, dy) in a.get("hair", [])[6:]:                           # the tail behind the body
        for k in range(3):
            lock([(x + 4, y), (x + 0.45 * dx, y + 0.1 * dy - 3 + k), (x + dx + rng.normal(0, 2), y + dy + rng.normal(0, 2))], 4.2)
    ops += form({"do": "form", "parts": [[[*at(x, y), r * unit] for x, y, r in part] for part in a["parts"]], "color": coat, "brush": brush, "opacity": strong, "outline": 0.45, **body}, rng)
    for s, e in a.get("hooves", []):
        s, e = np.asarray(s, float), np.asarray(e, float)
        along = (e - s) / np.hypot(*(e - s))
        side = np.array([-along[1], along[0]])
        fill([s + side * 2.7, s - side * 2.7, e - side * 3.6 + along, e + side * 3.6 + along], ink, 0.9 if not dry else 0.6)
    for (x, y), (dx, dy) in a.get("hair", [])[:6]:                           # the mane over the neck
        for k in range(3):
            lock([(x + rng.normal(0, 1), y + 1.5 * k), (x + 0.5 * dx, y + 0.1 * dy - 1 + 2 * k), (x + dx + rng.normal(0, 2), y + dy + 2 * k)], 3.0)
    for x, y, r in a["eyes"]:
        stare = a.get("slit")
        fill(ring(x, y, 1.12 * r if stare else r, r), a["iris"] if stare and not dry else ink if dry else a["iris"], 0.95 if not (dry and stare) else 0.35)
        if stare:
            fill(ring(x, y, 0.42 * r, 0.88 * r), "#15100e")
            out = 1 if x > a["size"][0] / 2 else -1                              # the outer corner higher than the inner: lower, it looks sad
            stroke([(x - out * 1.3 * r, y + 0.45 * r), (x - out * 0.4 * r, y - 0.95 * r), (x + out * 0.6 * r, y - 1.0 * r), (x + out * 1.45 * r, y - 0.45 * r)], 0.75, 1.0, "wave", ink)
        fill(ring(x - 0.3 * r, y - 0.35 * r, 0.28 * r, 0.28 * r, 9), "#ffffff" if not dry else o.get("ground") or "#ffffff")
    if o.get("kind", "cat") == "cat":
        for x, tip, foot in ((26.5, 23.4, 31), (48.5, 51.6, 44)):
            fill([(tip, 8), (x - 3.4, 17), (foot, 14.5)], "#d98f80" if not dry else ink, 0.55 if not dry else 0.3, "wet")
        fill(ring(37.5, 35.2, 6.4, 3.8), "#fff6ea" if not dry else o.get("ground") or "#ffffff", 0.6, "soft")
        fill([(35.6, 31.4), (39.4, 31.4), (37.5, 33.5)], "#c9705f" if not dry else ink)
        for s in (-1, 1):
            stroke([(37.5, 33.5), (37.5 + s * 0.6, 35.6), (37.5 + s * 2.6, 36.3), (37.5 + s * 4.4, 35.2)], 0.6, 0.9)
            for k in (-1, 0, 1):
                stroke([(37.5 + s * 6, 34.6 + 1.1 * k), (37.5 + s * 14, 33.4 + 2.2 * k), (37.5 + s * 23, 34.6 + 4.2 * k)], 0.42, 0.8, [0.9, 0.7, 0.4, 0.1])
            for k in (-1.5, 1.5):
                stroke([(37.5 + s * 7.4 + k, 93.8), (37.5 + s * 7.4 + 1.07 * k, 97)], 0.5, 0.7)
    if "nose" in a:
        x, y, r = a["nose"]
        fill(ring(x, y, 1.1 * r, 0.85 * r), "#1d1614" if not dry else ink)
        stroke(a["mouth"], 0.7, 0.9)
    if "nostril" in a:
        x, y = a["nostril"]
        stroke([(x - 1, y - 0.6), (x + 0.6, y + 0.8)], 1.1, 0.9)
        stroke([(x + 1.2, y + 4), (x - 3, y + 3.4), (x - 6, y + 1.2)], 0.6, 0.8)
    if "beak" in a:
        fill(a["beak"], "#d9932f" if not dry else ink, 0.95 if not dry else 0.4)
        stroke([(80, 22.8), (91, 23.6)], 0.6, 0.9)
    if a.get("plumes"):
        for i, u in enumerate(np.linspace(0, 1, 6)):
            stroke([(62 - 16 * u, 40 + 8 * u), (46 - 14 * u, 55 + 7 * u), (30 - 10 * u, 69 + 6 * u)], 1.0, 0.6, "taper", deep)
    if "gill" in a:
        stroke(a["gill"], 0.9, 0.85, "wave", deep)
        (x0, x1), mid = a["scales"]
        for i, x in enumerate(np.arange(x0, x1 - 6, 7.5)):
            high = 17.5 * np.sin(np.pi * (x - 4) / 118) ** 0.8
            for y in np.arange(-high + 4 + (i % 2) * 3, high - 3, 6.2):
                stroke([(x + 3, mid + y - 2.8), (x - 0.4, mid + y), (x + 3, mid + y + 2.8)], 0.5, 0.5, "wave", deep)
        stroke([(127, 44.2), (122.5, 45.4), (119.5, 44.6)], 0.7, 0.9, "taper", deep)
    return ops
