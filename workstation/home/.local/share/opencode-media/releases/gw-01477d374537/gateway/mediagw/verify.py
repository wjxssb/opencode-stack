"""Did an edit really produce what was asked? Measured facts about a media file, and before/after differences.

A file existing proves nothing about its content (a cut can be black, a mix silent, a dub a second late). This measures
on the CPU, from the bytes:
- streams: duration, codecs, picture size and rate, sample rate and channels;
- picture: black stretches (blackdetect), frozen stretches (freezedetect), scene cuts;
- sound: silent stretches (silencedetect), loudness (EBU R128), true peak, clipped samples, noise floor;
- sync: the offset between sound onsets and picture changes (cross-correlation of the two envelopes, with how sharp
  the peak is: talking heads give weak peaks, claps and hits strong ones);
- before/after: the same measures on two files, side by side, with the differences.
`check(expect, facts)` turns a caller's expectations into PASS / FAIL / UNMEASURED with the measured value, so "done"
can be said only with a value behind it.
"""
from __future__ import annotations

import json
import re
import subprocess

import numpy as np

from . import features

VERSION = "verify-1"  # bump when a measurement changes: kept facts are keyed by it


def probe(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration,size,format_name:stream=index,codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels,duration",
                        "-of", "json", path], capture_output=True, text=True, timeout=120)
    if p.returncode:
        raise ValueError(f"not a readable media file: {p.stderr.strip()[:200]}")
    d = json.loads(p.stdout)
    fmt = d.get("format") or {}
    v = [s for s in d.get("streams", []) if s.get("codec_type") == "video" and s.get("codec_name") not in ("png", "mjpeg")]
    a = [s for s in d.get("streams", []) if s.get("codec_type") == "audio"]

    def rate(r):
        try:
            n, m = r.split("/")
            return round(float(n) / float(m), 3) if float(m) else None
        except (ValueError, AttributeError):
            return None
    return {"duration_s": round(float(fmt.get("duration") or 0), 3), "bytes": int(fmt.get("size") or 0), "container": fmt.get("format_name"),
            "video": [{"codec": s.get("codec_name"), "size": [s.get("width"), s.get("height")], "fps": rate(s.get("r_frame_rate")),
                       "duration_s": float(s["duration"]) if s.get("duration") else None} for s in v],
            "audio": [{"codec": s.get("codec_name"), "rate": int(s.get("sample_rate") or 0), "channels": s.get("channels"),
                       "duration_s": float(s["duration"]) if s.get("duration") else None} for s in a]}


def _spans(err, start_key, end_key, total):
    starts = [float(x) for x in re.findall(start_key + r":\s*([-\d.]+)", err)]
    ends = [float(x) for x in re.findall(end_key + r":\s*([-\d.]+)", err)]
    out = []
    for k, s in enumerate(starts):
        e = ends[k] if k < len(ends) else total
        out.append([round(max(0.0, s), 2), round(min(e, total), 2)])
    return out


def picture_sound(path, info, timeout=3600):
    """Black, frozen and silent stretches, scene cuts, loudness, peak, clipping and noise floor of the whole file."""
    total = info["duration_s"]
    out = {}
    if info["video"]:
        err = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-map", "0:v:0", "-vf",
                              "fps=8,scale=320:-2,blackdetect=d=0.25:pix_th=0.10,freezedetect=n=0.003:d=0.75,"
                              "select='gt(scene,0.30)',showinfo", "-f", "null", "-"],
                             capture_output=True, text=True, timeout=timeout).stderr
        out["black"] = [[round(float(a), 2), round(float(b), 2)] for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", err)]
        out["frozen"] = _spans(err, r"freeze_start", r"freeze_end", total)
        out["scene_cuts"] = [round(float(t), 2) for t in re.findall(r"pts_time:([\d.]+)", err)][:500]
    if info["audio"]:
        err = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-map", "0:a:0", "-af",
                              "silencedetect=n=-50dB:d=0.5,astats=metadata=0:measure_overall=Peak_level+Noise_floor+Number_of_samples:measure_perchannel=none",
                              "-f", "null", "-"], capture_output=True, text=True, timeout=timeout).stderr
        out["silent"] = _spans(err, r"silence_start", r"silence_end", total)
        g = lambda k: (re.findall(k + r":\s*(-?[\d.]+|-inf)", err) or [None])[-1]  # noqa: E731
        peak, floor = g("Peak level dB"), g("Noise floor dB")
        out["peak_dbfs"] = float(peak) if peak not in (None, "-inf") else None
        out["astats_noise_floor_dbfs"] = float(floor) if floor not in (None, "-inf") else None
        try:
            out["noise_floor_dbfs"] = spectral_noise_floor(path)
        except Exception:  # noqa: BLE001
            out["noise_floor_dbfs"] = None
        try:
            x, rate = features.decode(path, 0, None, 0)
            out["clipped_samples"] = int((np.abs(x) >= 0.999).sum())
            out["clipped_share"] = round(float(out["clipped_samples"] / max(1, x.size)), 6)
        except Exception:  # noqa: BLE001 - clipping unmeasured is said by its absence
            pass
        out.update(features.loudness(path))
    return out


