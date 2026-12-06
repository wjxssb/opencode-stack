#!/usr/bin/env python3
"""Reference-image targets for blender_target: extract the subject's silhouette from a reference picture, and compare
a model's exact orthographic silhouette with it. numpy + Pillow only.

  target_compare.py extract  <request.json>   → JSON on stdout
  target_compare.py compare  <request.json>   → JSON on stdout

Why measured and not "looks right": 2026-11-08, a Space Shuttle modelled against a NASA three-view was declared
"side view highly consistent with the NASA three-view" while its fuselage was a third as tall as the drawing's and the
drawing had been dropped from the model's input. A number (IoU, profile ratios) cannot be talked into agreement.
"""
import json
import sys
from collections import deque

try:
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except ImportError as e:  # said as a result, not a traceback the agent has to read
    print(json.dumps({"ok": False, "error": "TARGET_DEPENDENCY_MISSING", "message": f"{e}: the comparison needs numpy and Pillow for /usr/bin/python3"}))
    sys.exit(0)

FONT = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
WORK = 512          # px: masks are compared on this width
BINS = 20           # profile columns along the subject's length


def font(size):
    try:
        return ImageFont.truetype(FONT, size)
    except OSError:
        return ImageFont.load_default()


# --- mask helpers (no scipy) -------------------------------------------------------------------------------------
def dilate(m, r=1):
    out = m.copy()
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            if dx or dy:
                out |= np.roll(np.roll(m, dy, 0), dx, 1)
    return out


def erode(m, r=1):
    return ~dilate(~m, r)


def fill_holes(m):
    """Pixels not reachable from the border through background become foreground (closes outline drawings)."""
    bg = ~m
    reach = np.zeros_like(m)
    reach[0, :] = bg[0, :]
    reach[-1, :] = bg[-1, :]
    reach[:, 0] |= bg[:, 0]
    reach[:, -1] |= bg[:, -1]
    while True:
        nxt = dilate(reach) & bg
        if (nxt == reach).all():
            break
        reach = nxt
    return ~reach


def components(m):
    """Label 8-connected components → (labels, sizes). Plain BFS; masks here are at most ~600×600."""
    h, w = m.shape
    lab = np.zeros((h, w), np.int32)
    sizes = [0]
    ys, xs = np.nonzero(m)
    for y0, x0 in zip(ys.tolist(), xs.tolist()):
        if lab[y0, x0]:
            continue
        k = len(sizes)
        lab[y0, x0] = k
        q = deque([(y0, x0)])
        n = 0
        while q:
            y, x = q.popleft()
            n += 1
            for yy in (y - 1, y, y + 1):
                for xx in (x - 1, x, x + 1):
                    if 0 <= yy < h and 0 <= xx < w and m[yy, xx] and not lab[yy, xx]:
                        lab[yy, xx] = k
                        q.append((yy, xx))
        sizes.append(n)
    return lab, sizes


def bbox(m):
    ys, xs = np.nonzero(m)
    if not len(xs):
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def otsu(v):
    hist = np.bincount(v.ravel(), minlength=256).astype(float)
    p = hist / max(1, hist.sum())
    om = np.cumsum(p)
    mu = np.cumsum(p * np.arange(256))
    sb = (mu[-1] * om - mu) ** 2 / np.maximum(om * (1 - om), 1e-9)
    return int(np.argmax(sb))


