"""The external verifier of a Geometry Package, frame by frame, from the package alone (2026-11-12, the user's Test B:
"导出连续 Depth、Normal、Mask、Camera 数据" and P3: "必须验证：深度值的定义 … 相机内外参 … 时间戳 … 所有帧可读取").
Blender opens the package's OWN copy of its scene (scene.blend inside the package) and geopack.py holds every frame
against it; then the frames are held against each other. No bridge, no agent, nothing written into the package.

  blender -b PACKAGE/scene.blend --factory-startup --python ops/verify_package.py -- --package PACKAGE [--out report.json]
                                                [--frames all|sampled] [--addon .../opencode_blender_bridge]

Every frame (unless --frames sampled): its files are there with the manifest's hashes and sizes; depth is finite and
positive exactly where an object id is, the ids are integers of the id map (EXR and PNG alike), normals are unit, the
Cryptomatte names the object the id names, line art is what the raw channels give, raw channels are float32; against
the scene: K and the pose, depth / id / normal against ray casts, id masks inside each mesh's projection, pose bones,
animated properties. Across frames: the frame numbers are consecutive, time steps are 1/fps, K does not jump, the
camera's path has no step or turn many times its usual one, and where the package has motion the camera or something
in the scene does move. Exit 0: accepted. 1: a check fails. 2: could not run.
"""
import argparse
import importlib.util
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else 0.0


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", required=True)
    ap.add_argument("--out")
    ap.add_argument("--frames", default="all", choices=["all", "sampled"])
    ap.add_argument("--addon", default=os.path.join(HERE, "..", "source", "blender", "addon", "opencode_blender_bridge"))
    a = ap.parse_args(argv)
    s = importlib.util.spec_from_file_location("opencode_blender_geopack", os.path.join(os.path.abspath(a.addon), "geopack.py"))
    gp = importlib.util.module_from_spec(s)
    sys.modules["opencode_blender_geopack"] = gp
    s.loader.exec_module(gp)
    import bpy
    root = os.path.abspath(a.package)
    manifest = gp.read_json(os.path.join(root, "manifest.json"))
    start, end = manifest["frames"]["start"], manifest["frames"]["end"]
    own = os.path.join(root, "scene.blend")
    scene_loaded = bool(bpy.data.filepath) and os.path.isfile(own) and gp.sha256_file(bpy.data.filepath) == gp.sha256_file(own)
    frames = list(range(start, end + 1)) if a.frames == "all" else None
    report = gp.validate(root, scene_checks=scene_loaded, sample_frames=frames, write=False)
    # the frames against each other
    cams = gp.read_json(os.path.join(root, "cameras.json"))["frames"]
    fps = manifest["frames"]["fps"]
    across = []

    def check(name, ok, **detail):
        across.append({"check": name, "pass": bool(ok), **detail})

    check("frames_consecutive", [c["frame"] for c in cams] == list(range(start, end + 1)), count=len(cams))
    check("time_steps", all(abs((b["time_s"] - a_["time_s"]) - 1.0 / fps) < 1e-9 for a_, b in zip(cams, cams[1:])), fps=fps)
    timeline = gp.camera_timeline(cams)
    steps, turns, k_jump = [], [], 0.0
    import numpy as np
    for a_, b in zip(cams, cams[1:]):
        A, B = np.array(a_["camera_to_world_blender"]), np.array(b["camera_to_world_blender"])
        steps.append(float(np.linalg.norm(A[:3, 3] - B[:3, 3])))
        R = A[:3, :3].T @ B[:3, :3]
        turns.append(math.degrees(math.acos(max(-1.0, min(1.0, (float(np.trace(R)) - 1.0) / 2.0)))))
        k_jump = max(k_jump, abs(a_["fx"] - b["fx"]) / max(a_["fx"], 1e-9))
    med_step, med_turn = median([x for x in steps if x > 1e-9]), median([x for x in turns if x > 1e-6])
    jumps = [cams[i + 1]["frame"] for i, x in enumerate(steps) if x > max(6 * med_step, 0.05)] + \
            [cams[i + 1]["frame"] for i, x in enumerate(turns) if x > max(6 * med_turn, 5.0)]
    check("camera_path_continuous", not jumps, jumps_at=sorted(set(jumps))[:12], median_step_m=round(med_step, 6), max_step_m=round(max(steps, default=0.0), 6),
          median_turn_deg=round(med_turn, 5), max_turn_deg=round(max(turns, default=0.0), 5))
    check("intrinsics_continuous", k_jump < 0.2, largest_relative_change_of_fx=round(k_jump, 6))
    motion = manifest["channels"].get("motion", {})
    if motion.get("written", True) and "adaptive" in manifest:
        needs = manifest["adaptive"]["needs"]["motion"]
        check("motion_has_a_cause", bool(timeline["moving"] or timeline["lens_changes"] or manifest["adaptive"].get("moving_objects") or "shape or modifier" in needs.get("why", "")),
              why=needs.get("why"))
    per_frame = {}
    for c in report["checks"]:
        name = c["check"]
        if "_f" in name and name.rsplit("_f", 1)[1].isdigit():
            per_frame.setdefault(int(name.rsplit("_f", 1)[1]), []).append(c["pass"])
    frames_checked = sorted(per_frame)
    frames_bad = sorted(f for f, v in per_frame.items() if not all(v))
    ok = bool(report["pass"]) and all(c["pass"] for c in across) and scene_loaded and (a.frames != "all" or frames_checked == list(range(start, end + 1)))
    out = {"schema": "opencode.package-verification/1", "package": root, "pass": ok, "schema_version": manifest.get("schema_version"),
           "generator": manifest.get("generator"), "frames": {"start": start, "end": end, "count": end - start + 1, "checked": len(frames_checked), "failing": frames_bad[:40]},
           "scene": {"loaded_from_the_package": scene_loaded, "blend": bpy.data.filepath or None},
           "channels": {k: {"required": v.get("required", True), "written": v.get("written", True)} for k, v in manifest["channels"].items()},
           "failed": report["failed"] + [c["check"] for c in across if not c["pass"]] + ([] if scene_loaded else ["scene_not_the_packages_own"]),
           "checks_per_frame": {str(f): len(v) for f, v in sorted(per_frame.items())[:3]}, "across_frames": across, "camera_timeline": timeline,
           "validation": {"pass": report["pass"], "coverage": report["coverage"], "checks": len(report["checks"]), "notes": report["notes"]},
           "blender": bpy.app.version_string, "verifier": {"script": os.path.abspath(__file__), "geopack": gp.VERSION}}
    if a.out:
        with open(a.out, "w") as f:
            json.dump(out, f, indent=1, default=str)
    print("VERIFY_PACKAGE " + json.dumps({"pass": ok, "frames": out["frames"], "failed": out["failed"][:12]}), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    try:
        code = main(argv)
    except Exception as error:
        import traceback
        traceback.print_exc()
        print(f"VERIFY_PACKAGE could not run: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        code = 2
    sys.stdout.flush()
    os._exit(code)