def _motion_envelope(path, fps=25, size=(64, 36), seconds=None):
    args = ["ffmpeg", "-hide_banner", "-nostats", "-i", path]
    if seconds:
        args[3:3] = ["-t", str(seconds)]
    args += ["-map", "0:v:0", "-vf", f"fps={fps},scale={size[0]}:{size[1]},format=gray", "-f", "rawvideo", "-"]
    raw = subprocess.run(args, capture_output=True, timeout=1800).stdout
    n = len(raw) // (size[0] * size[1])
    if n < 4:
        return None
    f = np.frombuffer(raw[: n * size[0] * size[1]], dtype=np.uint8).reshape(n, -1).astype(np.float32)
    d = np.abs(np.diff(f, axis=0)).mean(axis=1)
    return np.concatenate([[0.0], d])


def _audio_envelope(path, fps=25, seconds=None):
    x, rate = features.decode(path, 0, seconds, 0, max_rate=16000)
    mono = x.mean(axis=1)
    hop = int(rate / fps)
    n = len(mono) // hop
    if n < 4:
        return None
    mono = np.concatenate([np.zeros(hop // 2, dtype=mono.dtype), mono])  # window i centred on frame i's time
    frames = mono[: n * hop].reshape(n, hop)
    e = np.log1p(100 * np.sqrt((frames ** 2).mean(axis=1)))
    return np.maximum(0.0, np.diff(e, prepend=e[0]))


def av_sync(path, max_offset_s=1.0, seconds=600, fps=25):
    """Offset of sound against picture: positive means the sound comes late. Found as the lag that best lines up
    sound onsets with picture changes; `sharpness` is how far that peak stands above the others (below ~2 the content
    has no clear events to line up, and the offset is not trustworthy)."""
    v = _motion_envelope(path, fps=fps, seconds=seconds)
    a = _audio_envelope(path, fps=fps, seconds=seconds)
    if v is None or a is None:
        return {"note": "needs both picture and sound"}
    n = min(len(v), len(a))
    v, a = v[:n] - v[:n].mean(), a[:n] - a[:n].mean()
    v /= v.std() + 1e-9
    a /= a.std() + 1e-9
    # events that repeat would line up at every multiple of their spacing: search only within half the shortest
    # spacing between picture events (and never beyond max_offset_s)
    peaks = np.where((v[1:-1] > v[:-2]) & (v[1:-1] >= v[2:]) & (v[1:-1] > 2.0))[0]
    events = [p for k, p in enumerate(peaks) if k == 0 or p - peaks[k - 1] > 0.3 * fps]  # a flash on and off is one event
    spacing = int(np.median(np.diff(events))) if len(events) > 2 else n
    # a sound starts an event; the picture's later changes in the same event (a flash going off, a cut settling)
    # would line up as well as its start, so only the start of each picture event is kept
    keep = np.zeros_like(v)
    for p in events:
        keep[p + 1] = v[p + 1]
    if len(events) > 2:
        v = keep - keep.mean()
        v /= v.std() + 1e-9
    L = int(min(max_offset_s * fps, max(2, spacing // 2 - 1)))
    lags = np.arange(-L, L + 1)
    cc = np.array([(a[max(0, k):n + min(0, k)] * v[max(0, -k):n - max(0, k)]).mean() for k in lags])
    i = int(np.argmax(cc))
    frac = 0.0
    if 0 < i < len(cc) - 1:  # parabolic refinement between frames
        den = cc[i - 1] - 2 * cc[i] + cc[i + 1]
        frac = float(0.5 * (cc[i - 1] - cc[i + 1]) / den) if den else 0.0
    others = np.delete(cc, range(max(0, i - 2), min(len(cc), i + 3)))
    sharp = float((cc[i] - others.mean()) / (others.std() + 1e-9)) if len(others) > 3 else 0.0
    return {"offset_ms": int(round((lags[i] + frac) * 1000 / fps)), "sharpness": round(sharp, 2), "correlation": round(float(cc[i]), 3),
            "trustworthy": bool(sharp >= 2.5 and cc[i] > 0.2), "resolution_ms": int(1000 / fps), "searched_ms": int(L * 1000 / fps),
            "seconds_used": round(n / fps, 1)}


def spectral_noise_floor(path, seconds=600):
    """Broadband noise lifts every frequency; tones and voices occupy a few. The 20th percentile of the long-term
    spectrum between 100 Hz and 8 kHz (dBFS per bin) is therefore a noise floor that a denoiser should lower."""
    x, rate = features.decode(path, 0, seconds, 0, max_rate=32000)
    mono = x.mean(axis=1)
    n = 4096
    if len(mono) < n * 4:
        return None
    k = len(mono) // n
    frames = mono[: k * n].reshape(k, n) * np.hanning(n)[None, :]
    p = (np.abs(np.fft.rfft(frames, axis=1)) ** 2).mean(axis=0) / (n / 2) ** 2
    f = np.fft.rfftfreq(n, 1.0 / rate)
    band = p[(f >= 100) & (f <= min(8000, rate / 2 - 1))]
    return round(float(10 * np.log10(np.percentile(band, 20) + 1e-20)), 2)


def facts(path, sync=True):
    info = probe(path)
    out = {"path": path, **info, **picture_sound(path, info)}
    if sync and info["video"] and info["audio"]:
        out["av_sync"] = av_sync(path)
    if info["audio"]:
        try:
            x, rate = features.decode(path, 0, min(info["duration_s"], 600), 0)
            from . import dsp
            ev = dsp.analyse(x, rate)
            out["sound"] = {"register_energy_share": ev["timbre"]["register_energy_share"], "harmonic_share": ev["timbre"]["harmonic_share"],
                            "tempo_candidates": ev["rhythm"].get("tempo_candidates"), "key_candidates": ev.get("key_candidates")}
        except Exception:  # noqa: BLE001
            pass
    return out


def diff(before, after):
    """What changed from one file to the other, on the measures both have."""
    d = {}
    for k in ("duration_s", "integrated_lufs", "true_peak_dbfs", "peak_dbfs", "noise_floor_dbfs", "range_lu", "clipped_share"):
        if before.get(k) is not None and after.get(k) is not None:
            d[k] = {"before": before[k], "after": after[k], "change": round(after[k] - before[k], 4)}
    for k in ("black", "frozen", "silent", "scene_cuts"):
        if k in before or k in after:
            d[k + "_count"] = {"before": len(before.get(k) or []), "after": len(after.get(k) or [])}
    rb, ra = (before.get("sound") or {}).get("register_energy_share"), (after.get("sound") or {}).get("register_energy_share")
    if rb and ra:
        d["register_energy_share_change"] = {k: round(ra.get(k, 0) - rb.get(k, 0), 4) for k in ra}
    return d


def _total(spans):
    return round(sum(b - a for a, b in spans or []), 2)


def check(expect, f, d=None):
    """Expectations -> verdicts. Each verdict carries the measured value; UNMEASURED when the file cannot say."""
    out = []

    def put(name, ok, measured, want):
        out.append({"expect": name, "verdict": "UNMEASURED" if ok is None else ("PASS" if ok else "FAIL"), "measured": measured, "wanted": want})

    for k, want in (expect or {}).items():
        if k == "duration_s":
            lo, hi = want if isinstance(want, list) else (want - 0.5, want + 0.5)
            put(k, lo <= f["duration_s"] <= hi, f["duration_s"], [lo, hi])
        elif k == "has_video":
            put(k, bool(f["video"]) == bool(want), bool(f["video"]), want)
        elif k == "has_audio":
            put(k, bool(f["audio"]) == bool(want), bool(f["audio"]), want)
        elif k == "max_black_s":
            put(k, None if "black" not in f else _total(f["black"]) <= want, _total(f.get("black")), want)
        elif k == "max_frozen_s":
            put(k, None if "frozen" not in f else _total(f["frozen"]) <= want, _total(f.get("frozen")), want)
        elif k == "max_silent_s":
            put(k, None if "silent" not in f else _total(f["silent"]) <= want, _total(f.get("silent")), want)
        elif k == "loudness_lufs":
            v = f.get("integrated_lufs")
            put(k, None if v is None else want[0] <= v <= want[1], v, want)
        elif k == "max_true_peak_dbfs":
            v = f.get("true_peak_dbfs")
            put(k, None if v is None else v <= want, v, want)
        elif k == "no_clipping":
            v = f.get("clipped_share")
            put(k, None if v is None else (v <= 1e-5) == bool(want), v, want)
        elif k == "av_offset_ms_max":
            s = f.get("av_sync") or {}
            if "offset_ms" not in s:
                put(k, None, s.get("note"), want)
            elif not s.get("trustworthy"):
                out.append({"expect": k, "verdict": "UNMEASURED", "measured": s, "wanted": want,
                            "why": "no clear sound/picture events to line up; check a spot with a hit or a spoken word yourself"})
            else:
                put(k, abs(s["offset_ms"]) <= want, s["offset_ms"], want)
        elif k == "scene_cuts_min":
            put(k, None if "scene_cuts" not in f else len(f["scene_cuts"]) >= want, len(f.get("scene_cuts") or []), want)
        elif k == "size":
            v = f["video"][0]["size"] if f["video"] else None
            put(k, None if v is None else list(v) == list(want), v, want)
        elif k == "noise_floor_reduced_db" and d:
            c = (d.get("noise_floor_dbfs") or {}).get("change")
            put(k, None if c is None else -c >= want, c, want)
        elif k == "loudness_change_lu" and d:
            c = (d.get("integrated_lufs") or {}).get("change")
            put(k, None if c is None else want[0] <= c <= want[1], c, want)
        elif k == "duration_change_s" and d:
            c = (d.get("duration_s") or {}).get("change")
            put(k, None if c is None else want[0] <= c <= want[1], c, want)
        else:
            out.append({"expect": k, "verdict": "UNMEASURED", "wanted": want, "why": "not a known expectation" if not k.endswith(("_db", "_lu", "_s")) or d else "needs a before file"})
    return out
