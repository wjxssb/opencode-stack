#!/usr/bin/env python3
"""Measured visual checks of generated pictures and videos against their Geometry Package (2026-11-09, the user: "对于可
量化的指标，使用真实算法、时间序列和场景数据 … 不要凭空生成所谓 95%、99% 的视觉准确率").

  geometry   does the picture keep the scene's structure? Its luminance edges against the package's geometry edges
             (object boundaries, depth jumps, creases) at the same frame and size: precision (picture edges near
             geometry), recall (geometry edges the picture shows) and their F1, within a few pixels. Shading, texture
             and lighting add picture edges the geometry lacks, so precision is low for any photograph; recall and
             the comparison between candidates are what tell a kept layout from a moved one.
  temporal   does a video flicker or jump? Frame-to-frame luminance change of the video next to the control video's:
             a ratio well above the control's means the model added motion or flicker the scene does not have.

numpy and Pillow only; no GPU, no model. Each result carries its numbers and what they were measured on.
"""
import json
import subprocess
import sys

import numpy as np
from PIL import Image


def luminance(path_or_array):
    if isinstance(path_or_array, np.ndarray):
        a = path_or_array.astype("float32")
    else:
        a = np.asarray(Image.open(path_or_array).convert("RGB"), dtype="float32")
    if a.max() > 1.5:
        a = a / 255.0
    return a[:, :, :3] @ np.array([0.2126, 0.7152, 0.0722], dtype="float32") if a.ndim == 3 else a


def sobel(lum):
    p = np.pad(lum, 1, mode="edge")
    gx = (p[1:-1, 2:] - p[1:-1, :-2]) * 2 + (p[:-2, 2:] - p[:-2, :-2]) + (p[2:, 2:] - p[2:, :-2])
    gy = (p[2:, 1:-1] - p[:-2, 1:-1]) * 2 + (p[2:, :-2] - p[:-2, :-2]) + (p[2:, 2:] - p[:-2, 2:])
    return np.hypot(gx, gy)


def picture_edges(lum, keep=0.08, floor=0.2):
    """A picture's edges without a tuned absolute threshold: the strongest `keep` share of gradient pixels, but none
    weaker than `floor` of its strongest edges, so a plain picture's noise is not counted as edges everywhere."""
    g = sobel(lum)
    return g >= max(float(np.quantile(g, 1 - keep)), floor * float(np.quantile(g, 0.999)), 1e-3)


def dilate(mask, r):
    out = mask.copy()
    for _ in range(r):
        p = np.pad(out, 1)
        out = p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]
    return out


def alignment(picture, geometry, radius=3):
    """Precision, recall and F1 of picture edges against geometry edges, each within `radius` px of the other."""
    if picture.shape != geometry.shape:
        raise ValueError(f"sizes differ: {picture.shape} vs {geometry.shape}")
    near_geo, near_pic = dilate(geometry, radius), dilate(picture, radius)
    precision = float((picture & near_geo).sum() / max(picture.sum(), 1))
    recall = float((geometry & near_pic).sum() / max(geometry.sum(), 1))
    f1 = 2 * precision * recall / max(precision + recall, 1e-9)
    return {"precision": round(precision, 4), "recall": round(recall, 4), "f1": round(f1, 4), "radius_px": radius,
            "picture_edge_px": int(picture.sum()), "geometry_edge_px": int(geometry.sum())}


LIFT = 0.09       # edge recall above the picture's own chance level that counts as keeping the scene's structure
RADIUS = 0.02     # tolerance as a share of the width: a reference-guided render keeps the layout, not the exact pixels
# Calibrated 2026-11-09 on the acceptance shot: six real V100 candidates at frames 1 and 24 scored 0.110-0.342, sixteen
# unrelated pictures at most 0.064. At a 3 px tolerance two good candidates (about 15 px off) were indistinguishable from
# chance, and at frame 1 the long vertical lines made a mirrored picture line up as well as the real one.


