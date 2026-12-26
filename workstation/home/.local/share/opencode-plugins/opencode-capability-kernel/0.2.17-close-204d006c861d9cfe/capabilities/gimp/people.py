"""Articulated hands and whole human figures in varied poses, built as washes, shading and strokes of brushwork.py.

2026-12-25 (II.8): models painting hands or whole people in action strokes-by-stroke produced mitten blobs, stiff stick limbs,
or misaligned proportions. Here joints, tapered segments, garments, faces and five-fingered hands are derived together from
a spine/axis, pose kind, facing angle and lighting direction.
"""
from __future__ import annotations

import math

import numpy as np

from brushwork import SKETCH, spline
from faces import face, mixed

HANDS = ("open", "pointing", "fist", "holding", "wave", "peace")
FIGURES = ("standing", "walking", "sitting", "running", "reaching", "dancing", "crouching")


def _taper_poly(path: list[np.ndarray], widths: list[float], side_perp: np.ndarray | None = None) -> list[np.ndarray]:
    """Closed tapered capsule polygon around an articulated bone centerline."""
    pts = [np.asarray(p, float) for p in path]
    n = len(pts)
    left, right = [], []
    for i, p in enumerate(pts):
        if i == 0:
            tan = pts[1] - pts[0]
        elif i == n - 1:
            tan = pts[-1] - pts[-2]
        else:
            tan = pts[i + 1] - pts[i - 1]
        norm = float(np.hypot(*tan))
        if norm < 1e-6:
            perp = side_perp if side_perp is not None else np.array([1.0, 0.0])
        else:
            perp = np.array([tan[1], -tan[0]]) / norm
        w = widths[i] * 0.5
        left.append(p + perp * w)
        right.append(p - perp * w)
    tip_dir = pts[-1] - pts[-2]
    tn = float(np.hypot(*tip_dir))
    tip_dir = (tip_dir / tn) if tn > 1e-6 else np.array([0.0, 1.0])
    tip = [pts[-1] + tip_dir * (widths[-1] * 0.40)]
    base_dir = pts[0] - pts[1]
    bn = float(np.hypot(*base_dir))
    base_dir = (base_dir / bn) if bn > 1e-6 else -tip_dir
    base = [pts[0] + base_dir * (widths[0] * 0.18)]
    return [*base, *left, *tip, *reversed(right)]


def _curve_points(pts: list[np.ndarray], detail: int = 3) -> np.ndarray:
    arr = np.asarray(pts, float)
    if len(arr) < 3:
        return arr
    return spline(arr, max(1.0, float(np.hypot(*(arr[-1] - arr[0]))) / max(8, detail * len(arr))))


