"""Control Adapter: a Geometry Package turned into what one image or video model takes, without changing the package
(2026-11-09, the user: "不要改变原始 Geometry Package 来适配某个模型 … Geometry Package → Control Adapter → Model-Specific
Input. 所有适配转换应保留转换参数、输入来源和可追溯记录").

  adapt(package, out, spec)   writes `out` (never inside the package) and out/adapter_receipt.json: the package's
                              manifest sha256, every input file with its sha256, every output with the inputs it came
                              from and the transform's parameters.

  spec = {
    "frames":     [start, end] (inclusive) or a list of frame numbers; default every frame,
    "fps":        resample to this rate by nearest source frame time (default: the package's),
    "resolution": [W, H]; "fit": "crop" (default, centre) | "pad" | "stretch",
    "channels":   any of clay, depth, normal, mask, edges, pose, ids,
    "depth":      {"encoding": "inverse" (near bright, default) | "linear", "range": "clip" (one range for every
                   frame: no flicker) | "frame" | [near, far], "bits": 16 | 8},
    "normal":     {"space": "camera_opencv" (default) | "camera_opengl" | "world"},
    "mask":       {"instances": [names], "objects": [names]} (white where they are visible),
    "video":      true: also each channel as an MP4 (ffmpeg libx264 on the CPU),
  }

Runs on numpy and OpenImageIO: Blender's bundled Python (`<blender>/4.5/python/bin/python3.11 control_adapter.py
PACKAGE OUT 'SPEC'`) or inside Blender. No GPU.
"""
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time

import numpy as np
import OpenImageIO as oiio

VERSION = "control-adapter-1.0.0"
SCHEMA = "opencode.control-input/1"
NO_HIT = 1e9
CHANNELS = ("clay", "depth", "normal", "mask", "edges", "pose", "ids")
# A skeleton drawn from bones: each bone a segment from head to tail (any rig, no naming convention assumed).
POSE_COLOR = (1.0, 1.0, 1.0)


class AdapterError(RuntimeError):
    """INSIDE_PACKAGE, NOT_VALIDATED, UNKNOWN_CHANNEL, NO_FRAMES, OUT_NOT_EMPTY."""


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read_json(path):
    with open(path) as f:
        return json.load(f)


def read(path):
    inp = oiio.ImageInput.open(path)
    if inp is None:
        raise AdapterError(f"cannot read {path}")
    spec = inp.spec()
    px = inp.read_image(0, 0, 0, spec.nchannels, oiio.FLOAT)
    inp.close()
    return np.asarray(px, dtype="float32").reshape(spec.height, spec.width, spec.nchannels)


def write_png(path, array, bits=8):
    a = np.ascontiguousarray(np.clip(array, 0, 1))
    if a.ndim == 2:
        a = a[:, :, None]
    h, w, c = a.shape
    fmt, dtype, top = (oiio.UINT16, np.uint16, 65535) if bits == 16 else (oiio.UINT8, np.uint8, 255)
    spec = oiio.ImageSpec(w, h, c, fmt)
    spec.attribute("DateTime", "")
    tmp = os.path.join(os.path.dirname(path), f".{os.getpid()}.{os.path.basename(path)}")
    out = oiio.ImageOutput.create(tmp)
    if out is None or not out.open(tmp, spec):
        raise AdapterError(f"cannot write {path}")
    out.write_image(np.rint(a * top).astype(dtype))
    out.close()
    os.replace(tmp, path)


# ---- geometry: fitting a frame into the model's size ------------------------------------------------------------------
def fit_box(src_w, src_h, dst_w, dst_h, fit):
    """The source rectangle (x0, y0, x1, y1) taken and the scale applied, for crop / pad / stretch."""
    if fit == "stretch":
        return (0.0, 0.0, float(src_w), float(src_h)), (dst_w / src_w, dst_h / src_h)
    s = max(dst_w / src_w, dst_h / src_h) if fit == "crop" else min(dst_w / src_w, dst_h / src_h)
    w, h = dst_w / s, dst_h / s
    x0, y0 = (src_w - w) / 2, (src_h - h) / 2
    return (x0, y0, x0 + w, y0 + h), (s, s)


def dilate(img, k):
    """Each pixel the max of the k x k block it starts: a 1-px line keeps a sample in every output pixel it crosses."""
    if k <= 1:
        return img
    H, W = img.shape[:2]
    pad = np.pad(img, ((0, k - 1), (0, k - 1), (0, 0)))
    return np.max([pad[dy:dy + H, dx:dx + W] for dy in range(k) for dx in range(k)], axis=0)


