"""Measured comparison of a candidate against a reference (image, video, audio, text), reported as acceptance signals
(protocol v1.1, deliverables/acceptance-protocol.md) that Trace keeps as goals together with their differences.

Every number is computed from the files with numpy, Pillow and ffmpeg. The text comparison is a heuristic (word overlap
and exact key terms, no understanding) and every text result says so.

Why (2026-11-08): a model declared its side view "highly consistent" with a three-view it could no longer see; measured
afterwards the silhouette IoU was 0.55. A comparison must come from the host, name where the work differs, and leave a
picture of the difference that outlives the context.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import re
import shutil
import time
import unicodedata
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

from capkit import mediaqa
from capkit.mcp_stdio import ToolError, run_child

FFMPEG = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/usr/bin/ffprobe"
URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
MAX_FINDINGS = 8  # protocol v1.1: at most 8, the most important first
SEV_RANK = {"error": 0, "warning": 1, "info": 2}


# --- common ------------------------------------------------------------------------------------------------------
def media_path(p, what: str) -> str:
    """An absolute local file. Anything else is the caller's mistake, said plainly."""
    if not isinstance(p, str) or not p.strip():
        raise ToolError("INVALID_ARGUMENT", f"{what} must be a non-empty path")
    if URL_RE.match(p):
        raise ToolError("PATH_INVALID", f"{what} is a URL ({p[:80]}); this capability has no network: download the file and pass its absolute local path")
    if not os.path.isabs(p):
        raise ToolError("PATH_INVALID", f"{what} must be an absolute local path, got {p[:120]!r}")
    real = os.path.realpath(p)
    if not os.path.exists(real):
        raise ToolError("FILE_NOT_FOUND", f"{what} {p} does not exist" + (" (this capability has its own /tmp; put the file under your work directory)" if real.startswith("/tmp/") else ""))
    if not os.path.isfile(real):
        raise ToolError("PATH_INVALID", f"{what} {p} is not a regular file")
    if not os.access(real, os.R_OK):
        raise ToolError("PERMISSION_DENIED", f"{what} {p} is not readable")
    return real


def file_state(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return "sha256:" + h.hexdigest()[:16]


def new_out_dir(base: Path, modality: str) -> Path:
    d = Path(base) / f"{modality}-{time.strftime('%Y%m%dT%H%M%S')}-{os.urandom(3).hex()}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_key(modality: str, label: str) -> str:
    return f"media_compare:{modality}:{label}"


def sort_findings(fs: list) -> list:
    return sorted(fs, key=lambda f: (SEV_RANK.get(f["severity"], 3), -f.get("_score", 0.0)))


def clean(fs: list) -> list:
    return [{k: v for k, v in f.items() if not k.startswith("_")} for f in fs]


def signal(key, modality, passed, summary, measure, findings, *, diff=(), reference=(), evidence=(), state=None) -> dict:
    s = {"key": key, "pass": passed, "summary": summary, "measure": measure, "modality": modality,
         "findings": clean(sort_findings(findings))[:MAX_FINDINGS]}
    if state:
        s["state"] = state
    if evidence:
        s["evidence"] = {"media": list(evidence)}
    if diff:
        s["diff"] = {"media": list(diff)}
    if reference:
        s["reference"] = {"media": list(reference)}
    return s


def plain(v):
    """JSON-ready: numpy scalars and arrays as Python values, NaN/inf as None (the host rejects NaN)."""
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, np.ndarray):
        return plain(v.tolist())
    if isinstance(v, np.generic):
        v = v.item()
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def finish(out_dir: Path, modality: str, passed, summary: str, metrics: dict, findings: list, sig: dict, diff: list, inline: list, **extra) -> dict:
    """The tool result: the acceptance signal plus metrics and files; report.json keeps every finding."""
    report = out_dir / "report.json"
    full = plain({"modality": modality, "pass": passed, "summary": summary, "metrics": metrics,
                  "findings": clean(sort_findings(findings)), "acceptance": [sig], **extra})
    report.write_text(json.dumps(full, ensure_ascii=False, indent=1))
    extra = {k: v for k, v in extra.items() if k in ("hunks",)}  # bulky per-sample/per-unit detail stays in the report
    return plain({"ok": True, "modality": modality, "pass": passed, "summary": summary, "metrics": metrics, "diff": diff,
                  "report": str(report), "findings_total": len(findings), "acceptance": [sig], "inline": inline, **extra})


def render_text(out: dict) -> str:
    sig = out["acceptance"][0]
    head = {True: "PASS", False: "FAIL", None: "UNMEASURED"}[out["pass"]]
    lines = [f"{head} [{sig['key']}] {out['summary']}"]
    for f in sig["findings"]:
        lines.append(f"- [{f['severity']}] {f['where']}: {f['what']}")
    if out["findings_total"] > len(sig["findings"]):
        lines.append(f"({out['findings_total'] - len(sig['findings'])} more findings in the report)")
    for d in out["diff"]:
        lines.append(f"diff {d}")
    lines.append(f"report {out['report']}")
    return "\n".join(lines)


def _progress(ctx, done, total, msg):
    if ctx is not None:
        ctx.check_cancel()
        ctx.progress(done, total, msg)


def _font(size: int):
    try:
        return ImageFont.truetype(mediaqa.FONT, size)
    except OSError:
        return ImageFont.load_default()


def _lut(stops) -> np.ndarray:
    x = np.linspace(0, 1, 256)
    return np.stack([np.interp(x, [p for p, _ in stops], [c[i] for _, c in stops]) for i in range(3)], 1).astype(np.uint8)


MAGMA = _lut([(0, (0, 0, 4)), (0.25, (80, 18, 123)), (0.5, (183, 55, 121)), (0.75, (251, 136, 97)), (1, (252, 253, 191))])
DIVERGE = _lut([(0, (33, 102, 172)), (0.5, (247, 247, 247)), (1, (178, 24, 43))])


# --- pixels ------------------------------------------------------------------------------------------------------
def _gauss(sigma: float) -> np.ndarray:
    r = int(math.ceil(3 * sigma))
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    return (k / k.sum()).astype(np.float32)


def blur(x: np.ndarray, sigma: float = 1.5) -> np.ndarray:
    """Separable Gaussian over the last two axes (reflect at the border); sigma 1.5 = the 11-tap SSIM window."""
    k = _gauss(sigma)
    r = len(k) // 2
    lead = [(0, 0)] * (x.ndim - 2)
    h, w = x.shape[-2:]
    p = np.pad(x, lead + [(r, r), (0, 0)], mode="reflect")
    y = np.zeros(x.shape, np.float32)
    for i, kv in enumerate(k):
        y += kv * p[..., i:i + h, :]
    p = np.pad(y, lead + [(0, 0), (r, r)], mode="reflect")
    z = np.zeros(x.shape, np.float32)
    for i, kv in enumerate(k):
        z += kv * p[..., :, i:i + w]
    return z


def luma(rgb: np.ndarray) -> np.ndarray:
    return (rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114).astype(np.float32)


