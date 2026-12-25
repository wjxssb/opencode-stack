"""Look at one moment of a video as closely as it needs, from the original pixels, with where every pixel came from.

What a model is shown is a reduction: the 9B's front end gets ~0.2-0.4 MP a frame, a calling model's own images are
cut to its vision limit (Core: long side 2048, 1 MP). Text that is 14 px tall in a 4K source is 3 px there: gone. The
original still has it. So a look is decided by measurement, not by what a model says it could read:

1. the frame at time t is decoded at the SOURCE's full size (with its real PTS);
2. OCR (tesseract, CPU) reads the whole original frame: every text line with its box and height in source pixels;
3. the global view is the frame reduced to fit the caller's limit; any line whose text would be under
   READABLE_PX tall there is "small": regions around small lines (with context) are cut from the ORIGINAL pixels and
   scaled so that text reaches TARGET_PX (at most MAX_UPSCALE; an enlargement adds no detail and is labelled so);
4. a region the caller names is cut the same way;
5. every image carries its provenance: asset, source sha, PTS, frame index, source size, region in source pixels,
   scale, padding, preprocessing version, so a position read off any image maps back: source = region.xy + p / scale.

Budgets: at most MAX_IMAGES images and MAX_PIXELS shown pixels per look; regions merge before cutting.

moments() is the time side: a dense change scan of a span at up to the source frame rate on small frames. Peaks
between the times an analysis sampled are events the analysis could not see (a 0.1 s flash at 0.5 fps sampling).
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile

import numpy as np
from PIL import Image

from . import geometry

VERSION = "look-2"
READABLE_PX = 12          # text under this many pixels tall in a shown image is not reliably read (canary-measured)
TARGET_PX = 24            # an ROI is scaled so its small text is this tall
MAX_UPSCALE = 4.0         # an ROI is enlarged at most 4x, from the source's own pixels and labelled so: a 6 px letter
                          # needs ~4x to span an encoder patch (14-16 px) or for OCR; enlargement adds no detail
# letters whose ink is under this many pixels in the SOURCE cannot be read from it at any scale: enlarging adds no detail.
# Measured 2026-12-09 through this look's own crop-enlarge-OCR path, 12 random 6-character DejaVu codes per size: ink 3-4 px
# read 0/36, 5 px 2/12, 6 px 6/12, 7-9 px 2-10/12. The floor is where nothing was read (a model reads somewhat better
# than tesseract, so the line is drawn where neither can). tests/test_look.py::SourceLimit holds it.
SOURCE_MIN_PX = 5
MAX_IMAGES = 6
MAX_PIXELS = 4_000_000
CONTEXT = 0.6             # context around a text region, as a share of its size each way (at least 48 px)
TESSERACT = shutil.which("tesseract")


class LookError(Exception):
    pass


def frame(path, t, stream=0, timeout=120):
    """The frame shown at time t, decoded at the source's full size, and its real PTS (seconds)."""
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "f.png")
        p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{max(0.0, t):.3f}", "-i", path, "-map", f"0:v:{stream}",
                            "-frames:v", "1", "-vf", "showinfo", "-y", out], capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0 or not os.path.exists(out):
            raise LookError("decode failed: " + p.stderr.strip()[-300:])
        m = re.search(r"pts_time:\s*([\d.]+)", p.stderr)
        pts_rel = float(m.group(1)) if m else 0.0
        img = Image.open(out).convert("RGB")
        img.load()
    # -ss before -i seeks; showinfo's pts_time counts from the seek point
    return img, round(max(0.0, t) + pts_rel, 4)


def sharpness(img):
    """Variance of the Laplacian of the grey image: low = blurred (a measure, comparable within one source)."""
    g = np.asarray(img.convert("L"), dtype=np.float32)
    if g.shape[0] < 3 or g.shape[1] < 3:
        return 0.0
    lap = -4 * g[1:-1, 1:-1] + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:]
    return round(float(lap.var()), 1)


