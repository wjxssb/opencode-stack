"""Pixel-level measurement of still images: numbers in the image's own pixels, never a model's guess.

zoom        a native-resolution crop, enlarged with hard pixel edges, a pixel grid and source-pixel rulers
sample      colours at points or boxes (mean, spread)
profile     values along a line, with the runs where the line crosses a stroke or an edge (width of each crossing)
edges       the exact position of the edge nearest an expected x or y line (sub-pixel), for alignment checks
path        a drawn stroke against the intended path: deviation, coverage, end points, stroke width
diff        a picture against a reference: changed share, changed regions as boxes with their size and strength
"""
from __future__ import annotations

import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


class MeasureError(Exception):
    pass


def _font(size=12):
    for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",):
        if Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


def load(path) -> np.ndarray:
    """RGB uint8 at native resolution; transparency composited on white (and reported by the caller)."""
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise MeasureError(f"{p}: not a file")
    with Image.open(p) as im:
        im.seek(0)
        if im.mode in ("RGBA", "LA", "PA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
            im = Image.alpha_composite(bg, im)
        return np.asarray(im.convert("RGB")).copy()


def _box(img, region):
    h, w = img.shape[:2]
    if region is None:
        return 0, 0, w, h
    x, y, bw, bh = [int(round(v)) for v in region]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(w, x + bw), min(h, y + bh)
    if x1 <= x0 or y1 <= y0:
        raise MeasureError(f"region {region} lies outside the {w}x{h} image")
    return x0, y0, x1 - x0, y1 - y0


def zoom(path, region, out_dir: Path, scale: int | None = None) -> dict:
    img = load(path)
    x, y, w, h = _box(img, region)
    crop = img[y:y + h, x:x + w]
    if scale is None:
        scale = max(1, min(16, int(1000 / max(w, h))))
    # at most ~16 MP out (a 4000 px region at scale 16 would be 64000²: 2026-12-06 review)
    while scale > 1 and w * h * scale * scale > 16_000_000:
        scale -= 1
    big = cv2.resize(crop, (w * scale, h * scale), interpolation=cv2.INTER_NEAREST)
    margin = 36
    canvas = Image.new("RGB", (big.shape[1] + margin, big.shape[0] + margin), (255, 255, 255))
    canvas.paste(Image.fromarray(big), (margin, margin))
    d = ImageDraw.Draw(canvas)
    f = _font(11)
    if scale >= 6:  # pixel grid
        for i in range(w + 1):
            d.line([(margin + i * scale, margin), (margin + i * scale, margin + h * scale)], fill=(128, 128, 128))
        for j in range(h + 1):
            d.line([(margin, margin + j * scale), (margin + w * scale, margin + j * scale)], fill=(128, 128, 128))
    step = max(1, int(round(60 / scale)))
    for i in range(0, w + 1, step):
        d.text((margin + i * scale, 2), str(x + i), fill=(200, 0, 0), font=f)
        d.line([(margin + i * scale, margin - 6), (margin + i * scale, margin)], fill=(200, 0, 0))
    for j in range(0, h + 1, step):
        d.text((1, margin + j * scale - 6), str(y + j), fill=(200, 0, 0), font=f)
        d.line([(margin - 6, margin + j * scale), (margin, margin + j * scale)], fill=(200, 0, 0))
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{Path(path).stem}-zoom-{x}-{y}-{w}x{h}-x{scale}.png"
    canvas.save(out)
    return {"zoom": str(out), "region": [x, y, w, h], "scale": scale,
            "how_to_read": f"each source pixel is a {scale}×{scale} block; the red rulers are source-pixel coordinates"}


def sample(path, points=None, boxes=None) -> dict:
    img = load(path)
    h, w = img.shape[:2]
    out = []
    for p in points or []:
        x, y = int(round(p[0])), int(round(p[1]))
        if not (0 <= x < w and 0 <= y < h):
            out.append({"at": [x, y], "error": "outside the image"})
            continue
        r, g, b = (int(v) for v in img[y, x])
        out.append({"at": [x, y], "rgb": [r, g, b], "hex": f"#{r:02x}{g:02x}{b:02x}"})
    for bx in boxes or []:
        x, y, bw, bh = _box(img, bx)
        c = img[y:y + bh, x:x + bw].reshape(-1, 3).astype(float)
        m = c.mean(0)
        out.append({"box": [x, y, bw, bh], "mean_rgb": [round(v, 1) for v in m], "hex": "#%02x%02x%02x" % tuple(int(v) for v in m),
                    "spread": round(float(c.std(0).mean()), 2), "distinct_colours": int(len(np.unique(c.astype(np.uint8), axis=0)))})
    return {"image_size": [w, h], "samples": out}


def _line_points(p0, p1):
    n = int(max(abs(p1[0] - p0[0]), abs(p1[1] - p0[1]))) + 1
    xs = np.linspace(p0[0], p1[0], n)
    ys = np.linspace(p0[1], p1[1], n)
    return xs, ys


def profile(path, start, end, threshold: float = 40.0) -> dict:
    """Brightness and colour along a line (bilinear, 1 sample per pixel). A crossing is a run that differs from the
    line's background (its median colour) by more than `threshold` (0-441, Euclidean RGB): width in pixels along
    the line, centre position, and the colour inside."""
    img = load(path).astype(np.float32)
    xs, ys = _line_points(start, end)
    vals = np.stack([cv2.remap(img[:, :, c], xs.astype(np.float32)[None, :], ys.astype(np.float32)[None, :], cv2.INTER_LINEAR)[0] for c in range(3)], 1)
    bg = np.median(vals, 0)
    dist = np.linalg.norm(vals - bg, axis=1)
    on = dist > threshold
    runs, i = [], 0
    step = math.dist(start, end) / max(1, len(xs) - 1)
    while i < len(on):
        if on[i]:
            j = i
            while j < len(on) and on[j]:
                j += 1
            # sub-pixel edges where dist crosses the threshold
            def cross(a, b):
                da, db = dist[a] - threshold, dist[b] - threshold
                return a + (da / (da - db) if da != db else 0.5)
            s = cross(i - 1, i) if i > 0 else i
            e = cross(j - 1, j) if j < len(on) else j - 1
            mid = (s + e) / 2
            c = vals[i:j].mean(0)
            runs.append({"from": [round(float(np.interp(s, range(len(xs)), xs)), 2), round(float(np.interp(s, range(len(ys)), ys)), 2)],
                         "to": [round(float(np.interp(e, range(len(xs)), xs)), 2), round(float(np.interp(e, range(len(ys)), ys)), 2)],
                         "width_px": round((e - s) * step, 2), "centre": [round(float(np.interp(mid, range(len(xs)), xs)), 2), round(float(np.interp(mid, range(len(ys)), ys)), 2)],
                         "rgb": [int(v) for v in c]})
            i = j
        else:
            i += 1
    return {"line": [list(start), list(end)], "length_px": round(math.dist(start, end), 2), "background_rgb": [int(v) for v in bg],
            "crossings": runs[:60], "crossing_count": len(runs),
            "method": "bilinear samples one per pixel; a crossing differs from the line's median colour by > threshold; edges sub-pixel by interpolation"}


def edges(path, axis: str, at: float, span: list[float] | None = None, search: int = 12) -> dict:
    """Where the strongest edge actually is near an expected vertical line x=at (axis "x") or horizontal line
    y=at (axis "y"), measured in every row/column of `span`, sub-pixel by parabola fit of the gradient peak."""
    img = load(path)
    g = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY).astype(np.float32)
    h, w = g.shape
    if axis == "x":
        grad = np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3))
        lo, hi = (int(span[0]), int(span[1])) if span else (0, h)
        lines = range(max(0, lo), min(h, hi))
        get = lambda k: grad[k, :]  # noqa: E731
        limit = w
    elif axis == "y":
        grad = np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3))
        lo, hi = (int(span[0]), int(span[1])) if span else (0, w)
        lines = range(max(0, lo), min(w, hi))
        get = lambda k: grad[:, k]  # noqa: E731
        limit = h
    else:
        raise MeasureError('axis is "x" (a vertical edge at x=at) or "y" (a horizontal edge at y=at)')
    a0, a1 = max(1, int(at) - search), min(limit - 2, int(at) + search)
    found = []
    for k in lines:
        v = get(k)[a0:a1 + 1]
        if v.size < 3 or v.max() < 20:
            continue
        m = int(v.argmax())
        if 0 < m < len(v) - 1:
            y0, y1, y2 = v[m - 1], v[m], v[m + 1]
            den = y0 - 2 * y1 + y2
            off = 0.5 * (y0 - y2) / den if den else 0.0
        else:
            off = 0.0
        found.append(a0 + m + off)
    if not found:
        return {"axis": axis, "expected": at, "found": None, "note": f"no edge within ±{search} px"}
    f = np.array(found)
    return {"axis": axis, "expected": at, "measured_mean": round(float(f.mean()), 2), "offset_px": round(float(f.mean() - at), 2),
            "spread_px": round(float(f.std()), 2), "lines_measured": len(found), "min": round(float(f.min()), 2), "max": round(float(f.max()), 2),
            "straight": bool(f.std() < 0.6),
            "method": "Sobel gradient peak per row/column, parabola fit; the image's own pixels"}