def hand(o: dict, rng) -> list:
    """An articulated 5-fingered hand from [wrist, middle_tip].

    kind: open | pointing | fist | holding | wave | peace
    turn: -90..90 (sign mirrors thumb side; turn < -20 shows back of hand)
    """
    p0 = np.asarray(o["points"][0], float)
    p1 = np.asarray(o["points"][-1], float)
    along = p1 - p0
    tall = max(18.0, float(np.hypot(*along)))
    up = along / float(np.hypot(*along)) if np.hypot(*along) > 1e-6 else np.array([0.0, -1.0])
    kind = o.get("kind") or "open"
    if kind not in HANDS:
        kind = "open"
    turn = max(-90.0, min(90.0, float(o.get("turn") or 0.0)))
    mirror = -1.0 if turn < 0 else 1.0
    side = np.array([-up[1], up[0]]) * mirror
    brush = o.get("brush") or "pencil"
    anime = o.get("style") == "anime"
    dry = (brush in SKETCH) and not anime
    ink = o.get("color") or "#2b2623"
    skin = o.get("skin") or ("#ffe6d6" if anime else ("#f3c9b1" if not dry else o.get("ground") or "#f5f0e6"))
    strong = float(o.get("opacity", 0.95))
    lit = -1.0 if o.get("light") != "right" else 1.0
    fine = max(0.65, float(o.get("size") or (0.012 if anime else 0.012) * tall))
    shadow_col = mixed(skin, "#7a3b2e", 0.50) if (not dry and not anime) else mixed(skin, "#a85c52", 0.40) if anime else ink
    line_col = mixed(skin, "#3d1e18", 0.72) if (o.get("skin") and not dry and not anime) else ink
    stroke_brush = "ink-pen" if anime else (brush if dry else "ink-brush")
    ops: list = []

    def pt(x: float, y: float) -> np.ndarray:
        squash = 0.74 + 0.26 * math.cos(math.radians(abs(turn)))
        return p0 + (side * (x * squash) + up * y) * tall

    def fill(points, color, opacity=1.0, edge="hard"):
        ops.append({"do": "wash", "points": [list(map(float, q)) for q in points], "color": color,
                    "opacity": min(1.0, opacity * strong), "edge": edge, "mottle": 0.05 if not anime else 0})

    def stroke(points, size=1.0, tone=1.0, press="wave", col=None):
        ops.append({"do": "stroke", "points": [list(map(float, q)) for q in points], "brush": stroke_brush,
                    "color": col or line_col, "size": max(0.6, fine * size), "opacity": min(1.0, tone * strong), "pressure": press})

    def shade(points, tone=0.35, way=-45):
        pts_list = [list(map(float, q)) for q in points]
        if dry:
            ops.append({"do": "texture", "points": pts_list, "brush": brush, "color": ink,
                        "size": max(0.6, 0.6 * fine), "length": max(2.0, 0.07 * tall),
                        "spacing": max(1.8, 1.5 * fine), "direction": way, "vary": 0.15,
                        "opacity": min(1.0, tone * 1.15 * strong), "pressure": "lift"})
        else:
            ops.append({"do": "wash", "points": pts_list, "color": shadow_col,
                        "opacity": min(1.0, tone * strong), "edge": "soft" if not anime else "hard",
                        "edge_width": 0.028 * tall, "mottle": 0.08 if not anime else 0})

    # Palm polygon: wrist base -> hypothenar edge -> knuckles -> thenar thumb bulge
    palm_pts = [
        pt(-0.105, -0.04), pt(-0.145, 0.08), pt(-0.185, 0.28), pt(-0.195, 0.45),
        pt(-0.08, 0.51), pt(0.05, 0.53), pt(0.175, 0.50),
        pt(0.23, 0.34), pt(0.22, 0.17), pt(0.125, 0.03), pt(0.105, -0.04),
    ]
    fill(palm_pts, skin)
    away = -lit * mirror
    shade([
        pt(away * 0.02, 0.06), pt(away * 0.17, 0.13), pt(away * 0.19, 0.42),
        pt(away * 0.07, 0.48), pt(0.0, 0.28),
    ], 0.30 if not anime else 0.36)
    stroke([pt(-0.108, -0.04), pt(-0.148, 0.08), pt(-0.185, 0.28), pt(-0.195, 0.45)], 0.92)
    stroke([pt(0.108, -0.04), pt(0.128, 0.04), pt(0.222, 0.17)], 0.92)
    if turn >= -20:
        stroke([pt(0.125, 0.10), pt(0.105, 0.24), pt(0.045, 0.36)], 0.5, 0.5, "taper", shadow_col)
        stroke([pt(-0.15, 0.36), pt(-0.04, 0.39), pt(0.08, 0.41)], 0.48, 0.48, "taper", shadow_col)
    else:
        for kx in (-0.11, -0.01, 0.08):
            stroke([pt(kx * 0.65, 0.14), pt(kx, 0.42)], 0.42, 0.40, "taper", shadow_col)

    base_specs = [
        ("pinky", (-0.158, 0.455), -13.0, (0.145, 0.105, 0.085), 0.068),
        ("ring", (-0.062, 0.500), -5.0, (0.195, 0.145, 0.105), 0.076),
        ("middle", (0.042, 0.518), 2.0, (0.215, 0.160, 0.115), 0.080),
        ("index", (0.148, 0.488), 9.0, (0.195, 0.140, 0.105), 0.078),
    ]

    # Extended fingers use (spread_deg, [s1, s2, s3], curl); curled fingers draw clean folded ovals cleanly in-palm
    curled_pads = set()
    if kind == "open":
        pose = {"pinky": (-10.0, (1.0, 1.0, 1.0), 0.06), "ring": (-2.0, (1.0, 1.0, 1.0), 0.04),
                "middle": (1.0, (1.0, 1.0, 1.0), 0.02), "index": (9.0, (1.0, 1.0, 1.0), 0.04),
                "thumb": (42.0, (1.0, 1.0), 0.05)}
        order = ("pinky", "ring", "middle", "index", "thumb")
    elif kind == "wave":
        pose = {"pinky": (-4.0, (0.98, 0.95, 0.92), 0.10), "ring": (0.0, (1.0, 0.98, 0.95), 0.08),
                "middle": (2.0, (1.0, 1.0, 0.96), 0.06), "index": (4.0, (1.0, 0.98, 0.94), 0.08),
                "thumb": (34.0, (1.0, 0.95), 0.10)}
        order = ("pinky", "ring", "middle", "index", "thumb")
    elif kind == "pointing":
        pose = {"index": (2.0, (1.0, 1.0, 1.0), 0.02), "thumb": (14.0, (0.72, 0.42), 0.56)}
        curled_pads = {"pinky", "ring", "middle"}
        order = ("pinky", "ring", "middle", "thumb", "index")
    elif kind == "peace":
        pose = {"middle": (-8.0, (1.0, 1.0, 1.0), 0.03), "index": (12.0, (1.0, 1.0, 1.0), 0.03),
                "thumb": (12.0, (0.74, 0.40), 0.60)}
        curled_pads = {"pinky", "ring"}
        order = ("pinky", "ring", "thumb", "middle", "index")
    elif kind == "fist":
        pose = {"thumb": (8.0, (0.70, 0.34), 0.72)}
        curled_pads = {"pinky", "ring", "middle", "index"}
        order = ("pinky", "ring", "middle", "index", "thumb")
    else:  # holding
        pose = {"pinky": (-3.0, (0.68, 0.32, 0.12), 0.46), "ring": (-1.0, (0.72, 0.30, 0.12), 0.44),
                "middle": (1.0, (0.74, 0.28, 0.12), 0.42), "index": (6.0, (0.76, 0.26, 0.12), 0.40),
                "thumb": (46.0, (0.86, 0.66), 0.30)}
        order = ("pinky", "ring", "middle", "index", "thumb")

    def draw_finger(pts_local: list[tuple[float, float]], widths_local: list[float], curled: float):
        pts_w = [pt(x, y) for x, y in pts_local]
        widths = [w * tall for w in widths_local]
        poly = _taper_poly(pts_w, widths, side)
        base_col = mixed(skin, shadow_col, 0.18 * curled) if curled > 0.45 else skin
        fill(poly, base_col)
        if curled < 0.6:
            mid = len(poly) // 2
            half_shade = poly[mid - 2:] if away > 0 else poly[:mid + 1]
            if len(half_shade) >= 3:
                shade([*half_shade, *reversed(pts_w)], 0.24)
        stroke(_curve_points(poly[1:-1], 3).tolist(), 0.85)
        for j_idx in range(1, len(pts_w) - 1):
            jp = pts_w[j_idx]
            jw = widths[j_idx] * 0.32
            stroke([jp - side * jw, jp + side * jw], 0.45, 0.5, "taper", shadow_col)

    def draw_curled_pad(bx: float, by: float, w0: float, scale_h: float):
        top_y, bot_y = by + 0.062 * scale_h, by - 0.110 * scale_h
        r = w0 * 0.56
        ymid = 0.5 * (top_y + bot_y)
        oval = [
            pt(bx - r, ymid), pt(bx - r * 0.92, ymid + 0.55 * (top_y - ymid)), pt(bx - r * 0.55, top_y),
            pt(bx, top_y + 0.006), pt(bx + r * 0.55, top_y), pt(bx + r * 0.92, ymid + 0.55 * (top_y - ymid)),
            pt(bx + r, ymid), pt(bx + r * 0.85, ymid + 0.6 * (bot_y - ymid)), pt(bx + r * 0.45, bot_y),
            pt(bx - r * 0.45, bot_y), pt(bx - r * 0.85, ymid + 0.6 * (bot_y - ymid)),
        ]
        fill(oval, mixed(skin, shadow_col, 0.16))
        shade([pt(bx - r * 0.72, ymid), pt(bx + r * 0.72, ymid), pt(bx + r * 0.72, bot_y), pt(bx - r * 0.72, bot_y)], 0.25)
        stroke([*oval, oval[0]], 0.80)
        stroke([pt(bx - r * 0.52, by + 0.015), pt(bx + r * 0.52, by + 0.015)], 0.42, 0.5, "taper", shadow_col)

    spec_map = {s[0]: s for s in base_specs}
    for name in order:
        if name == "thumb":
            ang_deg, scales, curl = pose["thumb"]
            rad = math.radians(ang_deg)
            bx, by = 0.195, 0.215
            l1, l2 = 0.185 * scales[0], 0.150 * scales[1]
            dx1, dy1 = math.sin(rad) * l1, math.cos(rad) * l1 * (1.0 - 0.35 * curl)
            rad2 = math.radians(ang_deg - 24.0 - 38.0 * curl)
            dx2, dy2 = math.sin(rad2) * l2, math.cos(rad2) * l2 * (1.0 - 0.4 * curl)
            inward = -0.14 * curl
            p_t0 = (bx, by)
            p_t1 = (bx + dx1 + inward * 0.4, by + dy1)
            p_t2 = (p_t1[0] + dx2 + inward, p_t1[1] + dy2)
            draw_finger([p_t0, p_t1, p_t2], [0.100, 0.084, 0.068], curl)
            continue
        _, (bx, by), base_ang, segs, w0 = spec_map[name]
        if name in curled_pads:
            draw_curled_pad(bx, by, w0, 1.0 if name != "pinky" else 0.85)
            continue
        spread, scales, curl = pose[name]
        ang = math.radians(base_ang + spread)
        pts_f = [(bx, by)]
        cx, cy = bx, by
        for seg_len, sc in zip(segs, scales):
            step = seg_len * sc
            cx += math.sin(ang) * step
            cy += math.cos(ang) * step
            pts_f.append((cx, cy))
        draw_finger(pts_f, [w0, w0 * 0.88, w0 * 0.76, w0 * 0.62], curl)

    return ops


