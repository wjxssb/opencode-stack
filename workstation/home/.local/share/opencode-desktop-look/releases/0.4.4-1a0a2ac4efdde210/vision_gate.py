# Copied from opencode-qa acuity.py (2026-12-06): the same canary check, kept inside this release.
"""Can the model really read this picture at the size it gets it? A black-box check (user 2026-12-06).

A band of random digit groups is added under the picture, each group drawn smaller than the last (a ladder, in the
pixels the model will receive). The codes exist only in this server's memory: no text, file or log carries them, so the
agent cannot know them except by reading the pixels. The agent reports what it reads; the host compares. The smallest
group it reads right (with every larger one right too) is its measured acuity at this view, converted to the picture's
own pixels with the known scale. Below what the task needs it is told how far to zoom, and a gate can refuse to go on.
"""
from __future__ import annotations

import math
import re
import secrets
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

RUNGS = (16, 12, 9, 7, 5, 4, 3)    # glyph heights in the pixels the model receives, largest first
LETTERS = "ABCDEFG"
TTL = 1800                         # an unanswered check
PASS_TTL = 600                     # a pass: 10 minutes, and only for the same viewing conditions
_PROBES: dict[str, dict] = {}      # memory only (a restart forgets them: check again)
_PASSES: dict[str, dict] = {}


def _font_for(height_px: float):
    # DejaVu Sans digits are ~0.73 of the font size tall
    size = max(4, round(height_px / 0.73))
    for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


def new_codes(n=len(RUNGS)):
    return ["".join(str(secrets.randbelow(10)) for _ in range(4)) for _ in range(n)]


def canary(img: Image.Image, codes: list[str], rungs=RUNGS) -> Image.Image:
    """A TEST COPY of the picture with a white box of black digit groups over its top-left corner (the picture the
    agent works with is never changed): a large letter label, then the code at its rung height, one row per rung."""
    out = img.copy()
    d = ImageDraw.Draw(out)
    label = _font_for(11)
    rows = [(L, c, r) for L, c, r in zip(LETTERS, codes, rungs)]
    w = 26 + max(int(d.textlength(c, font=_font_for(r))) for _, c, r in rows) + 8
    h = sum(max(r, 11) + 6 for _, _, r in rows) + 6
    d.rectangle([0, 0, w, h], fill=(255, 255, 255), outline=(0, 0, 0))
    y = 4
    for L, c, r in rows:
        line = max(r, 11)
        d.text((4, y + line - 11), L + ":", fill=(0, 0, 0), font=label)
        d.text((24, y + line - r), c, fill=(0, 0, 0), font=_font_for(r))
        y += line + 6
    return out


def fit(size, vision: dict | None):
    """Scale (<= 1) at which a picture of `size` fits the model's own limits (what the host would do otherwise)."""
    w, h = size
    s = 1.0
    if vision:
        if vision.get("maxSide"):
            s = min(s, vision["maxSide"] / max(w, h))
        if vision.get("maxPixels"):
            s = min(s, math.sqrt(vision["maxPixels"] / (w * h)))
    return s


def prune():
    now = time.time()
    for k in [k for k, v in _PROBES.items() if now - v["at"] > TTL]:
        _PROBES.pop(k, None)


def conditions(source_sha: str, size, region, f, vision) -> str:
    """What a pass is bound to: the picture's bytes and size, the crop, the scale it is shown at, the model's limits."""
    import hashlib, json as _j
    return hashlib.sha256(_j.dumps([source_sha, list(size), region, round(f, 3), vision or {}], sort_keys=True).encode()).hexdigest()[:20]


