"""Did a repair stay inside what it was allowed to change? Two saved scenes (the one the errors were seeded into, or any
earlier accepted state, and the final one) are read again from their files and compared per uid: every object that
no diagnosis named must keep every hash (geometry, deform, transform, animation, material, visibility) and its
values (2026-11-12, the user: "准确定位并修正，同时不破坏已经完成的部分 … 必须使用外部可复现的验证脚本检查结果").
From files only: no bridge, no agent, nothing written but the report.

  blender -b --factory-startup --python ops/fence_check.py -- --before A.blend --after B.blend --named NAMED.json
                                                              [--out report.json] [--addon .../opencode_blender_bridge]

NAMED.json: a list of uids (or {"uids": […]}): the objects the diagnoses named. Allowed to differ: those, their
children, and objects that follow one of them by a constraint or driver. The scene's own settings (render, frames)
are reported under `scene`; --scene-may-change says they were part of the repair.
Exit 0: nothing outside the fence differs. 1: something does (the report names it). 2: could not run.
"""
import argparse
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--before", required=True)
    ap.add_argument("--after", required=True)
    ap.add_argument("--named", required=True)
    ap.add_argument("--out")
    ap.add_argument("--scene-may-change", action="store_true")
    ap.add_argument("--addon", default=os.path.join(HERE, "..", "source", "blender", "addon", "opencode_blender_bridge"))
    a = ap.parse_args(argv)
    s = importlib.util.spec_from_file_location("opencode_blender_scene_state", os.path.join(os.path.abspath(a.addon), "scene_state.py"))
    ss = importlib.util.module_from_spec(s)
    sys.modules["opencode_blender_scene_state"] = ss
    s.loader.exec_module(ss)
    si = ss.si
    import bpy
    with open(a.named) as f:
        named = json.load(f)
    named = set(named["uids"] if isinstance(named, dict) else named)
    before = ss.state_of_file(os.path.abspath(a.before))
    after = ss.state_of_file(os.path.abspath(a.after))
    graph = ss.graph(bpy.context.scene)                     # of the final scene: who follows whom
    follows = {row["uid"]: set(row.get("depends_on") or []) | ({row["parent_uid"]} if row.get("parent_uid") else set()) for row in graph["objects"]}
    allowed = set(named)
    grew = True
    while grew:
        grew = False
        for u, deps in follows.items():
            if u not in allowed and deps & allowed:
                allowed.add(u)
                grew = True
    d = si.diff2(before, after)
    hashes = ("geometry_sha256", "deform_sha256", "transform_sha256", "animation_sha256", "material_sha256", "visibility_sha256")
    A, B = before["objects"], after["objects"]
    outside, kept = [], 0
    for u in sorted(set(A) | set(B)):
        if u in allowed:
            continue
        if u not in A or u not in B:
            outside.append({"uid": u, "name": (B.get(u) or A.get(u))["name"], "what": "added" if u not in A else "removed"})
            continue
        differing = [h for h in hashes if h in A[u] and A[u].get(h) != B[u].get(h)]
        if differing or A[u].get("values") != B[u].get("values") or A[u].get("parent") != B[u].get("parent") or A[u]["name"] != B[u]["name"]:
            outside.append({"uid": u, "name": B[u]["name"], "what": differing or ["values"], "delta": (d.get("values") or {}).get(u)})
        else:
            kept += 1
    scene = {k: d.get(k) for k in ("render", "frames", "resolution", "world", "lights", "camera_values") if d.get(k)}
    scene_changed = bool((d.get("render") or {}).get("changed")) or bool(d.get("frames")) or bool(d.get("resolution")) or bool(d.get("world")) or bool(d.get("lights"))
    ok = not outside
    out = {"schema": "opencode.fence-check/1", "pass": ok, "before": {"blend": os.path.abspath(a.before), "snapshot_sha256": before["snapshot_sha256"]},
           "after": {"blend": os.path.abspath(a.after), "snapshot_sha256": after["snapshot_sha256"]},
           "objects": len(set(A) | set(B)), "named": sorted(named), "allowed": len(allowed), "kept_every_hash": kept,
           "differs_inside": sorted(u for u in d.get("touched") or [] if u in allowed), "outside": outside,
           "scene": scene, "scene_changed": scene_changed, "identical": before["snapshot_sha256"] == after["snapshot_sha256"],
           "blender": bpy.app.version_string}
    if a.out:
        with open(a.out, "w") as f:
            json.dump(out, f, indent=1, default=str)
    print("FENCE_CHECK " + json.dumps({"pass": ok, "kept_every_hash": kept, "outside": [o["name"] for o in outside], "differs_inside": len(out["differs_inside"]),
                                       "identical": out["identical"]}), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    try:
        code = main(argv)
    except Exception as error:
        import traceback
        traceback.print_exc()
        print(f"FENCE_CHECK could not run: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        code = 2
    sys.stdout.flush()
    os._exit(code)
