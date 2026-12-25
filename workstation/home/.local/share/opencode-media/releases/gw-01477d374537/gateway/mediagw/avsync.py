"""Sound against picture, measured: when things happen on screen (sudden visual changes: a flash, a cut, an object
appearing, a hit) and when sounds start, paired one to one, so "the sound is 120 ms late" comes from the file, not
from a model's impression. A video model sees a few frames a second and hears a summary: it cannot tell 100 ms.

- visual onsets: per frame, the largest change of any tile of a small grey copy (so a local flash counts as much as a
  cut), at the file's own frame times (pts); an onset is a rise above the span's quiet level;
- sound onsets: features.sound_events (10 ms RMS runs over the quiet floor);
- pairs: each visual onset with the nearest sound onset within MAX_PAIR_S, one to one, closest first; the offset is
  sound minus picture (positive: the sound comes late);
- the answer: the median offset, its spread (MAD), how many pairs and how many onsets stayed alone, the drift (offset
  against time, ms per minute), and how a viewer would take it against the detectability thresholds of ITU-R BT.1359
  (sound early by more than 45 ms, or late by more than 125 ms). Resolution: one frame (33 ms at 30 fps) for the
  picture, 10 ms for the sound; said with the result.
"""
from __future__ import annotations

import json
import subprocess

import numpy as np

from . import features

GRID = (16, 9)          # tiles of the grey copy
SMALL = (160, 90)
MAX_PAIR_S = 0.45
QUIET_S = 0.25          # a picture change this soon after another is part of the same event
EARLY_MS, LATE_MS = 45.0, 125.0     # ITU-R BT.1359 detectability: sound before picture / sound after picture


def _video_info(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=pts_time",
                          "-of", "json", path], capture_output=True, text=True, timeout=300)
    return [float(f["pts_time"]) for f in json.loads(out.stdout or "{}").get("frames", []) if f.get("pts_time") not in (None, "N/A")]


def visual_onsets(path, start=0.0, end=None):
    """[(t, strength, tile)] of sudden visual changes, at the frames' own times."""
    times = _video_info(path)
    w, h = SMALL
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", path, "-map", "0:v:0", "-vsync", "passthrough",
            "-vf", f"scale={w}:{h}:flags=area,format=gray", "-f", "rawvideo", "-"]
    raw = subprocess.run(args, capture_output=True, timeout=1800).stdout
    n = len(raw) // (w * h)
    if n < 3:
        return [], {"frames": n}
    frames = np.frombuffer(raw[: n * w * h], np.uint8).reshape(n, h, w).astype(np.float32)
    times = times[:n] if len(times) >= n else [k / 30.0 for k in range(n)]
    gx, gy = GRID
    th, tw = h // gy, w // gx
    d = np.abs(np.diff(frames, axis=0))[:, : th * gy, : tw * gx].reshape(n - 1, gy, th, gx, tw).mean(axis=(2, 4))
    peak = d.reshape(n - 1, -1).max(axis=1)
    quiet = float(np.percentile(peak, 50))
    thr = max(12.0, quiet * 4 + 4)
    # one picture event = its first change; the changes that follow within QUIET_S (a flash going off again, the
    # frames of a short animation) belong to it, not to new events
    out, last_change = [], -1e9
    for k in range(n - 1):
        t = times[k + 1]
        if peak[k] <= thr:
            continue
        if t - last_change > QUIET_S and t >= start and (end is None or t <= end):
            tile = int(np.argmax(d[k]))
            out.append((round(t, 4), round(float(peak[k]), 1), [tile % gx, tile // gx]))
        last_change = t
    fps = (len(times) - 1) / (times[-1] - times[0]) if len(times) > 1 and times[-1] > times[0] else None
    return out, {"frames": n, "fps": round(fps, 2) if fps else None, "threshold": round(thr, 1)}


def measure(path, start=0.0, end=None, stream=0):
    vis, vinfo = visual_onsets(path, start, end)
    snd = features.sound_events(path, start, end, stream)
    sounds = [e["t0"] for e in snd.get("events") or []]
    cand = sorted((abs(s - v[0]), i, j) for i, v in enumerate(vis) for j, s in enumerate(sounds) if abs(s - v[0]) <= MAX_PAIR_S)
    used_v, used_s, pairs = set(), set(), []
    for _, i, j in cand:
        if i in used_v or j in used_s:
            continue
        used_v.add(i)
        used_s.add(j)
        pairs.append({"picture_t": vis[i][0], "sound_t": sounds[j], "offset_ms": round(1000 * (sounds[j] - vis[i][0]), 1)})
    pairs.sort(key=lambda p: p["picture_t"])
    res = {"pairs": pairs[:40], "picture_onsets": len(vis), "sound_onsets": len(sounds),
           "picture_alone": len(vis) - len(pairs), "sound_alone": len(sounds) - len(pairs),
           "resolution_ms": {"picture": round(1000 / vinfo["fps"], 1) if vinfo.get("fps") else None, "sound": 10},
           "basis": "measured", "method": "tile-max frame difference onsets (pts) vs 10 ms RMS sound onsets, paired within "
                                        f"{int(MAX_PAIR_S * 1000)} ms"}
    if not pairs:
        res["verdict"] = "no picture event and sound start fall close enough together to measure sync"
        return res
    off = np.array([p["offset_ms"] for p in pairs])
    med = float(np.median(off))
    mad = float(np.median(np.abs(off - med)))
    res.update(offset_ms=round(med, 1), spread_ms=round(mad, 1), n=len(pairs))
    if len(pairs) >= 3:
        t = np.array([p["picture_t"] for p in pairs])
        span = float(t.max() - t.min())
        if span >= 2.0:
            # Theil-Sen (median of pairwise slopes): one odd pair (an encoder's priming at the start) tilts no line
            sl = [(off[j] - off[i]) / (t[j] - t[i]) for i in range(len(t)) for j in range(i + 1, len(t)) if t[j] - t[i] > 0.5]
            slope = float(np.median(sl)) if sl else 0.0
            frame_ms = 1000 / vinfo["fps"] if vinfo.get("fps") else 33.3
            if abs(slope * span) >= 2 * frame_ms:        # more than two frames over the span: a drift, not jitter
                res["drift_ms_per_min"] = round(slope * 60, 1)
    how = ("in sync for a viewer" if -EARLY_MS <= med <= LATE_MS else
           "sound noticeably EARLY" if med < -EARLY_MS else "sound noticeably LATE")
    res["verdict"] = (f"sound {'late' if med > 0 else 'early'} by {abs(med):.0f} ms (median of {len(pairs)} pairs, spread "
                      f"{mad:.0f} ms): {how} (BT.1359: early > {EARLY_MS:.0f} ms or late > {LATE_MS:.0f} ms is noticed)")
    if res.get("drift_ms_per_min") is not None and abs(res["drift_ms_per_min"]) >= 30:
        res["verdict"] += f"; the offset drifts {res['drift_ms_per_min']:+.0f} ms a minute"
    return res