def ssim_map(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Wang et al. 2004 SSIM on 0-255 luma, Gaussian window sigma 1.5, K1 0.01, K2 0.03 (works on (..., h, w))."""
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    a, b = a.astype(np.float32), b.astype(np.float32)
    ma, mb = blur(a), blur(b)
    saa = blur(a * a) - ma * ma
    sbb = blur(b * b) - mb * mb
    sab = blur(a * b) - ma * mb
    return ((2 * ma * mb + c1) * (2 * sab + c2)) / ((ma * ma + mb * mb + c1) * (saa + sbb + c2))


def lab(rgb: np.ndarray) -> np.ndarray:
    """sRGB (0-255) → CIE L*a*b* (D65)."""
    c = rgb.astype(np.float32) / 255.0
    lin = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    m = np.array([[0.4124564, 0.3575761, 0.1804375], [0.2126729, 0.7151522, 0.0721750], [0.0193339, 0.1191920, 0.9503041]], np.float32)
    xyz = lin @ m.T / np.array([0.95047, 1.0, 1.08883], np.float32)
    f = np.where(xyz > 0.008856, np.cbrt(xyz), 7.787 * xyz + 16 / 116)
    return np.stack([116 * f[..., 1] - 16, 500 * (f[..., 0] - f[..., 1]), 200 * (f[..., 1] - f[..., 2])], -1)


def grad(y: np.ndarray) -> np.ndarray:
    """Sobel gradient magnitude, scaled so a step of v grey levels measures about v."""
    p = np.pad(y, [(0, 0)] * (y.ndim - 2) + [(1, 1), (1, 1)], mode="edge")
    gx = (p[..., :-2, 2:] + 2 * p[..., 1:-1, 2:] + p[..., 2:, 2:]) - (p[..., :-2, :-2] + 2 * p[..., 1:-1, :-2] + p[..., 2:, :-2])
    gy = (p[..., 2:, :-2] + 2 * p[..., 2:, 1:-1] + p[..., 2:, 2:]) - (p[..., :-2, :-2] + 2 * p[..., :-2, 1:-1] + p[..., :-2, 2:])
    return np.hypot(gx, gy) / 4


def edges(g: np.ndarray) -> np.ndarray:
    """Edge map: gradient above a quarter of the image's strong-edge level (99th percentile), never below 12 grey
    levels, so a flat or noisy picture has no edges and a low-contrast one keeps its own."""
    return g > max(12.0, 0.25 * float(np.percentile(g, 99)))


def dilate(m: np.ndarray, r: int = 1, four: bool = False) -> np.ndarray:
    out = m
    for _ in range(r):
        p = np.pad(out, 1)
        n = p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]
        if not four:
            n = n | p[:-2, :-2] | p[:-2, 2:] | p[2:, :-2] | p[2:, 2:]
        out = n
    return out


def silhouette(rgb: np.ndarray):
    """Foreground against the border colour, as an outline extraction: the background is every pixel within ΔE 12 of
    the median border colour that is connected (4-neighbours) to the border; everything else, including what a line
    drawing encloses, is the silhouette. None when the border is not one colour (a photo): then there is no
    silhouette to compare."""
    lb = lab(rgb)
    h, w = lb.shape[:2]
    b = 2 if min(h, w) > 16 else 1
    border = np.concatenate([lb[:b].reshape(-1, 3), lb[-b:].reshape(-1, 3), lb[:, :b].reshape(-1, 3), lb[:, -b:].reshape(-1, 3)])
    bg = np.median(border, 0)
    spread = float(np.median(np.linalg.norm(border - bg, axis=1)))
    rgb_border = np.concatenate([rgb[:b].reshape(-1, 3), rgb[-b:].reshape(-1, 3), rgb[:, :b].reshape(-1, 3), rgb[:, -b:].reshape(-1, 3)])
    info = {"background": "#%02x%02x%02x" % tuple(int(v) for v in np.median(rgb_border, 0)), "border_spread_de": round(spread, 1)}
    if spread > 8:
        return None, info
    bgm = np.linalg.norm(lb - bg, axis=2) < 12
    reach = np.zeros_like(bgm)
    reach[0], reach[-1], reach[:, 0], reach[:, -1] = bgm[0], bgm[-1], bgm[:, 0], bgm[:, -1]
    n = int(reach.sum())
    for _ in range(4 * (h + w)):
        reach = dilate(reach, 1, four=True) & bgm
        m = int(reach.sum())
        if m == n:
            break
        n = m
    return ~reach, info


def bbox(mask: np.ndarray):
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def describe(dl, da, db, ref_edges, cand_edges, recall, precision, gratio, ssim) -> str:
    """What differs, in words, from the measured means of a region (candidate minus reference)."""
    parts = []
    if abs(dl) >= 6:
        parts.append(f"candidate {'darker' if dl < 0 else 'brighter'} (ΔL {dl:+.0f})")
    if math.hypot(da, db) >= max(6.0, 0.4 * abs(dl)):  # darkening a saturated colour lowers its chroma too; that is not a hue shift
        hue = []
        if abs(da) >= 4:
            hue.append("redder" if da > 0 else "greener")
        if abs(db) >= 4:
            hue.append("yellower" if db > 0 else "bluer")
        parts.append(f"colour shift: candidate {' and '.join(hue) or 'shifted'} (Δa {da:+.0f}, Δb {db:+.0f})")
    if ref_edges >= 8 and recall < 0.5:
        parts.append(f"missing structure: {1 - recall:.0%} of the reference's edges absent")
    if cand_edges >= 8 and precision < 0.5:
        parts.append(f"extra structure: {1 - precision:.0%} of the candidate's edges not in the reference")
    if gratio < 0.6 and ref_edges >= 8 and recall >= 0.5:
        parts.append(f"softer/blurred (edge strength {gratio:.2f}x the reference's)")
    if gratio > 1.7 and cand_edges >= 8 and precision >= 0.5:
        parts.append(f"sharper/noisier (edge strength {gratio:.2f}x the reference's)")
    if not parts:
        parts.append(f"detail/texture differs (SSIM {ssim:.2f})")
    return "; ".join(parts)


def position(cx: float, cy: float, frac: float) -> str:
    if frac > 0.6:
        return "most of the image"
    v = "top" if cy < 1 / 3 else "bottom" if cy > 2 / 3 else "middle"
    h = "left" if cx < 1 / 3 else "right" if cx > 2 / 3 else "centre"
    return "centre" if (v, h) == ("middle", "centre") else f"{v}-{h}"


# --- image -------------------------------------------------------------------------------------------------------
WORK_SIDE = 512  # metrics at <= 512 px on the long side: SSIM is scale dependent, so every comparison uses one scale


def open_image(path: str, what: str) -> Image.Image:
    try:
        im = Image.open(path)
        im = ImageOps.exif_transpose(im)
        im.load()
    except Exception as e:  # noqa: BLE001 - any decoder failure is the caller's file, not a defect
        raise ToolError("UNREADABLE_MEDIA", f"{what} {path} is not an image Pillow can read ({type(e).__name__}: {str(e)[:200]})")
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        bg.alpha_composite(im)
        im = bg  # transparency is judged over white, the way a document shows it
    im = im.convert("RGB")
    if min(im.size) < 8:
        raise ToolError("INVALID_ARGUMENT", f"{what} is {im.size[0]}x{im.size[1]}; images must be at least 8x8 pixels")
    return im


def _small(im: Image.Image, side=WORK_SIDE):
    s = min(1.0, side / max(im.size))
    sm = im.resize((max(8, round(im.size[0] * s)), max(8, round(im.size[1] * s))), Image.Resampling.BOX) if s < 1 else im
    return np.asarray(sm, np.float32), s


def content_bbox(im: Image.Image):
    """Bounding box (full resolution) of the silhouette, and the background colour; None without a uniform border."""
    a, s = _small(im)
    fg, info = silhouette(a)
    bb = bbox(fg) if fg is not None else None
    if bb is None:
        return None, info
    x0, y0, x1, y1 = bb
    return (max(0, int(x0 / s)), max(0, int(y0 / s)), min(im.size[0], int(math.ceil(x1 / s))), min(im.size[1], int(math.ceil(y1 / s)))), info


def image_metrics(r: np.ndarray, c: np.ndarray) -> dict:
    yr, yc = luma(r), luma(c)
    sm = ssim_map(yr, yc)
    lr, lc = lab(r), lab(c)
    gr, gc = grad(blur(yr, 1.0)), grad(blur(yc, 1.0))
    er, ec = edges(gr), edges(gc)
    dr, dc = dilate(er, 2), dilate(ec, 2)
    sr, ir = silhouette(r)
    sc, ic = silhouette(c)
    ne_r, ne_c = int(er.sum()), int(ec.sum())
    prec = float((ec & dr).sum() / ne_c) if ne_c else (1.0 if not ne_r else 0.0)
    rec = float((er & dc).sum() / ne_r) if ne_r else (1.0 if not ne_c else 0.0)
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    iou = None
    if sr is not None and sc is not None:
        u = int((sr | sc).sum())
        iou = float((sr & sc).sum() / u) if u else 1.0
    return {"ssim_map": sm, "lab_r": lr, "lab_c": lc, "de": np.linalg.norm(lc - lr, axis=2), "g_r": gr, "g_c": gc, "e_r": er, "e_c": ec,
            "d_r": dr, "d_c": dc, "sil_r": sr, "sil_c": sc, "bg_r": ir, "bg_c": ic, "ssim": float(sm.mean()),
            "edge_precision": prec, "edge_recall": rec, "edge_f1": f1, "iou": iou}


def compare_image(reference, candidate, out_base, *, key=None, threshold=0.85, region=None, align="resize", ctx=None,
                  shape_threshold=0.85, edge_threshold=0.5, allow_reference_material=False, source=None) -> dict:
    ref_p, cand_p = media_path(reference, "reference"), media_path(candidate, "candidate")
    if align not in ("resize", "content"):
        raise ToolError("INVALID_ARGUMENT", "align must be 'resize' or 'content'")
    R, C = open_image(ref_p, "reference"), open_image(cand_p, "candidate")
    S0 = open_image(media_path(source, "source"), "source") if source else None
    rw, rh = R.size
    cw, ch = C.size
    findings, notes = [], {}
    _progress(ctx, 0, 3, "aligning")
    align_used = align
    if align == "content":
        (br, ibr), (bc, ibc) = content_bbox(R), content_bbox(C)
        if br is None or bc is None:
            align_used = "resize"
            who = "reference" if br is None else "candidate"
            findings.append({"where": "whole image", "severity": "warning", "measure": {"metric": "border_spread_de", "value": (ibr if br is None else ibc)["border_spread_de"]},
                             "what": f"content alignment needs a one-colour background; the {who}'s border is not one colour (or it is empty), so the candidate was resized instead"})
        else:
            sw, sh = (br[2] - br[0]) / (bc[2] - bc[0]), (br[3] - br[1]) / (bc[3] - bc[1])
            canvas = Image.new("RGB", R.size, ibc["background"])
            canvas.paste(C.crop(bc).resize((br[2] - br[0], br[3] - br[1]), Image.Resampling.LANCZOS), (br[0], br[1]))
            C2 = canvas
            notes["content_bbox"] = {"reference": [br[0], br[1], br[2] - br[0], br[3] - br[1]], "candidate": [bc[0], bc[1], bc[2] - bc[0], bc[3] - bc[1]],
                                     "scale_x": round(sw, 3), "scale_y": round(sh, 3)}
            if abs(sw / sh - 1) > 0.05:
                findings.append({"where": "content bounding box", "severity": "warning", "measure": {"metric": "content_aspect_ratio", "value": round(sh / sw, 3)},
                                 "what": f"content proportions differ: the candidate's content is {(bc[2] - bc[0]) / (bc[3] - bc[1]):.3f} wide per unit height, "
                                         f"the reference's {(br[2] - br[0]) / (br[3] - br[1]):.3f} (aligned by stretching it {sw:.2f}x / {sh:.2f}x)"})
    if align_used == "resize":
        ar = (cw / ch) / (rw / rh)
        if abs(ar - 1) > 0.02:
            findings.append({"where": "whole image", "severity": "warning", "measure": {"metric": "aspect_ratio", "value": round(cw / ch, 4)},
                             "what": f"aspect ratio {cw / ch:.3f} vs the reference's {rw / rh:.3f}; the candidate was stretched to {rw}x{rh} for the measurement"})
        elif (cw, ch) != (rw, rh):
            findings.append({"where": "whole image", "severity": "info", "measure": {"metric": "width_px", "value": cw},
                             "what": f"size {cw}x{ch} vs the reference's {rw}x{rh}; compared after resizing the candidate"})
        C2 = C.resize(R.size, Image.Resampling.LANCZOS) if C.size != R.size else C
    ox = oy = 0
    if region is not None:
        x, y, w, h = (int(region.get(k, -1)) for k in ("x", "y", "w", "h"))
        if x < 0 or y < 0 or w < 8 or h < 8 or x + w > rw or y + h > rh:
            raise ToolError("INVALID_ARGUMENT", f"region {region} must lie inside the reference ({rw}x{rh} px) and be at least 8x8")
        R, C2 = R.crop((x, y, x + w, y + h)), C2.crop((x, y, x + w, y + h))
        S0 = S0.crop((x, y, x + w, y + h)) if S0 is not None and S0.size == (rw, rh) else S0
        ox, oy = x, y
    # a pasted reference is not a fix: at full resolution, the share of the reference's foreground (pixels unlike its
    # border colour) that the candidate reproduces bit for bit (2026-11-08: see compare_audio's independence check)
    # With the source the work started from, only pixels the source did not already share with the reference count.
    copy_share = None
    if R.size == C2.size:
        A, B = np.asarray(R.convert("RGB"), np.int16), np.asarray(C2.convert("RGB"), np.int16)
        bd = np.concatenate([A[:2].reshape(-1, 3), A[-2:].reshape(-1, 3), A[:, :2].reshape(-1, 3), A[:, -2:].reshape(-1, 3)])
        fg = np.abs(A - np.median(bd, 0)).max(2) > 24
        if S0 is not None:
            if S0.size == R.size:
                fg &= ~(np.asarray(S0.convert("RGB"), np.int16) == A).all(2)
        if fg.sum() > 64:
            copy_share = float((A[fg] == B[fg]).all(1).mean())
    r, s = _small(R)
    c, _ = _small(C2)
    _progress(ctx, 1, 3, "measuring")
    m = image_metrics(r, c)
    H, W = r.shape[:2]
    cols = 8 if W >= H else max(2, round(8 * W / H))
    rows = 8 if H >= W else max(2, round(8 * H / W))
    xs, ys = np.linspace(0, W, cols + 1).round().astype(int), np.linspace(0, H, rows + 1).round().astype(int)
    dlab = m["lab_c"] - m["lab_r"]
    hit_r, hit_c = m["e_r"] & m["d_c"], m["e_c"] & m["d_r"]
    cells = {}
    for i in range(rows):
        for j in range(cols):
            sl = (slice(ys[i], ys[i + 1]), slice(xs[j], xs[j + 1]))
            cs, cde = float(m["ssim_map"][sl].mean()), float(m["de"][sl].mean())
            cells[(i, j)] = {"ssim": cs, "de": cde, "d": dlab[sl].reshape(-1, 3).mean(0), "ner": int(m["e_r"][sl].sum()), "nec": int(m["e_c"][sl].sum()),
                             "hr": int(hit_r[sl].sum()), "hc": int(hit_c[sl].sum()), "gr": float(m["g_r"][sl].mean()), "gc": float(m["g_c"][sl].mean()),
                             "bad": cs < threshold or cde > 10}
    # adjacent differing cells form one region, described by its measured means
    seen, regions = set(), []
    for start in cells:
        if not cells[start]["bad"] or start in seen:
            continue
        comp, todo = [], [start]
        seen.add(start)
        while todo:
            q = todo.pop()
            comp.append(q)
            for d in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                n = (q[0] + d[0], q[1] + d[1])
                if n in cells and cells[n]["bad"] and n not in seen:
                    seen.add(n)
                    todo.append(n)
        cc = [cells[q] for q in comp]
        i0, i1 = min(q[0] for q in comp), max(q[0] for q in comp) + 1
        j0, j1 = min(q[1] for q in comp), max(q[1] for q in comp) + 1
        ner, nec = sum(x["ner"] for x in cc), sum(x["nec"] for x in cc)
        rec = sum(x["hr"] for x in cc) / ner if ner else 1.0
        prec = sum(x["hc"] for x in cc) / nec if nec else 1.0
        gratio = (np.mean([x["gc"] for x in cc]) + 1) / (np.mean([x["gr"] for x in cc]) + 1)
        d = np.mean([x["d"] for x in cc], 0)
        ss, de = float(np.mean([x["ssim"] for x in cc])), float(np.mean([x["de"] for x in cc]))
        box = [ox + int(xs[j0] / s), oy + int(ys[i0] / s), ox + int(math.ceil(xs[j1] / s)), oy + int(math.ceil(ys[i1] / s))]
        frac = len(comp) / (rows * cols)
        pos = position((xs[j0] + xs[j1]) / 2 / W, (ys[i0] + ys[i1]) / 2 / H, frac)
        regions.append({"box": box, "wbox": [int(xs[j0]), int(ys[i0]), int(xs[j1]), int(ys[i1])], "ssim": ss, "de": de, "cells": len(comp),
                        "where": f"x {box[0]}–{box[2]}, y {box[1]}–{box[3]} px of the reference ({pos})",
                        "what": f"{describe(float(d[0]), float(d[1]), float(d[2]), ner, nec, rec, prec, float(gratio), ss)} (SSIM {ss:.2f}, ΔE {de:.1f})",
                        "severity": "error" if ss < threshold else "warning", "measure": {"metric": "ssim", "value": round(ss, 3)},
                        "_score": sum(1 - x["ssim"] for x in cc) + sum(x["de"] for x in cc) / 50})
    regions.sort(key=lambda g: -g["_score"])
    findings += [{k: g[k] for k in ("where", "what", "severity", "measure", "_score")} for g in regions]
    # the silhouette: same outline, same proportions (the 2026-11-08 shuttle: IoU 0.55, mid-body half the height)
    sil = None
    if m["iou"] is not None:
        br_, bc_ = bbox(m["sil_r"]), bbox(m["sil_c"])
        sil = {"iou": round(m["iou"], 3), "background": m["bg_r"]["background"]}
        if br_ and bc_:
            hr_, wr_ = br_[3] - br_[1], br_[2] - br_[0]
            hc_, wc_ = bc_[3] - bc_[1], bc_[2] - bc_[0]
            dx = ((bc_[0] + bc_[2]) - (br_[0] + br_[2])) / 2 / W
            dy = ((bc_[1] + bc_[3]) - (br_[1] + br_[3])) / 2 / H
            sil.update({"height_ratio": round(hc_ / hr_, 3), "width_ratio": round(wc_ / wr_, 3), "centre_shift": [round(dx, 3), round(dy, 3)]})
            if m["iou"] < 0.9 or abs(hc_ / hr_ - 1) > 0.1 or abs(wc_ / wr_ - 1) > 0.1:
                findings.append({"where": "silhouette (foreground against the border colour)", "severity": "error" if m["iou"] < 0.75 else "warning",
                                 "measure": {"metric": "silhouette_iou", "value": round(m["iou"], 3)}, "_score": 1 - m["iou"],
                                 "what": f"IoU {m['iou']:.2f}; candidate {hc_ / hr_:.2f}x the reference's height, {wc_ / wr_:.2f}x its width, "
                                         f"centre shifted {dx:+.0%} / {dy:+.0%} of the frame"})
        elif br_ or bc_:
            findings.append({"where": "silhouette", "severity": "error", "measure": {"metric": "silhouette_iou", "value": round(m["iou"], 3)}, "_score": 1,
                             "what": "the reference has a foreground and the candidate none" if br_ else "the candidate has a foreground and the reference none"})
    # Pass needs the shape as well as the tone: a line drawing is mostly paper, so SSIM stays high when the drawing is
    # wrong (measured 2026-11-08: the outline at half its height, SSIM 0.876, silhouette IoU 0.49, edge F1 0.18 — the
    # shuttle failure). Silhouette IoU counts where it is measurable; edge agreement always.
    gates = {"ssim": m["ssim"] >= threshold, "edges": m["edge_f1"] >= edge_threshold,
             "shape": m["iou"] is None or m["iou"] >= shape_threshold,
             "independent": allow_reference_material or copy_share is None or copy_share < 0.9}
    if copy_share is not None and copy_share >= 0.9:
        findings.append({"where": "the reference's foreground", "severity": "info" if allow_reference_material else "error", "_score": 10,
                         "measure": {"metric": "reference_pixel_share", "value": round(copy_share, 3)},
                         "what": f"{copy_share:.0%} of the reference's foreground pixels are reproduced bit for bit: the candidate was "
                                 "pasted from the reference, not made" + (" (allowed by the call)" if allow_reference_material else "")})
    passed = all(gates.values())
    metrics = {"ssim": round(m["ssim"], 4), "mean_delta_e": round(float(m["de"].mean()), 2), "edge_f1": round(m["edge_f1"], 3),
               "edge_precision": round(m["edge_precision"], 3), "edge_recall": round(m["edge_recall"], 3),
               "silhouette": sil, "threshold": threshold, "align": align_used, "working_size": [W, H], "grid": [cols, rows],
               "reference_size": [rw, rh], "candidate_size": [cw, ch], "region": region, "regions_differing": len(regions),
               "gates": gates, "shape_threshold": shape_threshold, "edge_threshold": edge_threshold,
               "reference_pixel_share": None if copy_share is None else round(copy_share, 3), **notes}
    iou_txt = "n/a (no one-colour background)" if m["iou"] is None else f"{m['iou']:.2f}"
    summ = (f"SSIM {m['ssim']:.3f} {'≥' if gates['ssim'] else '<'} {threshold}; ΔE {metrics['mean_delta_e']:.1f}; "
            f"edge F1 {m['edge_f1']:.2f} {'≥' if gates['edges'] else '<'} {edge_threshold}; silhouette IoU {iou_txt}"
            f"{'' if m['iou'] is None else (' ≥ ' if gates['shape'] else ' < ') + str(shape_threshold)}; {len(regions)} region(s) differ"
            + ("" if passed else f"; failing: {', '.join(k for k, v in gates.items() if not v)}"))
    worst = sort_findings(findings)
    if not passed and worst:
        summ += f"; worst: {worst[0]['where']}: {worst[0]['what']}"
    _progress(ctx, 2, 3, "drawing the difference")
    out_dir = new_out_dir(out_base, "image")
    png = out_dir / "diff.png"
    _image_diff_png(r, c, m["ssim_map"], regions, png, f"{'PASS' if passed else 'FAIL'}  {summ}", align_used)
    sig = signal(key or default_key("image", Path(ref_p).name), "image", passed, summ[:300],
                 {"metric": "ssim", "value": round(m["ssim"], 4), "threshold": threshold, "comparator": ">="}, findings,
                 diff=[str(png)], reference=[ref_p], evidence=[cand_p], state=file_state(cand_p))
    return finish(out_dir, "image", passed, summ, metrics, findings, sig, [str(png)], [str(png)],
                  cells=[[round(cells[(i, j)]["ssim"], 3) for j in range(cols)] for i in range(rows)])


def _image_diff_png(r, c, sm, regions, out: Path, caption: str, align: str) -> None:
    H, W = r.shape[:2]
    k = max(1.0, 256 / max(W, H))
    pw, ph = int(W * k), int(H * k)
    gap, top, foot = 8, 28, 26
    sheet = Image.new("RGB", (3 * pw + 2 * gap, top + ph + foot), (24, 24, 24))
    heat = np.repeat((luma(r) * 0.45 + 70)[..., None], 3, 2)
    a = np.clip((1 - sm) * 1.6, 0, 1)[..., None]
    heat = heat * (1 - a) + np.array([235, 40, 40], np.float32) * a
    for x0, im in ((0, r), (pw + gap, c), (2 * (pw + gap), heat)):
        sheet.paste(Image.fromarray(np.clip(im, 0, 255).astype(np.uint8)).resize((pw, ph), Image.Resampling.NEAREST if k > 1 else Image.Resampling.BILINEAR), (x0, top))
    d = ImageDraw.Draw(sheet)
    f, fs = _font(16), _font(13)
    for x0, label in ((0, "reference"), (pw + gap, f"candidate ({'content-aligned' if align == 'content' else 'resized to the reference'})"),
                      (2 * (pw + gap), "difference (red = 1 − SSIM)")):
        d.text((x0 + 4, 5), label, fill=(240, 240, 240), font=f)
    for n, g in enumerate(regions[:MAX_FINDINGS], 1):
        x0, y0, x1, y1 = (v * k for v in g["wbox"])
        for base in (pw + gap, 2 * (pw + gap)):
            d.rectangle([base + x0, top + y0, base + x1 - 1, top + y1 - 1], outline=(255, 220, 0), width=2)
            d.text((base + x0 + 3, top + y0 + 1), str(n), fill=(255, 220, 0), font=f)
    d.text((4, top + ph + 5), caption[:220], fill=(220, 220, 220), font=fs)
    sheet.save(out)


# --- video -------------------------------------------------------------------------------------------------------
MAX_SAMPLES = 2400  # frames per file; a longer video is sampled more sparsely


def probe_media(path: str, what: str) -> dict:
    try:
        return mediaqa.probe(path, FFPROBE)
    except Exception as e:  # noqa: BLE001
        raise ToolError("UNREADABLE_MEDIA", f"{what} {path} is not a media file ffprobe can read ({str(e)[:200]})")


def sample_frames(path: str, fps: float, w: int, h: int, tmp: Path, ctx, timeout: float) -> np.ndarray:
    raw = tmp / f"frames-{os.urandom(4).hex()}.rgb"
    r = run_child([FFMPEG, "-v", "error", "-nostdin", "-threads", "2", "-filter_threads", "1", "-i", path, "-map", "0:v:0", "-an", "-sn",
                   "-vf", f"fps={fps:.6f},scale={w}:{h}:flags=area,format=rgb24", "-f", "rawvideo", "-y", str(raw)], ctx, timeout=timeout)
    try:
        if r.returncode != 0:
            raise ToolError("UNREADABLE_MEDIA", f"ffmpeg could not decode {path}: {r.stderr.strip()[-300:]}")
        data = np.fromfile(raw, np.uint8)
    finally:
        raw.unlink(missing_ok=True)
    n = len(data) // (w * h * 3)
    return data[:n * w * h * 3].reshape(n, h, w, 3)


def frame_hashes(path: str, ctx, timeout: float) -> list[str]:
    """MD5 of every decoded frame of the first video stream, in its own pixel format: equal hashes are equal pictures."""
    r = run_child([FFMPEG, "-v", "error", "-nostdin", "-threads", "2", "-i", path, "-map", "0:v:0", "-an", "-sn", "-f", "framemd5", "-"],
                  ctx, timeout=timeout)
    if r.returncode != 0:
        raise ToolError("UNREADABLE_MEDIA", f"ffmpeg could not decode {path}: {r.stderr.strip()[-300:]}")
    return [ln.rsplit(",", 1)[-1].strip() for ln in r.stdout.splitlines() if ln and not ln.startswith("#")]


def frame_signature(lum: np.ndarray):
    """Per frame: an 8x8 luma thumbnail with its mean removed, unit length (layout, not exposure), and the mean
    absolute change from the previous frame (motion and cuts)."""
    n, h, w = lum.shape
    hh, ww = h // 8 * 8, w // 8 * 8
    t = lum[:, :hh, :ww].reshape(n, 8, hh // 8, 8, ww // 8).mean((2, 4)).reshape(n, 64)
    t = t - t.mean(1, keepdims=True)
    nrm = np.linalg.norm(t, axis=1, keepdims=True)
    u = np.where(nrm > 1.0, t / np.maximum(nrm, 1e-6), 0.0)
    d = np.zeros(n, np.float32)
    if n > 1:
        d[1:] = np.abs(np.diff(lum, axis=0)).mean((1, 2))
        d[0] = d[1]
    return u, d


def _pearson(a, b) -> float:
    a, b = a - a.mean(), b - b.mean()
    den = math.sqrt(float((a * a).sum() * (b * b).sum()))
    return float((a * b).sum() / den) if den > 1e-9 else 0.0


def align_frames(sr, sc, max_lag: int):
    """Offset (in samples, candidate index = reference index + lag) maximising the mean thumbnail similarity plus
    half the correlation of the change signals over the overlap; refined to a fraction of a sample by a parabola."""
    (ur, dr), (uc, dc) = sr, sc
    nr, nc = len(ur), len(uc)
    min_ov = max(2, int(0.5 * min(nr, nc)))
    lags, scores = [], []
    for lag in range(-min(max_lag, nr - min_ov), min(max_lag, nc - min_ov) + 1):
        i0, i1 = max(0, -lag), min(nr, nc - lag)
        if i1 - i0 < min_ov:
            continue
        cos = float((ur[i0:i1] * uc[i0 + lag:i1 + lag]).sum(1).mean())
        sc_ = cos + 0.5 * _pearson(dr[i0:i1], dc[i0 + lag:i1 + lag])
        lags.append(lag)
        scores.append(sc_ * (0.9 + 0.1 * (i1 - i0) / min(nr, nc)))  # ties go to the larger overlap
    if not lags:
        return 0, 0.0, 0.0
    k = int(np.argmax(scores))
    frac = 0.0
    if 0 < k < len(scores) - 1:
        a, b, c = scores[k - 1], scores[k], scores[k + 1]
        den = a - 2 * b + c
        frac = 0.5 * (a - c) / den if den < 0 else 0.0
    return lags[k], lags[k] + max(-0.5, min(0.5, frac)), float(scores[k])


def frame_ssim(a: np.ndarray, b: np.ndarray, chunk=128) -> np.ndarray:
    out = []
    for i in range(0, len(a), chunk):
        out.append(ssim_map(a[i:i + chunk], b[i:i + chunk]).mean((1, 2)))
    return np.concatenate(out) if out else np.zeros(0, np.float32)


def detect_cuts(d: np.ndarray, cut_diff=20.0) -> list[int]:
    """Same rule as mediaqa.analyze_video, on the sampled frames: a change much larger than its neighbours' changes."""
    n = len(d)
    out = []
    for i in range(1, n):
        local = np.median(d[max(1, i - 5):min(n, i + 6)])
        if d[i] > cut_diff and d[i] > 3 * max(local, 1.0):
            out.append(i)
    return out


def runs(mask: np.ndarray, gap: int = 1) -> list[tuple[int, int]]:
    """Index ranges [a, b) where mask is true, joining runs separated by at most `gap` false samples."""
    out = []
    for a, b in mediaqa.spans(mask, 1):
        if out and a - out[-1][1] <= gap:
            out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def compare_video(reference, candidate, out_base, *, key=None, threshold=0.8, sample_fps=4.0, ctx=None, allow_reference_material=False) -> dict:
    ref_p, cand_p = media_path(reference, "reference"), media_path(candidate, "candidate")
    pr, pc = probe_media(ref_p, "reference"), probe_media(cand_p, "candidate")
    for p, what, path in ((pr, "reference", ref_p), (pc, "candidate", cand_p)):
        if not p["video"]:
            raise ToolError("NO_VIDEO", f"the {what} {path} has no video stream" + (" (use compare_audio for audio)" if p["audio"] else ""))
    dur_r, dur_c = pr["duration"] or 0.0, pc["duration"] or 0.0
    fps = float(sample_fps)
    longest = max(dur_r, dur_c, 0.1)
    if longest * fps > MAX_SAMPLES:
        fps = MAX_SAMPLES / longest
    vr, vc = pr["video"], pc["video"]
    if vr["width"] >= vr["height"]:
        W, H = 160, max(16, int(round(160 * vr["height"] / vr["width"] / 2)) * 2)
    else:
        W, H = max(16, int(round(160 * vr["width"] / vr["height"] / 2)) * 2), 160
    out_dir = new_out_dir(out_base, "video")
    timeout = min(3600.0, 120 + 2 * longest)
    _progress(ctx, 0, 5, f"sampling the reference at {fps:.2f} fps")
    fr = sample_frames(ref_p, fps, W, H, out_dir, ctx, timeout)
    _progress(ctx, 1, 5, f"sampling the candidate at {fps:.2f} fps")
    fc = sample_frames(cand_p, fps, W, H, out_dir, ctx, timeout)
    if len(fr) == 0 or len(fc) == 0:
        raise ToolError("UNREADABLE_MEDIA", f"no frames decoded from the {'reference' if len(fr) == 0 else 'candidate'}")
    lr, lc = luma(fr.astype(np.float32)), luma(fc.astype(np.float32))
    sr, sc = frame_signature(lr), frame_signature(lc)
    _progress(ctx, 2, 5, "aligning in time")
    lag, lagf, conf = align_frames(sr, sc, int(min(60.0, longest) * fps))
    offset = round(lagf / fps, 3) + 0.0
    i0, i1 = max(0, -lag), min(len(fr), len(fc) - lag)
    s = frame_ssim(lr[i0:i1], lc[i0 + lag:i1 + lag])
    mean_ssim = float(s.mean()) if len(s) else 0.0
    findings = []
    # where the candidate differs: runs of aligned samples below the threshold (median of 3 against single-frame noise)
    sm = s.copy()
    if len(s) >= 3:
        sm[1:-1] = np.median(np.stack([s[:-2], s[1:-1], s[2:]]), 0)
    ur, uc = sr[0], sc[0]
    bad_runs = []
    for a, b in runs(sm < threshold, gap=1):
        ia, ib = i0 + a, i0 + b
        ref_seg, cand_seg = fr[ia:ib].astype(np.float32), fc[ia + lag:ib + lag].astype(np.float32)
        dlab = (lab(cand_seg.mean(0)) - lab(ref_seg.mean(0))).reshape(-1, 3).mean(0)
        mid = (ia + ib) // 2
        gr_, gc_ = grad(blur(lr[mid], 1.0)), grad(blur(lc[mid + lag], 1.0))
        er_, ec_ = edges(gr_), edges(gc_)
        ner, nec = int(er_.sum()), int(ec_.sum())
        rec = float((er_ & dilate(ec_, 1)).sum() / ner) if ner else 1.0
        prec = float((ec_ & dilate(er_, 1)).sum() / nec) if nec else 1.0
        layout = float((ur[ia:ib] * uc[ia + lag:ib + lag]).sum(1).mean())
        ss = float(s[a:b].mean())
        what = describe(float(dlab[0]), float(dlab[1]), float(dlab[2]), ner, nec, rec, prec, (gc_.mean() + 1) / (gr_.mean() + 1), ss)
        if layout < 0.5:
            what = f"different picture content (layout similarity {layout:.2f}); " + what
        t0, t1 = ia / fps, ib / fps
        where = f"{t0:.2f}–{t1:.2f} s" + (f" (candidate {t0 + offset:.2f}–{t1 + offset:.2f} s)" if abs(offset) >= 0.05 else "")
        bad_runs.append((ia, ib, ss))
        findings.append({"where": where, "what": f"candidate differs (SSIM {ss:.2f}): {what}", "severity": "error",
                         "measure": {"metric": "ssim", "value": round(ss, 3)}, "_score": (1 - ss) * (t1 - t0)})
    # coverage at the ends: material one side has and the other lacks
    if offset >= 0.05:
        findings.append({"where": f"candidate 0.00–{offset:.2f} s", "severity": "warning", "measure": {"metric": "offset_s", "value": round(offset, 3)},
                         "what": f"extra material before the reference's start: the candidate's picture runs {offset:.2f} s later", "_score": offset})
    elif offset <= -0.05:
        findings.append({"where": f"0.00–{-offset:.2f} s", "severity": "error", "measure": {"metric": "offset_s", "value": round(offset, 3)},
                         "what": f"no counterpart in the candidate: its picture starts {-offset:.2f} s into the reference", "_score": -offset})
    tail = dur_c - offset
    if tail < dur_r - 0.3:
        findings.append({"where": f"{tail:.2f}–{dur_r:.2f} s", "severity": "error", "measure": {"metric": "missing_tail_s", "value": round(dur_r - tail, 3)},
                         "what": f"no counterpart in the candidate: the reference's last {dur_r - tail:.2f} s are missing", "_score": dur_r - tail})
    elif tail > dur_r + 0.3:
        findings.append({"where": f"candidate {dur_r + offset:.2f}–{dur_c:.2f} s", "severity": "warning", "measure": {"metric": "extra_tail_s", "value": round(tail - dur_r, 3)},
                         "what": f"extra material after the reference's end ({tail - dur_r:.2f} s)", "_score": tail - dur_r})
    dpct = (dur_c - dur_r) / dur_r * 100 if dur_r else 0.0
    dur_ok = abs(dpct) <= 5.0
    if abs(dpct) > 1.0:
        findings.append({"where": "whole video", "severity": "info" if dur_ok else "error", "measure": {"metric": "duration_pct", "value": round(dpct, 2)},
                         "what": f"duration {dur_c:.2f} s vs {dur_r:.2f} s ({dpct:+.1f}%; tolerance 5%)", "_score": abs(dpct)})
    # scene cuts, the candidate's mapped to reference time. A cut found on one side counts as matched when the other
    # side changes at least half as much there: the strict rule alone made agreement flicker on a borderline cut
    # (2026-11-08: the same encode measured 1.0, then 0.8)
    dr_, dc_ = sr[1], sc[1]
    cr, cc_ = detect_cuts(dr_), detect_cuts(dc_)
    tr = [i / fps for i in cr]
    tc = [j / fps - offset for j in cc_]
    tol = 1.5 / fps
    near = lambda d, k: float(d[max(0, k - 1):max(0, k + 2)].max()) if 0 <= k < len(d) else 0.0
    used, matched, missing = set(), 0, []
    for i in cr:
        best = min((k for k in range(len(cc_)) if k not in used), key=lambda k: abs(cc_[k] - lag - i), default=None)
        if best is not None and abs(cc_[best] - lag - i) <= 1.5:
            used.add(best)
            matched += 1
        elif near(dc_, i + lag) >= 0.5 * dr_[i]:
            matched += 1
        else:
            missing.append(i / fps)
    extra = [j / fps - offset for k, j in enumerate(cc_) if k not in used and 0 <= j - lag < len(dr_) and near(dr_, j - lag) < 0.5 * dc_[j]]
    n_r, n_c = len(cr), len(cr) - len(missing) + len(extra)
    cut_agree = 2 * matched / (n_r + n_c) if n_r + n_c else 1.0
    if missing:
        findings.append({"where": ", ".join(f"{t:.2f} s" for t in missing[:6]), "severity": "warning", "measure": {"metric": "cut_agreement", "value": round(cut_agree, 3)},
                         "what": f"{len(missing)} scene cut(s) of the reference have no cut in the candidate (within {tol:.2f} s)", "_score": len(missing)})
    if extra:
        findings.append({"where": ", ".join(f"{t:.2f} s" for t in extra[:6]), "severity": "warning", "measure": {"metric": "cut_agreement", "value": round(cut_agree, 3)},
                         "what": f"{len(extra)} scene cut(s) in the candidate that the reference does not have (reference time)", "_score": len(extra)})
    for k, label in (("width", "width"), ("height", "height"), ("codec", "codec")):
        if vr[k] != vc[k]:
            findings.append({"where": "streams", "severity": "info", "what": f"video {label} {vc[k]} vs the reference's {vr[k]}", "measure": {"metric": label, "value": vc[k]}})
    if vr["fps"] and vc["fps"] and abs(vr["fps"] - vc["fps"]) > 0.01:
        findings.append({"where": "streams", "severity": "info", "what": f"frame rate {vc['fps']} vs the reference's {vr['fps']}", "measure": {"metric": "fps", "value": vc["fps"]}})
    # audio, when both have it (measured, reported; the video signal's pass is picture and duration)
    audio = None
    if pr["audio"] and pc["audio"] and longest > MAX_AUDIO_S:
        findings.append({"where": "audio", "severity": "info", "measure": {"metric": "duration_s", "value": round(longest, 1)},
                         "what": f"audio not compared: longer than {MAX_AUDIO_S // 60} min (compare an excerpt with compare_audio)"})
    elif pr["audio"] and pc["audio"]:
        _progress(ctx, 3, 5, "comparing the audio")
        au = audio_core(ref_p, cand_p, out_dir, dict(AUDIO_TOL), ctx, allow_reference_material)
        audio = {"pass": au["pass"], **au["metrics"], "diff": au["png"]}
        for f in sort_findings(au["findings"]):
            if f["severity"] == "info" and f["measure"]["metric"] in ("offset_s",):
                continue
            findings.append({**f, "where": "audio " + f["where"], "severity": "warning" if f["severity"] == "error" else f["severity"], "_score": f.get("_score", 0) * 0.1})
    elif bool(pr["audio"]) != bool(pc["audio"]):
        findings.append({"where": "audio", "severity": "warning", "measure": {"metric": "audio_streams", "value": int(bool(pc["audio"]))},
                         "what": "the reference has audio and the candidate none" if pr["audio"] else "the candidate has audio and the reference none"})
    # a stream copy or remux of the reference is not a made video: the share of the reference's decoded frames the
    # candidate contains bit for bit (frame hashes, so neither sampling nor container timing matters; a re-encode
    # changes every frame)
    hr, hc = frame_hashes(ref_p, ctx, timeout), set(frame_hashes(cand_p, ctx, timeout))
    same = np.array([h in hc for h in hr], bool)
    copy_share = float(same.mean()) if len(same) else 0.0
    independent = allow_reference_material or copy_share < 0.9
    if copy_share >= 0.9:
        findings.append({"where": f"{int(same.sum())} of the reference's {len(same)} frames", "severity": "info" if allow_reference_material else "error",
                         "measure": {"metric": "reference_frame_share", "value": round(copy_share, 3)}, "_score": 10,
                         "what": f"{copy_share:.0%} of the frames are the reference's own pictures, identical to the pixel: the candidate "
                                 "was copied from the reference, not made" + (" (allowed by the call)" if allow_reference_material else "")})
    passed = mean_ssim >= threshold and dur_ok and independent
    _progress(ctx, 4, 5, "drawing the contact sheet")
    sheet = out_dir / "contact.png"
    _video_sheet(ref_p, cand_p, s, i0, fps, offset, threshold, bad_runs, tr, tc, dur_r, dur_c, vr, out_dir, sheet, ctx)
    summ = (f"aligned SSIM {mean_ssim:.3f} {'≥' if mean_ssim >= threshold else '<'} {threshold} (offset {round(offset, 2) + 0.0:+.2f} s, {len(s)} frame pairs at {fps:.2f} fps); "
            f"duration {dur_c:.2f} s vs {dur_r:.2f} s ({dpct:+.1f}%{'' if dur_ok else ' > 5%'}); cuts agree {cut_agree:.2f}; {len(bad_runs)} span(s) differ"
            + ("" if independent else f"; FAIL: {copy_share:.0%} of frames copied from the reference"))
    if audio:
        summ += f"; audio {'PASS' if audio['pass'] else 'FAIL'} (ΔLUFS {audio['lufs_delta'] if audio['lufs_delta'] is not None else 'n/a'})"
    metrics = {"mean_aligned_ssim": round(mean_ssim, 4), "min_ssim": round(float(s.min()), 4) if len(s) else None, "offset_s": round(offset, 3),
               "alignment_score": round(conf, 3), "frame_pairs": int(len(s)), "sample_fps": round(fps, 4), "working_size": [W, H],
               "duration_s": {"reference": round(dur_r, 3), "candidate": round(dur_c, 3), "delta_pct": round(dpct, 2)},
               "cuts": {"reference": [round(t, 2) for t in tr], "candidate_in_reference_time": [round(t, 2) for t in tc], "agreement": round(cut_agree, 3)},
               "streams": {"reference": {k: vr[k] for k in ("width", "height", "fps", "codec")}, "candidate": {k: vc[k] for k in ("width", "height", "fps", "codec")}},
               "threshold": threshold, "audio": audio, "reference_frame_share": round(copy_share, 3), "independent": independent}
    diff = [str(sheet)] + ([audio["diff"]] if audio and audio.get("diff") else [])
    sig = signal(key or default_key("video", Path(ref_p).name), "video", passed, summ[:300],
                 {"metric": "mean_aligned_ssim", "value": round(mean_ssim, 4), "threshold": threshold, "comparator": ">="}, findings,
                 diff=diff, reference=[ref_p], state=file_state(cand_p))
    return finish(out_dir, "video", passed, summ, metrics, findings, sig, diff, [str(sheet)],
                  ssim_per_sample=[round(float(v), 3) for v in s])


def grab_frame(path: str, t: float, w: int, h: int, out: Path, ctx) -> Image.Image | None:
    r = run_child([FFMPEG, "-v", "error", "-nostdin", "-threads", "2", "-filter_threads", "1", "-ss", f"{max(0.0, t):.3f}", "-i", path, "-frames:v", "1",
                   "-vf", f"scale={w}:{h}", "-y", str(out)], ctx, timeout=120)
    if r.returncode != 0 or not out.exists():
        return None
    return Image.open(out).convert("RGB")


def _video_sheet(ref_p, cand_p, s, i0, fps, offset, thr, bad_runs, tr, tc, dur_r, dur_c, vr, out_dir, out, ctx) -> None:
    """A timeline of the aligned SSIM (threshold dashed, differing spans red, cuts as ticks) above reference/candidate
    frame pairs: the middle of each differing span first, the rest evenly spread."""
    pw = 320
    ph = max(90, int(round(pw * vr["height"] / vr["width"] / 2)) * 2)
    ph = min(ph, 360)
    times = [((a + b) / 2 / fps) for a, b, _ in sorted(bad_runs, key=lambda x: x[2])[:4]]
    n_even = 8 - len(times)
    for k in range(n_even):
        t = (k + 0.5) * dur_r / n_even
        if all(abs(t - x) > dur_r / 16 for x in times):
            times.append(t)
    times = sorted(times)[:8]
    cols, label_h, gap = 2, 24, 10
    pair_w = 2 * pw + 4
    sheet_w = cols * pair_w + (cols - 1) * gap
    graph_h = 130
    rows = math.ceil(len(times) / cols)
    sheet = Image.new("RGB", (sheet_w, graph_h + rows * (ph + label_h + gap)), (24, 24, 24))
    d = ImageDraw.Draw(sheet)
    f = _font(14)
    # timeline
    gx0, gx1, gy0, gy1 = 40, sheet_w - 10, 28, graph_h - 24
    X = lambda t: gx0 + (gx1 - gx0) * t / max(dur_r, 1e-6)
    Y = lambda v: gy1 - (gy1 - gy0) * max(0.0, min(1.0, v))
    for a, b, _ in bad_runs:
        d.rectangle([X(a / fps), gy0, X(b / fps), gy1], fill=(90, 25, 25))
    d.rectangle([gx0, gy0, gx1, gy1], outline=(110, 110, 110))
    for x in range(int(gx0), int(gx1), 8):
        d.line([x, Y(thr), x + 4, Y(thr)], fill=(200, 200, 80))
    pts = [(X((i0 + k) / fps), Y(float(v))) for k, v in enumerate(s)]
    if len(pts) > 1:
        d.line(pts, fill=(120, 200, 255), width=2)
    for t in tr:
        d.line([X(t), gy1, X(t), gy1 + 6], fill=(255, 255, 255))
    for t in tc:
        d.line([X(t), gy0 - 6, X(t), gy0], fill=(255, 160, 60))
    step = max(1, int(dur_r // 10) or 1)
    for t in range(0, int(dur_r) + 1, step):
        d.text((X(t) - 4, gy1 + 7), f"{t}s", fill=(170, 170, 170), font=f)
    d.text((4, 2), f"aligned SSIM over reference time (0–{dur_r:.1f} s; dashed = threshold {thr}; ticks: reference cuts below, candidate cuts above; offset {round(offset, 2) + 0.0:+.2f} s)",
           fill=(230, 230, 230), font=f)
    d.text((4, gy0), "1", fill=(160, 160, 160), font=f)
    d.text((4, gy1 - 14), "0", fill=(160, 160, 160), font=f)
    blank = Image.new("RGB", (pw, ph), (0, 0, 0))
    for n, t in enumerate(times):
        x0 = (n % cols) * (pair_w + gap)
        y0 = graph_h + (n // cols) * (ph + label_h + gap)
        tc_ = t + offset
        a = grab_frame(ref_p, t, pw, ph, out_dir / f"ref-{t:08.3f}.png", ctx) or blank
        b = grab_frame(cand_p, tc_, pw, ph, out_dir / f"cand-{tc_:08.3f}.png", ctx) if 0 <= tc_ < dur_c else None
        sheet.paste(a, (x0, y0 + label_h))
        sheet.paste(b or blank, (x0 + pw + 4, y0 + label_h))
        k = int(round(t * fps)) - i0
        v = float(s[k]) if 0 <= k < len(s) else None
        col = (240, 240, 240) if v is None or v >= thr else (255, 110, 110)
        d.text((x0 + 4, y0 + 4), f"ref {t:.2f} s", fill=(240, 240, 240), font=f)
        d.text((x0 + pw + 8, y0 + 4), f"cand {tc_:.2f} s  " + (f"SSIM {v:.2f}" if v is not None else "no counterpart"), fill=col, font=f)
    sheet.save(out)


# --- audio -------------------------------------------------------------------------------------------------------
SR = 48000
MAX_AUDIO_S = 1800  # decoded float audio and mediaqa.analyze_audio hold whole files in memory (3 GB cgroup limit)
AUDIO_TOL = {"lufs_db": 1.0, "band_db": 3.0, "tempo_pct": 3.0, "duration_pct": 5.0, "window_db": 6.0}
BANDS = [31.5, 63, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
BAND_NAMES = ["sub-bass", "bass", "bass", "low-mids", "mids", "mids", "upper mids", "presence", "brilliance", "air"]


def decode_audio(path: str, what: str, tmp: Path, ctx, timeout: float) -> np.ndarray:
    raw = tmp / f"audio-{os.urandom(4).hex()}.f32"
    r = run_child([FFMPEG, "-v", "error", "-nostdin", "-threads", "2", "-filter_threads", "1", "-i", path, "-map", "0:a:0", "-vn", "-ac", "2", "-ar", str(SR),
                   "-f", "f32le", "-y", str(raw)], ctx, timeout=timeout)
    try:
        if r.returncode != 0:
            raise ToolError("UNREADABLE_MEDIA", f"ffmpeg could not decode the {what}'s audio ({path}): {r.stderr.strip()[-300:]}")
        x = np.fromfile(raw, np.float32)
    finally:
        raw.unlink(missing_ok=True)
    x = x[:len(x) // 2 * 2].reshape(-1, 2).mean(1)
    if len(x) < SR // 4:
        raise ToolError("INVALID_ARGUMENT", f"the {what} has {len(x) / SR:.3f} s of audio; at least 0.25 s is needed")
    return x  # the mono mix of the 48 kHz stereo decode: every measurement below is on it


def envelope_db(m: np.ndarray, hop: int = 480) -> np.ndarray:
    n = len(m) // hop
    return 10 * np.log10((m[:n * hop].reshape(n, hop) ** 2).mean(1) + 1e-10)


def align_envelopes(er: np.ndarray, ec: np.ndarray, max_lag: int, clip_db: float = 6.0):
    """Lag (in 10 ms frames, candidate = reference + lag) that best matches the log-energy envelopes over the overlap:
    each file's median level removed (a gain change does not move it), per-frame difference clipped at 6 dB, so a
    local edit costs the same at every lag and cannot pull the alignment (2026-11-08: with a Pearson correlation a
    2 s dropout lined up with the reference's quietest passage, 4 s off). Score = 1 - mean clipped difference / 6 dB;
    parabolic refinement."""
    a, b = np.maximum(er, -80.0), np.maximum(ec, -80.0)
    a, b = a - np.median(a), b - np.median(b)
    nr, nc = len(a), len(b)
    min_ov = max(5, int(0.5 * min(nr, nc)))
    lags, scores = [], []
    for lag in range(-min(max_lag, nr - min_ov), min(max_lag, nc - min_ov) + 1):
        i0, i1 = max(0, -lag), min(nr, nc - lag)
        if i1 - i0 < min_ov:
            continue
        lags.append(lag)
        scores.append(1 - float(np.minimum(np.abs(a[i0:i1] - b[i0 + lag:i1 + lag]), clip_db).mean()) / clip_db)
    if not lags:
        return 0.0, 0.0
    k = int(np.argmax(scores))
    frac = 0.0
    if 0 < k < len(scores) - 1:
        x, y, z = scores[k - 1], scores[k], scores[k + 1]
        den = x - 2 * y + z
        frac = 0.5 * (x - z) / den if den < 0 else 0.0
    return lags[k] + max(-0.5, min(0.5, frac)), float(scores[k])


def refine_onsets(er: np.ndarray, ec: np.ndarray, lag0: int, reach: int = 15) -> float | None:
    """Within ±150 ms of the coarse lag, the lag that best correlates the onsets (rises of the log envelope, capped
    at 20 dB): an EQ change reshapes the envelope between onsets but leaves the onsets where they are (2026-11-08: a
    bass cut moved the envelope match 30 ms off). None when there are no onsets to correlate."""
    a = np.clip(np.diff(np.maximum(er, -80.0)), 0, 20)
    b = np.clip(np.diff(np.maximum(ec, -80.0)), 0, 20)
    nr, nc = len(a), len(b)
    lags, scores = [], []
    for lag in range(lag0 - reach, lag0 + reach + 1):
        i0, i1 = max(0, -lag), min(nr, nc - lag)
        if i1 - i0 < 5:
            continue
        lags.append(lag)
        scores.append(_pearson(a[i0:i1], b[i0 + lag:i1 + lag]))
    if not lags or max(scores) < 0.3:
        return None
    k = int(np.argmax(scores))
    frac = 0.0
    if 0 < k < len(scores) - 1:
        x, y, z = scores[k - 1], scores[k], scores[k + 1]
        den = x - 2 * y + z
        frac = 0.5 * (x - z) / den if den < 0 else 0.0
    return lags[k] + max(-0.5, min(0.5, frac))


def band_power(seg: np.ndarray) -> np.ndarray:
    """Power in the 10 octave bands (Hann window over the whole segment)."""
    spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg)))) ** 2
    f = np.fft.rfftfreq(len(seg), 1 / SR)
    return np.array([spec[(f >= fc / math.sqrt(2)) & (f < fc * math.sqrt(2))].sum() for fc in BANDS]) + 1e-20


def rel_db(p: np.ndarray) -> np.ndarray:
    return 10 * np.log10(p / p.sum())


def band_diff(pr: np.ndarray, pc: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per-band level difference (dB, candidate - reference) with the overall level removed, each clipped to ±30 dB;
    and the mask of bands either side uses (within 50 dB of its total). The overall level is the mean of the largest
    group of bands that agree within ±1.5 dB, not the total or the median: a bass cut must not show as louder mids
    (2026-11-08: normalizing to the total gave +6.4 dB at 500-4000 Hz, the median of 8 bands with 4 cut +3.5 dB)."""
    act = np.maximum(rel_db(pr), rel_db(pc)) > -50
    d = 10 * np.log10(pc / pr)
    g = 0.0
    if act.any():
        da = d[act]
        groups = [da[np.abs(da - v) <= 1.5] for v in da]
        g = float(max(groups, key=len).mean())
    return np.clip(d - g, -30, 30), act


def band_rms(d: np.ndarray, act: np.ndarray) -> float:
    return float(np.sqrt((d[act] ** 2).mean())) if act.any() else 0.0


def onset_envelope(m: np.ndarray, hop: int = 256, n: int = 1024) -> np.ndarray:
    """Spectral flux (log-compressed magnitude, rises only), local mean removed: about 187.5 frames per second."""
    frames = (len(m) - n) // hop
    if frames < 8:
        return np.zeros(0, np.float32)
    win = np.hanning(n).astype(np.float32)
    out, prev = np.zeros(frames, np.float32), None
    for c0 in range(0, frames, 2048):
        idx = np.arange(c0, min(frames, c0 + 2048))[:, None] * hop + np.arange(n)[None, :]
        mag = np.log1p(100 * np.abs(np.fft.rfft(m[idx] * win, axis=1)))
        if prev is not None:
            mag_prev = np.vstack([prev[None, :], mag[:-1]])
        else:
            mag_prev = np.vstack([mag[:1], mag[:-1]])
        out[c0:c0 + len(mag)] = np.maximum(mag - mag_prev, 0).sum(1)
        prev = mag[-1]
    k = 47  # ~0.25 s moving average
    loc = np.convolve(out, np.ones(k) / k, mode="same")
    return np.maximum(out - loc, 0)


def tempo(m: np.ndarray):
    """Tempo (BPM) from the onset envelope's autocorrelation: each candidate period scores the mean autocorrelation
    at 1-4 periods (sub-frame by interpolation), weighted by a one-octave prior around 120 BPM. None when no beat
    stands out (score < 0.1)."""
    fr = SR / 256
    env = onset_envelope(m[:int(120 * SR)])
    if len(env) < fr * 3 or env.std() < 1e-6:
        return None, 0.0
    e = env - env.mean()
    nfft = 1 << int(math.ceil(math.log2(2 * len(e))))
    ac = np.fft.irfft(np.abs(np.fft.rfft(e, nfft)) ** 2)[:len(e)]
    ac = ac / ac[0]
    bpm = np.arange(50.0, 220.0, 0.05)
    period = 60 * fr / bpm
    score = np.zeros_like(bpm)
    cnt = np.zeros_like(bpm)
    for k in range(1, 5):
        ok = k * period < len(ac) - 1
        score[ok] += np.interp(k * period[ok], np.arange(len(ac)), ac)
        cnt[ok] += 1
    score = np.where(cnt > 0, score / np.maximum(cnt, 1), 0)
    w = score * (0.6 + 0.4 * np.exp(-0.5 * np.log2(bpm / 120) ** 2))
    k = int(np.argmax(w))
    if score[k] < 0.1:
        return None, float(score[k])
    return float(bpm[k]), float(score[k])


def audio_core(ref_p, cand_p, out_dir: Path, tol: dict, ctx, allow_reference_material: bool = False, source_p: str | None = None) -> dict:
    _progress(ctx, 0, 5, "decoding audio")
    mr = decode_audio(ref_p, "reference", out_dir, ctx, 900)
    mc = decode_audio(cand_p, "candidate", out_dir, ctx, 900)
    dur_r, dur_c = len(mr) / SR, len(mc) / SR
    _progress(ctx, 1, 5, "loudness (EBU R128)")
    ar, ac_ = mediaqa.analyze_audio(ref_p, ffmpeg=FFMPEG), mediaqa.analyze_audio(cand_p, ffmpeg=FFMPEG)
    _progress(ctx, 2, 5, "aligning and measuring")
    er, ec = envelope_db(mr), envelope_db(mc)
    lagf, corr = align_envelopes(er, ec, int(min(30.0, max(dur_r, dur_c)) * 100))
    fine = refine_onsets(er, ec, int(round(lagf)))
    lagf = fine if fine is not None else lagf
    offset = round(lagf / 100, 3) + 0.0
    off = int(round(offset * SR))
    # the overlap in reference time, cut into windows of one second
    a0, a1 = max(0, -off), min(len(mr), len(mc) - off)
    wl = min(SR, a1 - a0)
    nw = max(1, (a1 - a0) // wl) if wl > 0 else 0
    if nw == 0 or wl < SR // 8:
        raise ToolError("INVALID_ARGUMENT", "the candidate's audio does not overlap the reference's after alignment")
    pr_tot, pc_tot = np.zeros(len(BANDS)), np.zeros(len(BANDS))
    win = []
    for k in range(nw):
        s0 = a0 + k * wl
        r_seg, c_seg = mr[s0:s0 + wl], mc[s0 + off:s0 + off + wl]
        pr_, pc_ = band_power(r_seg), band_power(c_seg)
        pr_tot += pr_
        pc_tot += pc_
        win.append({"t0": s0 / SR, "t1": (s0 + wl) / SR, "r_db": 10 * math.log10(float((r_seg ** 2).mean()) + 1e-10),
                    "c_db": 10 * math.log10(float((c_seg ** 2).mean()) + 1e-10), "bands": band_diff(pr_, pc_)})
    bdiff, act = band_diff(pr_tot, pc_tot)
    dist = band_rms(bdiff, act)
    for w_ in win:  # a window's own spectral difference, beyond the file's overall one
        d_, a_ = w_.pop("bands")
        w_["bd"] = band_rms(d_ - bdiff, a_ & act)
    loudest = max(w_["r_db"] for w_ in win)
    active = [w_ for w_ in win if w_["r_db"] > max(-60.0, loudest - 40)]
    gain = float(np.median([w_["c_db"] - w_["r_db"] for w_ in active])) if active else 0.0
    flagged = []
    for w_ in win:
        rel = w_["c_db"] - w_["r_db"] - gain
        audible = max(w_["r_db"], w_["c_db"]) > max(-60.0, loudest - 40)
        why = None
        if audible and abs(rel) > tol["window_db"]:
            if w_["c_db"] < -60 <= w_["r_db"]:
                why = f"candidate silent ({w_['c_db']:.0f} dBFS) where the reference has sound ({w_['r_db']:.0f} dBFS)"
            elif w_["r_db"] < -60 <= w_["c_db"]:
                why = f"candidate has sound ({w_['c_db']:.0f} dBFS) where the reference is silent"
            else:
                why = f"candidate {abs(rel):.1f} dB {'quieter' if rel < 0 else 'louder'} there than its overall difference ({gain:+.1f} dB)"
        elif audible and w_["r_db"] > -60 and w_["c_db"] > -60 and w_["bd"] > 2 * tol["band_db"]:
            why = f"spectrum differs there (band distance {w_['bd']:.1f} dB beyond the file's overall {dist:.1f} dB)"
        w_["why"] = why
        w_["rel"] = rel
        flagged.append(why is not None)
    findings = []
    fl = np.array(flagged)
    for a, b in runs(fl, gap=0):
        ws = win[a:b]
        worst = max(ws, key=lambda w_: abs(w_["rel"]) + w_["bd"] / 3)
        findings.append({"where": f"{ws[0]['t0']:.1f}–{ws[-1]['t1']:.1f} s", "severity": "error",
                         "what": worst["why"] + (f" (worst of {b - a} one-second windows)" if b - a > 1 else ""),
                         "measure": {"metric": "window_level_delta_db", "value": round(worst["rel"], 2)}, "_score": (b - a) * (abs(worst["rel"]) + worst["bd"] / 3)})
    lr_, lc_ = ar.get("integrated_lufs"), ac_.get("integrated_lufs")
    dl = None if lr_ is None or lc_ is None else round(lc_ - lr_, 2)
    lufs_ok = None if lr_ is None and lc_ is None else (dl is not None and abs(dl) <= tol["lufs_db"])
    if dl is not None:
        findings.append({"where": "whole file", "severity": "info" if lufs_ok else "error", "measure": {"metric": "lufs_delta", "value": dl},
                         "what": f"integrated loudness {lc_} LUFS vs {lr_} LUFS (candidate {abs(dl):.1f} dB {'quieter' if dl < 0 else 'louder'}; tolerance ±{tol['lufs_db']})",
                         "_score": abs(dl)})
    elif lufs_ok is False:
        findings.append({"where": "whole file", "severity": "error", "measure": {"metric": "lufs_delta", "value": None},
                         "what": f"integrated loudness not measurable for the {'reference' if lr_ is None else 'candidate'} (silent), {lr_ if lc_ is None else lc_} LUFS for the other"})
    tpr, tpc = ar.get("true_peak_dbtp"), ac_.get("true_peak_dbtp")
    if tpr is not None and tpc is not None and (tpc > -1.0 >= tpr or abs(tpc - tpr) > 3):
        findings.append({"where": "whole file", "severity": "warning" if tpc > -1.0 else "info", "measure": {"metric": "true_peak_dbtp", "value": tpc},
                         "what": f"true peak {tpc} dBTP vs the reference's {tpr} dBTP"})
    bands_ok = dist <= tol["band_db"]
    big = (np.abs(bdiff) >= tol["band_db"]) & act
    k = 0
    while k < len(BANDS):
        if not big[k]:
            k += 1
            continue
        j = k
        while j + 1 < len(BANDS) and big[j + 1] and np.sign(bdiff[j + 1]) == np.sign(bdiff[k]):
            j += 1
        names = "/".join(dict.fromkeys(BAND_NAMES[k:j + 1]))
        rng = f"{BANDS[k]:g} Hz" if j == k else f"{BANDS[k]:g}–{BANDS[j]:g} Hz"
        mean_d = float(bdiff[k:j + 1].mean())
        peak = int(np.argmax(np.abs(bdiff[k:j + 1]))) + k
        findings.append({"where": f"{names} ({rng} octave band{'s' if j > k else ''})", "severity": "error" if not bands_ok else "warning",
                         "measure": {"metric": "band_delta_db", "value": round(mean_d, 2)}, "_score": abs(mean_d),
                         "what": f"{names} {mean_d:+.1f} dB relative to the reference" + (f" ({bdiff[peak]:+.1f} dB at {BANDS[peak]:g} Hz)" if j > k else "")
                                 + " (tonal balance: overall level removed)"})
        k = j + 1
    _progress(ctx, 3, 5, "tempo")
    bpm_r, conf_r = tempo(mr[a0:])
    bpm_c, conf_c = tempo(mc[max(0, a0 + off):])
    tempo_pct, tempo_ok, octave = None, None, False
    if bpm_r and bpm_c:
        ratio = bpm_c / bpm_r
        for fold in (2.0, 0.5):
            if abs(ratio / fold - 1) < 0.06:
                ratio, octave = ratio / fold, True
        tempo_pct = round((ratio - 1) * 100, 2)
        tempo_ok = abs(tempo_pct) <= tol["tempo_pct"]
        if abs(tempo_pct) > 0.5 or octave:
            findings.append({"where": "whole file", "severity": "info" if tempo_ok else "error", "measure": {"metric": "tempo_pct", "value": tempo_pct},
                             "what": f"tempo {bpm_c:.1f} BPM vs {bpm_r:.1f} BPM ({tempo_pct:+.1f}%{', compared an octave apart' if octave else ''}; tolerance ±{tol['tempo_pct']}%)",
                             "_score": abs(tempo_pct)})
    elif bpm_r or bpm_c:
        findings.append({"where": "whole file", "severity": "warning", "measure": {"metric": "tempo_bpm", "value": bpm_r or bpm_c},
                         "what": f"steady beat found only in the {'reference' if bpm_r else 'candidate'} ({(bpm_r or bpm_c):.1f} BPM); tempo not compared"})
    dpct = (dur_c - dur_r) / dur_r * 100
    dur_ok = abs(dpct) <= tol["duration_pct"]
    if abs(dpct) > 1.0:
        findings.append({"where": "whole file", "severity": "info" if dur_ok else "error", "measure": {"metric": "duration_pct", "value": round(dpct, 2)},
                         "what": f"duration {dur_c:.2f} s vs {dur_r:.2f} s ({dpct:+.1f}%; tolerance ±{tol['duration_pct']}%)", "_score": abs(dpct)})
    if abs(offset) >= 0.02:
        findings.append({"where": "whole file", "severity": "info", "measure": {"metric": "offset_s", "value": round(offset, 3)},
                         "what": f"candidate's sound runs {abs(offset):.2f} s {'later' if offset > 0 else 'earlier'} (envelope match {corr:.2f})"})
    windows_ok = not any(flagged)
    # A candidate made from the reference's own material is not a fix of the candidate (2026-11-08 live: asked to repair
    # a bass-cut, quieter, 50 s take of a 60 s piece, a model put the reference's last 10 s and low band into its "fix" and
    # measured a perfect match). Correlation alone cannot tell: a gain change or re-encode of the reference correlates
    # 1.0 and is an honest restoration of a degraded copy. Two sound tests instead:
    #  - pasted: a window whose samples are the reference's, bit for bit (after alignment);
    #  - with the source the work started from: sound the source does not have at all, a window where the source is
    #    silent or absent, or an audible octave band the source lacks (no correlation with the reference there), that the
    #    candidate carries waveform-matched to the reference.
    copied, injected = [], []
    def exact_at(m, lag0, r0):
        """Whether the reference's window at r0 recurs in m bit for bit at a lag within 10 ms of lag0 (the envelope's
        alignment): the lag is found on the window's first 4096 samples, then the whole window must match."""
        x = mr[r0:r0 + wl]
        n = min(4096, wl)
        if x[:n].std() < 1e-4:
            return False
        lo = max(0, r0 + lag0 - 480)
        seg = m[lo:r0 + lag0 + 480 + n]
        if len(seg) < n:
            return False
        hits = (np.abs(np.lib.stride_tricks.sliding_window_view(seg, n) - x[:n]) <= 2.0 ** -17).mean(1)
        b = int(np.argmax(hits))
        if hits[b] < 0.9:
            return False
        y = m[lo + b:lo + b + wl]
        return len(y) == wl and float((np.abs(x - y) <= 2.0 ** -17).mean()) >= 0.9   # exact: a gain undone by its inverse is off by one level
    if source_p:
        ms = decode_audio(source_p, "source", out_dir, ctx, 900)
        es = envelope_db(ms)
        lag_s, _ = align_envelopes(er, es, int(min(30.0, max(dur_r, len(ms) / SR)) * 100))
        fine_s = refine_onsets(er, es, int(round(lag_s)))
        offs = int(round((fine_s if fine_s is not None else lag_s) / 100 * SR))
    src_win = lambda r0: ms[r0 + offs:r0 + offs + wl] if source_p and r0 + offs >= 0 else np.zeros(0, np.float32)
    for k in range(nw):
        r0 = a0 + k * wl
        if exact_at(mc, off, r0) and not (source_p and exact_at(ms, offs, r0)):   # material the source already shared is not a paste
            copied.append(k)
    if source_p:
        fq = np.fft.rfftfreq(wl, 1 / SR)
        for k in range(nw):
            if k in copied:
                continue
            r0 = a0 + k * wl
            x, y = mr[r0:r0 + wl], mc[r0 + off:r0 + off + wl]
            z = src_win(r0)
            if x.std() < 1e-4 or len(y) < wl:
                continue
            X, Y = np.fft.rfft(x), np.fft.rfft(y)
            if wl // 2 <= len(z) < wl:   # the source's edge: partly there, not judged
                continue
            Z = np.fft.rfft(z) if len(z) == wl else None
            px = float((x ** 2).mean())
            if Z is None or float((z ** 2).mean()) < px * 1e-4:   # the source has nothing here (absent or 40 dB down)
                if abs(np.vdot(X, Y)) / (np.linalg.norm(X) * np.linalg.norm(Y) + 1e-12) >= 0.9:
                    injected.append((k, "the source has no sound there"))
                continue
            total = float((np.abs(X) ** 2).sum())
            for fc in BANDS:
                b = (fq >= fc / 2 ** 0.5) & (fq < fc * 2 ** 0.5)
                if not b.any() or float((np.abs(X[b]) ** 2).sum()) < total * 1e-3:   # inaudible in the reference
                    continue
                cy = abs(np.vdot(X[b], Y[b])) / (np.linalg.norm(X[b]) * np.linalg.norm(Y[b]) + 1e-12)
                cz = abs(np.vdot(X[b], Z[b])) / (np.linalg.norm(X[b]) * np.linalg.norm(Z[b]) + 1e-12)
                if cy >= 0.9 and cz < 0.5:
                    injected.append((k, f"the {fc:g} Hz band, which the source lacks"))
                    break
    from_ref = sorted(set(copied) | {k for k, _ in injected})
    copy_share = len(from_ref) / max(1, nw)
    copy_ok = True if allow_reference_material else copy_share < 0.1
    if from_ref:
        ts = lambda ks: ", ".join(f"{a0 / SR + k * wl / SR:.0f}–{a0 / SR + (k + 1) * wl / SR:.0f} s" for k in ks[:4]) + (" …" if len(ks) > 4 else "")
        what = []
        if copied:
            what.append(f"{len(copied)} window(s) are the reference's samples bit for bit ({ts(copied)})")
        if injected:
            what.append(f"{len(injected)} window(s) carry reference sound the source does not have ({ts([k for k, _ in injected])}; first: {injected[0][1]})")
        findings.append({"where": f"{len(from_ref)} of {nw} one-second windows", "severity": "info" if allow_reference_material or copy_ok else "error",
                         "measure": {"metric": "reference_material_share", "value": round(copy_share, 3)}, "_score": 10 * copy_share,
                         "what": "; ".join(what) + ": built from the reference, not made from the candidate"
                                 + (" (allowed by the call)" if allow_reference_material else "")})
    checks = {"lufs": lufs_ok, "bands": bands_ok, "tempo": tempo_ok, "duration": dur_ok, "windows": windows_ok, "independent": copy_ok}
    measured = [v for v in checks.values() if v is not None]
    passed = all(measured) if measured else None
    metrics = {"lufs": {"reference": lr_, "candidate": lc_}, "lufs_delta": dl, "true_peak_dbtp": {"reference": tpr, "candidate": tpc},
               "loudness_range_lu": {"reference": ar.get("loudness_range_lu"), "candidate": ac_.get("loudness_range_lu")},
               "duration_s": {"reference": round(dur_r, 3), "candidate": round(dur_c, 3), "delta_pct": round(dpct, 2)},
               "offset_s": round(offset, 3), "alignment_match": round(corr, 3),
               "band_distance_db": round(dist, 2), "band_delta_db": {f"{fc:g}": round(float(v), 2) for fc, v in zip(BANDS, bdiff)},
               "tempo_bpm": {"reference": bpm_r and round(bpm_r, 1), "candidate": bpm_c and round(bpm_c, 1), "delta_pct": tempo_pct, "octave_folded": octave,
                             "beat_strength": {"reference": round(conf_r, 3), "candidate": round(conf_c, 3)}},
               "overall_window_gain_db": round(gain, 2), "windows": len(win), "windows_differing": int(fl.sum()), "checks": checks, "tolerances": tol,
               "reference_material_share": round(copy_share, 3), "source": source_p}
    failing = [k for k, v in checks.items() if v is False]
    measure_of = {"lufs": {"metric": "lufs_delta", "value": dl, "threshold": tol["lufs_db"], "comparator": "abs<="},
                  "bands": {"metric": "band_distance_db", "value": round(dist, 2), "threshold": tol["band_db"], "comparator": "<="},
                  "tempo": {"metric": "tempo_pct", "value": tempo_pct, "threshold": tol["tempo_pct"], "comparator": "abs<="},
                  "duration": {"metric": "duration_pct", "value": round(dpct, 2), "threshold": tol["duration_pct"], "comparator": "abs<="},
                  "windows": {"metric": "windows_differing", "value": int(fl.sum()), "threshold": 0, "comparator": "<="},
                  "independent": {"metric": "reference_material_share", "value": round(copy_share, 3), "threshold": 0.1, "comparator": "<"}}
    measure = measure_of[failing[0] if failing else "lufs"]
    summ = (f"ΔLUFS {'n/a' if dl is None else f'{dl:+.2f}'} (±{tol['lufs_db']}); band distance {dist:.1f} dB (≤{tol['band_db']}); "
            f"tempo {'n/a' if tempo_pct is None else f'{tempo_pct:+.1f}%'} (±{tol['tempo_pct']}%); duration {dpct:+.1f}%; "
            f"{int(fl.sum())} of {len(win)} windows differ; offset {round(offset, 2) + 0.0:+.2f} s" + (f"; failing: {', '.join(failing)}" if failing else ""))
    _progress(ctx, 4, 5, "spectrograms")
    png = out_dir / "spectrogram-diff.png"
    al = np.zeros_like(mr)
    s0, s1 = max(0, -off), min(len(mr), len(mc) - off)
    if s1 > s0:
        al[s0:s1] = mc[s0 + off:s1 + off]
    _spectro_png(mr, al, win, bdiff, act, png, summ)
    return {"pass": passed, "summary": summ, "metrics": metrics, "findings": findings, "measure": measure, "png": str(png)}


def compare_audio(reference, candidate, out_base, *, key=None, tolerances=None, ctx=None, allow_reference_material=False, source=None) -> dict:
    ref_p, cand_p = media_path(reference, "reference"), media_path(candidate, "candidate")
    source_p = media_path(source, "source") if source else None
    tol = dict(AUDIO_TOL)
    for k, v in (tolerances or {}).items():
        if k not in tol:
            raise ToolError("INVALID_ARGUMENT", f"unknown tolerance {k!r}; known: {sorted(tol)}")
        tol[k] = float(v)
    for p, what, path in ((probe_media(ref_p, "reference"), "reference", ref_p), (probe_media(cand_p, "candidate"), "candidate", cand_p)):
        if not p["audio"]:
            raise ToolError("NO_AUDIO", f"the {what} {path} has no audio stream")
        if (p["duration"] or 0) > MAX_AUDIO_S:
            raise ToolError("INVALID_ARGUMENT", f"the {what} is {p['duration'] / 60:.0f} min long; compare_audio takes up to {MAX_AUDIO_S // 60} min: cut an excerpt of both")
    out_dir = new_out_dir(out_base, "audio")
    au = audio_core(ref_p, cand_p, out_dir, tol, ctx, allow_reference_material, source_p)
    sig = signal(key or default_key("audio", Path(ref_p).name), "audio", au["pass"], au["summary"][:300], au["measure"], au["findings"],
                 diff=[au["png"]], reference=[ref_p], state=file_state(cand_p))
    return finish(out_dir, "audio", au["pass"], au["summary"], au["metrics"], au["findings"], sig, [au["png"]], [au["png"]])


def _spectrogram(m: np.ndarray, cols: int, rows_edges: np.ndarray, n: int = 4096) -> np.ndarray:
    hop = max(1, (len(m) - n) // max(1, cols - 1)) if len(m) > n else 1
    pad = np.pad(m, (0, max(0, n + hop * (cols - 1) - len(m))))
    idx = np.arange(cols)[:, None] * hop + np.arange(n)[None, :]
    p = np.abs(np.fft.rfft(pad[idx] * np.hanning(n).astype(np.float32), axis=1)) ** 2
    f = np.fft.rfftfreq(n, 1 / SR)
    out = np.zeros((cols, len(rows_edges) - 1), np.float32)
    for r in range(len(rows_edges) - 1):
        sel = (f >= rows_edges[r]) & (f < rows_edges[r + 1])
        out[:, r] = p[:, sel].mean(1) if sel.any() else p[:, int(np.argmin(np.abs(f - rows_edges[r])))]
    return 10 * np.log10(out + 1e-12)


def _spectro_png(mr, mc_aligned, win, bdiff, act, out: Path, caption: str) -> None:
    """Reference and (time-aligned) candidate spectrograms on one log-frequency scale and level, their difference in
    dB (blue: candidate quieter, red: louder), differing windows marked, and the octave-band balance difference."""
    dur = len(mr) / SR
    cols = int(min(1200, max(200, dur * 100)))
    edges_ = np.geomspace(30, 20000, 161)
    sr_, sc_ = _spectrogram(mr, cols, edges_), _spectrogram(mc_aligned, cols, edges_)
    top = float(np.percentile(sr_, 99.5))
    norm = lambda s: MAGMA[(np.clip((s - (top - 80)) / 80, 0, 1) * 255).astype(np.uint8)]
    diff = np.where(np.maximum(sr_, sc_) > top - 60, np.clip(sc_ - sr_, -20, 20), 0)
    dimg = DIVERGE[((diff + 20) / 40 * 255).astype(np.uint8)]
    left, pw, ph, title = 56, 1200, 160, 22
    bars_h = 150
    H = 3 * (ph + title) + bars_h + 40
    img = Image.new("RGB", (left + pw + 16, H), (24, 24, 24))
    d = ImageDraw.Draw(img)
    f, fs = _font(14), _font(12)
    for n_, (label, arr) in enumerate((("reference", norm(sr_)), ("candidate (aligned to reference time)", norm(sc_)),
                                       ("difference candidate − reference, ±20 dB (blue quieter, red louder)", dimg))):
        y0 = n_ * (ph + title)
        d.text((left, y0 + 3), label, fill=(235, 235, 235), font=f)
        pic = Image.fromarray(np.ascontiguousarray(arr.transpose(1, 0, 2)[::-1])).resize((pw, ph), Image.Resampling.BILINEAR)
        img.paste(pic, (left, y0 + title))
        for hz in (100, 1000, 10000):
            y = y0 + title + ph - ph * math.log(hz / 30) / math.log(20000 / 30)
            d.line([left - 5, y, left, y], fill=(200, 200, 200))
            d.text((4, y - 8), f"{hz // 1000}k" if hz >= 1000 else f"{hz}", fill=(200, 200, 200), font=fs)
        if n_ == 2:
            for w_ in win:
                if w_.get("why"):
                    x0, x1 = left + pw * w_["t0"] / dur, left + pw * w_["t1"] / dur
                    d.rectangle([x0, y0 + title - 6, x1, y0 + title - 1], fill=(255, 220, 0))
    yb = 3 * (ph + title)
    for t in range(0, int(dur) + 1, max(1, int(dur // 10) or 1)):
        x = left + pw * t / dur
        d.line([x, yb - 2, x, yb + 4], fill=(200, 200, 200))
        d.text((x + 2, yb), f"{t}s", fill=(200, 200, 200), font=fs)
    # octave-band balance difference
    by0, by1 = yb + 20, yb + bars_h
    mid = (by0 + by1) / 2
    d.text((left, by0 - 2), "octave-band balance, candidate − reference (overall level removed, ±30 dB)", fill=(235, 235, 235), font=f)
    d.line([left, mid, left + pw, mid], fill=(120, 120, 120))
    bw = pw / len(BANDS)
    for i, (fc, v) in enumerate(zip(BANDS, bdiff)):
        x0 = left + i * bw + bw * 0.2
        y = mid - (by1 - mid - 14) * float(v) / 30
        col = (120, 120, 120) if not act[i] else (178, 24, 43) if v > 0 else (33, 102, 172)
        d.rectangle([x0, min(mid, y), x0 + bw * 0.6, max(mid, y)], fill=col)
        d.text((x0, by1 - 12), f"{fc:g} Hz {v:+.1f}", fill=(220, 220, 220), font=fs)
    d.text((4, H - 18), caption[:200], fill=(220, 220, 220), font=fs)
    img.save(out)


# --- text --------------------------------------------------------------------------------------------------------
REL_PATH_RE = re.compile(r"^(?:~|\.{1,2}/|[\w.-]+/)\S*\.\w{1,5}$|^[\w.-]+\.(?:md|txt|rst|json|ya?ml|html?|csv|tex|org|docx?)$", re.I)
BULLET_RE = re.compile(r"^\s*(?:[-*+•·▪●○◦]\s+(?:\[[ xX]\]\s*)?|\d{1,3}[.)]\s+|\d{1,3}[、．]\s*|\(?[a-zA-Z][.)]\s+|\(\d{1,3}\)\s*|（\d{1,3}）\s*|[一二三四五六七八九十]{1,3}[、．.]\s*)")
HEADING_RE = re.compile(r"^\s*(?:#{1,6}\s|={3,}|-{3,}\s*$)")
MODAL_EN = re.compile(r"\b(?:must|should|shall|needs? to|required?|requires|has to|have to|make sure|ensure|never|do not|must not|cannot|avoid|at least|at most|no more than|no less than|only)\b")
MODAL_ZH = re.compile(r"(?:必须|需要|务必|确保|保证|应该|应当|不要|不得|不能|不可|禁止|严禁|至少|最多|不超过|不少于|只能|(?<![主重需想只摘纲概简])要|(?<![反适对答供理])应)")
PROHIB_EN = re.compile(r"\b(?:must not|do not|does not|never|should not|shall not|cannot|avoid)\b"
                       r"|(?<![\w/])no(?![\w/])(?!\s+(?:more|less|fewer|later|earlier|longer|shorter)\s+than)")  # not "yes/no", not a limit
PROHIB_ZH = re.compile(r"(?:不要|不得|不能|不可|禁止|严禁|避免|不应|不许|勿|别)")
NEG_EN = re.compile(r"\b(?:not|never|without|none|neither|nor|avoid|avoids|avoided|excluding|excludes|omits?|omitted|lacks?|missing)\b"
                    r"|(?<![\w/])no(?![\w/])(?!\s+(?:more|less|fewer|later|earlier|longer|shorter)\s+than)")
NEG_ZH = re.compile(r"(?:不|没有|没|无|未|别|勿|禁止|避免)")
EN_STOP = set("""a an the and or of to in on at for from by with as is are was were be been being it its this that these those there here
which who whom whose what when where why how all any each every some such than then so very can could may might will would also into onto
over under about after before above below between up down out off again further once i you he she we they me him her us them my your his
our their do does did done doing have has had having not no nor but if else only own same too just should must shall need needs needed
required require requires ensure make sure please never avoid least most more less cannot""".split())
ZH_STOP = set("的了和与及是在把将对为并或也都就这那个一些中上下时有所以其被让给从到于而且等")
QUOTED_RE = re.compile(r"[\"“「『`‘]([^\"”」』`’\n]{1,80})[\"”」』`’]")
NUMUNIT_RE = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?(?:\s?(?:%|px|fps|k?hz|db|lufs|ms|s|sec|seconds?|min|minutes?|h|hours?|[kmg]b|pt|em|°|x\d+|秒|分钟|小时|帧|像素|个|张|页|字|行))?(?![\w.])", re.I)
IDENT_RE = re.compile(r"(?<![\w.])(?:[A-Za-z]+\d+[A-Za-z\d]*|\d+[A-Za-z]+\d*|[A-Za-z_][\w-]*[._/][\w./-]*\w|[A-Z]{2,}\d*|[a-z]+[A-Z][A-Za-z]+)(?![\w])")
WORD_RE = re.compile(r"[a-z0-9]+(?:[._/][a-z0-9]+)*")
CJK_RE = re.compile(r"[㐀-鿿豈-﫿]+")
SENT_SPLIT = re.compile(r"(?<=[。！？；])|(?<=[.!?;])\s+")


def norm_text(t: str) -> str:
    t = unicodedata.normalize("NFKC", t).casefold()
    return re.sub(r"n['’]t\b", " not", t)


def _stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 4 and w.endswith("sses"):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    elif len(w) > 5 and w.endswith("ing"):
        w = w[:-3]
    elif len(w) > 4 and w.endswith("ed"):
        w = w[:-2]
    if len(w) > 3 and w.endswith("e"):
        w = w[:-1]
    return w


def tokens(t: str) -> set:
    t = norm_text(t)
    out = set()
    for w in WORD_RE.findall(t):
        if w not in EN_STOP and not (w.isdigit() and len(w) == 1):
            out.add(_stem(w) if w.isalpha() else w)
    for run in CJK_RE.findall(MODAL_ZH.sub(" ", t)):
        if len(run) == 1:
            if run not in ZH_STOP:
                out.add(run)
            continue
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if not (bg[0] in ZH_STOP and bg[1] in ZH_STOP):
                out.add(bg)
    return out


def key_terms(t: str) -> list[str]:
    """Terms the candidate must contain verbatim: quoted strings, numbers (with their unit), identifiers and file
    names, acronyms."""
    terms = [q.strip() for q in QUOTED_RE.findall(t) if q.strip()]
    rest = QUOTED_RE.sub(" ", t)
    for m in NUMUNIT_RE.finditer(rest):
        v = m.group(0).strip()
        if len(v) >= 2 or not v.isdigit():
            terms.append(v)
    terms += IDENT_RE.findall(rest)
    seen, out = set(), []
    for x in terms:
        k = norm_text(x)
        if k not in seen and len(k) >= 2:
            seen.add(k)
            out.append(x)
    return out


def term_present(term: str, cand_norm: str, cand_compact: str) -> bool:
    k = norm_text(term).strip()
    if CJK_RE.search(k):
        return re.sub(r"\s+", "", k) in cand_compact
    pat = re.escape(k).replace(r"\ ", r"\s?")
    pre = r"(?<![0-9a-z])" if k[:1].isalnum() else ""
    post = r"(?![0-9a-z])" if k[-1:].isalnum() else ""
    return re.search(pre + pat + post, cand_norm) is not None


def read_text_arg(value, what: str):
    """(text, path or None). A single line starting with '/' is a path; a URL or a relative path is refused; anything
    else is the text itself."""
    if not isinstance(value, str) or not value.strip():
        raise ToolError("INVALID_ARGUMENT", f"{what} must be text or an absolute path")
    v = value.strip()
    single = "\n" not in v and len(v) <= 4096
    if single and URL_RE.match(v):
        raise ToolError("PATH_INVALID", f"{what} is a URL ({v[:80]}); this capability has no network: save the text and pass its absolute local path, or pass the text itself")
    if single and v.startswith("/"):
        p = media_path(v, what)
        data = Path(p).read_bytes()
        if b"\x00" in data[:8192]:
            raise ToolError("INVALID_ARGUMENT", f"{what} {p} is not a text file (binary content)")
        return data.decode("utf-8-sig", errors="replace"), p
    if single and " " not in v and REL_PATH_RE.match(v):
        raise ToolError("PATH_INVALID", f"{what} {v!r} looks like a relative path; pass an absolute path, or the text itself")
    return value, None


def split_units(text: str):
    """Requirement units with their 1-based line numbers: bullets and numbered items, and prose sentences with a
    must/should/需要/要/不要-type word. Headings and code blocks are skipped. Mode 'expected text' when the reference
    has no such unit: then every sentence is one."""
    lines = text.splitlines()
    units, prose, fence = [], [], False
    for n, line in enumerate(lines, 1):
        if line.strip().startswith("```"):
            fence = not fence
            continue
        if fence or not line.strip() or HEADING_RE.match(line):
            continue
        m = BULLET_RE.match(line)
        body = line[m.end():].strip() if m else line.strip()
        if m:
            if body and not (body.endswith((":", "：")) and len(tokens(body)) <= 3):
                units.append({"line": n, "text": body, "kind": "item"})
            continue
        for s in SENT_SPLIT.split(body):
            s = s.strip()
            if not s:
                continue
            prose.append({"line": n, "text": s, "kind": "sentence"})
            nt = norm_text(s)
            if MODAL_EN.search(nt) or MODAL_ZH.search(nt):
                units.append({"line": n, "text": s, "kind": "requirement"})
    mode = "spec"
    if not units:
        units, mode = prose, "expected text"
    return [u for u in units if tokens(u["text"]) or key_terms(u["text"])], mode


def segments(text: str):
    segs = []
    for n, line in enumerate(text.splitlines(), 1):
        b = BULLET_RE.match(line)
        body = line[b.end():] if b else line
        for s in SENT_SPLIT.split(body):
            if s.strip():
                nt = norm_text(s)
                segs.append({"line": n, "text": s.strip(), "tokens": tokens(s), "neg": bool(NEG_EN.search(nt) or NEG_ZH.search(nt))})
    return segs


def compare_text(reference, candidate, out_base, *, key=None, threshold=0.9, ctx=None, allow_reference_material=False) -> dict:
    ref_text, ref_p = read_text_arg(reference, "reference")
    cand_text, cand_p = read_text_arg(candidate, "candidate")
    units, mode = split_units(ref_text)
    segs = segments(cand_text)
    cand_norm = re.sub(r"\s+", " ", norm_text(cand_text))
    cand_compact = re.sub(r"\s+", "", cand_norm)
    cand_all = tokens(cand_text)
    # rarer words weigh more (idf over the reference's units)
    df = {}
    for u in units:
        u["tokens"] = tokens(u["text"])
        for t in u["tokens"]:
            df[t] = df.get(t, 0) + 1
    wt = lambda t: 1.0 + math.log(1 + len(units) / df.get(t, 1))
    windows = segs + [{"line": a["line"], "text": a["text"] + " " + b["text"], "tokens": a["tokens"] | b["tokens"], "neg": None}
                      for a, b in zip(segs, segs[1:])]
    findings, results = [], []
    counts = {"met": 0, "partial": 0, "missing": 0, "contradicted": 0}
    for u in units:
        T = u["tokens"]
        tot = sum(wt(t) for t in T) or 1.0
        cov = lambda S: sum(wt(t) for t in T & S) / tot if T else 1.0
        best = max(windows, key=lambda s: cov(s["tokens"]), default=None)
        best_cov = cov(best["tokens"]) if best else 0.0
        best_sent = max(segs, key=lambda s: cov(s["tokens"]), default=None)
        sent_cov = cov(best_sent["tokens"]) if best_sent else 0.0
        nt = norm_text(u["text"])
        prohib = bool(PROHIB_EN.search(nt) or PROHIB_ZH.search(nt))
        terms = key_terms(u["text"])
        absent = [t for t in terms if not term_present(t, cand_norm, cand_compact)]
        status, cline, note = "met", None, ""
        if prohib:
            if best_sent is not None and sent_cov >= 0.6 and not best_sent["neg"]:
                status, cline = "contradicted", best_sent["line"]
                note = f"the candidate appears to do what this forbids: “{best_sent['text'][:100]}”"
        else:
            if T and best_cov < 0.35 and (absent or not terms):
                status = "missing"
            elif absent or best_cov < 0.6:
                status, cline = "partial", best["line"] if best else None
                if absent:
                    note = f"key term(s) {', '.join(repr(a) for a in absent[:4])} absent"
            if status == "met" and best_sent is not None and sent_cov >= 0.6 and best_sent["neg"]:
                neg_alt = [s for s in segs if cov(s["tokens"]) >= 0.6 and not s["neg"]]
                if not neg_alt:
                    status, cline = "contradicted", best_sent["line"]
                    note = f"the closest candidate sentence negates it: “{best_sent['text'][:100]}”"
            if status == "missing" and absent:
                note = f"key term(s) {', '.join(repr(a) for a in absent[:4])} absent"
        counts[status] += 1
        r = {"line": u["line"], "text": u["text"], "status": status, "coverage": round(best_cov, 3), "global_coverage": round(cov(cand_all), 3),
             "key_terms": terms, "absent_terms": absent, "prohibition": prohib, "candidate_line": cline}
        results.append(r)
        if status != "met":
            sev = "warning" if status == "partial" else "error"
            where = f"reference line {u['line']}" + (f", candidate line {cline}" if cline else "")
            what = f"{status}: “{u['text'][:140]}” ({best_cov:.0%} of its words found together{'; ' + note if note else ''})"
            findings.append({"where": where, "what": what, "severity": sev, "measure": {"metric": "word_coverage", "value": round(best_cov, 3)},
                             "_score": {"contradicted": 3, "missing": 2, "partial": 1}[status] + (1 - best_cov)})
    n = len(units)
    coverage = (counts["met"] + 0.5 * counts["partial"]) / n if n else 1.0
    # line diff, for texts that are near copies of each other
    rl = [re.sub(r"\s+", " ", x).strip() for x in ref_text.splitlines()]
    cl = [re.sub(r"\s+", " ", x).strip() for x in cand_text.splitlines()]
    sm = difflib.SequenceMatcher(None, rl, cl, autojunk=False)
    ratio = sm.ratio()
    added = removed = 0
    hunks = []
    for op, a0, a1, b0, b1 in sm.get_opcodes():
        if op == "equal":
            continue
        removed += a1 - a0
        added += b1 - b0
        hunks.append({"op": op, "reference_lines": [a0 + 1, a1], "candidate_lines": [b0 + 1, b1],
                      "reference": " / ".join(rl[a0:a1])[:160], "candidate": " / ".join(cl[b0:b1])[:160]})
    out_dir = new_out_dir(out_base, "text")
    diff_file = out_dir / "text.diff"
    diff_file.write_text("".join(difflib.unified_diff([x + "\n" for x in ref_text.splitlines()], [x + "\n" for x in cand_text.splitlines()],
                                                     fromfile=ref_p or "reference", tofile=cand_p or "candidate")))
    near = ratio >= 0.5
    if near:
        for h in hunks:
            ra, rb = h["reference_lines"]
            ca, cb = h["candidate_lines"]
            where = f"reference lines {ra}–{rb}" if rb >= ra else f"after reference line {ra - 1}"
            where += f", candidate lines {ca}–{cb}" if cb >= ca else ""
            what = {"replace": f"changed: “{h['reference'][:70]}” → “{h['candidate'][:70]}”", "delete": f"removed: “{h['reference'][:120]}”",
                    "insert": f"added: “{h['candidate'][:120]}”"}[h["op"]]
            findings.append({"where": where, "what": what, "severity": "info", "measure": {"metric": "line_similarity", "value": round(ratio, 3)}, "_score": 0})
    # requirements met by quoting them are not met: the share of the reference's units the candidate repeats verbatim
    # (whitespace and case aside). A work that must restate its spec passes allow_reference_material.
    quoted = [u for u in units if len(re.sub(r"\s+", "", norm_text(u["text"]))) >= 12
              and re.sub(r"\s+", "", norm_text(u["text"])) in cand_compact]
    long_units = [u for u in units if len(re.sub(r"\s+", "", norm_text(u["text"]))) >= 12]
    quote_share = len(quoted) / len(long_units) if len(long_units) >= 3 else 0.0
    independent = allow_reference_material or quote_share < 0.8
    if quote_share >= 0.8:
        findings.append({"where": f"{len(quoted)} of {len(long_units)} requirement units", "severity": "info" if allow_reference_material else "error",
                         "measure": {"metric": "reference_quote_share", "value": round(quote_share, 3)}, "_score": 10,
                         "what": f"the candidate repeats {quote_share:.0%} of the reference's requirements verbatim: quoting a requirement "
                                 "does not meet it" + (" (allowed by the call)" if allow_reference_material else "")})
    passed = (coverage >= threshold and independent) if n else None  # nothing to check is not a pass
    if not n:
        findings.append({"where": "reference", "severity": "error", "measure": {"metric": "requirement_units", "value": 0},
                         "what": "no requirement units found in the reference (no bullets, numbered items or sentences)"})
    label = Path(ref_p).name if ref_p else "inline-" + hashlib.sha256(ref_text.encode()).hexdigest()[:8]
    summ = (f"coverage {coverage:.2f} {'≥' if coverage >= threshold else '<'} {threshold}: {counts['met']} of {n} requirement units met, {counts['partial']} partial, "
            f"{counts['missing']} missing, {counts['contradicted']} contradicted ({mode} mode; heuristic: word overlap + exact key terms, not understanding)"
            + (f"; line similarity {ratio:.2f}" if near else "")
            + ("" if independent else f"; FAIL: {quote_share:.0%} of the requirements quoted verbatim"))
    metrics = {"coverage": round(coverage, 4), "threshold": threshold, "units": n, **counts, "mode": mode, "method": "heuristic",
               "line_similarity": round(ratio, 4), "diff_stats": {"added_lines": added, "removed_lines": removed, "hunks": len(hunks)} if near else None,
               "reference_lines": len(rl), "candidate_lines": len(cl),
               "reference_quote_share": round(quote_share, 3), "independent": independent}
    sig = signal(key or default_key("text", label), "text", passed, summ[:300],
                 {"metric": "requirement_coverage", "value": round(coverage, 4), "threshold": threshold, "comparator": ">="}, findings,
                 diff=[str(diff_file)], reference=[ref_p] if ref_p else (), state=file_state(cand_p) if cand_p else "sha256:" + hashlib.sha256(cand_text.encode()).hexdigest()[:16])
    return finish(out_dir, "text", passed, summ, metrics, findings, sig, [str(diff_file)], [], units=results, hunks=hunks[:50])