def _bezier(pts, n=200):
    pts = np.asarray(pts, float)
    if len(pts) == 3:
        t = np.linspace(0, 1, n)[:, None]
        return (1 - t) ** 2 * pts[0] + 2 * (1 - t) * t * pts[1] + t ** 2 * pts[2]
    if len(pts) == 4:
        t = np.linspace(0, 1, n)[:, None]
        return (1 - t) ** 3 * pts[0] + 3 * (1 - t) ** 2 * t * pts[1] + 3 * (1 - t) * t ** 2 * pts[2] + t ** 3 * pts[3]
    raise MeasureError("a bezier is 3 (quadratic) or 4 (cubic) points")


def _densify(poly, step=0.5):
    out = [np.asarray(poly[0], float)]
    for a, b in zip(poly[:-1], poly[1:]):
        a, b = np.asarray(a, float), np.asarray(b, float)
        n = max(1, int(math.dist(a, b) / step))
        for k in range(1, n + 1):
            out.append(a + (b - a) * k / n)
    return np.array(out)


def stroke_mask(img, colour=None, tolerance: float = 60.0, background=None):
    if colour is not None:
        c = np.array(colour[:3], float)
        return np.linalg.norm(img.astype(float) - c, axis=2) <= tolerance
    bg = np.array(background[:3], float) if background is not None else np.median(img.reshape(-1, 3), 0)
    return np.linalg.norm(img.astype(float) - bg, axis=2) > tolerance