def figure(o: dict, rng) -> list:
    """An articulated full/half-body human figure from [head_top, feet_base] (or multi-point spine).

    kind: standing | walking | sitting | running | reaching | dancing | crouching
    """
    raw_pts = [np.asarray(p, float) for p in o["points"]]
    top, foot = raw_pts[0], raw_pts[-1]
    span = foot - top
    tall = max(60.0, float(np.hypot(*span)))
    u_down = span / float(np.hypot(*span)) if np.hypot(*span) > 1e-6 else np.array([0.0, 1.0])
    u_side = np.array([u_down[1], -u_down[0]])
    if u_side[0] < 0 and abs(u_down[1]) > 0.3:
        u_side = -u_side

    kind = o.get("kind") or "standing"
    if kind not in FIGURES:
        kind = "standing"
    turn = max(-90.0, min(90.0, float(o.get("turn") or 0.0)))
    face_dir = 1.0 if turn >= 0 else -1.0
    front_k = 0.38 + 0.62 * math.cos(math.radians(abs(turn)))
    age = float(o.get("age", 25))
    child = float(np.clip((15.0 - age) / 12.0, 0.0, 1.0))
    style = o.get("style") or "natural"
    anime = style == "anime"
    brush = o.get("brush") or ("ink-pen" if anime else "pencil")
    dry = (brush in SKETCH) and not anime
    ink = o.get("color") or "#2b2623"
    hair_col = o.get("color_to") or "#3b2c26"
    skin = o.get("skin") or ("#ffe6d6" if anime else "#edc5ac")
    wear = o.get("clothes") if o.get("clothes") not in (None, "none") else "#556d84"
    trouser_col = mixed(wear, "#1f2430", 0.38)
    shoe_col = mixed(ink, "#302824", 0.6)
    strong = float(o.get("opacity", 0.95))
    lit = -1.0 if o.get("light") != "right" else 1.0

    div = 5.4 if kind == "crouching" else 6.0 if kind == "sitting" else (6.0 if (anime or child > 0.3) else 7.2)
    H = tall / div
    fine = max(0.8, float(o.get("size") or 0.052 * H))
    line_col = mixed(wear, "#151822", 0.72) if (not dry and not anime) else ink
    skin_shadow = mixed(skin, "#7a3b2e", 0.48) if not dry else ink
    wear_shadow = mixed(wear, "#151822", 0.44) if not dry else ink
    trouser_shadow = mixed(trouser_col, "#10121a", 0.48) if not dry else ink
    stroke_brush = "ink-pen" if anime else (brush if dry else "ink-brush")

    mid_shift = 0.0
    if len(raw_pts) >= 3:
        mid = raw_pts[len(raw_pts) // 2]
        expected = 0.5 * (top + foot)
        mid_shift = float(np.dot(mid - expected, u_side)) / H

    def J(hx: float, hy: float) -> np.ndarray:
        hx_shifted = hx * front_k * face_dir + mid_shift * math.sin(math.pi * min(1.0, hy / div))
        return top + u_side * (hx_shifted * H) + u_down * (hy * H)

    def J_raw(hx: float, hy: float) -> np.ndarray:
        return top + u_side * ((hx * face_dir + mid_shift * math.sin(math.pi * min(1.0, hy / div))) * H) + u_down * (hy * H)

    # Pose joints in head-units: shoulder sits near head bottom (~1.22 H) so neck overlaps cleanly with collar
    if kind == "standing":
        head_top_pt, chin_pt = J(0.0, 0.0), J(0.04, 0.96)
        sh_n, sh_f = J(-0.85, 1.24), J(0.85, 1.22)
        waist_n, waist_f = J(-0.56, 2.88), J(0.58, 2.88)
        hip_c = J(0.02, 3.65)
        hip_n, hip_f = J(-0.48, 3.45), J(0.48, 3.44)
        leg_s_n, leg_s_f = J(-0.34, 3.30), J(0.36, 3.28)
        elb_n, wri_n, hnd_n = J_raw(-0.98, 2.40), J_raw(-1.05, 3.50), (J_raw(-1.02, 4.30), "open")
        elb_f, wri_f, hnd_f = J_raw(0.95, 2.38), J_raw(1.02, 3.45), (J_raw(1.00, 4.24), "open")
        knee_n, ank_n, toe_n = J_raw(-0.42, 5.15), J_raw(-0.46, 6.85), J_raw(-0.24, 7.12)
        knee_f, ank_f, toe_f = J_raw(0.45, 5.15), J_raw(0.56, 6.82), J_raw(0.84, 7.10)
    elif kind == "walking":
        head_top_pt, chin_pt = J(0.08, 0.0), J(0.14, 0.96)
        sh_n, sh_f = J(-0.78, 1.24), J(0.80, 1.24)
        waist_n, waist_f = J(-0.48, 2.88), J(0.52, 2.88)
        hip_c = J(0.04, 3.62)
        hip_n, hip_f = J(-0.42, 3.42), J(0.44, 3.42)
        leg_s_n, leg_s_f = J(0.16, 3.28), J(-0.14, 3.28)
        elb_n, wri_n, hnd_n = J_raw(-0.75, 2.40), J_raw(-1.22, 3.38), (J_raw(-1.42, 4.10), "wave")
        elb_f, wri_f, hnd_f = J_raw(0.84, 2.36), J_raw(1.45, 3.16), (J_raw(1.80, 3.84), "open")
        knee_n, ank_n, toe_n = J_raw(0.72, 5.05), J_raw(1.18, 6.82), J_raw(1.60, 7.06)
        knee_f, ank_f, toe_f = J_raw(-0.62, 5.18), J_raw(-1.28, 6.68), J_raw(-1.02, 7.08)
    elif kind == "running":
        head_top_pt, chin_pt = J(0.45, 0.0), J(0.58, 0.92)
        sh_n, sh_f = J(-0.22, 1.20), J(0.78, 1.22)
        waist_n, waist_f = J(-0.38, 2.82), J(0.44, 2.88)
        hip_c = J(0.0, 3.55)
        hip_n, hip_f = J(-0.40, 3.40), J(0.36, 3.40)
        leg_s_n, leg_s_f = J(0.14, 3.22), J(-0.18, 3.25)
        elb_n, wri_n, hnd_n = J_raw(-0.82, 2.32), J_raw(0.25, 2.58), (J_raw(0.75, 2.32), "fist")
        elb_f, wri_f, hnd_f = J_raw(1.05, 2.12), J_raw(1.75, 1.72), (J_raw(2.12, 1.25), "fist")
        knee_n, ank_n, toe_n = J_raw(1.22, 4.48), J_raw(0.80, 6.08), J_raw(1.22, 6.38)
        knee_f, ank_f, toe_f = J_raw(-1.10, 4.95), J_raw(-2.25, 6.02), J_raw(-2.35, 6.38)
    elif kind == "sitting":
        head_top_pt, chin_pt = J(0.0, 0.0), J(0.08, 0.95)
        sh_n, sh_f = J(-0.75, 1.22), J(0.76, 1.20)
        waist_n, waist_f = J(-0.52, 2.80), J(0.50, 2.80)
        hip_c = J(-0.08, 3.55)
        hip_n, hip_f = J(-0.44, 3.42), J(0.36, 3.42)
        leg_s_n, leg_s_f = J(-0.10, 3.28), J(0.15, 3.22)
        elb_n, wri_n, hnd_n = J_raw(-0.35, 2.40), J_raw(0.82, 3.05), (J_raw(1.48, 3.30), "holding")
        elb_f, wri_f, hnd_f = J_raw(0.88, 2.32), J_raw(1.48, 3.02), (J_raw(2.08, 3.22), "open")
        knee_n, ank_n, toe_n = J_raw(1.32, 3.58), J_raw(1.38, 5.58), J_raw(1.88, 5.82)
        knee_f, ank_f, toe_f = J_raw(1.56, 3.48), J_raw(1.68, 5.48), J_raw(2.14, 5.72)
    elif kind == "reaching":
        head_top_pt, chin_pt = J(0.12, 0.0), J(0.24, 0.95)
        sh_n, sh_f = J(-0.76, 1.24), J(0.78, 1.18)
        waist_n, waist_f = J(-0.48, 2.85), J(0.48, 2.82)
        hip_c = J(0.0, 3.58)
        hip_n, hip_f = J(-0.44, 3.40), J(0.44, 3.38)
        leg_s_n, leg_s_f = J(-0.22, 3.25), J(0.22, 3.24)
        elb_n, wri_n, hnd_n = J_raw(-1.00, 2.40), J_raw(-1.14, 3.48), (J_raw(-1.22, 4.22), "open")
        elb_f, wri_f, hnd_f = J_raw(1.45, 0.78), J_raw(2.12, 0.25), (J_raw(2.68, -0.25), "open")
        knee_n, ank_n, toe_n = J_raw(-0.42, 5.18), J_raw(-0.54, 6.85), J_raw(-0.26, 7.10)
        knee_f, ank_f, toe_f = J_raw(0.58, 5.08), J_raw(0.76, 6.80), J_raw(1.12, 7.05)
    elif kind == "dancing":
        head_top_pt, chin_pt = J(0.10, 0.0), J(0.02, 0.95)
        sh_n, sh_f = J(-0.82, 1.20), J(0.80, 1.32)
        waist_n, waist_f = J(-0.34, 2.82), J(0.56, 2.88)
        hip_c = J(0.12, 3.56)
        hip_n, hip_f = J(-0.36, 3.42), J(0.54, 3.44)
        leg_s_n, leg_s_f = J(0.18, 3.26), J(-0.18, 3.28)
        elb_n, wri_n, hnd_n = J_raw(-1.55, 0.85), J_raw(-1.10, 0.15), (J_raw(-0.62, -0.35), "wave")
        elb_f, wri_f, hnd_f = J_raw(1.40, 2.15), J_raw(1.98, 2.75), (J_raw(2.48, 3.25), "wave")
        knee_n, ank_n, toe_n = J_raw(0.82, 4.95), J_raw(0.24, 6.45), J_raw(0.52, 6.95)
        knee_f, ank_f, toe_f = J_raw(-0.48, 5.20), J_raw(-0.70, 6.85), J_raw(-0.40, 7.10)
    else:  # crouching
        head_top_pt, chin_pt = J(0.18, 0.0), J(0.28, 0.94)
        sh_n, sh_f = J(-0.72, 1.22), J(0.78, 1.20)
        waist_n, waist_f = J(-0.50, 2.55), J(0.44, 2.52)
        hip_c = J(-0.18, 3.22)
        hip_n, hip_f = J(-0.52, 3.08), J(0.26, 3.06)
        leg_s_n, leg_s_f = J(-0.18, 2.95), J(0.08, 2.92)
        elb_n, wri_n, hnd_n = J_raw(-0.28, 2.32), J_raw(0.64, 2.95), (J_raw(1.12, 3.45), "holding")
        elb_f, wri_f, hnd_f = J_raw(0.98, 2.28), J_raw(1.48, 2.98), (J_raw(1.95, 3.45), "open")
        knee_n, ank_n, toe_n = J_raw(1.00, 3.30), J_raw(0.18, 4.85), J_raw(0.74, 5.10)
        knee_f, ank_f, toe_f = J_raw(1.20, 3.22), J_raw(0.54, 4.78), J_raw(1.10, 5.05)

    ops: list = []

    def fill(points, color, opacity=1.0, edge="hard"):
        ops.append({"do": "wash", "points": [list(map(float, p)) for p in points], "color": color,
                    "opacity": min(1.0, opacity * strong), "edge": edge, "mottle": 0.1 if not anime else 0})

    def stroke(points, size=1.0, tone=1.0, press="wave", col=None):
        ops.append({"do": "stroke", "points": [list(map(float, p)) for p in points], "brush": stroke_brush,
                    "color": col or line_col, "size": max(0.7, fine * size), "opacity": min(1.0, tone * strong), "pressure": press})

    def shade(points, color, tone=0.32, way=-50):
        pts_list = [list(map(float, p)) for p in points]
        if dry:
            ops.append({"do": "texture", "points": pts_list, "brush": brush, "color": ink,
                        "size": max(0.7, 0.7 * fine), "length": max(3.0, 0.25 * H),
                        "spacing": max(2.0, 1.5 * fine), "direction": way, "vary": 0.18,
                        "opacity": min(1.0, tone * 1.15 * strong), "pressure": "lift"})
        else:
            ops.append({"do": "wash", "points": pts_list, "color": color,
                        "opacity": min(1.0, tone * strong), "edge": "soft" if not anime else "hard",
                        "edge_width": 0.10 * H, "mottle": 0.10 if not anime else 0})

    def draw_limb(joints_w: list[tuple[np.ndarray, float]], col: str, sh_col: str, tone_dark: float = 0.0, outline_root: bool = False):
        pts = [p for p, _ in joints_w]
        ws = [w * H for _, w in joints_w]
        poly = _taper_poly(pts, ws, u_side)
        base_col = mixed(col, sh_col, tone_dark) if tone_dark > 0 else col
        fill(poly, base_col)
        away_side = -lit
        mid = len(poly) // 2
        sh_strip = [*poly[:mid + 1], *reversed(pts)] if (away_side * face_dir < 0) else [*poly[mid:], *pts]
        if len(sh_strip) >= 3:
            shade(sh_strip, sh_col, 0.28 if not anime else 0.38)
        # Stroke only outer side edges unless outline_root is set (prevents artificial dark oval seam at shoulder/hip!)
        if outline_root:
            stroke(_curve_points(poly, 3).tolist(), 0.88, 0.9)
        else:
            half_n = len(pts)
            left_edge = poly[1:1 + half_n]
            right_edge = list(reversed(poly[2 + half_n:]))
            stroke(_curve_points(left_edge, 3).tolist(), 0.88, 0.9)
            stroke(_curve_points(right_edge, 3).tolist(), 0.88, 0.9)
        if len(pts) >= 3:
            jp = pts[1]
            perp_d = u_side * (ws[1] * 0.24)
            stroke([jp - perp_d * 0.55, jp + perp_d * 0.55], 0.5, 0.5, "taper", sh_col)

    def draw_shoe(ankle: np.ndarray, toe: np.ndarray, tone_dark: float = 0.0):
        fwd = toe - ankle
        uf = fwd / float(np.hypot(*fwd)) if np.hypot(*fwd) > 1e-6 else u_side * face_dir
        shoe_pts = [
            ankle - uf * 0.14 * H - u_down * 0.04 * H,
            ankle + uf * 0.18 * H - u_down * 0.04 * H,
            toe + uf * 0.10 * H + u_down * 0.04 * H,
            toe + uf * 0.12 * H + u_down * 0.16 * H,
            ankle - uf * 0.18 * H + u_down * 0.16 * H,
        ]
        fill(shoe_pts, mixed(shoe_col, "#0e0e14", tone_dark))
        stroke([*shoe_pts, shoe_pts[0]], 0.82, 0.95)

    def draw_hand_at(wrist: np.ndarray, hand_spec: tuple[np.ndarray, str], mirror_sgn: float):
        tip, hkind = hand_spec
        ops.extend(hand({
            "do": "hand",
            "points": [wrist.tolist(), tip.tolist()],
            "kind": hkind,
            "turn": mirror_sgn * (25.0 if face_dir >= 0 else -25.0),
            "style": style,
            "brush": brush,
            "skin": skin,
            "color": ink,
            "light": o.get("light") or "left",
            "size": max(0.65, 0.45 * fine),
            "opacity": strong,
        }, rng))

    # 1. Far arm + sleeve + far hand (partially occluded behind torso)
    neck_mid = 0.5 * (sh_f + sh_n)
    sh_in_f = sh_f * 0.82 + neck_mid * 0.18
    draw_limb([(sh_in_f, 0.34), (elb_f, 0.29), (wri_f, 0.21)], skin, skin_shadow, 0.14)
    draw_limb([(sh_in_f, 0.36), (sh_f * 0.48 + elb_f * 0.52, 0.32)], wear, wear_shadow, 0.16)
    draw_hand_at(wri_f, hnd_f, -1.0)

    # 2. Far leg + shoe (originating high inside pelvis so no hip gap)
    draw_limb([(leg_s_f, 0.56), (knee_f, 0.40), (ank_f, 0.25)], trouser_col, trouser_shadow, 0.16)
    draw_shoe(ank_f, toe_f, 0.18)

    # 3. Unified pelvis & trouser hip block (bridges both legs cleanly!)
    pelvis_poly = [waist_f, hip_f, hip_c, hip_n, waist_n]
    fill(pelvis_poly, trouser_col)

    # 4. Near leg + shoe
    draw_limb([(leg_s_n, 0.58), (knee_n, 0.42), (ank_n, 0.26)], trouser_col, trouser_shadow, 0.0)
    draw_shoe(ank_n, toe_n, 0.0)

    # 5. Torso (smooth shoulders -> waist -> hem overlapping hip block, with collarbone bridge)
    sh_top_mid = 0.5 * (sh_f + sh_n) - u_down * 0.12 * H
    torso_poly = _curve_points([
        sh_f, sh_top_mid, sh_n, waist_n, hip_n, hip_c, hip_f, waist_f,
    ], 3).tolist()
    fill(torso_poly, wear)
    sh_torso = [sh_f, waist_f, hip_f, hip_c, waist_n * 0.2 + sh_f * 0.8] if (lit * face_dir < 0) else [sh_n, waist_n, hip_n, hip_c, waist_f * 0.2 + sh_n * 0.8]
    shade(sh_torso, wear_shadow, 0.30 if not anime else 0.42)
    # Belt / waistline crease + curved collar neckline + torso sides
    stroke([waist_f * 0.88 + hip_c * 0.12, hip_c * 0.15 + waist_n * 0.85], 0.6, 0.55, "taper", wear_shadow)
    stroke([0.72 * neck_mid + 0.28 * sh_f, neck_mid + u_down * 0.22 * H, 0.72 * neck_mid + 0.28 * sh_n], 0.75, 0.7, "wave", wear_shadow)
    stroke([sh_n, waist_n, hip_n], 0.92, 0.9)
    stroke([sh_f, waist_f, hip_f], 0.92, 0.9)

    # 6. Near arm + sleeve (seamless from torso shoulder cap, no dark circle seam!)
    sh_in_n = sh_n * 0.82 + neck_mid * 0.18
    draw_limb([(sh_in_n, 0.36), (elb_n, 0.30), (wri_n, 0.22)], skin, skin_shadow, 0.0)
    draw_limb([(sh_in_n, 0.38), (sh_n * 0.48 + elb_n * 0.52, 0.33)], wear, wear_shadow, 0.0)
    draw_hand_at(wri_n, hnd_n, 1.0)

    # 7. Neck + Face (reusing faces.face with clothes="none"; neck extends down behind collar cleanly)
    face_op = {
        "do": "face",
        "points": [head_top_pt.tolist(), chin_pt.tolist()],
        "hair": o.get("hair") or "short",
        "turn": max(-50.0, min(50.0, turn * 0.65)),
        "mouth": o.get("mouth", 0.1),
        "age": age,
        "jaw": o.get("jaw", 0.3),
        "color": ink,
        "color_to": hair_col,
        "skin": skin,
        "clothes": "none",
        "eyes": o.get("eyes") or "#3b5678",
        "style": style,
        "brush": brush,
        "light": o.get("light") or "left",
        "size": max(0.7, 0.52 * fine),
        "opacity": strong,
        "ground": o.get("ground") or "#f5f0e6",
    }
    ops.extend(face(face_op, rng))

    return ops