# --- extract -----------------------------------------------------------------------------------------------------
def extract(req):
    """Reference picture → subject silhouette. Background = median colour of the image border; foreground = pixels far
    from it (Otsu on the distance); gaps in outline drawings closed, holes filled; the largest component kept (labels,
    dimension text and arrows drop out)."""
    im = Image.open(req["image"]).convert("RGB")
    if req.get("crop"):
        x, y, w, h = [int(round(v)) for v in req["crop"]]
        im = im.crop((x, y, x + w, y + h))
    W0, H0 = im.size
    k = min(1.0, 600 / max(W0, H0))
    small = im.resize((max(8, int(W0 * k)), max(8, int(H0 * k))), Image.LANCZOS) if k < 1 else im
    a = np.asarray(small, dtype=np.int16)
    border = np.concatenate([a[:3].reshape(-1, 3), a[-3:].reshape(-1, 3), a[:, :3].reshape(-1, 3), a[:, -3:].reshape(-1, 3)])
    bgc = np.median(border, axis=0)
    dist = np.abs(a - bgc).max(axis=2).clip(0, 255).astype(np.uint8)
    # threshold from the background's own noise (a near-white hull on light grey differs by ~20 levels, which Otsu
    # on the whole image misses), never above Otsu
    noise = float(np.abs(border - bgc).max(axis=1).std())
    t = req.get("threshold") or int(min(max(24, otsu(dist)), max(12, 4 * noise + 8)))
    fg = dist > t
    # an object close in colour to its background (a white hull on light grey) still has an outline: edges, closed
    g = np.asarray(small.convert("L").filter(ImageFilter.GaussianBlur(1.2)), dtype=np.int16)
    grad = np.abs(np.diff(g, axis=1, prepend=g[:, :1])) + np.abs(np.diff(g, axis=0, prepend=g[:1]))
    fg |= grad > max(18, int(np.percentile(grad, 92)))
    # parts of the picture that are not the goal (a drawing's landing gear, a stand): rectangles in the original
    # picture's pixels (before crop), erased before the outline is closed and filled (a rectangle that overlaps the subject is refilled, never a hole)
    ox, oy = (req.get("crop") or [0, 0])[:2]
    for ex_, ey_, ew, eh in req.get("erase") or []:
        x0, y0 = int((ex_ - ox) * k), int((ey_ - oy) * k)
        fg[max(0, y0):max(0, y0 + int(eh * k) + 1), max(0, x0):max(0, x0 + int(ew * k) + 1)] = False
    fg = erode(dilate(fg, 2), 2)          # close small gaps in outlines
    fg = fill_holes(fg)
    r = int(req.get("open_px", 3))        # opening: leader lines, arrows and hairlines (≤ 2r px wide) drop out
    if r > 0:
        fg = dilate(erode(fg, r), r)
    lab, sizes = components(fg)
    if len(sizes) <= 1:
        raise SystemExit(json.dumps({"ok": False, "error": "NO_SUBJECT", "message": "no foreground found; give crop or threshold"}))
    keep = req.get("keep", "largest")
    if keep == "largest":
        fg = lab == int(np.argmax(sizes))
    else:
        big = max(sizes)
        fg = np.isin(lab, [i for i, s in enumerate(sizes) if s >= big * 0.05 and i])
    if req.get("flip_x"):
        fg = fg[:, ::-1]
    bb = bbox(fg)
    Image.fromarray((fg * 255).astype(np.uint8)).save(req["mask_out"])
    # preview: the reference with the silhouette it was read as (green edge), so a wrong extraction is visible
    prev = small.copy().convert("RGB")
    edge = fg & ~erode(fg, 1)
    pa = np.asarray(prev).copy()
    pa[edge] = (0, 200, 0)
    if req.get("flip_x"):
        pa = pa[:, ::-1]
    # a grid in the picture's own pixels (every 100, labelled) so crop / erase rectangles can be read off, not guessed
    pim = Image.fromarray(pa)
    g = ImageDraw.Draw(pim)
    cx0, cy0 = (req.get("crop") or [0, 0])[:2]
    for X in range(int(cx0 // 100 + 1) * 100, int(cx0 + W0) + 1, 100):
        x = (X - cx0) * k
        g.line([(x, 0), (x, pim.height)], fill=(255, 120, 0), width=1)
        g.text((x + 2, 2), str(X), fill=(255, 90, 0), font=font(12))
    for Y in range(int(cy0 // 100 + 1) * 100, int(cy0 + H0) + 1, 100):
        y = (Y - cy0) * k
        g.line([(0, y), (pim.width, y)], fill=(0, 120, 255), width=1)
        g.text((2, y + 2), str(Y), fill=(0, 90, 255), font=font(12))
    pim.save(req["preview_out"])
    x0, y0, x1, y1 = bb
    return {"ok": True, "mask": req["mask_out"], "preview": req["preview_out"], "size": [fg.shape[1], fg.shape[0]],
            "bbox": bb, "aspect": round((x1 - x0) / max(1, y1 - y0), 4), "threshold": int(t),
            "components_dropped": len(sizes) - 2 if keep == "largest" else None, "fill": round(float(fg.sum()) / max(1, (x1 - x0) * (y1 - y0)), 4)}


# --- compare -----------------------------------------------------------------------------------------------------
def norm(m, width):
    """Crop to bbox, scale to `width` keeping aspect → bool array."""
    x0, y0, x1, y1 = bbox(m)
    c = Image.fromarray((m[y0:y1, x0:x1] * 255).astype(np.uint8))
    h = max(1, int(round(width * (y1 - y0) / max(1, x1 - x0))))
    return np.asarray(c.resize((width, h), Image.BILINEAR)) > 127


def profile(m):
    """Per column bin: (top, bottom, filled share) as fractions of the subject's length (same scale as width)."""
    h, w = m.shape
    out = []
    for b in range(BINS):
        cols = m[:, int(b * w / BINS):max(int(b * w / BINS) + 1, int((b + 1) * w / BINS))]
        rows = np.nonzero(cols.any(axis=1))[0]
        out.append((rows.min() / w, (rows.max() + 1) / w, cols.sum() / cols.size) if len(rows) else (None, None, 0.0))
    return out


def iou_on_canvas(r, m):
    """Both scaled to the same length, centred vertically on their bboxes."""
    H = max(r.shape[0], m.shape[0])
    W = r.shape[1]
    A = np.zeros((H, W), bool)
    B = np.zeros((H, W), bool)
    A[(H - r.shape[0]) // 2:(H - r.shape[0]) // 2 + r.shape[0]] = r
    B[(H - m.shape[0]) // 2:(H - m.shape[0]) // 2 + m.shape[0]] = m
    inter = (A & B).sum()
    union = (A | B).sum()
    return inter / max(1, union), A, B


def stations(req, mod, turns, flip, A, B, at=(0.05, 0.15, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85, 0.95)):
    """Where the reference's outline lies in the scene's own coordinates, at stations along the subject: what a model
    can build to (2026-11-08: told "0.76x too thin at 75-85%", a model kept scaling whole parts and stalled at 0.65).
    Canvas → oriented model pixels (inverse of the bbox normalisation) → original pixels (inverse turn/mirror, affine)
    → world (the frame's pixel_to_world)."""
    p2w = req.get("pixel_to_world")
    if not p2w:
        return None
    H0, W0 = mod.shape
    Y, X = np.mgrid[0:H0, 0:W0]
    OY, OX = np.rot90(Y, turns), np.rot90(X, turns)
    if flip:
        OY, OX = OY[:, ::-1], OX[:, ::-1]
    p00 = np.array([OX[0, 0], OY[0, 0]], float)
    ex = np.array([OX[0, 1], OY[0, 1]], float) - p00     # one oriented pixel to the right, in original pixels
    ey = np.array([OX[1, 0], OY[1, 0]], float) - p00     # one oriented pixel down
    oriented = np.rot90(mod, turns)[:, ::-1] if flip else np.rot90(mod, turns)
    bx0, by0, bx1, by1 = bbox(oriented)
    s = WORK / (bx1 - bx0)
    offB = (A.shape[0] - int(round(WORK * (by1 - by0) / (bx1 - bx0)))) // 2
    o, dx, dy = (np.array(p2w[k], float) for k in ("origin", "dx", "dy"))

    def world(cx, cy):
        ox, oy = bx0 + cx / s, by0 + (cy - offB) / s
        px, py = p00 + ox * ex + oy * ey
        return o + px * dx + py * dy

    along_vec = world(1, 0) - world(0, 0)
    up_vec = world(0, 0) - world(0, 1)                   # canvas y grows downwards
    ax_a, ax_h = int(np.argmax(np.abs(along_vec))), int(np.argmax(np.abs(up_vec)))
    out = []
    for f in at:
        cx = min(WORK - 1, int(f * WORK))
        rows_r, rows_m = np.nonzero(A[:, cx])[0], np.nonzero(B[:, cx])[0]

        def span(rows):
            if not len(rows):
                return None
            a, b = world(cx, rows.min())[ax_h], world(cx, rows.max() + 1)[ax_h]
            return [round(float(min(a, b)), 3), round(float(max(a, b)), 3)]
        out.append({"at": f, "along": "XYZ"[ax_a], "position": round(float(world(cx, 0)[ax_a]), 3), "height_axis": "XYZ"[ax_h],
                    "reference": span(rows_r), "model": span(rows_m)})
    return out


def compare(req):
    ref = np.asarray(Image.open(req["ref_mask"])) > 127
    mod = np.asarray(Image.open(req["model_mask"]).convert("L")) > 127
    if bbox(mod) is None:
        return {"ok": False, "error": "EMPTY_MODEL", "message": "the targets draw nothing from this view"}
    r = norm(ref, WORK)
    # a drawing's orientation is arbitrary (NASA's planform has the nose down; the model's top view has it sideways):
    # every quarter turn, mirrored or not, and the best fit is the comparison (its orientation is reported)
    best = None
    for k in range(4):
        for flip in (False, True):
            cand = np.rot90(mod, k)
            m = norm(cand[:, ::-1] if flip else cand, WORK)
            iou, A, B = iou_on_canvas(r, m)
            if best is None or iou > best[0]:
                best = (iou, flip, A, B, m, k, cand[:, ::-1] if flip else cand)
    iou, flip, A, B, m, turns, oriented = best
    rx0, ry0, rx1, ry1 = bbox(ref)
    mx0, my0, mx1, my1 = bbox(oriented)
    ref_aspect = (rx1 - rx0) / max(1, ry1 - ry0)
    mod_aspect = (mx1 - mx0) / max(1, my1 - my0)
    pr, pm = profile(r), profile(m)
    issues = []
    for b in range(BINS):
        (rt_, rb_, rf), (mt, mb, mf) = pr[b], pm[b]
        span = f"{b * 100 // BINS}–{(b + 1) * 100 // BINS}% across the reference picture (left→right)"
        if rt_ is None and mt is not None:
            issues.append((mf, f"{span}: the model has material where the reference has none"))
        elif mt is None and rt_ is not None:
            issues.append((rf, f"{span}: the reference has material the model lacks"))
        elif rt_ is not None:
            rh, mh = rb_ - rt_, mb - mt
            ratio = mh / max(rh, 1e-6)
            if abs(ratio - 1) > 0.2:
                issues.append((abs(ratio - 1) * rh, f"{span}: model {'taller' if ratio > 1 else 'thinner'} — {ratio:.2f}× the reference's vertical extent there"))
    issues.sort(key=lambda t: -t[0])
    out = {"ok": True, "iou": round(float(iou), 4), "mirrored": flip, "quarter_turns": turns, "ref_aspect": round(ref_aspect, 3), "model_aspect": round(mod_aspect, 3),
           "aspect_ratio_error": round(mod_aspect / ref_aspect - 1, 3), "issues": [t for _, t in issues[:5]],
           "profile": [{"bin": b, "ref": [None if v is None else round(v, 4) for v in pr[b][:2]],
                        "model": [None if v is None else round(v, 4) for v in pm[b][:2]]} for b in range(BINS)]}
    st = stations(req, mod, turns, flip, A, B)
    if st:
        out["stations"] = st
    if req.get("real_length_m") and req.get("meters_per_px"):
        ox0, oy0, ox1, oy1 = bbox(mod)
        length = max(ox1 - ox0, oy1 - oy0) * float(req["meters_per_px"])  # the subject's longest extent, in metres
        out["model_length_m"] = round(length, 3)
        out["scale_error"] = round(length / float(req["real_length_m"]) - 1, 3)
    # picture: reference (with its silhouette edge) | overlay (reference red, model cyan, both white) + header
    H = A.shape[0]
    ov = np.zeros((H, WORK, 3), np.uint8) + 24
    ov[A & ~B] = (230, 60, 60)
    ov[B & ~A] = (40, 200, 230)
    ov[A & B] = (235, 235, 235)
    panel = Image.fromarray(ov)
    refp = Image.open(req["ref_preview"]).convert("RGB")
    refp = refp.resize((WORK, max(1, int(refp.height * WORK / refp.width))), Image.LANCZOS)
    hh = max(refp.height, panel.height)
    head = 64
    canvas = Image.new("RGB", (WORK * 2 + 12, hh + head), (16, 16, 20))
    canvas.paste(refp, (0, head))
    canvas.paste(panel, (WORK + 12, head + (hh - panel.height) // 2))
    d = ImageDraw.Draw(canvas)
    d.text((8, 6), f"target {req.get('name', '')} · view {req.get('view', '')} · IoU {out['iou']:.2f} · aspect model {mod_aspect:.2f} vs ref {ref_aspect:.2f}"
           + (" · mirrored" if flip else "") + (f" · model turned {turns * 90}°" if turns else ""), fill=(255, 230, 120), font=font(18))
    d.text((8, 34), "left: reference (green = silhouette read) · right: red = only reference, cyan = only model, white = both",
           fill=(200, 200, 200), font=font(15))
    canvas.save(req["overlay_out"])
    out["overlay"] = req["overlay_out"]
    return out


if __name__ == "__main__":
    cmd, path = sys.argv[1], sys.argv[2]
    req = json.load(open(path))
    try:
        res = extract(req) if cmd == "extract" else compare(req)
    except SystemExit as e:
        print(e.code if isinstance(e.code, str) else json.dumps({"ok": False, "error": "FAILED"}))
        sys.exit(0)
    print(json.dumps(res))