def path_error(path, intended: dict, colour=None, tolerance: float = 60.0, region=None, transform=None, out_dir: Path | None = None) -> dict:
    """How far a drawn stroke is from the intended path.

    intended: {"polyline": [[x,y],...]} or {"bezier": [[x,y]x3|4]} in image pixels, or in another frame with
    transform={"scale": s | [sx, sy], "offset": [ox, oy]} meaning image = point*scale + offset (canvas zoom/pan).
    The stroke is the pixels of `colour` (± tolerance) or, without a colour, pixels unlike the background.
    Reports: deviation of drawn pixels from the path (mean/p95/max), coverage (share of the path with ink within
    max(2, half the stroke width)), end point errors, stroke width, and a picture with the path drawn over it.
    """
    img = load(path)
    h, w = img.shape[:2]
    if "bezier" in intended:
        pts = _bezier(intended["bezier"])
    elif "polyline" in intended:
        pts = _densify(intended["polyline"])
    else:
        raise MeasureError('intended needs "polyline" or "bezier"')
    if transform:
        sc = transform.get("scale", 1)
        sc = np.array(sc if isinstance(sc, (list, tuple)) else [sc, sc], float)
        pts = pts * sc + np.array(transform.get("offset", [0, 0]), float)
    mask = stroke_mask(img, colour, tolerance)
    if region:
        x, y, bw, bh = _box(img, region)
        keep = np.zeros_like(mask)
        keep[y:y + bh, x:x + bw] = True
        mask &= keep
    else:
        # only ink near the path counts as this stroke (other drawing elsewhere is not its error)
        guide = np.zeros((h, w), np.uint8)
        cv2.polylines(guide, [np.round(pts).astype(np.int32)], False, 255, thickness=1)
        near = cv2.distanceTransform(255 - guide, cv2.DIST_L2, 5) <= 40
        mask &= near
    if mask.sum() == 0:
        return {"found": False, "note": "no stroke pixels near the intended path: wrong colour, wrong place, or nothing drawn"}
    ink = mask.astype(np.uint8)
    # deviation of ink from the path: distance transform of the rasterised path
    guide = np.zeros((h, w), np.uint8)
    cv2.polylines(guide, [np.round(pts * 4).astype(np.int32)], False, 255, thickness=1, shift=2)
    dpath = cv2.distanceTransform(255 - guide, cv2.DIST_L2, 5)
    dev = dpath[mask]
    # stroke width: twice the distance to the stroke's edge, at its ridge
    dt = cv2.distanceTransform(ink * 255, cv2.DIST_L2, 5)
    ridge = dt[(dt >= cv2.dilate(dt, np.ones((3, 3))) - 1e-3) & mask]
    width = float(np.median(ridge) * 2) if ridge.size else 1.0
    # coverage: distance from each path point to the nearest ink pixel
    dink = cv2.distanceTransform(255 - ink * 255, cv2.DIST_L2, 5)
    inside = (pts[:, 0] >= 0) & (pts[:, 0] < w) & (pts[:, 1] >= 0) & (pts[:, 1] < h)
    pp = np.round(pts[inside]).astype(int)
    dcov = dink[pp[:, 1], pp[:, 0]]
    tol = max(2.0, width / 2 + 1)
    covered = float((dcov <= tol).mean())
    gaps = []
    run = None
    for k, ok in enumerate(dcov <= tol):
        if not ok and run is None:
            run = k
        if ok and run is not None:
            if k - run >= 4:
                gaps.append([[round(float(v), 1) for v in pts[inside][run]], [round(float(v), 1) for v in pts[inside][k - 1]]])
            run = None
    if run is not None and len(dcov) - run >= 4:
        gaps.append([[round(float(v), 1) for v in pts[inside][run]], [round(float(v), 1) for v in pts[inside][-1]]])
    # end points of the ink: the ink pixels farthest along the path direction at each end
    ys, xs = np.nonzero(mask)
    ink_pts = np.stack([xs, ys], 1).astype(float)
    def end_err(p, direction):
        # among ink within 3*width of the path end, the one farthest along the outward direction
        near = ink_pts[np.linalg.norm(ink_pts - p, axis=1) < max(12, 4 * width)]
        if not len(near):
            return None, None, None
        proj = (near - p) @ direction
        q = near[int(proj.argmax())]
        return [round(float(q[0]), 1), round(float(q[1]), 1)], round(float(proj.max()), 2), round(float(np.linalg.norm(q - p)), 2)
    d0 = pts[0] - pts[min(5, len(pts) - 1)]
    d1 = pts[-1] - pts[max(0, len(pts) - 6)]
    d0 /= (np.linalg.norm(d0) or 1)
    d1 /= (np.linalg.norm(d1) or 1)
    s_pt, s_over, s_dist = end_err(pts[0], d0)
    e_pt, e_over, e_dist = end_err(pts[-1], d1)
    res = {"found": True, "ink_pixels": int(mask.sum()), "stroke_width_px": round(width, 2),
           "deviation_px": {"mean": round(float(dev.mean()), 2), "p95": round(float(np.percentile(dev, 95)), 2), "max": round(float(dev.max()), 2),
                            "beyond_half_width": round(float(np.clip(dev - width / 2, 0, None).mean()), 2)},
           "coverage": round(covered, 4), "gaps": gaps[:10],
           "start": {"intended": [round(float(v), 1) for v in pts[0]], "ink_end": s_pt, "overshoot_px": s_over, "distance_px": s_dist},
           "end": {"intended": [round(float(v), 1) for v in pts[-1]], "ink_end": e_pt, "overshoot_px": e_over, "distance_px": e_dist},
           "method": "distance transforms in image pixels; overshoot = how far ink reaches past the intended end along the path direction (negative: stops short; a round cap adds half the width); distance = intended end to the ink's last pixel"}
    if out_dir is not None:
        vis = img.copy()
        vis[mask] = (vis[mask] * 0.4 + np.array([255, 0, 255]) * 0.6).astype(np.uint8)
        cv2.polylines(vis, [np.round(pts * 4).astype(np.int32)], False, (0, 200, 0), thickness=1, shift=2)
        out_dir.mkdir(parents=True, exist_ok=True)
        o = out_dir / f"{Path(path).stem}-path-check.png"
        Image.fromarray(vis).save(o)
        res["picture"] = str(o)
        res["picture_legend"] = "magenta = measured ink, green = intended path"
    return res


