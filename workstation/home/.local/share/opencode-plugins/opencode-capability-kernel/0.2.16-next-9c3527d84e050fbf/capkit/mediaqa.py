"""Deterministic audit of a rendered video: every frame and every audio sample, not a sample of them.

Video: each frame decoded at a small working size; per frame mean/std luma, difference to the previous frame and a
perceptual hash. From these: black spans, frozen spans, scene cuts, duplicate runs. Audio: decoded to float PCM;
EBU R128 integrated loudness and true peak (ffmpeg ebur128), per-channel peak, clipped samples, silent spans,
loudness over time. Against an expected timeline (edit points, spans that must have picture or sound) the report
says where the output disagrees with the edit. Evidence frames (first, last, each shot, around each cut, each
subtitle change) are written as labelled PNGs and one contact sheet for a person or a vision model to look at.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

FONT = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"


def probe(path: str, ffprobe: str = "/usr/bin/ffprobe") -> dict:
    r = subprocess.run([ffprobe, "-v", "error", "-print_format", "json", "-show_streams", "-show_format", "-count_packets", path],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {r.stderr[:300]}")
    j = json.loads(r.stdout)
    v = next((s for s in j["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in j["streams"] if s["codec_type"] == "audio"), None)

    def rate(x):
        if not x or x == "0/0":
            return None
        n, d = x.split("/")
        return round(int(n) / int(d), 4)
    return {"duration": float(j["format"].get("duration", 0)), "size_bytes": int(j["format"].get("size", 0)),
            "format": j["format"].get("format_name"), "bit_rate": int(j["format"].get("bit_rate", 0) or 0),
            "video": v and {"codec": v["codec_name"], "profile": v.get("profile"), "width": v["width"], "height": v["height"],
                            "fps": rate(v.get("avg_frame_rate")) or rate(v.get("r_frame_rate")), "pix_fmt": v.get("pix_fmt"),
                            "frames": int(v.get("nb_read_packets") or v.get("nb_frames") or 0)},
            "audio": a and {"codec": a["codec_name"], "sample_rate": int(a["sample_rate"]), "channels": a["channels"],
                            "layout": a.get("channel_layout"), "packets": int(a.get("nb_read_packets") or 0)},
            "streams": len(j["streams"])}


def video_frames(path: str, fps: float, w: int = 160, h: int = 90, ffmpeg: str = "/usr/bin/ffmpeg"):
    """Yield (index, gray uint8 h×w) for every frame, decoded once."""
    p = subprocess.Popen([ffmpeg, "-v", "error", "-i", path, "-map", "0:v:0", "-vf", f"scale={w}:{h}:flags=area",
                          "-pix_fmt", "gray", "-f", "rawvideo", "-"], stdout=subprocess.PIPE)
    n = w * h
    i = 0
    try:
        while True:
            buf = p.stdout.read(n)
            if len(buf) < n:
                break
            yield i, np.frombuffer(buf, dtype=np.uint8).reshape(h, w)
            i += 1
    finally:
        p.stdout.close()
        p.wait()


def dhash(g: np.ndarray) -> int:
    small = np.asarray(Image.fromarray(g).resize((9, 8), Image.Resampling.BILINEAR), dtype=np.int16)
    bits = (small[:, 1:] > small[:, :-1]).flatten()
    return int("".join("1" if b else "0" for b in bits), 2)


def spans(mask: np.ndarray, min_len: int) -> list[tuple[int, int]]:
    out, start = [], None
    for i, m in enumerate(list(mask) + [False]):
        if m and start is None:
            start = i
        elif not m and start is not None:
            if i - start >= min_len:
                out.append((start, i))
            start = None
    return out


def analyze_video(path: str, fps: float, *, ffmpeg="/usr/bin/ffmpeg", black_luma=18.0, black_std=6.0, freeze_diff=0.6,
                  freeze_min_s=1.0, cut_diff=28.0) -> dict:
    means, stds, diffs, hashes, lagd = [], [], [], [], []
    prev = None
    lag = max(1, int(round(fps * 0.5)))  # a slow pan moves little per frame but clearly over half a second
    ring = []
    for i, g in video_frames(path, fps, ffmpeg=ffmpeg):
        gf = g.astype(np.float32)
        means.append(float(gf.mean()))
        stds.append(float(gf.std()))
        diffs.append(float(np.abs(gf - prev).mean()) if prev is not None else 0.0)
        lagd.append(float(np.abs(gf - ring[0]).mean()) if len(ring) == lag else 0.0)
        ring = (ring + [gf])[-lag:]
        hashes.append(dhash(g))
        prev = gf
    n = len(means)
    if n == 0:
        return {"frames": 0}
    means, stds, diffs, lagd = np.array(means), np.array(stds), np.array(diffs), np.array(lagd)
    black = (means < black_luma) & (stds < black_std)
    # static frame to frame AND over half a second: a real slow pan is not "frozen" (2026-11-08: review of a span the
    # model called a slow pan measured zero displacement at full resolution; the finding now carries the numbers)
    frozen = np.concatenate([[False], (diffs[1:] < freeze_diff) & ((lagd[1:] < 2 * freeze_diff) | (np.arange(1, n) < lag))])
    # a cut: a frame much more different from its predecessor than its neighbours are (robust to motion)
    cuts = []
    for i in range(1, n):
        local = np.median(diffs[max(1, i - 5):min(n, i + 6)])
        if diffs[i] > cut_diff and diffs[i] > 3 * max(local, 1.0):
            cuts.append(i)
    fr = lambda f: round(f / fps, 3)
    bl = spans(black, max(1, int(0.1 * fps)))
    fz = spans(frozen, max(2, int(freeze_min_s * fps)))
    dup = sum(1 for i in range(1, n) if hashes[i] == hashes[i - 1] and diffs[i] < 0.05)
    return {"frames": n, "duration_s": fr(n), "mean_luma": round(float(means.mean()), 1),
            "black_frames": int(black.sum()), "black_spans": [{"start": fr(a), "end": fr(b), "frames": b - a} for a, b in bl],
            "frozen_spans": [{"start": fr(a), "end": fr(b), "frames": b - a, "max_change_per_frame": round(float(diffs[a:b].max()), 3),
                              "max_change_per_half_second": round(float(lagd[a:b].max()), 3)} for a, b in fz],
            "cuts": [{"frame": c, "time": fr(c), "diff": round(float(diffs[c]), 1)} for c in cuts],
            "exact_repeat_frames": dup, "_means": means, "_diffs": diffs, "_black": black}


def analyze_audio(path: str, *, ffmpeg="/usr/bin/ffmpeg", sr=48000, silence_db=-50.0, silence_min_s=0.5) -> dict:
    r = subprocess.run([ffmpeg, "-v", "error", "-i", path, "-map", "0:a:0", "-ac", "2", "-ar", str(sr), "-f", "f32le", "-"],
                       capture_output=True, timeout=600)
    if r.returncode != 0 or not r.stdout:
        return {"present": False, "error": r.stderr.decode(errors="replace")[:300]}
    x = np.frombuffer(r.stdout, dtype=np.float32).reshape(-1, 2)
    peak = np.abs(x).max(axis=0)
    clipped = int((np.abs(x) >= 0.999).sum())
    win = int(sr * 0.1)
    nwin = len(x) // win
    rms = np.sqrt((x[:nwin * win].reshape(nwin, win, 2) ** 2).mean(axis=(1, 2)) + 1e-12)
    db = 20 * np.log10(rms)
    silent = spans(db < silence_db, int(silence_min_s / 0.1))
    loud = subprocess.run([ffmpeg, "-v", "info", "-nostats", "-i", path, "-map", "0:a:0", "-af", "ebur128=peak=true", "-f", "null", "-"],
                          capture_output=True, text=True, timeout=600).stderr
    summ = loud[loud.rfind("Summary:"):] if "Summary:" in loud else ""

    def grab(label):
        m = re.search(label + r":\s+(-?[\d.]+|-inf)", summ)
        return None if not m or m.group(1) == "-inf" else float(m.group(1))
    per_s = [round(float(v), 1) for v in 20 * np.log10(np.sqrt((x[:len(x) // sr * sr].reshape(-1, sr, 2) ** 2).mean(axis=(1, 2)) + 1e-12))]
    return {"present": True, "duration_s": round(len(x) / sr, 3), "peak_dbfs": [round(20 * math.log10(max(p, 1e-9)), 2) for p in peak],
            "clipped_samples": clipped, "integrated_lufs": grab("I"), "loudness_range_lu": grab("LRA"),
            "true_peak_dbtp": grab("Peak"), "silent_spans": [{"start": round(a * 0.1, 2), "end": round(b * 0.1, 2)} for a, b in silent],
            "rms_db_per_second": per_s, "_db": db}


def label_frame(path: str, t: float, out: Path, label: str, *, ffmpeg="/usr/bin/ffmpeg", width=640) -> str:
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", path, "-frames:v", "1", "-vf", f"scale={width}:-2", str(out)],
                   capture_output=True, timeout=120)
    if not out.exists():
        return ""
    try:  # ffmpeg can leave an empty or partial file when it cannot decode at t (2026-11-11: INTERNAL on frames/0000.000.png)
        im = Image.open(out).convert("RGB")
    except (OSError, ValueError):
        out.unlink(missing_ok=True)
        return ""
    d = ImageDraw.Draw(im)
    try:
        f = ImageFont.truetype(FONT, 20)
    except OSError:
        f = ImageFont.load_default()
    d.rectangle([0, 0, im.width, 28], fill=(0, 0, 0))
    d.text((6, 2), f"{t:7.3f}s  {label}", fill=(255, 230, 80), font=f)
    im.save(out)
    return str(out)


def contact_sheet(frames: list[str], out: Path, cols: int = 4) -> str:
    ims = [Image.open(f) for f in frames if f]
    if not ims:
        return ""
    w, h = ims[0].size
    rows = math.ceil(len(ims) / cols)
    sheet = Image.new("RGB", (cols * w, rows * h), (30, 30, 30))
    for i, im in enumerate(ims):
        sheet.paste(im.resize((w, h)), ((i % cols) * w, (i // cols) * h))
    sheet.save(out)
    return str(out)


def audit(path: str, out_dir: Path, *, expect: dict | None = None, timeline: dict | None = None, ffmpeg="/usr/bin/ffmpeg",
          ffprobe="/usr/bin/ffprobe", max_evidence=40, sources: dict | None = None, pr: dict | None = None) -> dict:
    """expect: {width,height,fps,min_duration,max_duration,vcodec,acodec,min_lufs,max_lufs,max_true_peak,audio_required}
    timeline: {"edit_points":[sec], "picture":[[a,b],...], "sound":[[a,b],...], "subtitles":[{start,end,text}],
               "scenes":[{start,end,label}]}
    sources: per expect key, where the value came from ({"from": "caller"|"timeline_media"|...}); "default": True marks
    a value nobody chose (a project's creation default): a mismatch with it is a warning with cause default_expectation,
    not an error. pr: the probe of `path`, when the caller already has it."""
    expect, timeline, sources = expect or {}, timeline or {}, sources or {}
    out_dir.mkdir(parents=True, exist_ok=True)
    pr = pr or probe(path, ffprobe)
    findings = []

    def add(sev, code, msg, t=None, **more):
        findings.append({"severity": sev, "code": code, "message": msg, "time": t, **more})

    def spec(code, key, msg, expected, actual):
        src = sources.get(key) or {}
        more = {"expected": expected, "actual": actual, **({"expected_from": src["from"]} if src.get("from") else {})}
        if src.get("default"):
            add("warning", code, f"{msg} — the expectation is the project's default profile, which nothing in the project chose and no "
                "media confirms; set the profile, or pass expect, if this matters", cause="default_expectation", **more)
        else:
            add("error", code, msg + (f" (expected from {src['from'].replace('_', ' ')})" if src.get("from") else ""), **more)
    v, a = pr["video"], pr["audio"]
    if not v:
        add("error", "NO_VIDEO", "no video stream")
        return {"pass": False, "probe": pr, "findings": findings}
    for k, actual in (("width", v["width"]), ("height", v["height"]), ("vcodec", v["codec"])):
        if expect.get(k) is not None and expect[k] != actual:
            spec("SPEC_" + k.upper(), k, f"{k} is {actual}, expected {expect[k]}", expect[k], actual)
    if expect.get("fps") and abs((v["fps"] or 0) - expect["fps"]) > 0.01:
        spec("SPEC_FPS", "fps", f"fps {v['fps']}, expected {expect['fps']}", expect["fps"], v["fps"])
    lo, hi = expect.get("min_duration"), expect.get("max_duration")
    if lo is not None and pr["duration"] < lo or hi is not None and pr["duration"] > hi:
        spec("SPEC_DURATION", "min_duration" if lo is not None and pr["duration"] < lo else "max_duration",
             f"duration {pr['duration']:.2f}s outside [{lo}, {hi}]", [lo, hi], round(pr["duration"], 3))
    if expect.get("acodec") and (not a or a["codec"] != expect["acodec"]):
        spec("SPEC_ACODEC", "acodec", f"audio codec {a and a['codec']}, expected {expect['acodec']}", expect["acodec"], a and a["codec"])
    fps = v["fps"] or 30
    va = analyze_video(path, fps, ffmpeg=ffmpeg)
    if abs(va["frames"] - round(pr["duration"] * fps)) > 2:
        add("warning", "FRAME_COUNT", f"decoded {va['frames']} frames, container says {pr['duration']:.3f}s × {fps}")
    au = analyze_audio(path, ffmpeg=ffmpeg) if a else {"present": False}
    if expect.get("audio_required", True) and not au.get("present"):
        src = (sources.get("audio_required") or {}).get("from")
        add("error", "NO_AUDIO", "no decodable audio" + (f" (audio expected from {src.replace('_', ' ')})" if src else ""),
            **({"expected_from": src} if src else {}))
    if au.get("present"):
        if au["clipped_samples"] > 0:
            add("error", "AUDIO_CLIPPING", f"{au['clipped_samples']} samples at full scale")
        tp = au.get("true_peak_dbtp")
        if tp is not None and tp > expect.get("max_true_peak", -1.0):
            add("error", "TRUE_PEAK", f"true peak {tp} dBTP > {expect.get('max_true_peak', -1.0)}")
        lu = au.get("integrated_lufs")
        if lu is not None and not (expect.get("min_lufs", -24) <= lu <= expect.get("max_lufs", -10)):
            add("warning", "LOUDNESS", f"integrated loudness {lu} LUFS outside [{expect.get('min_lufs', -24)}, {expect.get('max_lufs', -10)}]")
    # against the edit
    means, black = va["_means"], va["_black"]
    for s, e in timeline.get("picture", []):
        a_, b_ = int(s * fps), min(va["frames"], int(e * fps))
        if b_ > a_:
            frac = float(black[a_:b_].mean())
            if frac > 0.5:
                add("error", "PICTURE_MISSING", f"{frac:.0%} of {s:.2f}-{e:.2f}s is black but the edit has picture there", s)
    if au.get("present"):
        db = au["_db"]
        for s, e in timeline.get("sound", []):
            a_, b_ = int(s * 10), min(len(db), int(e * 10))
            if b_ > a_ and float((db[a_:b_] < -50).mean()) > 0.5:
                add("error", "SOUND_MISSING", f"{s:.2f}-{e:.2f}s is silent but the edit has sound there", s)
    edits = sorted(set(round(x, 3) for x in timeline.get("edit_points", [])))
    cut_times = [c["time"] for c in va["cuts"]]
    unexplained = [c for c in cut_times if not any(abs(c - e) <= 3 / fps for e in edits)] if edits else []
    if edits and unexplained:
        add("warning", "UNEXPECTED_CUTS", f"{len(unexplained)} hard cuts not at an edit point: {unexplained[:8]}")
    for f in va["frozen_spans"]:
        if f["end"] - f["start"] >= expect.get("max_freeze_s", 3.0):
            add("warning", "FROZEN", f"picture static {f['start']}-{f['end']}s (largest mean change: {f['max_change_per_frame']} per frame, "
                f"{f['max_change_per_half_second']} over 0.5 s, on a 0-255 scale at 160x90; a visible pan or zoom measures well above 1)", f["start"])
    for bspan in va["black_spans"]:
        inside = any(s <= bspan["start"] < e for s, e in timeline.get("picture", []))
        if inside or not timeline.get("picture"):
            if bspan["end"] - bspan["start"] > 0.5:
                add("warning" if not inside else "error", "BLACK", f"black {bspan['start']}-{bspan['end']}s", bspan["start"])
    # evidence frames
    times = [(0.0, "first frame"), (max(0.0, pr["duration"] - 1.5 / fps), "last frame")]
    for sc in timeline.get("scenes", []):
        times.append(((sc["start"] + sc["end"]) / 2, f"scene: {sc.get('label', '')}"))
    for c in va["cuts"][:20]:
        times += [(max(0, c["time"] - 0.25), "before cut"), (c["time"] + 0.25, "after cut")]
    for sub in timeline.get("subtitles", [])[:20]:
        times.append((sub["start"] + 0.2, f"subtitle: {sub['text'][:24]}"))
    seen, ev = set(), []
    for t, lab in sorted(times):
        key = round(t, 1)
        if key in seen or len(ev) >= max_evidence:
            continue
        seen.add(key)
        ev.append(label_frame(path, t, out_dir / "frames" / f"{t:08.3f}.png", lab, ffmpeg=ffmpeg))
    sheet = contact_sheet([e for e in ev if e], out_dir / "contact.png")
    for k in ("_means", "_diffs", "_black"):
        va.pop(k, None)
    au.pop("_db", None)
    errors = sum(1 for f in findings if f["severity"] == "error")
    rep = {"pass": errors == 0, "errors": errors, "warnings": len(findings) - errors, "probe": pr, "video": va, "audio": au,
           "findings": findings, "evidence_frames": [e for e in ev if e], "contact_sheet": sheet}
    (out_dir / "report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1))
    return rep