def text_regions(img, scales=(1.0, 0.5, 0.25)):
    """Where text lines are, in img's pixels: morphological gradient, Otsu, horizontal closing, connected components,
    at several scales (large letters only join at a smaller scale), duplicates removed. Tesseract's own layout pass
    finds 1-4 of 16 lines on a sparse 4K frame; this finds the lines and OCR then reads each one alone."""
    import cv2
    G = cv2.cvtColor(np.asarray(img.convert("RGB")), cv2.COLOR_RGB2GRAY)
    found = []
    for s in scales:
        g = G if s == 1.0 else cv2.resize(G, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
        grad = cv2.morphologyEx(g, cv2.MORPH_GRADIENT, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
        _, bw = cv2.threshold(grad, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        closed = cv2.morphologyEx(bw, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 1)))
        n, _, st, _ = cv2.connectedComponentsWithStats(closed, 8)
        for i in range(1, n):
            x, y, w, h, area = (int(v) for v in st[i])
            if h < 5 or w < h * 1.2 or area / (w * h) < 0.25:
                continue
            found.append((int(x / s), int(y / s), int(w / s), int(h / s)))

    def iou(a, b):
        x0, y0 = max(a[0], b[0]), max(a[1], b[1])
        x1, y1 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
        i = max(0, x1 - x0) * max(0, y1 - y0)
        return i / (a[2] * a[3] + b[2] * b[3] - i + 1e-9)
    W, H = img.size
    out = []
    for c in sorted(found, key=lambda c: -c[2] * c[3]):
        if c[3] < min(400, H // 3) and c[2] < W * 0.9 and all(iou(c, u) < 0.5 for u in out):
            out.append(c)
    return out[:200]


def ocr(img, lang="eng+chi_sim", timeout=120, max_lines=120):
    """Text lines in img: [{text, box [x,y,w,h], height, conf}] in img's pixels; [] without tesseract. Each detected
    line is read alone (psm 7) from img's own pixels; a line under 40 px is enlarged for tesseract only."""
    if not TESSERACT:
        return []
    import cv2
    arr = np.asarray(img.convert("RGB"))
    out = []
    for x, y, w, h in text_regions(img)[:max_lines]:
        m = max(4, h // 3)
        crop = arr[max(0, y - m): y + h + m, max(0, x - m): x + w + m]
        if crop.shape[0] < 40:
            f = 40 / crop.shape[0]
            crop = cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
        ok, buf = cv2.imencode(".png", crop[:, :, ::-1])
        p = subprocess.run([TESSERACT, "stdin", "stdout", "-l", lang, "--psm", "7", "tsv"], input=buf.tobytes(),
                           capture_output=True, timeout=timeout)
        words, confs = [], []
        for row in p.stdout.decode("utf-8", "replace").splitlines()[1:]:
            f = row.split("\t")
            if len(f) >= 12 and f[11].strip():
                try:
                    c = float(f[10])
                except ValueError:
                    continue
                if c >= 30:
                    words.append(f[11].strip())
                    confs.append(c)
        if words:
            out.append({"text": " ".join(words), "box": [x, y, w, h], "height": h, "conf": round(sum(confs) / len(confs), 1)})
    out.sort(key=lambda r: (r["box"][1], r["box"][0]))
    return out


def fit_scale(w, h, max_side=2048, max_pixels=1_048_576, cap=1.0):
    """The largest scale (at most cap) at which a w x h image fits the caller's vision limit."""
    return min(cap, max_side / max(w, h), math.sqrt(max_pixels / (w * h)))


def ink_height(arr, box, depth=0):
    """Letter height in a text box, in source pixels: the box itself may be a card or a padded line. Otsu splits the
    crop; the rarer class is ink; ink components touching the crop edge (backgrounds, frames) and specks are dropped;
    the 75th percentile of the rest is the letter (cap) height. The box height when nothing qualifies."""
    import cv2
    x, y, w, h = box
    g = cv2.cvtColor(np.ascontiguousarray(arr[y:y + h, x:x + w]), cv2.COLOR_RGB2GRAY)
    if g.size < 16:
        return h
    _, bw = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    ink = bw if (bw > 0).mean() < 0.5 else 255 - bw
    n, _, st, _ = cv2.connectedComponentsWithStats(ink, 8)
    keep = [i for i in range(1, n) if st[i][4] >= 3 and st[i][0] > 0 and st[i][1] > 0
            and st[i][0] + st[i][2] < w and st[i][1] + st[i][3] < h and st[i][3] >= 3]
    # One filled blob and nothing else: Otsu split a plate (a card, a button, a label) from what is around it, not the
    # letters from the plate; tiny letters on a card were measured as the card (16 px for 4 px letters, 2026-12-09).
    # Measure again inside the plate.
    if len(keep) == 1 and depth == 0:
        i = keep[0]
        px, py, pw, ph, area = (int(v) for v in st[i])
        if area >= 0.6 * pw * ph and pw > 6 and ph > 6:
            return ink_height(arr, (x + px + 1, y + py + 1, pw - 2, ph - 2), depth=1)
    hs = [int(st[i][3]) for i in keep]
    return int(np.percentile(hs, 75)) if hs else h


def _merge(boxes, gap):
    boxes = [list(b) for b in boxes]
    changed = True
    while changed:
        changed = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[0] - gap <= b[0] + b[2] and b[0] - gap <= a[0] + a[2] and a[1] - gap <= b[1] + b[3] and b[1] - gap <= a[1] + a[3]:
                    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
                    boxes[i] = [x0, y0, max(a[0] + a[2], b[0] + b[2]) - x0, max(a[1] + a[3], b[1] + b[3]) - y0]
                    boxes.pop(j)
                    changed = True
                    break
            if changed:
                break
    return boxes


def _context(box, W, H):
    x, y, w, h = box
    mx, my = max(48, int(w * CONTEXT)), max(48, int(h * CONTEXT * 2))
    x0, y0 = max(0, x - mx), max(0, y - my)
    return [x0, y0, min(W, x + w + mx) - x0, min(H, y + h + my) - y0]


def provenance(asset, pts, fps, size, region, scale, kind, extra=None):
    W, H = size
    return {"asset_id": asset["asset_id"], "source_sha256": asset.get("sha256"), "pts": pts,
            "frame_index": None if not fps else int(round(pts * fps)), "source_size": [W, H], "region": [int(v) for v in region],
            "scale": round(scale, 5), "padding": [0, 0, 0, 0], "kind": kind, "prep": VERSION,
            "to_source": "x_src = region[0] + x_img / scale; y_src = region[1] + y_img / scale", **(extra or {})}


def _encode(img, lossless):
    buf = io.BytesIO()
    if lossless:
        img.save(buf, "PNG", optimize=True)
        return "image/png", buf.getvalue()
    img.save(buf, "JPEG", quality=90)
    return "image/jpeg", buf.getvalue()


def on_grid(w, h, g, grid):
    """(w, h) of a w x h picture at scale g, each side floored to the encoder's grid (Vision Budget Contract: the
    model's encoder then takes the picture as it is instead of resampling it once more); (w*g, h*g) without a grid."""
    ow, oh = max(1, round(w * g)), max(1, round(h * g))
    if grid and grid > 1 and ow >= grid and oh >= grid:
        ow, oh = ow // grid * grid, oh // grid * grid
    return ow, oh


def look(asset, t, region=None, max_side=2048, max_pixels=1_048_576, max_images=MAX_IMAGES, fps=None, stream=0, read_text=True,
         total_pixels=MAX_PIXELS, grid=None, stamp=None):
    """The adaptive look: [(provenance, mime, bytes)], text lines (source pixels) and the decisions taken. grid: the
    calling model's encoder grid (Qwen: 32): every image's sides are a multiple of it, so nothing is resampled again.
    stamp: the asset's opencode.screen-geometry/1 (a screen recording's, a Live span's; clock at asset time 0): every
    image, and every tile of a sheet, then says where its pixels lie on that screen, at the frame's own time."""
    img, pts = frame(asset["path"], t, stream)
    W, H = img.size
    if stamp is not None:
        if tuple(stamp["image_size"]) != (W, H):
            stamp = geometry.scaled(stamp, (W, H))
        wall0 = (stamp.get("clock") or {}).get("captured_at")
        stamp = geometry.retimed(stamp, None if wall0 is None else round(wall0 + pts, 3))
    g = fit_scale(W, H, max_side, max_pixels)
    images, decisions = [], []
    size = on_grid(W, H, min(g, 1.0), grid)
    glob = img if size == (W, H) else img.resize(size, Image.LANCZOS)
    mime, data = _encode(glob, False)
    # The scales of what is shown, per axis: grid alignment floors each side apart (1920x1080 at grid 32 is 1344x768: 0.7
    # across, 0.71111 down), and a picture under the limits is shown 1:1 whatever g is (Codex round 26 on #101).
    sx, sy = glob.size[0] / W, glob.size[1] / H
    images.append((provenance(asset, pts, fps, (W, H), [0, 0, W, H], sx, "global",
                              {"shown_size": list(glob.size), "scale_x": round(sx, 5), "scale_y": round(sy, 5),
                               "to_source": "x_src = region[0] + x_img / scale_x; y_src = region[1] + y_img / scale_y",
                               **({"grid": grid} if grid else {}),
                               **({"geometry": geometry.scaled(stamp, glob.size)} if stamp is not None else {})}), mime, data))
    lines = ocr(img) if read_text else []
    arr = np.asarray(img)
    # letter height (not the box's: a box can be a card or a padded line), measured on the source; every detected
    # line counts, read or not: a line OCR cannot read is the first reason to look closer
    found = text_regions(img) if read_text else []
    sized = [(b, ink_height(arr, b)) for b in found]
    for L in lines:
        L["height"] = ink_height(arr, L["box"])
        L["height_in_global"] = round(L["height"] * g, 1)
        L["readable_in_global"] = L["height"] * g >= READABLE_PX
    small = [(list(b), hh) for b, hh in sized if hh * g < READABLE_PX]
    wanted = []
    if region is not None:
        x, y, w, h = region
        if all(0 <= float(v) <= 1 for v in (x, y, w, h)):       # fractions of the frame; otherwise source pixels
            x, y, w, h = x * W, y * H, w * W, h * H
        x0, y0 = max(0, int(x)), max(0, int(y))
        b = [x0, y0, min(W, int(x + w)) - x0, min(H, int(y + h)) - y0]
        inside = [hh for f, hh in sized if f[0] < b[0] + b[2] and b[0] < f[0] + f[2] and f[1] < b[1] + b[3] and b[1] < f[1] + f[3]]
        # text inside sets the scale; without text a small region is still shown at least 512 px long (enlarged, labelled)
        wanted.append(("asked", b, min(inside) if inside else max(1, round(TARGET_PX * max(b[2], b[3]) / 512))))
        decisions.append(f"region asked: {wanted[-1][1]} (source pixels)")
    if small:
        merged = _merge([_context(b, W, H) for b, _ in small], 24)
        decisions.append(f"{len(small)} text lines with letters under {READABLE_PX} px in the global view (scale {g:.3f}): "
                         f"{len(merged)} original-pixel regions cut")
        for b in merged:
            inside = [hh for f, hh in small if b[0] <= f[0] < b[0] + b[2] and b[1] <= f[1] < b[1] + b[3]]
            wanted.append(("small_text", b, min(inside) if inside else 8))
    # each ROI is cut from the source and scaled so its smallest text reaches TARGET_PX (at most MAX_UPSCALE); the
    # tiles are packed onto sheets (shelf packing, smallest text first) so many regions cost few images. A tile keeps
    # its own region/scale/offset: x_src = region[0] + (x_sheet - at[0]) / scale
    tiles = []
    for why, b, h_text in sorted(wanted, key=lambda r: (r[0] != "asked", r[2] or 99)):
        x, y, w, h = b
        if w < 2 or h < 2:
            continue
        want = max(1.0, TARGET_PX / max(1, h_text)) if h_text else 1.0
        sc = fit_scale(w, h, max_side, max_pixels, cap=min(want, MAX_UPSCALE))
        crop = img.crop((x, y, x + w, y + h))
        shown = crop if abs(sc - 1.0) < 1e-3 else crop.resize((max(1, round(w * sc)), max(1, round(h * sc))), Image.LANCZOS)
        tiles.append({"why": why, "region": [int(v) for v in b], "scale": round(sc, 5), "img": shown,
                      **({"stamp": geometry.scaled(geometry.cropped(stamp, b), shown.size)} if stamp is not None else {}),
                      **({"upscaled": round(sc, 3)} if sc > 1.0 else {}), **({"text_px": h_text} if h_text else {})})
    spent = glob.size[0] * glob.size[1]
    LABEL, GAP = 16, 6
    sheets, cur = [], None
    for k, t in enumerate(tiles, 1):
        t["n"] = k
        tw, th = t["img"].size
        th += LABEL
        if cur is not None:
            if cur["x"] + tw > cur["width"]:
                cur["y"] += cur["row"] + GAP
                cur["x"], cur["row"] = 0, 0
            if cur["y"] + th > cur["height_cap"]:
                cur = None
        if cur is None:
            if len(images) + len(sheets) >= max_images:
                decisions.append(f"budget: {max_images} images reached; {t['why']} region {t['region']} not shown")
                continue
            width = max(min(max_side, int(math.sqrt(max_pixels) * 1.4)), tw)
            cap = max(min(max_side, max_pixels // width), th)
            if grid and grid > 1:          # caps on the grid: the sheet is padded up to it, never over the limits
                width, cap = max(width // grid * grid, tw), max(cap // grid * grid, th)
            cur = {"tiles": [], "x": 0, "y": 0, "row": 0, "width": width, "height_cap": cap}
            sheets.append(cur)
        t["at"] = [cur["x"], cur["y"] + LABEL]
        cur["tiles"].append(t)
        cur["x"] += tw + GAP
        cur["row"] = max(cur["row"], th)
    from PIL import ImageDraw
    for sh in sheets:
        width = max(t["at"][0] + t["img"].size[0] for t in sh["tiles"])
        height = max(t["at"][1] + t["img"].size[1] for t in sh["tiles"])
        if grid and grid > 1:              # padded (background, no resampling) up to the encoder's grid
            pw, ph = -(-width // grid) * grid, -(-height // grid) * grid
            if pw <= max(max_side, width) and ph <= max(max_side, height) and pw * ph <= max(max_pixels, width * height):
                width, height = pw, ph
        if spent + width * height > total_pixels:
            decisions.append(f"budget: {total_pixels} shown pixels reached; {len(sh['tiles'])} regions not shown")
            continue
        spent += width * height
        sheet = Image.new("RGB", (width, height), (40, 40, 40))
        draw = ImageDraw.Draw(sheet)
        for t in sh["tiles"]:
            sheet.paste(t["img"], tuple(t["at"]))
            draw.text((t["at"][0] + 2, t["at"][1] - LABEL + 2), f"#{t['n']} x{t['scale']:g}", fill=(255, 230, 0))
        mime, data = _encode(sheet, lossless=width * height <= 600_000)
        prov = provenance(asset, pts, fps, (W, H), [0, 0, W, H], 1.0, "roi_sheet", {
            "shown_size": [width, height], **({"grid": grid} if grid else {}),
            "tiles": [{**{k2: t[k2] for k2 in ("n", "why", "region", "scale", "at", "upscaled", "text_px") if k2 in t},
                       # the tile where it is on this sheet: its points map to the screen through it
                       **({"geometry": geometry.placed(t["stamp"], (width, height), t["at"])} if "stamp" in t else {})}
                      for t in sh["tiles"]],
            "to_source": "for a point in tile n: x_src = region[0] + (x_img - at[0]) / scale; y_src = region[1] + (y_img - at[1]) / scale",
            **({"upscale_note": "tiles with upscaled > 1 are enlarged from the source's own pixels: no detail beyond the source"}
               if any("upscaled" in t for t in sh["tiles"]) else {})})
        prov.pop("region"), prov.pop("scale")
        images.append((prov, mime, data))
    # What the source itself cannot settle: text whose letters are too small in the original pixels. Shown or not, no
    # look recovers it; the caller is told so instead of reading guesses off an enlarged blur.
    limited = [list(b) for b, hh in sized if hh < SOURCE_MIN_PX]
    if limited:
        decisions.append(f"{len(limited)} text regions have letters under {SOURCE_MIN_PX} px in the source itself: "
                         "not readable from this source at any scale")
    not_shown = sum(1 for d in decisions if d.startswith("budget:"))
    return {"pts": pts, "source_size": [W, H], "global_scale": round(g, 5), "sharpness": sharpness(img),
            "text": [{k: L[k] for k in ("text", "box", "height", "conf", "readable_in_global")} for L in lines][:80],
            "decisions": decisions, "images": images, "source_limited": limited[:40], "not_shown": not_shown}


MOMENT_GRID = (16, 9)     # tiles across, down: a change is measured where it happens, not averaged over the picture


def moments(path, start, end, sampled=(), fps=None, width=160, stream=0, threshold=None, timeout=900):
    """Changes in [start, end) at up to the source frame rate (fps=None: every frame) on width-px frames.
    A frame's change is that of its most-changed tile (MOMENT_GRID), not the whole-picture mean: on 2026-12-09 a popup
    covering 3% of a 1080p frame moved the mean by 1.4 (under the floor of 4) and a 4-frame popup was reported as no
    event at all. Peaks well above the span's typical change are events, each with the region (source pixels) where
    it happened. `sampled`: times an analysis looked at; an event with no sampled time within it is 'between samples'."""
    w = int(width)
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", f"v:{stream}", "-show_entries", "stream=width,height,r_frame_rate",
                            "-of", "json", path], capture_output=True, text=True)
    s = json.loads(probe.stdout)["streams"][0]
    # the scan's height is set here and given to ffmpeg, never predicted from its "-2" rounding: a 1920x800 film came
    # out 66 rows high where 68 were assumed, and every frame of the scan was read misaligned (2026-12-09)
    h = max(2, int(round(s["height"] * w / s["width"] / 2)) * 2)
    vf = f"scale={w}:{h},format=gray" if not fps else f"fps={fps},scale={w}:{h},format=gray"
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "error", "-ss", f"{start:.3f}", "-i", path, "-t", f"{end - start:.3f}",
                        "-map", f"0:v:{stream}", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise LookError("scan failed: " + p.stderr.decode()[-300:])
    n = len(p.stdout) // (w * h)
    if n < 3:
        return {"frames": n, "events": []}
    a = np.frombuffer(p.stdout[: n * w * h], dtype=np.uint8).reshape(n, h, w)
    num, den = (int(v) for v in s["r_frame_rate"].split("/"))
    rate = fps or (num / den if den else 25.0)
    tx, ty = MOMENT_GRID
    tw, th = w // tx, h // ty
    tiles = np.empty((n - 1, ty, tx), dtype=np.float32)
    whole = np.empty(n - 1, dtype=np.float32)
    for c in range(0, n - 1, 512):                                   # bounded memory for long spans
        d = np.abs(np.diff(a[c:min(n, c + 513)].astype(np.int16), axis=0))
        whole[c:c + len(d)] = d.mean(axis=(1, 2))
        d = d[:, :ty * th, :tx * tw]
        tiles[c:c + len(d)] = d.reshape(len(d), ty, th, tx, tw).mean(axis=(2, 4))
    local = tiles.reshape(n - 1, -1).max(axis=1)
    # both measures, each against its own typical value: a local change (popup, toast, a dialog) or a change of the
    # whole picture (a cut, a flash). In constant motion (film) every frame has some busy tile, so the local measure's
    # threshold rises out of reach and cuts are found by the whole-picture one, as before.
    # Each against the change around it (median of the surrounding ~1 s), not one value for the span: a film's
    # steady camera motion is not an event, its cut is; a still screen's popup is.
    typ_l, typ_w = float(np.median(local)), float(np.median(whole))
    win = max(9, int(round(rate)) | 1)
    def around(x):
        if len(x) < win:
            return np.full_like(x, float(np.median(x)))
        pad = np.pad(x, (win // 2, win // 2), mode="edge")
        return np.median(np.lib.stride_tricks.sliding_window_view(pad, win), axis=1).astype(np.float32)
    thr_l = np.full(n - 1, float(threshold), np.float32) if threshold else np.maximum(6.0, around(local) * 3 + 3.0)
    thr_w = np.full(n - 1, float(threshold), np.float32) if threshold else np.maximum(4.0, around(whole) * 3 + 2.0)
    score = np.maximum(local / thr_l, whole / thr_w)                 # > 1: an event; > 0.5: it goes on
    diff, typical, thr = score, typ_l, 1.0
    sx, sy = s["width"] / (tx * tw), s["height"] / (ty * th)

    def region(k0, k1):
        hot = (tiles[k0:k1 + 1] > thr_l[k0:k1 + 1, None, None] * 0.5).any(axis=0)
        if (whole[k0:k1 + 1] > thr_w[k0:k1 + 1]).any() and not hot.all():
            return [0, 0, int(s["width"]), int(s["height"])]           # the whole picture changed (a cut)
        ys, xs = np.nonzero(hot)
        if not len(xs):
            return None
        return [int(xs.min() * tw * sx), int(ys.min() * th * sy), int((xs.max() + 1 - xs.min()) * tw * sx), int((ys.max() + 1 - ys.min()) * th * sy)]

    events, k = [], 0
    while k < len(diff):
        if diff[k] > thr:
            j = k
            while j + 1 < len(diff) and diff[j + 1] > thr * 0.5:
                j += 1
            t0, t1 = start + (k + 1) / rate, start + (j + 2) / rate
            seen = [x for x in sampled if t0 - 0.5 / rate <= x <= t1 + 0.5 / rate]
            events.append({"start": round(t0, 3), "end": round(t1, 3), "seconds": round(t1 - t0, 3), "peak": round(float(max(local[k:j + 1].max(), whole[k:j + 1].max())), 1),
                           "region": region(k, j), "_k": (k, j), **({"between_samples": not seen} if sampled else {})})
            k = j + 1
        else:
            k += 1
    merged = []                         # an on/off pair (a flash, a popup shown and hidden) is one event
    for e in events:
        if merged and e["start"] - merged[-1]["end"] <= 0.25:
            m = merged[-1]
            m.update(end=e["end"], seconds=round(e["end"] - m["start"], 3), peak=max(m["peak"], e["peak"]), changes=m.get("changes", 1) + 1,
                     _k=(m["_k"][0], e["_k"][1]))
            m["region"] = region(*m["_k"])
            if sampled:
                m["between_samples"] = not [x for x in sampled if m["start"] - 0.5 / rate <= x <= m["end"] + 0.5 / rate]
        else:
            merged.append(dict(e))
    for m in merged:
        m.pop("_k", None)
    return {"frames": n, "rate": rate, "typical_change": round(typ_w, 2), "threshold": round(float(np.median(thr_w)), 2),
            "typical_local_change": round(typ_l, 2), "local_threshold": round(float(np.median(thr_l)), 2),
            "measure": f"whole picture, and its most-changed tile of {tx}x{ty}",
            "events": merged}