def resample(img, box, dst_w, dst_h, nearest):
    """img (H, W, C) float: the box (in source pixels, may reach outside: padded with 0) to dst size. Nearest for
    data that must not be blended (ids, masks, depth edges stay exact), area/linear for pictures."""
    H, W, C = img.shape
    x0, y0, x1, y1 = box
    xs = x0 + (np.arange(dst_w) + 0.5) * (x1 - x0) / dst_w - 0.5
    ys = y0 + (np.arange(dst_h) + 0.5) * (y1 - y0) / dst_h - 0.5
    if nearest:
        xi, yi = np.rint(xs).astype(int), np.rint(ys).astype(int)
        valid = (xi >= 0) & (xi < W), (yi >= 0) & (yi < H)
        out = img[np.clip(yi, 0, H - 1)][:, np.clip(xi, 0, W - 1)]
        return np.where((valid[1][:, None] & valid[0][None, :])[:, :, None], out, 0.0)
    # the box on whole pixels (centre crops of the usual sizes land on them), padded with 0 where it reaches outside,
    # then OpenImageIO's filtered resize of exactly that
    ix0, iy0, ix1, iy1 = int(round(x0)), int(round(y0)), int(round(x1)), int(round(y1))
    sub = np.zeros((iy1 - iy0, ix1 - ix0, C), dtype="float32")
    sx0, sy0, sx1, sy1 = max(ix0, 0), max(iy0, 0), min(ix1, W), min(iy1, H)
    sub[sy0 - iy0:sy1 - iy0, sx0 - ix0:sx1 - ix0] = img[sy0:sy1, sx0:sx1]
    buf = oiio.ImageBuf(oiio.ImageSpec(sub.shape[1], sub.shape[0], C, oiio.FLOAT))
    buf.set_pixels(oiio.ROI(0, sub.shape[1], 0, sub.shape[0], 0, 1, 0, C), np.ascontiguousarray(sub))
    if sub.shape[1] == dst_w and sub.shape[0] == dst_h:
        return sub
    full = oiio.ImageBufAlgo.resize(buf, roi=oiio.ROI(0, dst_w, 0, dst_h, 0, 1, 0, C))
    return np.asarray(full.get_pixels(oiio.FLOAT)).reshape(dst_h, dst_w, C)


# ---- channels ---------------------------------------------------------------------------------------------------------
def depth_range(package, frames, mode):
    if isinstance(mode, (list, tuple)):
        return float(mode[0]), float(mode[1])
    lo, hi = [], []
    for f in frames:
        z = read(os.path.join(package, "frames", "depth", f"{f:04d}.exr"))[:, :, 0]
        fin = z[z < NO_HIT]
        if fin.size:
            lo.append(float(np.percentile(fin, 0.5)))
            hi.append(float(np.percentile(fin, 99.5)))
    return (min(lo), max(hi)) if lo else (0.1, 100.0)


def encode_depth(z, near, far, encoding):
    fg = z < NO_HIT
    zc = np.clip(z, near, far)
    if encoding == "linear":                         # near dark, far bright
        v = (zc - near) / max(far - near, 1e-9)
    else:                                            # inverse depth, near bright (disparity-like)
        v = (1 / zc - 1 / far) / max(1 / near - 1 / far, 1e-12)
    return np.where(fg, v, 0.0 if encoding != "linear" else 1.0)


def camera_normals(n, w2c, space):
    """World normals to camera space: OpenCV (+X right, +Y down, +Z forward) or OpenGL (+Y up, +Z back), mapped to RGB."""
    if space == "world":
        out = n
    else:
        R = np.array(w2c)[:3, :3]
        out = n @ R.T
        if space == "camera_opengl":
            out = out * np.array([1, -1, -1], dtype="float32")
    fg = np.linalg.norm(n, axis=2) > 0.5
    return np.where(fg[:, :, None], out * 0.5 + 0.5, 0.0)


def edges_from(ids, z, n):
    """Lines where the geometry breaks: another object, a depth jump of more than 2% or a crease over 30 degrees.
    Measured from the package's data, not from a picture (no texture or shading edges)."""
    e = np.zeros(ids.shape, dtype=bool)
    for axis in (0, 1):
        a = [slice(None)] * 2
        b = [slice(None)] * 2
        a[axis], b[axis] = slice(1, None), slice(None, -1)
        a, b = tuple(a), tuple(b)
        jump = ids[a] != ids[b]
        za, zb = z[a], z[b]
        fin = (za < NO_HIT) & (zb < NO_HIT)
        jump |= fin & (np.abs(za - zb) > 0.02 * np.minimum(za, zb))
        jump |= fin & ((n[a] * n[b]).sum(axis=-1) < math.cos(math.radians(30)))
        e[a] |= jump
    return e.astype("float32")


