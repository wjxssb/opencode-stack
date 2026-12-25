"""Where to look and how closely: scene cuts, quiet points, segments with their own frame rate, and the clips sent.

The 9B model sees a segment as up to N frames (uniformly sampled at a frame rate) plus its whole soundtrack. A plan
cuts the asset into segments that end near a scene cut or a quiet point (so a line of dialogue or a shot is not cut in
two), overlap a little, and spend frames where the picture changes: fps follows the cut density of the segment.

Budgets (frames x pixels) are what the measured 9B runs fit in the card; ``BUDGETS`` names them:
  glance   overview of long material: few frames, low resolution, long segments
  watch    the default: 64 frames at ~0.2 MP each
  detail   active re-watch of a short span: more frames, full resolution budget
"""
from __future__ import annotations

import math
import os
import re
import subprocess

from . import geometry

PLAN_VERSION = "plan-2"  # plan-2: clips at the sampling rate (clip_fps), MP4
BUDGETS = {
    "glance": {"seg_s": 180.0, "max_frames": 48, "pixels": 4_718_592, "fps_lo": 0.25, "fps_hi": 1.0},
    "watch": {"seg_s": 60.0, "max_frames": 64, "pixels": 12_582_912, "fps_lo": 0.5, "fps_hi": 2.0},
    "detail": {"seg_s": 30.0, "max_frames": 96, "pixels": 25_165_824, "fps_lo": 2.0, "fps_hi": 4.0},
    "listen": {"seg_s": 300.0, "max_frames": 0, "pixels": 0, "fps_lo": 0, "fps_hi": 0},
}
OVERLAP_S = 3.0


def scene_cuts(path, duration, threshold=0.3, stream=0, timeout=3600):
    """Scene changes (seconds) from a low-resolution decode at 5 fps; good enough to place segment edges."""
    vf = f"fps=5,scale=192:-2,select='gt(scene\\,{threshold})',showinfo"
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-threads", "8", "-i", path, "-map", f"0:v:{stream}", "-an",
                        "-vf", vf, "-f", "null", "-"], capture_output=True, text=True, timeout=timeout)
    return [round(float(m), 3) for m in re.findall(r"pts_time:([0-9.]+)", p.stderr)]


