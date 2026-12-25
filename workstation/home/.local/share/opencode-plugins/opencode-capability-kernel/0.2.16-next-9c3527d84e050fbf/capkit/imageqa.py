"""Deterministic image/diagram checks on what GIMP reports (layers, text fit, per-layer alpha) and on the exported
pixels. Each finding names the layers involved, a severity, and a crop of the output as evidence, so a person or the
model can look at exactly the place in question instead of trusting a pass/fail line."""
from __future__ import annotations

import math
import re
import struct
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image

CJK = re.compile(r"[㐀-鿿豈-﫿　-〿＀-￯]")


def _cjk_families() -> set[str]:
    try:
        out = subprocess.run(["/usr/bin/fc-list", ":lang=zh", "family"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    fams = set()
    for line in out.splitlines():
        for f in line.split(","):
            fams.add(f.strip().lower())
    return fams


def load_alpha(path: str) -> np.ndarray:
    raw = Path(path).read_bytes()
    w, h = struct.unpack("<II", raw[:8])
    return np.frombuffer(raw[8:8 + w * h], dtype=np.uint8).reshape(h, w)


def hex_rgb(c: str | None):
    if not c or not isinstance(c, str) or not c.startswith("#") or len(c) not in (7, 9):
        return None
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def luminance(rgb) -> float:
    def ch(v):
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (ch(x) for x in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def point_rect_dist(px, py, box):
    """Distance from a point to the border of rectangle box [x,y,w,h] (0 on the border, >0 inside or outside)."""
    x, y, w, h = box
    inside = x <= px <= x + w and y <= py <= y + h
    if inside:
        return min(px - x, x + w - px, py - y, y + h - py)
    dx = max(x - px, 0, px - (x + w))
    dy = max(y - py, 0, py - (y + h))
    return math.hypot(dx, dy)


def point_poly_dist(px, py, poly):
    best = 1e18
    for i in range(len(poly)):
        (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % len(poly)]
        vx, vy = x2 - x1, y2 - y1
        t = max(0, min(1, ((px - x1) * vx + (py - y1) * vy) / ((vx * vx + vy * vy) or 1)))
        best = min(best, math.hypot(px - (x1 + t * vx), py - (y1 + t * vy)))
    return best


def shape_border_dist(px, py, meta):
    box = meta.get("box")
    if not box:
        return None
    x, y, w, h = box
    k = meta.get("kind")
    if k == "diamond":
        return point_poly_dist(px, py, [(x + w / 2, y), (x + w, y + h / 2), (x + w / 2, y + h), (x, y + h / 2)])
    if k == "ellipse":
        # approximate: distance to the ellipse along the ray from the centre
        cx, cy, rx, ry = x + w / 2, y + h / 2, w / 2, h / 2
        ang = math.atan2(py - cy, px - cx)
        ex, ey = cx + rx * math.cos(ang), cy + ry * math.sin(ang)
        return math.hypot(px - ex, py - ey)
    return point_rect_dist(px, py, box)


def check(inspect: dict, alpha: dict, textfit: dict, png_path: str | None, evidence_dir: Path, *,
          expect: dict | None = None) -> dict:
    expect = expect or {}
    evidence_dir.mkdir(parents=True, exist_ok=True)
    findings = []
    W, H = inspect["width"], inspect["height"]
    layers = inspect["layers"]
    by_name = {l["name"]: l for l in layers}
    scale = alpha["scale"]
    full = Image.open(png_path).convert("RGBA") if png_path else None
    # A painting or a collage: shapes there are parts of a picture, not nodes, and lie over each other and over the edge on
    # purpose (2026-12-23: a landscape failed with 24 errors for "nodes" that overlapped and "arrows" without targets).
    artwork = bool(expect.get("artwork"))

    def crop(tag, box, pad=40):
        if full is None or not box:
            return None
        x, y, w, h = (int(v) for v in box)
        c = full.crop((max(0, x - pad), max(0, y - pad), min(W, x + w + pad), min(H, y + h + pad)))
        if c.width < 2 or c.height < 2:
            return None
        p = evidence_dir / f"{len(findings):03d}-{tag}.png"
        c.save(p)
        return str(p)

    def add(sev, code, msg, box=None, layers_=None):
        findings.append({"severity": sev, "code": code, "message": msg, "layers": layers_ or [],
                         "box": [int(v) for v in box] if box else None, "evidence": crop(code.lower(), box)})

    # 1. canvas
    if expect.get("width") and (W, H) != (expect["width"], expect["height"]):
        add("error", "CANVAS_SIZE", f"canvas {W}x{H}, expected {expect['width']}x{expect['height']}")
    # 2. off-canvas
    for l in layers:
        if artwork or l["kind"] == "group" or not l["visible"]:
            continue
        if l["x"] < -2 or l["y"] < -2 or l["x"] + l["width"] > W + 2 or l["y"] + l["height"] > H + 2:
            meta_box = (l.get("meta") or {}).get("box")
            real = meta_box or [l["x"], l["y"], l["width"], l["height"]]
            if real[0] < 0 or real[1] < 0 or real[0] + real[2] > W or real[1] + real[3] > H:
                add("error", "OFF_CANVAS", f"layer {l['name']} extends past the canvas", real, [l["name"]])
    # 3. text fit and fonts
    cjk_fams = _cjk_families()
    for t in textfit.get("text_layers", []):
        if t["clipped"]:
            add("error", "TEXT_CLIPPED", f"text in {t['name']} needs {t['rendered_height']} px but its box is {t['box'][3]} px "
                f"high: the last line(s) are cut off", t["box"], [t["name"]])
        if CJK.search(t["text"] or ""):
            fam = re.sub(r"\s+(regular|bold|medium|light|black|thin|semibold|heavy)$", "", t["font"].lower()).strip()
            if cjk_fams and fam not in cjk_fams:
                add("error", "FONT_NO_CJK", f"{t['name']} uses '{t['font']}', which has no Chinese glyphs", t["box"], [t["name"]])
    # 4. pixel overlaps from alpha maps
    al = []
    for l in alpha["layers"]:
        kind = (l.get("meta") or {}).get("kind") or l["kind"]
        if kind in ("fill",) or l["name"] in expect.get("ignore_layers", []):
            continue
        a = load_alpha(l["alpha"]) > 40
        al.append((l, kind, a))
    canvas = (alpha["height"], alpha["width"])

    def place(l, a):
        m = np.zeros(canvas, dtype=bool)
        x, y = l["ax"], l["ay"]
        h, w = a.shape
        x0, y0, x1, y1 = max(0, x), max(0, y), min(canvas[1], x + w), min(canvas[0], y + h)
        if x1 > x0 and y1 > y0:
            m[y0:y1, x0:x1] = a[y0 - y:y1 - y, x0 - x:x1 - x]
        return m
    placed = {l["name"]: (l, kind, place(l, a)) for l, kind, a in al}
    texts = [v for v in placed.values() if v[0]["kind"] == "text"]
    lines = [v for v in placed.values() if v[1] in ("arrow", "line")]
    min_px = max(2, int(expect.get("overlap_px", 60) * scale * scale))

    def overlap_box(m):
        ys, xs = np.nonzero(m)
        return [xs.min() / scale, ys.min() / scale, (xs.max() - xs.min() + 1) / scale, (ys.max() - ys.min() + 1) / scale]
    refine = expect.get("_refine")  # callable(names, box) -> full-scale overlap pixel count, or None

    def confirmed(a_name, b_name, box):
        if not refine:
            return True
        n = refine([a_name, b_name], box)
        return n is None or n >= expect.get("overlap_px_full", 4)
    for tl, _k, tm in texts:
        for ll, _lk, lm in lines:
            ov = tm & lm
            if ov.sum() >= min_px and confirmed(tl["name"], ll["name"], overlap_box(ov)):
                add("error", "TEXT_OVER_ARROW", f"text {tl['name']} is crossed by {ll['name']}", overlap_box(ov),
                    [tl["name"], ll["name"]])
    for i in range(len(texts)):
        for j in range(i + 1, len(texts)):
            ov = texts[i][2] & texts[j][2]
            if ov.sum() >= min_px:
                add("error", "TEXT_OVER_TEXT", f"text {texts[i][0]['name']} overlaps {texts[j][0]['name']}",
                    overlap_box(ov), [texts[i][0]["name"], texts[j][0]["name"]])
    # 5. node overlaps (shapes on the same level, not containers)
    LEGEND = lambda l: (l.get("meta") or {}).get("role") == "legend" or bool(re.search(r"(^|[-_])leg(end)?([-_\d]|$)", str(l.get("name", ""))))
    shapes = [l for l in layers if (l.get("meta") or {}).get("kind") in ("rect", "diamond", "ellipse", "hexagon", "parallelogram")
              and (l.get("meta") or {}).get("role") != "zone" and l["visible"] and not LEGEND(l)]
    zone_boxes = [(l["name"], l["meta"]["box"]) for l in layers if (l.get("meta") or {}).get("role") == "zone" and (l.get("meta") or {}).get("box")]
    shapes = [] if artwork else shapes
    for i in range(len(shapes)):
        for j in range(i + 1, len(shapes)):
            a, b = shapes[i]["meta"]["box"], shapes[j]["meta"]["box"]
            ix = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
            iy = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
            if ix > 4 and iy > 4:
                add("error", "NODE_OVERLAP", f"nodes {shapes[i]['name']} and {shapes[j]['name']} overlap",
                    [max(a[0], b[0]), max(a[1], b[1]), ix, iy], [shapes[i]["name"], shapes[j]["name"]])
    # 6. arrow endpoints land on their shapes
    tol = expect.get("connect_tolerance", 14)
    arrows = [l for l in layers if (l.get("meta") or {}).get("kind") in ("arrow", "line") and not LEGEND(l) and not artwork]
    unconnected = 0
    for l in arrows:
        m = l["meta"]
        pts = m.get("points") or []
        if not (m.get("from") and m.get("to")):
            unconnected += 1
            add("warning", "ARROW_UNLABELLED", f"{l['name']} does not say which nodes it connects", None, [l["name"]])
            continue
        for end, node_name, p in (("start", m["from"], pts[0]), ("end", m["to"], pts[-1])):
            node = by_name.get(node_name)
            if not node:
                add("error", "ARROW_TARGET_MISSING", f"{l['name']} {end} names missing node {node_name}", None, [l["name"]])
                continue
            dist = shape_border_dist(p[0], p[1], node.get("meta") or {})
            if dist is None:
                continue
            if dist > tol:
                add("error", "ARROW_NOT_CONNECTED", f"{l['name']} {end} is {dist:.0f} px from the edge of {node_name}",
                    [p[0] - 30, p[1] - 30, 60, 60], [l["name"], node_name])
    # 7. text contrast against what is really rendered behind it. The background is the median colour of a thin ring
    #    just outside the text box (never text, whatever the colours); compared with the text colour as a WCAG ratio.
    rgb = np.asarray(full.convert("RGB"), dtype=np.int32) if full is not None else None
    for t in [l for l in layers if l["kind"] == "text" and l["visible"]]:
        tc = hex_rgb((t.get("text") or {}).get("color"))
        if not tc or rgb is None:
            continue
        g = 6
        x0, y0, x1, y1 = t["x"], t["y"], t["x"] + t["width"], t["y"] + t["height"]
        ring = np.zeros((H, W), dtype=bool)
        ring[max(0, y0 - g):min(H, y1 + g), max(0, x0 - g):min(W, x1 + g)] = True
        ring[max(0, y0):min(H, y1), max(0, x0):min(W, x1)] = False
        if ring.sum() < 20:
            continue
        bg = tuple(int(v) for v in np.median(rgb[ring], axis=0))
        r = contrast(tc, bg)
        if r < expect.get("min_contrast", 4.5):
            add("error", "LOW_CONTRAST", f"text {t['name']} ({'#%02x%02x%02x' % tc}) on background {'#%02x%02x%02x' % bg}: "
                f"contrast {r:.1f}:1, need ≥ {expect.get('min_contrast', 4.5)}", [x0, y0, x1 - x0, y1 - y0], [t["name"]])
    # 7b. what a reviewer sees that the geometry above does not (2026-11-08 audit of a real diagram):
    #     empty nodes, text not centred in its node, text too small for the canvas, nodes straddling or outside zones
    text_layers = [l for l in layers if l["kind"] == "text" and l["visible"] and not LEGEND(l)]
    alpha_by_name = {l["name"]: l for l in alpha["layers"]}

    def text_bbox(t):
        al = alpha_by_name.get(t["name"])
        if not al:
            return [t["x"], t["y"], t["width"], t["height"]]
        a = load_alpha(al["alpha"]) > 40
        ys, xs = np.nonzero(a)
        if not len(xs):
            return None
        return [t["x"] + xs.min() / scale, t["y"] + ys.min() / scale, (xs.max() - xs.min() + 1) / scale, (ys.max() - ys.min() + 1) / scale]
    min_font = expect.get("min_font", max(20, round(H / 72)))
    for s_ in shapes:
        x, y, w, h = s_["meta"]["box"]
        inside = [t for t in text_layers if x <= t["x"] + t["width"] / 2 <= x + w and y <= t["y"] + t["height"] / 2 <= y + h]
        if not inside:
            add("error", "NODE_EMPTY", f"node {s_['name']} has no text inside", [x, y, w, h], [s_["name"]])
            continue
        for t in inside:
            bb = text_bbox(t)
            if bb is None:
                add("error", "NODE_EMPTY", f"node {s_['name']}: its text layer {t['name']} renders nothing", [x, y, w, h], [s_["name"], t["name"]])
                continue
            dx = (bb[0] + bb[2] / 2) - (x + w / 2)
            dy = (bb[1] + bb[3] / 2) - (y + h / 2)
            if len(inside) == 1 and (abs(dy) > 0.18 * h or abs(dx) > 0.35 * w):
                add("warning", "TEXT_OFF_CENTER", f"text {t['name']} sits {dx:+.0f}px/{dy:+.0f}px from the centre of {s_['name']}",
                    [x, y, w, h], [t["name"], s_["name"]])
    # text that exists but cannot be seen: covered by a shape above it in the stack, or drawn in the colour behind it.
    # Measured on the exported pixels where the text's own glyphs are.
    if full is not None:
        rgb_full = np.asarray(full.convert("RGB"), dtype=np.int32)
        for t in text_layers:
            tc = hex_rgb((t.get("text") or {}).get("color"))
            al = alpha_by_name.get(t["name"])
            if not tc or not al:
                continue
            a = load_alpha(al["alpha"]) > 160
            ys, xs = np.nonzero(a)
            if len(xs) < 8:
                continue
            px = np.clip((t["x"] + xs / scale).astype(int), 0, W - 1)
            py = np.clip((t["y"] + ys / scale).astype(int), 0, H - 1)
            seen = (np.abs(rgb_full[py, px] - np.array(tc)).sum(axis=1) < 60).mean()
            if seen < 0.15:
                above = [l["name"] for l in layers[:layers.index(next(x for x in layers if x["name"] == t["name"]))]
                         if (l.get("meta") or {}).get("box") and (lambda b: b[0] <= t["x"] + t["width"] / 2 <= b[0] + b[2]
                                                                   and b[1] <= t["y"] + t["height"] / 2 <= b[1] + b[3])(l["meta"]["box"])]
                add("error", "TEXT_INVISIBLE", f"text {t['name']} ('{(t.get('text') or {}).get('text', '')[:30]}') is not visible in the output"
                    + (f"; it lies under {above[:2]} in the layer stack" if above else "; its colour matches what is behind it"),
                    [t["x"], t["y"], t["width"], t["height"]], [t["name"]] + above[:2])
    # layers that are drawn but covered: by the stack order, each layer's pixels against the union of the opaque
    # pixels of every layer above it (2026-11-08: zone underlays sent below the background disappeared under a PASS)
    order = [l["name"] for l in layers]
    cover = np.zeros(canvas, dtype=bool)
    full_opaque = {}
    for l in alpha["layers"]:
        a8 = load_alpha(l["alpha"])
        m = np.zeros(canvas, dtype=bool)
        x, y = l["ax"], l["ay"]
        hh, ww = a8.shape
        x0, y0, x1, y1 = max(0, x), max(0, y), min(canvas[1], x + ww), min(canvas[0], y + hh)
        if x1 > x0 and y1 > y0:
            m[y0:y1, x0:x1] = a8[y0 - y:y1 - y, x0 - x:x1 - x] > 200
        full_opaque[l["name"]] = (m, l)
    for name in order:
        if name not in full_opaque:
            continue
        m, l = full_opaque[name]
        mine = int(m.sum())
        kind = (l.get("meta") or {}).get("kind") or l["kind"]
        if not artwork and mine >= 40 and kind not in ("fill",) and l.get("opacity", 100) > 20 and not LEGEND(l):
            hidden = float((m & cover).sum()) / mine
            if hidden > 0.9:
                above = [n for n in order[:order.index(name)] if n in full_opaque and (full_opaque[n][0] & m).sum() > 0.3 * mine][:2]
                add("error", "LAYER_HIDDEN", f"{name} is {hidden:.0%} covered by layers above it ({', '.join(above) or 'several'}); "
                    "it does not show in the output", [l["x"], l["y"], l["width"], l["height"]], [name] + above)
        if l.get("opacity", 100) >= 90:
            cover |= m
    # text ink that leaves its node (rectangles: the box; diamonds: the inscribed rhombus)
    def ink_inside(t, s_):
        """Is this text this shape's label? By the centre of its ink (not its text box), inside the shape itself."""
        bb = text_bbox(t)
        if not bb:
            return None
        x, y, w, h = s_["meta"]["box"]
        cx, cy = bb[0] + bb[2] / 2, bb[1] + bb[3] / 2
        if s_["meta"].get("kind") == "diamond":
            return bb if abs(cx - (x + w / 2)) / (w / 2) + abs(cy - (y + h / 2)) / (h / 2) <= 0.8 else None
        return bb if x <= cx <= x + w and y <= cy <= y + h else None
    for s_ in shapes:
        x, y, w, h = s_["meta"]["box"]
        for t in text_layers:
            bb = ink_inside(t, s_)
            if not bb:
                continue
            corners = [(bb[0], bb[1]), (bb[0] + bb[2], bb[1]), (bb[0], bb[1] + bb[3]), (bb[0] + bb[2], bb[1] + bb[3])]
            if s_["meta"].get("kind") == "diamond":
                cx, cy = x + w / 2, y + h / 2
                out = max(abs(px - cx) / (w / 2) + abs(py - cy) / (h / 2) for px, py in corners) > 1.0
            else:
                out = bb[0] < x - 1 or bb[1] < y - 1 or bb[0] + bb[2] > x + w + 1 or bb[1] + bb[3] > y + h + 1
            if out:
                add("error", "TEXT_OVERFLOWS_NODE", f"text {t['name']} ('{(t.get('text') or {}).get('text', '')[:24]}') runs outside {s_['name']}",
                    [min(bb[0], x), min(bb[1], y), max(bb[0] + bb[2], x + w) - min(bb[0], x), max(bb[1] + bb[3], y + h) - min(bb[1], y)],
                    [t["name"], s_["name"]])
    # texts so close they read as one
    boxes = [(t, text_bbox(t)) for t in text_layers]
    boxes = [(t, b) for t, b in boxes if b]
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            (ta, a_), (tb, b_) = boxes[i], boxes[j]
            gx = max(a_[0], b_[0]) - min(a_[0] + a_[2], b_[0] + b_[2])
            gy = max(a_[1], b_[1]) - min(a_[1] + a_[3], b_[1] + b_[3])
            if gx < 6 and gy < 6:
                if gx < 0 and gy < 0:
                    continue  # real overlap is TEXT_OVER_TEXT above
                add("warning", "TEXT_TOO_CLOSE", f"texts {ta['name']} and {tb['name']} are {max(gx, gy):.0f}px apart",
                    [min(a_[0], b_[0]), min(a_[1], b_[1]), max(a_[0] + a_[2], b_[0] + b_[2]) - min(a_[0], b_[0]),
                     max(a_[1] + a_[3], b_[1] + b_[3]) - min(a_[1], b_[1])], [ta["name"], tb["name"]])
    for t in text_layers:
        size = (t.get("text") or {}).get("size") or 0
        if size and size < min_font:
            add("warning", "FONT_TOO_SMALL", f"text {t['name']} is {size:.0f}px; on a {W}x{H} canvas use at least {min_font}px",
                [t["x"], t["y"], t["width"], t["height"]], [t["name"]])
    if zone_boxes:
        for s_ in shapes:
            x, y, w, h = s_["meta"]["box"]
            states = []
            for zn, (zx, zy, zw, zh) in zone_boxes:
                ix = min(x + w, zx + zw) - max(x, zx)
                iy = min(y + h, zy + zh) - max(y, zy)
                if ix > 0 and iy > 0:
                    states.append((zn, ix * iy >= 0.98 * w * h))
            if not states:
                add("warning", "NODE_OUTSIDE_ZONES", f"node {s_['name']} is not inside any zone", [x, y, w, h], [s_["name"]])
            elif not any(full for _, full in states):
                add("warning", "NODE_ON_ZONE_BORDER", f"node {s_['name']} straddles the border of {states[0][0]}", [x, y, w, h],
                    [s_["name"], states[0][0]])
    # 8. output pixels
    out_stats = None
    if full is not None:
        arr = np.asarray(full.convert("L"), dtype=np.float32)
        out_stats = {"width": full.width, "height": full.height, "mean": round(float(arr.mean()), 1),
                     "std": round(float(arr.std()), 1)}
        if arr.std() < 3:
            add("error", "OUTPUT_BLANK", "the exported image is (nearly) a single colour")
    nodes = [s for s in shapes]
    zones = [l for l in layers if (l.get("meta") or {}).get("role") == "zone"]
    stats = {"nodes": len(nodes), "zones": len(zones), "arrows": len(arrows), "text_layers": len(texts),
             "unlabelled_arrows": unconnected, "decisions": sum(1 for s in shapes if s["meta"].get("kind") == "diamond"),
             "output": out_stats}
    for k, v in (("min_nodes", "nodes"), ("min_zones", "zones"), ("min_arrows", "arrows"), ("min_decisions", "decisions")):
        if expect.get(k) and stats[v] < expect[k]:
            findings.append({"severity": "error", "code": f"TOO_FEW_{v.upper()}", "message": f"{stats[v]} {v}, expected ≥ {expect[k]}",
                             "layers": [], "box": None, "evidence": None})
    errors = sum(1 for f in findings if f["severity"] == "error")
    return {"pass": errors == 0, "errors": errors, "warnings": len(findings) - errors, "stats": stats, "findings": findings}