def diff(path, reference, region=None, threshold: int = 24, out_dir: Path | None = None, min_area: int = 4) -> dict:
    a = load(path)
    b = load(reference)
    note = None
    if a.shape != b.shape:
        note = f"sizes differ ({a.shape[1]}x{a.shape[0]} vs {b.shape[1]}x{b.shape[0]}): the reference was resized to the picture for this comparison"
        b = cv2.resize(b, (a.shape[1], a.shape[0]), interpolation=cv2.INTER_AREA)
    x, y, w, h = _box(a, region)
    A, B = a[y:y + h, x:x + w].astype(np.int16), b[y:y + h, x:x + w].astype(np.int16)
    d = np.abs(A - B).max(2)
    m = (d > threshold).astype(np.uint8)
    n, lab, stats, cent = cv2.connectedComponentsWithStats(cv2.dilate(m, np.ones((3, 3), np.uint8)), 8)
    regions = []
    for k in range(1, n):
        bx, by, bw, bh, area = stats[k]
        sel = (lab[by:by + bh, bx:bx + bw] == k) & (m[by:by + bh, bx:bx + bw] > 0)
        if sel.sum() < min_area:
            continue
        sy, sx = np.nonzero(sel)
        tight = [int(bx + sx.min() + x), int(by + sy.min() + y), int(sx.max() - sx.min() + 1), int(sy.max() - sy.min() + 1)]
        regions.append({"box": tight, "changed_px": int(sel.sum()),
                        "mean_diff": round(float(d[by:by + bh, bx:bx + bw][sel].mean()), 1), "max_diff": int(d[by:by + bh, bx:bx + bw][sel].max())})
    regions.sort(key=lambda r: -r["changed_px"])
    out = {"size": [int(a.shape[1]), int(a.shape[0])], "compared": [x, y, w, h], "changed_share": round(float(m.mean()), 5),
           "changed_px": int(m.sum()), "max_diff": int(d.max()), "mean_diff": round(float(d.mean()), 3), "regions": regions[:30],
           "region_count": len(regions), "threshold": threshold, **({"note": note} if note else {}),
           "method": "per-pixel max channel |Δ| (0-255) at native resolution; regions = connected changed pixels (8-neighbour)"}
    if out_dir is not None and regions:
        vis = (a.astype(np.float32) * 0.45).astype(np.uint8)
        sub = vis[y:y + h, x:x + w]
        sub[m > 0] = (255, 40, 40)
        for r in regions[:30]:
            bx, by, bw, bh = r["box"]
            cv2.rectangle(vis, (bx - 2, by - 2), (bx + bw + 1, by + bh + 1), (255, 220, 0), 1)
        out_dir.mkdir(parents=True, exist_ok=True)
        o = out_dir / f"{Path(path).stem}-vs-{Path(reference).stem}-diff.png"
        Image.fromarray(vis).save(o)
        out["picture"] = str(o)
    return out
