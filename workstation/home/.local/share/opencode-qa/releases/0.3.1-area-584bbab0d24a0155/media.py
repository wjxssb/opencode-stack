"""Deterministic media perception: probe, timeline motion analysis, coverage sheets, audio analysis, A/V sync.

Everything here is measurement (ffprobe/ffmpeg, Pillow, OpenCV, numpy), never a model. Numbers come with the frame index,
the timestamp and the method that produced them, so a finding can be looked at again (media_sheet times=[...]).
"""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageSequence

FFPROBE = "ffprobe"
FFMPEG = "ffmpeg"
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
ANIM_EXT = {".gif", ".webp", ".apng"}
AUDIO_EXT = {".wav", ".mp3", ".flac", ".ogg", ".opus", ".m4a", ".aac", ".wma"}
ANALYSIS_WIDTH = 320          # motion analysis runs on a small grey copy: enough for timing, not for detail
MAX_ANALYSIS_FRAMES = 20000   # ~11 min at 30 fps; longer media are strided and the answer says so


class MediaError(Exception):
    pass


def _run(cmd, timeout=120, binary=False):
    p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise MediaError(f"{cmd[0]} failed ({p.returncode}): {p.stderr.decode(errors='replace')[-600:]}")
    return p.stdout if binary else p.stdout.decode(errors="replace")


def _font(size=14):
    for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "/usr/share/fonts/truetype/noto/NotoSansMono-Regular.ttf"):
        if Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


# ----------------------------------------------------------------------------------------------------------- probe
def kind_of(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in ANIM_EXT:
        try:
            with Image.open(path) as im:
                return "animation" if getattr(im, "n_frames", 1) > 1 else "image"
        except Exception:
            pass
    if ext in IMAGE_EXT:
        return "image"
    if ext in AUDIO_EXT:
        return "audio"
    info = ffprobe(path)
    streams = info.get("streams", [])
    if any(s.get("codec_type") == "video" and s.get("disposition", {}).get("attached_pic") != 1 for s in streams):
        return "video"
    if any(s.get("codec_type") == "audio" for s in streams):
        return "audio"
    raise MediaError(f"{path}: no picture, video or audio stream found")


def ffprobe(path: Path) -> dict:
    out = _run([FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    return json.loads(out or "{}")


def _rate(s):
    try:
        a, b = s.split("/")
        return float(a) / float(b) if float(b) else None
    except Exception:
        return None


def animation_info(path: Path):
    """Frame delays (ms) and loop/format/transparency/disposal of a GIF/WebP/APNG, without keeping any frame."""
    durations, disposal = [], []
    with Image.open(path) as im:
        info = {"loop": im.info.get("loop"), "format": im.format, "size": im.size,
                "transparency": "transparency" in im.info or im.mode in ("RGBA", "LA", "PA")}
        for fr in ImageSequence.Iterator(im):
            durations.append(int(fr.info.get("duration", 0) or 0))
            disposal.append(getattr(fr, "disposal_method", None))
    info["disposal"] = sorted({d for d in disposal if d is not None})
    return durations, info


def iter_animation(path: Path):
    """(index, start seconds, composited RGBA frame), one frame in memory at a time (a 1000-frame 1080p GIF held
    whole is ~8 GB: 2026-12-06 review)."""
    t = 0.0
    with Image.open(path) as im:
        for i, fr in enumerate(ImageSequence.Iterator(im)):
            d = int(fr.info.get("duration", 0) or 0)
            yield i, t, d, fr.convert("RGBA")
            t += max(d, 0) / 1000


def probe(path: Path) -> dict:
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise MediaError(f"{path}: not a file")
    k = kind_of(path)
    out = {"path": str(path), "kind": k, "bytes": path.stat().st_size}
    if k == "image":
        with Image.open(path) as im:
            out.update(width=im.size[0], height=im.size[1], mode=im.mode, format=im.format)
        return out
    if k == "animation":
        durations, info = animation_info(path)
        total = sum(durations)
        # Browsers draw a GIF frame delay under 20 ms (0 or 1 cs) as 100 ms: a file that means 50 fps plays at 10 fps.
        clamped = [i for i, d in enumerate(durations) if d < 20] if info["format"] == "GIF" else []
        out.update(width=info["size"][0], height=info["size"][1], format=info["format"], frames=len(durations),
                   durations_ms=durations if len(durations) <= 64 else f"{len(durations)} values, min {min(durations)} max {max(durations)}",
                   duration_s=round(total / 1000, 3), loop=("forever" if info["loop"] == 0 else info["loop"]),
                   transparency=info["transparency"], disposal_methods=info["disposal"])
        notes = []
        if info["loop"] is None:
            notes.append("no loop entry: browsers play it once and stop")
        if clamped:
            notes.append(f"{len(clamped)} frame(s) with a delay under 20 ms (frames {clamped[:12]}): browsers show each for 100 ms")
        if len(set(durations)) > 1:
            notes.append(f"frame delays differ ({min(durations)}–{max(durations)} ms): uneven timing unless intended")
        out["notes"] = notes
        return out
    info = ffprobe(path)
    fmt = info.get("format", {})
    out["duration_s"] = round(float(fmt.get("duration", 0) or 0), 3)
    out["streams"] = []
    for s in info.get("streams", []):
        e = {"index": s.get("index"), "type": s.get("codec_type"), "codec": s.get("codec_name")}
        if s.get("codec_type") == "video":
            e.update(width=s.get("width"), height=s.get("height"), fps=_rate(s.get("avg_frame_rate", "0/0")),
                     r_frame_rate=s.get("r_frame_rate"), frames=int(s["nb_frames"]) if str(s.get("nb_frames", "")).isdigit() else None,
                     pix_fmt=s.get("pix_fmt"), attached_pic=s.get("disposition", {}).get("attached_pic") == 1,
                     start_s=float(s.get("start_time", 0) or 0))
            fr, rf = e["fps"], _rate(s.get("r_frame_rate", "0/0"))
            if fr and rf and abs(fr - rf) / rf > 0.02:
                e["note"] = f"variable frame rate (average {fr:.3f} vs nominal {rf:.3f} fps)"
        elif s.get("codec_type") == "audio":
            e.update(sample_rate=int(s.get("sample_rate", 0) or 0), channels=s.get("channels"),
                     layout=s.get("channel_layout"), start_s=float(s.get("start_time", 0) or 0))
        out["streams"].append(e)
    v = [s for s in out["streams"] if s["type"] == "video"]
    a = [s for s in out["streams"] if s["type"] == "audio"]
    if v and a and abs(v[0]["start_s"] - a[0]["start_s"]) > 0.02:
        out["note"] = f"audio starts {a[0]['start_s'] - v[0]['start_s']:+.3f} s from the video stream"
    return out


# -------------------------------------------------------------------------------------------------------- decoding
def iter_frames(path: Path, kind: str, width: int | None = None, start: float = 0.0, end: float | None = None):
    """Yield (index, t_seconds, BGR ndarray). width=None keeps native resolution."""
    if kind == "animation":
        for i, t, d, f in iter_animation(path):
            if end is not None and t >= end:
                break
            # every frame on screen during [start, end): one that began before start but still shows at start counts
            if t + max(d, 1) / 1000 > start:
                bg = Image.new("RGBA", f.size, (255, 255, 255, 255))
                rgb = Image.alpha_composite(bg, f).convert("RGB")
                arr = cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)
                if width and arr.shape[1] > width:
                    arr = cv2.resize(arr, (width, round(arr.shape[0] * width / arr.shape[1])), interpolation=cv2.INTER_AREA)
                yield i, t, arr
        return
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise MediaError(f"{path}: cannot decode video")
    try:
        if start > 0:
            cap.set(cv2.CAP_PROP_POS_MSEC, start * 1000)
        i = int(cap.get(cv2.CAP_PROP_POS_FRAMES) or 0)
        while True:
            ok, fr = cap.read()
            if not ok:
                break
            t = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if end is not None and t >= end:
                break
            if width and fr.shape[1] > width:
                fr = cv2.resize(fr, (width, round(fr.shape[0] * width / fr.shape[1])), interpolation=cv2.INTER_AREA)
            yield i, t, fr
            i += 1
    finally:
        cap.release()


def frames_at(path: Path, kind: str, times: list[float]):
    """Native-resolution frames nearest to each requested time: [(index, t, BGR)]."""
    want = sorted(set(round(float(t), 4) for t in times))
    out = {}
    if kind == "animation":
        # one pass: for each wanted time the last frame that starts at or before it (the first frame for earlier times)
        pending = list(want)
        last = None
        for f in iter_frames(path, kind):
            while pending and f[1] > pending[0] + 1e-6:
                out[pending.pop(0)] = last or f
            last = f
            if not pending:
                break
        for w in pending:
            out[w] = last
        return [out[w] for w in want if out.get(w) is not None]
    cap = cv2.VideoCapture(str(path))
    try:
        for w in want:
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, w) * 1000)
            i = int(cap.get(cv2.CAP_PROP_POS_FRAMES) or 0)
            ok, fr = cap.read()
            if ok:
                out[w] = (i, cap.get(cv2.CAP_PROP_POS_MSEC) / 1000, fr)
    finally:
        cap.release()
    return [out[w] for w in want if w in out]