def check(image: Image.Image, source: str, region=None, detail_px: float | None = None, vision: dict | None = None,
          out: Path | None = None, source_sha: str = "") -> dict:
    """A test copy of the picture (or a region of it) as the model will get it, with the canary over a corner. Returns
    the probe id and the transform; the codes stay here."""
    prune()
    img = image.convert("RGB")
    W, H = img.size
    crop = None
    if region:
        x, y, w, h = [int(round(v)) for v in region]
        x, y = max(0, x), max(0, y)
        w, h = min(w, W - x), min(h, H - y)
        if w <= 0 or h <= 0:
            raise ValueError(f"region lies outside the {W}x{H} picture")
        img = img.crop((x, y, x + w, y + h))
        crop = [x, y, w, h]
    s = fit((img.width, img.height), vision)
    shown = img.resize((max(1, round(img.width * s)), max(1, round(img.height * s))), Image.LANCZOS) if s < 1 else img
    codes = new_codes()
    canvas = canary(shown, codes)          # same size as what the agent works with: same scale, same encoder treatment
    pid = "vc_" + secrets.token_hex(6)
    f = 1 / s if s < 1 else 1.0
    cond = conditions(source_sha, (W, H), crop, f, vision)
    _PROBES[pid] = {"codes": codes, "at": time.time(), "f": f, "detail_px": detail_px, "tries": 0, "source": source, "crop": crop, "cond": cond}
    import io as _io
    buf = _io.BytesIO(); canvas.save(buf, "PNG")      # in memory only: never a file anyone could open again
    path = None
    if out is not None:                             # tests only
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"{pid}.png"
        path.write_bytes(buf.getvalue())
    return {"probe": pid, "png": buf.getvalue(), "picture": str(path) if path else None, "source": source, "source_size": [W, H], "region": crop,
            "shown_size": list(shown.size), "source_px_per_shown_px": round(f, 3),
            "ladder_shown_px": list(RUNGS), "ladder_source_px": [round(r * f, 1) for r in RUNGS],
            "detail_px_needed": detail_px,
            "do": "This is a TEST COPY (your picture is unchanged; this copy is shown only now and kept nowhere): read the four-digit group after each letter in the white box at its top-left (A largest, G smallest) with your own eyes and call vision_verify once with probe and readings like \"A=1234 B=5678 …\"; write ? for a group you cannot read. A wrong group counts as unreadable. A pass holds only for this picture at this scale and crop for 10 minutes: after any new screenshot size, zoom, crop or rescale, check again."}


def verify(pid: str, readings) -> dict:
    prune()
    # one answer per check, and no per-group feedback: a second try after learning which group was wrong would let a
    # half-read group be guessed (2026-12-06 review). A new check has new codes.
    p = _PROBES.pop(pid, None)
    if not p or time.time() - p["at"] > TTL:
        raise KeyError(f"{pid}: no such open check here (answered already, expired after {TTL // 60} min, or the server restarted): run the check again")
    width = len(p["codes"][0])
    if isinstance(readings, dict):
        got = {str(k).upper(): (str(v).zfill(width) if isinstance(v, int) else str(v)) for k, v in readings.items()}
    else:
        got = {m.group(1).upper(): m.group(2) for m in re.finditer(rf"([{LETTERS}{LETTERS.lower()}])\s*[:=]\s*([0-9?]{{1,6}})", str(readings))}
    right = [got.get(L, "?") == c for L, c in zip(LETTERS, p["codes"])]
    # acuity: the smallest rung read right with every larger rung right too
    best = None
    for ok, rung in zip(right, RUNGS):
        if not ok:
            break
        best = rung
    f, need = p["f"], p["detail_px"]
    acuity_src = round(best * f, 1) if best else None
    res = {"probe": pid, "acuity_shown_px": best,
           "acuity_source_px": acuity_src,
           "meaning": (f"at this view you reliably read details of about {acuity_src} source pixels and larger" if best else
                       "you could not read even the largest group: this view is not legible for you")}
    if need:
        res["detail_px_needed"] = need
        res["pass"] = bool(acuity_src and acuity_src <= need)
        if not res["pass"]:
            zoom = (acuity_src or max(RUNGS) * f * 1.5) / need
            res["zoom_needed"] = round(max(zoom, 1.2), 2)
            res["do"] = (f"Not clear enough for {need}-pixel detail: look at a region about {round(1 / res['zoom_needed'] * 100)}% of the "
                         f"current width (read with image regions / the tool's region or zoom), then run vision_check on that view.")
    else:
        res["pass"] = best is not None
    if res["pass"]:
        token = "vp_" + secrets.token_hex(6)
        _PASSES[token] = {"cond": p["cond"], "at": time.time(), "acuity_source_px": acuity_src}
        res["pass_token"] = token
        res["valid"] = "10 minutes, for this picture at this scale and crop only; anything else needs a new check"
    return res


def prune_passes():
    now = time.time()
    for k in [k for k, v in _PASSES.items() if now - v["at"] > PASS_TTL]:
        _PASSES.pop(k, None)


def valid_pass(token: str, cond: str) -> bool:
    prune_passes()
    p = _PASSES.get(token or "")
    return bool(p and p["cond"] == cond and time.time() - p["at"] <= PASS_TTL)