def displaced(edges):
    """Copies of a picture's edges that cannot line up with the scene: mirrored, moved an eighth and a quarter of the
    width either way, a sixth of the height either way."""
    h, w = edges.shape
    return [edges[:, ::-1]] + [np.roll(edges, s, axis=1) for s in (w // 8, -w // 8, w // 4, -w // 4)] + \
        [np.roll(edges, s, axis=0) for s in (h // 6, -h // 6)]


def geometry_check(image, geometry_edges_png, radius=None):
    """One picture against the package's geometry edges at its frame (control_adapter channel 'edges', same size). The
    chance level is the median recall of displaced copies of the same picture, so a picture busy with edges does not
    pass by having them. A screen of the layout, not a proof: a layout slid by about one of those displacements can
    line up by coincidence, and faces, hands and objects need a vision review."""
    geo = luminance(geometry_edges_png) > 0.5
    lum = luminance(image)
    if lum.shape != geo.shape:
        lum = luminance(np.asarray(Image.open(image).convert("RGB").resize(geo.shape[::-1], Image.LANCZOS), dtype="float32"))
    r = radius or max(3, round(RADIUS * geo.shape[1]))
    edges = picture_edges(lum)
    measured = alignment(edges, geo, r)
    chance = float(np.median([alignment(e, geo, r)["recall"] for e in displaced(edges)]))
    lift = round(measured["recall"] - chance, 4)
    return {"image": str(image), "geometry_edges": str(geometry_edges_png), **measured, "chance_recall": round(chance, 4),
            "lift": lift, "keeps_structure": lift >= LIFT, "rule": f"edge recall within {r} px minus chance >= {LIFT}"}


def video_frames(path, size=None):
    """Every frame of a video as luminance arrays (ffmpeg on the CPU)."""
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json", str(path)],
                           capture_output=True, text=True, check=True)
    s = json.loads(probe.stdout)["streams"][0]
    w, h = size or (s["width"], s["height"])
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         capture_output=True, check=True, env={"CUDA_VISIBLE_DEVICES": "", "PATH": "/usr/bin:/bin"}).stdout
    frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, h, w).astype("float32") / 255.0
    return frames


def temporal_check(video, control_video):
    """Frame-to-frame change of the video against its control video's, frame by frame."""
    v = video_frames(video)
    c = video_frames(control_video, size=(v.shape[2], v.shape[1]))
    n = min(len(v), len(c))
    dv = np.abs(np.diff(v[:n], axis=0)).mean(axis=(1, 2))
    dc = np.abs(np.diff(c[:n], axis=0)).mean(axis=(1, 2))
    ratio = dv / np.maximum(dc, 1e-4)
    jumps = [int(i + 1) for i in np.nonzero(dv > max(5 * float(np.median(dv)), 0.02))[0]]
    return {"video": str(video), "control": str(control_video), "frames": int(len(v)), "control_frames": int(len(c)),
            "mean_change": round(float(dv.mean()), 5), "control_mean_change": round(float(dc.mean()), 5),
            "change_ratio_median": round(float(np.median(ratio)), 3), "change_ratio_max": round(float(ratio.max()), 3),
            "jumps_at_frames": jumps[:20]}


def video_geometry_check(video, edges_dir, radius=None):
    """Each video frame against the package's geometry edges for that frame (the adapter's edges/0000.png ...), with the
    picture check's tolerance and chance level: mean and lowest lift, and the frames below the bar."""
    from pathlib import Path
    v = video_frames(video)
    files = sorted(Path(edges_dir).glob("[0-9][0-9][0-9][0-9].png"))
    per = []
    for i, f in enumerate(files[:len(v)]):
        geo = luminance(f) > 0.5
        frame = v[i] if v[i].shape == geo.shape else np.asarray(Image.fromarray((v[i] * 255).astype(np.uint8)).resize(geo.shape[::-1]), dtype="float32") / 255.0
        r = radius or max(3, round(RADIUS * geo.shape[1]))
        edges = picture_edges(frame)
        recall = alignment(edges, geo, r)["recall"]
        chance = float(np.median([alignment(e, geo, r)["recall"] for e in displaced(edges)]))
        per.append(recall - chance)
    lifts = np.array(per) if per else np.zeros(0)
    return {"video": str(video), "frames_checked": len(per), "lift_mean": round(float(lifts.mean()), 4) if per else None,
            "lift_min": round(float(lifts.min()), 4) if per else None, "worst_frame": int(lifts.argmin()) if per else None,
            "frames_below": [int(i) for i in np.nonzero(lifts < LIFT)[0]][:24], "keeps_structure": bool(per) and float(lifts.mean()) >= LIFT,
            "rule": f"mean edge-recall lift over chance >= {LIFT} (tolerance {RADIUS:.0%} of the width)"}


if __name__ == "__main__":
    op, *rest = sys.argv[1:]
    out = {"geometry": lambda: geometry_check(*rest), "temporal": lambda: temporal_check(*rest),
           "video_geometry": lambda: video_geometry_check(*rest)}[op]()
    print(json.dumps(out))