def draw_segments(img, segments, color, width=3):
    """Anti-aliasing-free thick lines (a control image, not a picture)."""
    H, W = img.shape[:2]
    for (x0, y0), (x1, y1) in segments:
        length = max(1, int(math.hypot(x1 - x0, y1 - y0) * 2))
        for t in np.linspace(0, 1, length + 1):
            x, y = x0 + (x1 - x0) * t, y0 + (y1 - y0) * t
            xi, yi = int(round(x)), int(round(y))
            r = width // 2
            if -r <= xi < W + r and -r <= yi < H + r:
                img[max(0, yi - r):min(H, yi + r + 1), max(0, xi - r):min(W, xi + r + 1)] = color
    return img


def project(cam, p):
    q = np.array(cam["world_to_camera_opencv"]) @ np.array([p[0], p[1], p[2], 1.0])
    if q[2] <= 1e-6:
        return None
    return cam["fx"] * q[0] / q[2] + cam["cx"], cam["fy"] * q[1] / q[2] + cam["cy"]


# ---- adapt ------------------------------------------------------------------------------------------------------------
def adapt(package, out, spec):
    started = time.time()
    package, out = os.path.abspath(package), os.path.abspath(out)
    if out == package or out.startswith(package + os.sep):
        raise AdapterError("INSIDE_PACKAGE: adapter outputs go outside the package; the package stays as exported")
    if os.path.isdir(out) and os.listdir(out):
        raise AdapterError(f"OUT_NOT_EMPTY: {out}")
    manifest = read_json(os.path.join(package, "manifest.json"))
    report_path = os.path.join(package, "validation", "report.json")
    report = read_json(report_path) if os.path.isfile(report_path) else None
    if not (report and report.get("pass")) and not spec.get("allow_unvalidated"):
        raise AdapterError("NOT_VALIDATED: the package has no passing validation/report.json; validate it first")
    channels = list(spec.get("channels") or ["clay", "depth"])
    unknown = [c for c in channels if c not in CHANNELS]
    if unknown:
        raise AdapterError(f"UNKNOWN_CHANNEL: {unknown} (known: {', '.join(CHANNELS)})")
    fr = manifest["frames"]
    start, end, src_fps = fr["start"], fr["end"], fr["fps"]
    if isinstance(spec.get("frames"), list) and len(spec["frames"]) == 2 and not spec.get("frame_list"):
        wanted = list(range(int(spec["frames"][0]), int(spec["frames"][1]) + 1))
    elif spec.get("frame_list"):
        wanted = [int(f) for f in spec["frame_list"]]
    else:
        wanted = list(range(start, end + 1))
    fps = float(spec.get("fps") or src_fps)
    if fps != src_fps:                               # nearest source frame for each target time
        t0, t1 = (wanted[0] - start) / src_fps, (wanted[-1] - start) / src_fps
        count = int(math.floor((t1 - t0) * fps + 1e-9)) + 1
        frames = [start + int(math.floor((t0 + k / fps) * src_fps + 0.5)) for k in range(count)]   # half up: even gaps
    else:
        frames = wanted
    frames = [f for f in frames if start <= f <= end]
    if not frames:
        raise AdapterError("NO_FRAMES: none of the asked frames is in the package")
    W, H = manifest["resolution"]
    dst_w, dst_h = (int(v) for v in (spec.get("resolution") or (W, H)))
    fit = spec.get("fit", "crop")
    box, scale = fit_box(W, H, dst_w, dst_h, fit)
    dspec = {"encoding": "inverse", "range": "clip", "bits": 16, **(spec.get("depth") or {})}
    nspec = {"space": "camera_opencv", **(spec.get("normal") or {})}
    graph = read_json(os.path.join(package, "scene_graph.json"))
    cams = {c["frame"]: c for c in read_json(os.path.join(package, "cameras.json"))["frames"]}
    anim = {a["frame"]: a for a in read_json(os.path.join(package, "animation.json"))["frames"]} \
        if "pose" in channels else {}
    near, far = depth_range(package, frames if dspec["range"] == "clip" else [], dspec["range"]) \
        if "depth" in channels and dspec["range"] != "frame" else (None, None)
    mask_ids = set()
    if "mask" in channels:
        m = spec.get("mask") or {}
        for o in graph["objects"]:
            if o["id"] and (o["instance"] in (m.get("instances") or []) or o["name"] in (m.get("objects") or [])):
                mask_ids.add(o["id"])
        if not mask_ids:
            raise AdapterError("UNKNOWN_CHANNEL: mask names no instance or object of this package")
    os.makedirs(out, exist_ok=True)
    for c in channels:
        os.makedirs(os.path.join(out, c), exist_ok=True)

    inputs, outputs = {}, []

    def src(rel):
        if rel not in inputs:
            inputs[rel] = sha256_file(os.path.join(package, rel))
        return rel

    def emit(rel, used, transform):
        outputs.append({"path": rel, "sha256": sha256_file(os.path.join(out, rel)), "from": used, "transform": transform})

    geometry = {"source_size": [W, H], "size": [dst_w, dst_h], "fit": fit, "source_box": [round(v, 3) for v in box],
                "scale": [round(v, 6) for v in scale]}
    for k, f in enumerate(frames):
        name = f"{k:04d}.png"
        stem = f"{f:04d}"
        z = n = ids = None
        if any(c in channels for c in ("depth", "edges")):
            z = read(os.path.join(package, src(f"frames/depth/{stem}.exr")))[:, :, 0]
        if any(c in channels for c in ("normal", "edges")):
            n = read(os.path.join(package, src(f"frames/normal/{stem}.exr")))[:, :, :3]
        if any(c in channels for c in ("mask", "edges", "ids")):
            ids = np.rint(read(os.path.join(package, src(f"frames/object_id/{stem}.exr")))[:, :, 0]).astype("int64")
        if "clay" in channels:
            rel = src(f"frames/clay/{stem}.png")
            img = read(os.path.join(package, rel))[:, :, :3]
            write_png(os.path.join(out, "clay", name), resample(img, box, dst_w, dst_h, nearest=False))
            emit(f"clay/{name}", [rel], {"op": "resize", "filter": "OpenImageIO default (lanczos3/blackman-harris)",
                                         **geometry, "source_frame": f})
        if "depth" in channels:
            lo, hi = (near, far) if dspec["range"] != "frame" else depth_range(package, [f], "clip")
            v = encode_depth(z, lo, hi, dspec["encoding"])
            write_png(os.path.join(out, "depth", name), resample(v[:, :, None], box, dst_w, dst_h, nearest=True),
                      bits=int(dspec["bits"]))
            emit(f"depth/{name}", [f"frames/depth/{stem}.exr"],
                 {"op": "depth_encode", "encoding": dspec["encoding"], "near_m": lo, "far_m": hi,
                  "range": dspec["range"] if isinstance(dspec["range"], str) else "fixed", "bits": int(dspec["bits"]),
                  "no_surface": 0.0 if dspec["encoding"] != "linear" else 1.0, "resample": "nearest", **geometry,
                  "source_frame": f})
        if "normal" in channels:
            rgb = camera_normals(n, cams[f]["world_to_camera_opencv"], nspec["space"])
            write_png(os.path.join(out, "normal", name), resample(rgb, box, dst_w, dst_h, nearest=True))
            emit(f"normal/{name}", [f"frames/normal/{stem}.exr", "cameras.json"],
                 {"op": "normal_encode", "space": nspec["space"], "rgb": "n * 0.5 + 0.5", "resample": "nearest",
                  **geometry, "source_frame": f})
        if "mask" in channels:
            m = np.isin(ids, sorted(mask_ids)).astype("float32")[:, :, None]
            write_png(os.path.join(out, "mask", name), resample(m, box, dst_w, dst_h, nearest=True))
            emit(f"mask/{name}", [f"frames/object_id/{stem}.exr", "scene_graph.json"],
                 {"op": "mask", "ids": sorted(mask_ids), "resample": "nearest", **geometry, "source_frame": f})
        if "ids" in channels:
            write_png(os.path.join(out, "ids", name), resample(ids.astype("float32")[:, :, None] / 65535.0, box,
                                                               dst_w, dst_h, nearest=True), bits=16)
            emit(f"ids/{name}", [f"frames/object_id/{stem}.exr"],
                 {"op": "ids16", "values": "scene_graph.json id_map", "resample": "nearest", **geometry,
                  "source_frame": f})
        if "edges" in channels:
            e = edges_from(ids, z, n)[:, :, None]
            grow = max(1, math.ceil(1 / min(scale)))        # downscaling: max over each output pixel's footprint
            write_png(os.path.join(out, "edges", name), resample(dilate(e, grow), box, dst_w, dst_h, nearest=True))
            emit(f"edges/{name}", [f"frames/object_id/{stem}.exr", f"frames/depth/{stem}.exr",
                                   f"frames/normal/{stem}.exr"],
                 {"op": "geometry_edges", "object_change": True, "depth_jump_rel": 0.02, "crease_deg": 30,
                  "resample": f"max over {max(1, math.ceil(1 / min(scale)))} px, then nearest", **geometry,
                  "source_frame": f})
        if "pose" in channels:
            canvas = np.zeros((dst_h, dst_w, 3), dtype="float32")
            keypoints = {}
            for obj, rec in anim[f]["objects"].items():
                for bone, b in (rec.get("pose_bones") or {}).items():
                    h, t = project(cams[f], b["head"]), project(cams[f], b["tail"])
                    if h is None or t is None:
                        continue
                    to_dst = lambda p: ((p[0] + 0.5 - box[0]) * scale[0] - 0.5, (p[1] + 0.5 - box[1]) * scale[1] - 0.5)
                    h2, t2 = to_dst(h), to_dst(t)
                    keypoints[f"{obj}/{bone}"] = {"head": [round(v, 2) for v in h2], "tail": [round(v, 2) for v in t2]}
                    draw_segments(canvas, [(h2, t2)], POSE_COLOR, width=max(2, dst_w // 300))
            write_png(os.path.join(out, "pose", name), canvas)
            with open(os.path.join(out, "pose", f"{k:04d}.json"), "w") as fj:
                json.dump({"frame": f, "keypoints": keypoints, "pixels": "OpenCV, in the adapted image"}, fj, indent=1)
            emit(f"pose/{name}", [src("animation.json"), src("cameras.json")],
                 {"op": "pose_skeleton", "bones": "every pose bone, head to tail, projected with cameras.json",
                  **geometry, "source_frame": f})
            emit(f"pose/{k:04d}.json", [src("animation.json"), src("cameras.json")],
                 {"op": "pose_keypoints", **geometry, "source_frame": f})
    videos = {}
    if spec.get("video"):
        ffmpeg = shutil.which("ffmpeg")
        for c in channels:
            dest = os.path.join(out, f"{c}.mp4")
            argv = [ffmpeg, "-nostdin", "-v", "error", "-y", "-framerate", f"{fps:g}", "-i",
                    os.path.join(out, c, "%04d.png"), "-c:v", "libx264", "-preset", "medium", "-crf", "12",
                    "-pix_fmt", "yuv420p", "-threads", "4", "-map_metadata", "-1", "-fflags", "+bitexact",
                    "-flags:v", "+bitexact", dest]
            done = subprocess.run(argv, env={**os.environ, "CUDA_VISIBLE_DEVICES": ""}, capture_output=True, text=True,
                                  timeout=600) if ffmpeg else None
            if done and done.returncode == 0:
                videos[c] = f"{c}.mp4"
                emit(f"{c}.mp4", [f"{c}/0000.png .. {c}/{len(frames) - 1:04d}.png"],
                     {"op": "encode", "codec": "libx264 (CPU)", "crf": 12, "pix_fmt": "yuv420p", "fps": fps,
                      "frames": len(frames)})
    receipt = {
        "schema": SCHEMA, "adapter": VERSION, "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "package": {"root": package, "manifest_sha256": sha256_file(os.path.join(package, "manifest.json")),
                    "label": manifest.get("label"), "validation_pass": bool(report and report.get("pass"))},
        "spec": spec, "frames": {"source": frames, "count": len(frames), "fps": fps, "source_fps": src_fps,
                                 "time_s": [round((f - start) / src_fps, 6) for f in frames]},
        "geometry": geometry, "channels": channels, "videos": videos,
        "inputs": [{"path": p, "sha256": h} for p, h in sorted(inputs.items())],
        "outputs": outputs, "seconds": round(time.time() - started, 2),
    }
    with open(os.path.join(out, "adapter_receipt.json"), "w") as f:
        json.dump(receipt, f, indent=1)
    return receipt


if __name__ == "__main__":
    try:
        r = adapt(sys.argv[1], sys.argv[2], json.loads(sys.argv[3]) if len(sys.argv) > 3 else {})
        print("CONTROL_ADAPTER " + json.dumps({"ok": True, "out": sys.argv[2], "outputs": len(r["outputs"]),
                                               "frames": r["frames"]["count"], "seconds": r["seconds"]}))
    except AdapterError as e:
        print("CONTROL_ADAPTER " + json.dumps({"ok": False, "error": str(e)}))
        sys.exit(2)