def quiet_points(path, stream=0, noise_db=-35, min_s=0.5, timeout=1800):
    """Middles of silences (seconds): where speech is not cut in two."""
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-map", f"0:a:{stream}", "-vn",
                        "-af", f"silencedetect=n={noise_db}dB:d={min_s}", "-f", "null", "-"], capture_output=True, text=True, timeout=timeout)
    starts = [float(x) for x in re.findall(r"silence_start: ([0-9.]+)", p.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([0-9.]+)", p.stderr)]
    return [round((s + e) / 2, 3) for s, e in zip(starts, ends)]


def _snap(t, points, window):
    best = None
    for p in points:
        if abs(p - t) <= window and (best is None or abs(p - t) < abs(best - t)):
            best = p
    return best if best is not None else t


def segments(duration, budget="watch", cuts=(), quiet=(), start=0.0, end=None, has_video=True, has_audio=True):
    """Plan the span [start, end) in segments of about ``seg_s`` seconds, edges snapped to a quiet point or a cut."""
    b = BUDGETS[budget if has_video else "listen"]
    end = duration if end is None else min(end, duration)
    span = max(0.0, end - start)
    if span <= 0:
        return []
    seg_s = b["seg_s"]
    n = max(1, math.ceil(span / seg_s - 0.15))  # a short remainder joins the last segment
    edges = [start]
    for i in range(1, n):
        t = start + span * i / n
        snapped = _snap(t, quiet, seg_s * 0.15) if quiet else t
        if snapped == t and cuts:
            snapped = _snap(t, cuts, seg_s * 0.15)
        edges.append(round(snapped, 3))
    edges.append(end)
    out = []
    for i in range(n):
        s0 = max(start, edges[i] - (OVERLAP_S if i else 0.0))
        s1 = min(end, edges[i + 1] + (OVERLAP_S if i < n - 1 else 0.0))
        dur = s1 - s0
        if has_video:
            inside = [c for c in cuts if s0 <= c < s1]
            density = len(inside) / max(dur / 60.0, 1e-6)  # cuts per minute
            fps = min(b["fps_hi"], max(b["fps_lo"], b["fps_lo"] + density / 8.0))
            frames = int(min(b["max_frames"], max(4, math.ceil(dur * fps))))
            pixels = int(b["pixels"] * frames / b["max_frames"])
            reason = f"{len(inside)} cuts, {density:.1f}/min"
        else:
            fps, frames, pixels, reason = 0.0, 0, 0, "audio"
        out.append({"start": round(s0, 3), "end": round(s1, 3), "fps": round(fps, 3), "max_frames": frames,
                    "pixels": pixels, "audio": bool(has_audio), "reason": reason})
    return out


def clip_fps(sample_fps, source_fps):
    """Frame rate a clip is encoded at: four frames per sampled frame (at least 4 fps), never above the source.

    The model's front end spreads its frames evenly over the clip's own frame count and stamps each pair index/fps, so
    the sampled frames are the same and their times move by at most 1/(2*rate) s; encoding, counting and selecting
    work on 4x the needed frames instead of every source frame (2026-12-08: a 180 s 1080p clip at 24 fps was 730 MB
    and 55 s to cut, then decoded twice more, single-threaded, by the front end)."""
    if not sample_fps or not source_fps or source_fps <= 0:
        return None
    rate = max(4.0, math.ceil(4 * float(sample_fps)))
    return None if rate >= source_fps else rate


def cut_clip(src, dst, start, end, video_stream=0, audio_stream=0, has_video=True, has_audio=True, max_width=1280, detail=False, crop=None,
             rate=None, size=None):
    """A segment as its own small file. The picture is re-encoded at a high quality and at most ``max_width`` wide (the
    model's own resize then works from that); the sound keeps its channels and sample rate, losslessly (FLAC): the
    model's front end makes its own 16 kHz mono from it, and nothing here lowers the music before that.
    ``crop`` = [x, y, w, h] as fractions of the frame: a close look at one region, at the source's full resolution.
    ``rate``: encode at this frame rate (clip_fps). Write MP4: its header carries the frame count, which the model's
    front end otherwise decodes the whole clip to learn.
    ``size``: the source's frame size. With it the crop and the scale are given to the encoder as whole numbers decided by
    geometry.clip_plan, the same numbers the clip's geometry is composed from (nothing is left to the filter's rounding)."""
    if os.path.exists(dst):
        return dst
    tmp = dst + ".part" + os.path.splitext(dst)[1]
    args = ["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "error", "-y", "-ss", f"{start:.3f}", "-i", src,
            "-t", f"{end - start:.3f}"]
    if has_video:
        w = 0 if (detail or crop) else max_width
        vf = f"scale='min({w},iw)':-2:flags=lanczos" if w else "null"
        if crop:
            x, y, cw, ch = (min(max(float(v), 0.0), 1.0) for v in crop)
            vf = f"crop=trunc(iw*{cw}/2)*2:trunc(ih*{ch}/2)*2:iw*{x}:ih*{y}"
        if size:
            box, out = geometry.clip_plan(size, max_width, detail, crop)
            vf = ("crop={2}:{3}:{0}:{1}:exact=1".format(*box) if box else
                  "null" if tuple(out) == (int(size[0]), int(size[1])) else f"scale={out[0]}:{out[1]}:flags=lanczos")
        if rate:
            vf = f"fps={rate:g}," + vf
        args += ["-map", f"0:v:{video_stream}", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "12",
                 "-pix_fmt", "yuv420p", "-g", "48"]
    if has_audio:
        args += ["-map", f"0:a:{audio_stream}", "-c:a", "flac"]
    args += ["-map_metadata", "-1", "-sn", "-dn", tmp]
    p = subprocess.run(args, capture_output=True, text=True, timeout=1200)
    if p.returncode != 0:
        raise RuntimeError("clip cut failed: " + p.stderr.strip()[-300:])
    os.replace(tmp, dst)
    return dst