# ---------------------------------------------------------------------------------------------------------- motion
def motion(path: Path, start: float = 0.0, end: float | None = None, loop: bool | None = None) -> dict:
    """Frame-to-frame change timeline and anomalies with timestamps.

    Per frame: mean absolute grey difference to the previous frame (0-255), share of pixels that changed (>12),
    mean brightness, and where the change happened (centroid of changed pixels). Anomalies are relative to the
    file's own motion level (median), so a slow and a busy clip are judged against themselves.
    """
    path = Path(path).expanduser().resolve()
    kind = kind_of(path)
    if kind not in ("video", "animation"):
        raise MediaError(f"{path}: {kind}, not a moving picture")
    rows, prev, prev_c = [], None, None
    first = last = None
    stride = 1
    meta = probe(path)
    nframes = meta.get("frames") or next((s.get("frames") for s in meta.get("streams", []) if s["type"] == "video"), None) or 0
    if nframes and nframes > MAX_ANALYSIS_FRAMES:
        stride = math.ceil(nframes / MAX_ANALYSIS_FRAMES)
    for i, t, fr in iter_frames(path, kind, ANALYSIS_WIDTH, start, end):
        if i % stride:
            continue
        g = cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY).astype(np.int16)
        if first is None:
            first = g
        last = g
        lum = float(g.mean())
        row = {"i": i, "t": round(t, 4), "luma": round(lum, 2), "std": round(float(g.std()), 2)}
        if prev is not None:
            d = np.abs(g - prev)
            ch = d > 12
            row["diff"] = round(float(d.mean()), 3)
            row["changed"] = round(float(ch.mean()), 4)
            if ch.any():
                ys, xs = np.nonzero(ch)
                c = (float(xs.mean()) / g.shape[1], float(ys.mean()) / g.shape[0])
                row["where"] = [round(c[0], 3), round(c[1], 3)]
                if prev_c is not None:
                    row["shift"] = round(math.dist(c, prev_c), 3)
                prev_c = c
        else:
            row["diff"] = 0.0
            row["changed"] = 0.0
        rows.append(row)
        prev = g
    if len(rows) < 2:
        raise MediaError(f"{path}: fewer than two frames decoded")
    diffs = np.array([r["diff"] for r in rows[1:]])
    med = float(np.median(diffs))
    p90 = float(np.percentile(diffs, 90))
    mad = float(np.median(np.abs(diffs - med))) or 0.05
    anomalies = []

    def add(kind_, r, score, why):
        anomalies.append({"kind": kind_, "t": r["t"], "frame": r["i"], "score": round(score, 2), "why": why})

    # spikes: a change far above the clip's own level that does not continue (a jump, a flash, a pop, a cut)
    for k in range(1, len(rows)):
        r = rows[k]
        d = r["diff"]
        z = (d - med) / (1.4826 * mad)
        if d > 2.0 and z > 8 and d > 3 * max(med, 0.3):
            nb = [rows[j]["diff"] for j in (k - 1, k + 1) if 1 <= j < len(rows)]
            isolated = all(x < d / 2.5 for x in nb) if nb else True
            what = "isolated jump (pop, teleport or one wrong frame)" if isolated else "burst of change (cut or fast move)"
            add("spike", r, z, f"change {d:.1f} vs typical {med:.2f}: {what}")
    # flashes / flicker: brightness leaves and returns within a frame or two
    lum = np.array([r["luma"] for r in rows])
    for k in range(1, len(rows) - 1):
        a, b, c = lum[k - 1], lum[k], lum[k + 1]
        if abs(b - a) > 12 and abs(b - c) > 12 and (b - a) * (b - c) > 0 and abs(a - c) < 0.5 * abs(b - a):
            add("flicker", rows[k], float(abs(b - a)), f"brightness {a:.0f}→{b:.0f}→{c:.0f} in two frames")
    # blank frames
    for r in rows:
        if r["std"] < 2.0:
            add("blank", r, 1.0, f"uniform frame (brightness {r['luma']:.0f}, spread {r['std']:.1f})")
    # freezes inside motion: >= 0.4 s with (almost) no change while the clip otherwise moves; "almost" because a
    # lossy encoder leaves noise on repeated frames
    if med > 0.3:
        still = max(0.05, 0.12 * med)
        run = []
        for r in rows[1:] + [{"diff": 99, "t": None, "i": None}]:
            if r["diff"] < still:
                run.append(r)
            else:
                if len(run) >= 2 and run[-1]["t"] - run[0]["t"] >= 0.4:
                    add("freeze", run[0], max(1.0, (run[-1]["t"] - run[0]["t"]) / 0.2), f"no change from {run[0]['t']:.2f} s to {run[-1]['t']:.2f} s (frames {run[0]['i']}–{run[-1]['i']})")
                run = []
    # position jumps of the changing region (moving object teleports while the amount of change is normal)
    shifts = [r for r in rows if "shift" in r]
    if len(shifts) > 4:
        sv = np.array([r["shift"] for r in shifts])
        sm = float(np.median(sv)) or 0.005
        for r in shifts:
            if r["shift"] > max(0.15, 6 * sm) and r["changed"] > 0.002:
                add("position-jump", r, r["shift"] / sm, f"where things change moved {r['shift']:.2f} of the frame in one step (typical {sm:.3f})")
    # loop seam
    is_loop = loop if loop is not None else (kind == "animation" and meta.get("loop") is not None)
    seam = None
    if first is not None and last is not None and first.shape == last.shape:
        sd = float(np.abs(first - last).mean())
        seam = {"last_to_first_diff": round(sd, 3), "typical_step_diff": round(med, 3), "p90_step_diff": round(p90, 3)}
        zs = (sd - med) / (1.4826 * mad)
        seam["robust_z"] = round(zs, 1)
        if is_loop and zs > 6 and sd > 1.25 * max(p90, 0.3):
            anomalies.append({"kind": "loop-seam", "t": rows[-1]["t"], "frame": rows[-1]["i"], "score": round(sd / max(med, 0.3), 2),
                              "why": f"last→first frame change {sd:.1f} vs typical step {med:.2f}: the loop visibly jumps"})
        seam["judged_as_loop"] = bool(is_loop)
    # timing irregularity (video: timestamps; animation: delays)
    ts = np.array([r["t"] for r in rows])
    steps = np.diff(ts)
    timing = {"mean_step_s": round(float(steps.mean()), 4), "min_step_s": round(float(steps.min()), 4), "max_step_s": round(float(steps.max()), 4)}
    if steps.size and float(np.median(steps)) > 0 and steps.max() > 2.5 * max(float(np.median(steps)), 1e-3):
        k = int(steps.argmax()) + 1
        anomalies.append({"kind": "timing-gap", "t": rows[k]["t"], "frame": rows[k]["i"], "score": round(float(steps.max() / np.median(steps)), 2),
                          "why": f"a {steps.max()*1000:.0f} ms gap between frames where the usual step is {np.median(steps)*1000:.0f} ms"})
    # one event per defect: hits of the same kind within 3 frames merge into a span
    anomalies.sort(key=lambda a: (a["kind"], a["t"]))
    step = float(np.median(steps)) if steps.size else 0.04
    merged = []
    for a in anomalies:
        m = merged[-1] if merged else None
        if m and m["kind"] == a["kind"] and a["t"] - m.get("t_end", m["t"]) <= 3 * step + 1e-6:
            m["t_end"] = a["t"]; m["frame_end"] = a["frame"]; m["score"] = max(m["score"], a["score"])
        else:
            merged.append(dict(a))
    anomalies = merged
    anomalies.sort(key=lambda a: (-a["score"], a["t"]))
    # a compact timeline: 48 buckets of max change, so the model sees the shape without every frame
    buckets = []
    nb = min(48, len(rows))
    for b in range(nb):
        seg = rows[b * len(rows) // nb:(b + 1) * len(rows) // nb]
        if seg:
            buckets.append([seg[0]["t"], round(max(r["diff"] for r in seg), 2)])
    return {"path": str(path), "kind": kind, "frames_analysed": len(rows), "stride": stride,
            "analysis_width_px": ANALYSIS_WIDTH, "motion_level": {"median_step_diff": round(med, 3), "p90_step_diff": round(p90, 3)},
            "timing": timing, "loop_seam": seam, "anomalies": anomalies[:40], "anomaly_count": len(anomalies),
            "timeline_max_diff": buckets,
            "method": "grey frames at ≤320 px width; diff = mean |Δ| 0-255 to the previous frame; anomalies relative to this file's median (robust z)",
            "next": "media_sheet with times=[the anomaly times] (and area=[left,top,right,bottom], 0-1000 of a frame) shows those frames at full resolution"}


# ----------------------------------------------------------------------------------------------------- coverage sheet
def coverage_times(path: Path, count: int = 16, start: float = 0.0, end: float | None = None, focus: list[float] | None = None,
                   motion_result: dict | None = None) -> tuple[list[float], dict]:
    meta = probe(path)
    dur = meta.get("duration_s") or 0
    end = min(end, dur) if end else dur
    span = max(end - start, 1e-3)
    count = max(4, min(int(count), 64))
    uniform = [start + span * (k + 0.5) / count for k in range(count)]
    picked = {round(t, 4): "uniform" for t in uniform}
    if meta.get("kind") == "animation":
        picked[0.0] = "first"
        # last frame starts at duration - last delay
        durations, _ = animation_info(path)
        picked[round(sum(durations[:-1]) / 1000, 4)] = "last"
    for t in focus or []:
        picked[round(float(t), 4)] = "focus"
    if motion_result:
        for a in motion_result["anomalies"][:8]:
            picked[round(a["t"], 4)] = a["kind"]
    times = sorted(t for t in picked if start - 1e-6 <= t <= end + 1e-6)
    return times, picked


def seen(area, width, height) -> list[int]:
    """[left, top, right, bottom] in thousandths of a picture, as a model reads a place off it, as [x, y, width, height] in
    its pixels."""
    left, top, right, bottom = (float(v) for v in area)
    if not (0 <= left < right <= 1000 and 0 <= top < bottom <= 1000):
        raise MediaError("area is [left, top, right, bottom], each 0-1000 across or down the picture, with left < right and top < bottom")
    x, y = math.floor(left * width / 1000), math.floor(top * height / 1000)
    return [x, y, math.ceil(right * width / 1000) - x, math.ceil(bottom * height / 1000) - y]


def sheet(path: Path, out_dir: Path, count: int = 16, start: float = 0.0, end: float | None = None,
          times: list[float] | None = None, region: list[int] | None = None, with_anomalies: bool = True,
          tile_max: int | None = None, area: list[float] | None = None) -> dict:
    """Frames laid out with their time and index. times=[...] gives exactly those (native size, each up to tile_max);
    otherwise a coverage set: uniform over the span + anomalies from `motion` (+ first/last of an animation)."""
    path = Path(path).expanduser().resolve()
    kind = kind_of(path)
    if kind not in ("video", "animation"):
        raise MediaError(f"{path}: {kind}, not a moving picture")
    reasons = {}
    mres = None
    if times:
        sel = sorted(set(round(float(t), 4) for t in times))
        reasons = {t: "requested" for t in sel}
    else:
        if with_anomalies:
            mres = motion(path, start, end)
        sel, reasons = coverage_times(path, count, start, end, None, mres)
    got = frames_at(path, kind, sel)
    if not got:
        raise MediaError("no frame decoded at those times")
    h0, w0 = got[0][2].shape[:2]
    crop = None
    if area:
        region = seen(area, w0, h0)
    if region:
        x, y, w, h = [int(v) for v in region]
        x, y = max(0, x), max(0, y)
        w, h = min(w, w0 - x), min(h, h0 - y)
        if w <= 0 or h <= 0:
            raise MediaError(f"region outside the {w0}x{h0} frame")
        crop = (x, y, w, h)
    n = len(got)
    cols = math.ceil(math.sqrt(n * 16 / 9 * (h0 / max(w0, 1)))) if n > 1 else 1
    cols = max(1, min(cols, n, 8))
    rows_ = math.ceil(n / cols)
    fw, fh = (crop[2], crop[3]) if crop else (w0, h0)
    # the sheet stays near 2 MP so a model with a ~1 MP budget is downscaled at most ~1.4x; few frames keep native size
    budget = 2_000_000
    scale = min(1.0, math.sqrt(budget / max(1, n * fw * fh)))
    if tile_max:
        scale = min(scale, tile_max / max(fw, fh))
    tw, th = max(32, int(fw * scale)), max(24, int(fh * scale))
    label_h = 18
    canvas = Image.new("RGB", (cols * tw + (cols + 1) * 4, rows_ * (th + label_h) + (rows_ + 1) * 4), (24, 24, 24))
    draw = ImageDraw.Draw(canvas)
    font = _font(13)
    entries = []
    for k, (i, t, fr) in enumerate(got):
        if crop:
            fr = fr[crop[1]:crop[1] + crop[3], crop[0]:crop[0] + crop[2]]
        img = Image.fromarray(cv2.cvtColor(fr, cv2.COLOR_BGR2RGB)).resize((tw, th), Image.LANCZOS if scale < 1 else Image.NEAREST)
        cx, cy = 4 + (k % cols) * (tw + 4), 4 + (k // cols) * (th + label_h + 4)
        canvas.paste(img, (cx, cy + label_h))
        why = reasons.get(min(reasons, key=lambda r: abs(r - t)) if reasons else None, "")
        draw.text((cx + 2, cy + 2), f"#{k+1} t={t:.3f}s f{i} {why}"[:int(tw / 7.5)], fill=(255, 230, 120), font=font)
        entries.append({"tile": k + 1, "t": round(t, 4), "frame": i, "why": why})
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{path.stem}-sheet-{abs(hash((str(path), tuple(sel), tuple(crop or ())))) % 10**8:08d}.png"
    out = out_dir / stem
    canvas.save(out)
    res = {"sheet": str(out), "sheet_size": list(canvas.size), "frame_size": [w0, h0], "tiles": entries,
           "tile_scale": round(scale, 3), "region": list(crop) if crop else None,
           "detail_note": (f"tiles are {scale:.2f}× of the {'region' if crop else 'frame'}: details under ~{max(1, round(2/scale))} px are not visible here; "
                           "pass times=[…] with fewer frames, or area=[left,top,right,bottom] (0-1000 across and down one frame), for full resolution") if scale < 0.9 else "tiles at full resolution"}
    if mres:
        res["anomalies"] = mres["anomalies"][:12]
        res["motion_level"] = mres["motion_level"]
    return res


# ----------------------------------------------------------------------------------------------------------- audio
def load_audio(path: Path, sr: int = 16000, mono: bool = True, start: float = 0.0, end: float | None = None):
    cmd = [FFMPEG, "-v", "error", "-nostdin"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", str(path)]
    if end:
        cmd += ["-t", str(max(0.0, end - start))]
    cmd += ["-vn", "-f", "f32le", "-acodec", "pcm_f32le", "-ar", str(sr)]
    if mono:
        cmd += ["-ac", "1"]
    cmd += ["pipe:1"]
    raw = _run(cmd, timeout=600, binary=True)
    x = np.frombuffer(raw, dtype=np.float32)
    if not mono:
        ch = int(ffprobe(path)["streams"][[s.get("codec_type") for s in ffprobe(path)["streams"]].index("audio")].get("channels", 1))
        x = x.reshape(-1, ch)
    return x


WHISPER_MODELS = {  # sha256 checked before use (the files are shared with tier1-browser watch)
    "small": ("/home/frank/.local/share/opencode-browser-agent/whisper/ggml-small-q5_1.bin", "ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb"),
    "large": ("/home/frank/.local/share/opencode-browser-agent/whisper/ggml-large-v3-turbo-q5_0.bin", "394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2"),
}
_checked = set()


def transcribe(path: Path, work: Path, language: str = "auto", model: str = "small", start: float = 0.0, end: float | None = None,
               max_seconds: float = 900) -> dict:
    """Speech to text with segment times (whisper.cpp on the CPU, the same build and model tier1-browser uses)."""
    import hashlib, os, tempfile
    mpath, msha = WHISPER_MODELS[model]
    if mpath not in _checked:
        h = hashlib.sha256()
        with open(mpath, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 22), b""):
                h.update(chunk)
        if h.hexdigest() != msha:
            raise MediaError(f"whisper model {mpath} does not match its recorded sha256")
        _checked.add(mpath)
    binary = Path(__file__).resolve().parent / "bin" / "whisper-cli"
    if not binary.exists():
        raise MediaError("whisper-cli is not part of this release")
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as td:
        wav = Path(td) / "a.wav"
        cmd = [FFMPEG, "-v", "error", "-nostdin", "-y"] + (["-ss", str(start)] if start else []) + ["-i", str(path)]
        span = (end - start) if end else None
        cmd += ["-t", str(min(span or max_seconds, max_seconds))]
        cmd += ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)]
        _run(cmd, timeout=300)
        threads = str(max(2, min(8, (os.cpu_count() or 4) // 2)))
        _run([str(binary), "-m", mpath, "-f", str(wav), "-l", language, "-t", threads, "-oj", "-of", str(Path(td) / "out"), "-np"], timeout=1800)
        data = json.loads((Path(td) / "out.json").read_text(errors="replace"))
    segs = []
    for seg in data.get("transcription", []):
        off = seg.get("offsets", {})
        text = seg.get("text", "").strip()
        if text:
            segs.append({"t": round(start + off.get("from", 0) / 1000, 2), "end": round(start + off.get("to", 0) / 1000, 2), "text": text})
    total = (end - start) if end else (probe(path).get("duration_s") or 0) - start
    capped = total > max_seconds
    return {"language": data.get("result", {}).get("language"), "segments": segs, "model": Path(mpath).name,
            "transcribed_s": round(min(total, max_seconds), 2),
            **({"not_transcribed": f"only the first {max_seconds:.0f} s from {start:g} s were transcribed; pass start/end for the rest"} if capped else {}),
            "note": "whisper may write words into music or noise; a segment over a non-speech event is not proof of speech"}


def _db(v):
    return 20 * math.log10(max(float(v), 1e-9))


def audio(path: Path, out_dir: Path, start: float = 0.0, end: float | None = None, silence_db: float = -50.0,
          speech: str = "auto", language: str = "auto") -> dict:
    """Levels, clipping, silence, onsets (sound events) with timestamps and a coarse character per event, plus a
    spectrogram picture with a time axis. Classification is by signal features, not a sound-recognition model."""
    path = Path(path).expanduser().resolve()
    meta = probe(path)
    a_streams = [s for s in meta.get("streams", []) if s["type"] == "audio"]
    if meta["kind"] in ("image", "animation") or (meta.get("streams") is not None and not a_streams):
        raise MediaError(f"{path}: no audio stream")
    native_sr = a_streams[0].get("sample_rate") or 48000
    MAX_AUDIO_S = 1800      # 30 min per call (the frame analysis holds the spectrum in memory); start/end for more
    total_s = (end - start) if end else max(0.0, float(meta.get("duration_s") or 0) - start)
    capped = total_s > MAX_AUDIO_S
    if capped:
        end = start + MAX_AUDIO_S      # before both loads (2026-12-06 review 2)
    raw = load_audio(path, sr=native_sr, mono=False, start=start, end=end)
    peak = float(np.abs(raw).max()) if raw.size else 0.0
    clip_runs = int(((np.abs(raw) >= 0.999).astype(np.int8).max(axis=1) if raw.ndim > 1 else (np.abs(raw) >= 0.999)).sum())
    dc = [round(float(v), 4) for v in (raw.mean(axis=0) if raw.ndim > 1 else [raw.mean()])]
    sr = 16000
    x = load_audio(path, sr=sr, start=start, end=end)
    dur = len(x) / sr
    hop, win = 160, 400  # 10 ms hop, 25 ms window
    nfr = max(0, 1 + (len(x) - win) // hop)
    if nfr < 3:
        raise MediaError("audio shorter than 30 ms")
    idx = np.arange(win)[None, :] + hop * np.arange(nfr)[:, None]
    frames = x[idx] * np.hanning(win).astype(np.float32)[None, :]
    rms = np.sqrt((x[idx] ** 2).mean(axis=1) + 1e-12)
    db = 20 * np.log10(rms + 1e-9)
    spec = np.abs(np.fft.rfft(frames, n=512, axis=1))
    freqs = np.fft.rfftfreq(512, 1 / sr)
    centroid = (spec * freqs[None, :]).sum(1) / (spec.sum(1) + 1e-9)
    flat = np.exp(np.log(spec + 1e-9).mean(1)) / (spec.mean(1) + 1e-9)  # spectral flatness: 1 noise, 0 tone
    flux = np.r_[0, np.maximum(0, np.diff(np.log1p(spec), axis=0)).sum(1)]
    # silence spans
    silent = db < silence_db
    spans, s0 = [], None
    for k, v in enumerate(list(silent) + [False]):
        if v and s0 is None:
            s0 = k
        if not v and s0 is not None:
            if (k - s0) * hop / sr >= 0.3:
                spans.append([round(start + s0 * hop / sr, 2), round(start + k * hop / sr, 2)])
            s0 = None
    # onsets: flux peaks above a moving median threshold, at least 60 ms apart, louder than the silence floor
    med = np.convolve(flux, np.ones(51) / 51, mode="same")
    thr = med * 1.5 + np.percentile(flux, 75) * 0.5 + 1e-6
    onsets = [k for k in range(1, nfr - 1) if flux[k] > thr[k] and flux[k] >= flux[k - 1] and flux[k] >= flux[k + 1] and db[k] > silence_db + 6]
    # events = sounding stretches (not silent), joined across gaps under 0.4 s; each carries the onsets inside it
    active = ~silent
    segs, s0, quiet = [], None, 0
    gap = int(0.4 * sr / hop)
    for k in range(nfr):
        if active[k]:
            if s0 is None:
                s0 = k
            quiet = 0
        elif s0 is not None:
            quiet += 1
            if quiet > gap:
                segs.append((s0, k - quiet + 1)); s0 = None; quiet = 0
    if s0 is not None:
        segs.append((s0, nfr - quiet))
    events = []
    for a_, b_ in segs:
        if (b_ - a_) * hop / sr < 0.03:
            continue
        seg = slice(a_, b_)
        c = float(np.median(centroid[seg]))
        f = float(np.median(flat[seg]))
        d = (b_ - a_) * hop / sr
        ins = [k for k in onsets if a_ - 2 <= k < b_]
        if d < 0.12 and f > 0.3:
            char = "click/impact (short, broadband)"
        elif f < 0.05:
            char = "tonal (pitched: beep, note, whistle, ringing)"
        elif f > 0.4:
            char = "noise-like (hiss, wind, whoosh)"
        else:
            char = "mixed (voice, music or textured sound)"
        clip_here = int((np.abs(x[a_ * hop:b_ * hop + win]) >= 0.999).sum())
        events.append({"t": round(start + a_ * hop / sr, 3), "end": round(start + b_ * hop / sr, 3), "duration_s": round(d, 3),
                       "peak_dbfs": round(float(db[seg].max()), 1), "centroid_hz": round(c), "flatness": round(f, 3),
                       "onsets": [round(start + k * hop / sr, 3) for k in ins][:12], "character": char,
                       **({"clipped_samples": clip_here} if clip_here else {})})
    # speech-likeness: syllable-rate (3-8 Hz) modulation of the 300-3400 Hz band energy
    band = spec[:, (freqs >= 300) & (freqs <= 3400)].sum(1)
    env = band - band.mean()
    mod = np.abs(np.fft.rfft(env))
    mf = np.fft.rfftfreq(len(env), hop / sr)
    syl = float(mod[(mf >= 3) & (mf <= 8)].sum() / (mod[(mf > 0.5) & (mf <= 30)].sum() + 1e-9))
    # spectrogram picture with seconds on the axis
    out_dir.mkdir(parents=True, exist_ok=True)
    S = 20 * np.log10(spec.T[::-1] + 1e-6)
    S = np.clip((S - (S.max() - 80)) / 80, 0, 1)
    W = min(1800, max(400, nfr))
    img = cv2.resize((S * 255).astype(np.uint8), (W, 256), interpolation=cv2.INTER_AREA)
    img = cv2.applyColorMap(img, cv2.COLORMAP_MAGMA)
    lvl = np.full((80, W, 3), 20, np.uint8)
    dbr = np.interp(np.linspace(0, nfr - 1, W), np.arange(nfr), db)
    for xk in range(W):
        hgt = int(np.clip((dbr[xk] + 80) / 80, 0, 1) * 78)
        lvl[80 - hgt:, xk] = (90, 200, 90)
    pic = Image.fromarray(cv2.cvtColor(np.vstack([img, lvl]), cv2.COLOR_BGR2RGB))
    pic = pic.resize((W, 336 + 20))
    full = Image.new("RGB", (W, 356 + 20), (10, 10, 10))
    full.paste(pic, (0, 0))
    dr = ImageDraw.Draw(full)
    font = _font(12)
    ticks = max(1, round(dur / 10))
    for s in np.arange(0, dur + 1e-6, ticks):
        xx = int(s / dur * (W - 1)) if dur else 0
        dr.line([(xx, 356), (xx, 362)], fill=(220, 220, 220))
        dr.text((xx + 2, 360), f"{start + s:.0f}s", fill=(220, 220, 220), font=font)
    for ev in events[:60]:
        for xx in (int((ev["t"] - start) / dur * (W - 1)), int((ev["end"] - start) / dur * (W - 1))):
            dr.line([(xx, 256), (xx, 336)], fill=(255, 220, 0))
    dr.text((4, 2), f"0–{sr//2} Hz (top = high); green = level dBFS; yellow = event start/end", fill=(255, 255, 255), font=font)
    spath = out_dir / f"{path.stem}-spectrogram-{int(start*1000)}.png"
    full.save(spath)
    asr = None
    if speech == "yes" or (speech == "auto" and any(e["character"].startswith("mixed") for e in events)):
        try:
            asr = transcribe(path, out_dir, language, start=start, end=end)
        except MediaError as exc:
            asr = {"error": str(exc)}
    return {"path": str(path), "duration_s": round(dur, 3), "native_sample_rate": native_sr,
            "channels": a_streams[0].get("channels"), "peak_dbfs": round(_db(peak), 2),
            "rms_dbfs": round(_db(float(np.sqrt((x ** 2).mean()))), 2), "clipped_samples": clip_runs,
            "dc_offset": dc, "silence_spans_s": spans[:50], "silence_share": round(float(silent.mean()), 3),
            "events": events[:80], "event_count": len(events), "speech_likeness": round(syl, 3),
            "speech_hint": "likely speech present" if syl > 0.35 and not all(e["character"].startswith("tonal") for e in events) else "no clear speech rhythm",
            "spectrogram": spath.as_posix(), **({"speech": asr} if asr else {"speech": "not transcribed (no voice-like event; speech=\"yes\" forces it)"}),
            "method": "ffmpeg decode → 16 kHz mono; 25 ms frames / 10 ms hop; onsets = spectral-flux peaks; character from duration, spectral flatness and centroid (a heuristic, not a sound-recognition model)",
            "notes": ([f"{clip_runs} clipped sample(s) (|x| ≥ 0.999)"] if clip_runs else []) + ([f"DC offset {dc}"] if any(abs(v) > 0.01 for v in dc) else [])
                     + ([f"only {MAX_AUDIO_S // 60} min from {start:g} s were analysed; pass start/end for the rest"] if capped else [])}


# ---------------------------------------------------------------------------------------------------------- A/V sync
def av_sync(path: Path, max_offset: float = 1.0) -> dict:
    """Estimate how far sound runs ahead/behind picture: cross-correlates the audio onset envelope with the
    picture's change envelope, and pairs sharp visual events with the nearest sound onset."""
    path = Path(path).expanduser().resolve()
    meta = probe(path)
    if meta["kind"] != "video" or not any(s["type"] == "audio" for s in meta.get("streams", [])) or not any(s["type"] == "video" for s in meta.get("streams", [])):
        raise MediaError(f"{path}: av_sync needs a video with a sound track ({meta['kind']})")
    v = [s for s in meta["streams"] if s["type"] == "video"][0]
    fps = v.get("fps") or 25
    # visual envelope: onsets of change (frame difference rising) plus abrupt changes of where things move
    # (a bounce, a hit, a stop: the moving region's velocity changes), both per frame at 160 px
    vis, prev, cen = [], None, []
    for i, t, fr in iter_frames(path, "video", 160):
        g = cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY).astype(np.int16)
        if prev is None:
            vis.append((t, 0.0)); cen.append(None)
        else:
            d = np.abs(g - prev)
            vis.append((t, float(d.mean())))
            m = d > 12
            if m.sum() > 4:
                ys, xs = np.nonzero(m)
                cen.append((xs.mean() / g.shape[1], ys.mean() / g.shape[0]))
            else:
                cen.append(None)
        prev = g
    vt = np.array([a_ for a_, _ in vis])
    vv = np.array([b_ for _, b_ in vis])
    onset = np.maximum(0, np.r_[0, np.diff(vv)])
    acc = np.zeros(len(vt))
    for k in range(2, len(cen)):
        if cen[k] and cen[k - 1] and cen[k - 2]:
            v1 = np.subtract(cen[k - 1], cen[k - 2]); v2 = np.subtract(cen[k], cen[k - 1])
            acc[k - 1] = float(np.linalg.norm(v2 - v1))  # centroids are of frame pairs: the turn is at the middle frame
    def zn(a_):  # robust z: median and MAD, so the ordinary level, not the outliers, sets the scale
        m_ = float(np.median(a_)); d_ = float(np.median(np.abs(a_ - m_)))
        return (a_ - m_) / (1.4826 * d_ + 1e-3 * (float(np.abs(a_).max()) + 1e-9))
    # capped so one flash or cut cannot outweigh every ordinary event
    vv = np.minimum(np.maximum(zn(onset), 0), 4) + np.minimum(np.maximum(zn(acc), 0), 4)
    sr, hop = 16000, 160
    x = load_audio(path, sr)
    nfr = max(0, 1 + (len(x) - 400) // hop)
    idx = np.arange(400)[None, :] + hop * np.arange(nfr)[:, None]
    spec = np.abs(np.fft.rfft(x[idx] * np.hanning(400)[None, :], n=512, axis=1))
    flux = np.r_[0, np.maximum(0, np.diff(np.log1p(spec), axis=0)).sum(1)]
    at = np.arange(nfr) * hop / sr
    grid = np.arange(0, max(vt.max(), at.max()), 1 / fps)
    A = np.interp(grid, at, flux)
    V = np.interp(grid, vt, vv)
    A = np.minimum(zn(A), 4)
    V = np.minimum(zn(V), 4)
    L = max(0, min(int(max_offset * fps), len(V) - 2))   # a lag longer than the clip has nothing to compare (review)
    best, corr = 0, []
    for lag in range(-L, L + 1):
        a_, v_ = (A[lag:], V[:len(V) - lag]) if lag >= 0 else (A[:lag], V[-lag:])
        if len(a_) == 0 or len(v_) == 0:
            continue
        c = float((a_[:len(v_)] * v_[:len(a_)]).mean())
        if np.isfinite(c):
            corr.append((lag, c))
    if not corr:
        raise MediaError("the clip is too short to line sound up with picture")
    lag, c = max(corr, key=lambda p: p[1])
    cs = sorted(v for _, v in corr)
    confidence = (c - float(np.median(cs))) / (float(np.std(cs)) + 1e-9)
    # pair visual hits and sound onsets
    vpk = [float(grid[k]) for k in range(1, len(V) - 1) if V[k] > 2.0 and V[k] >= V[k - 1] and V[k] >= V[k + 1]]
    apk = [float(grid[k]) for k in range(1, len(A) - 1) if A[k] > 2.0 and A[k] >= A[k - 1] and A[k] >= A[k + 1]]
    def collapse(ts_):  # one event per burst: peaks closer than 3 frames are the same event
        out_ = []
        for t_ in ts_:
            if not out_ or t_ - out_[-1] > 2.5 / fps:
                out_.append(t_)
        return out_
    vpk, apk = collapse(vpk), collapse(apk)
    # one-to-one pairing around the correlation lag, closest pairs first
    cand = sorted(((abs(a_ - v_ - lag / fps), v_, a_) for v_ in vpk for a_ in apk if abs(a_ - v_) <= max_offset), key=lambda c_: c_[0])
    used_v, used_a, pairs = set(), set(), []
    for _, v_, a_ in cand:
        if v_ not in used_v and a_ not in used_a:
            used_v.add(v_); used_a.add(a_)
            pairs.append({"visual_t": round(v_, 3), "sound_t": round(a_, 3), "sound_minus_picture_ms": round((a_ - v_) * 1000)})
    pairs.sort(key=lambda p_: p_["visual_t"])
    unpaired_v = [round(v_, 3) for v_ in vpk if v_ not in used_v]
    unpaired_a = [round(a_, 3) for a_ in apk if a_ not in used_a]
    xoff = lag / fps
    diffs = [p_["sound_minus_picture_ms"] / 1000 for p_ in pairs]
    if len(diffs) >= 3:
        off, basis = float(np.median(diffs)), f"median of {len(diffs)} paired events (cross-correlation says {xoff*1000:+.0f} ms)"
    else:
        off, basis = xoff, "cross-correlation (fewer than 3 paired events)"
    if len(diffs) < 3 and confidence <= 4:
        # too little to go on: no number presented as a measurement (2026-12-06 review)
        return {"path": str(path), "fps": fps, "offset_s": None, "meaning": "not measurable: too few sharp events in sound or picture",
                "weak_guess_s": round(off, 3), "confidence_z": round(confidence, 2), "pairs": pairs[:30],
                "visual_hits_without_sound": unpaired_v[:30], "sounds_without_visual_hit": unpaired_a[:30]}
    return {"path": str(path), "fps": fps, "offset_s": round(off, 3), "basis": basis,
            "meaning": ("sound comes after the picture" if off > 0 else "sound comes before the picture" if off < 0 else "aligned") + f" by {abs(off)*1000:.0f} ms",
            "confidence_z": round(confidence, 2), "confidence": "usable" if confidence > 4 else "weak: too few sharp events in sound or picture",
            "pairs": pairs[:30], "visual_hits_without_sound": unpaired_v[:30], "sounds_without_visual_hit": unpaired_a[:30],
            "method": "cross-correlation of the audio spectral-flux envelope with the picture's change onsets and the moving region's velocity changes (bounces, hits, stops), ±max_offset; resolution one frame. Co-occurrence, not proof of cause"}
