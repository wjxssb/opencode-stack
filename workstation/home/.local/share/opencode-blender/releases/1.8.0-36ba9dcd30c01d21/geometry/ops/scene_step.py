"""One step of a scene on disk, in a Blender of its own: the unit the self-correction loop is built from (2026-11-12, the
user's P4: "OBSERVE → EVALUATE → DIAGNOSE → REFLECT → REPAIR → VERIFY → COMMIT … 如果修复效果变差，自动回滚" and P5:
"必须实际测试进程退出和重新启动后的恢复能力"). A step file is never changed: a repair opens it, applies its operations
through the add-on's own edit path (one transaction, the ops' own checks, the edit's audit, a history step with its
checkpoint and scene diff) and writes the result to a NEW file. So a failed edit, an exception, a crash, a timeout
or a kill -9 leave the step they started from exactly as it was: the way back is the file.

  blender -b --factory-startup --python ops/scene_step.py -- --request REQ.json --result RES.json [--addon-parent DIR]

Requests ({op, …}); the answer is written to --result (whole, then renamed) and printed as one `SCENE_STEP {…}` line:
  new       {out, state_out?}                             an empty scene saved as `out`: where a scene that is built starts
  package   {blend, out, frames?, resolution?, label?, threads?}
                                                          the Geometry Package of a step (geopack.py: export, then its own
                                                          validation against the scene); {receipt, validation}
  open      {blend, out, state_out?}                      a scene taken in: every object gets its uid (kept ones stay), saved
                                                          as `out` with the paths the file had; {snapshot_sha256, objects, identity}
  observe   {blend, spec?, gates?, stage?, graph?: [uid|name] | true, state_out?, diff_from?: state.json,
             look?: {size, frame?, out, when?: "gates_pass" | "always"}}
                                                          the scene measured: its state and snapshot hash, the quality gates
                                                          against the gate spec, graph rows of the named objects, and with
                                                          diff_from the scene diff (opencode.scene-diff/2) from that state,
                                                          recomputed here from the file alone. With look (last, after all of
                                                          that): the camera's picture for a model to compare with a photo
                                                          (gates.look_render), by default only when every gate passes
  suggest   {blend, spec, size, frame?, boxes: {uid: box}, shape?: [uid]}
                                                          a model's reading of the photo turned into measured one-object
                                                          repairs (gates.photo_suggestions)
  apply     {blend, out, ops?, code?, justification?, intent, operation_id, session?, trace?, deadline_s?, state_out?}
                                                          the operations as one edit; applied → the result saved as `out` with
                                                          its state, the diff before→after and what it touched; not applied →
                                                          no file, the error, and how the edit was reverted
  export    {blend, out}                                  a copy of a step for its owner (paths rewritten for where it lies)

Faults for the loop's own tests come from the environment, never from a request (SCENE_STEP_FAULT = crash | hang |
raise | tamper_diff, at SCENE_STEP_FAULT_AT = apply | observe; SCENE_STEP_FAULT_ONCE = a marker file: the fault
happens once). Exit 0: the request was answered (an edit that was not applied is an answer). 2: it could not run.
"""
import argparse
import hashlib
import json
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_whole(path, value):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(value, f, indent=1, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def fault(at):
    """The injected fault for this point, once if a marker is named."""
    kind = os.environ.get("SCENE_STEP_FAULT")
    if not kind or os.environ.get("SCENE_STEP_FAULT_AT", "apply") != at:
        return None
    marker = os.environ.get("SCENE_STEP_FAULT_ONCE")
    if marker:
        if os.path.exists(marker):
            return None
        with open(marker, "w") as f:
            f.write(f"{kind} at {at}, pid {os.getpid()}, {time.time()}\n")
    return kind


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--request", required=True)
    ap.add_argument("--result", required=True)
    ap.add_argument("--addon-parent", default=os.path.join(HERE, "..", "source", "blender", "addon"))
    a = ap.parse_args(argv)
    with open(a.request) as f:
        req = json.load(f)
    sys.path.insert(0, os.path.abspath(a.addon_parent))
    import bpy
    import opencode_blender_bridge.edit as ed
    import opencode_blender_bridge.gates as gates
    import opencode_blender_bridge.runtime as rt
    import opencode_blender_bridge.scene_state as ss
    si = ss.si

    def save_as(path, remap):
        tmp = path + ".partial.blend"
        res = bpy.ops.wm.save_as_mainfile(filepath=tmp, copy=True, check_existing=False, relative_remap=remap)
        if "FINISHED" not in res or not os.path.isfile(tmp):
            raise RuntimeError(f"save_as_mainfile returned {res}")
        with open(tmp, "rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, path)               # a step file is whole or absent
        return sha256_file(path)

    op = req.get("op")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    rt.register_handlers()
    if op == "new":
        dest = os.path.abspath(req["out"])
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        bpy.ops.wm.save_as_mainfile(filepath=dest, check_existing=False)
        blend = dest
    else:
        blend = os.path.abspath(req["blend"])
        bpy.ops.wm.open_mainfile(filepath=blend)
    bpy.context.view_layer.update()
    rt.ensure_identity()
    scene = bpy.context.scene
    out = {"schema": "opencode.scene-step/1", "op": op, "blend": blend, "blender": bpy.app.version_string, "addon": rt.RUNTIME_VERSION}
    if op == "package":
        import importlib.util
        gs = importlib.util.spec_from_file_location("opencode_blender_geopack_job", os.path.join(os.path.abspath(a.addon_parent), "opencode_blender_bridge", "geopack.py"))
        gp = importlib.util.module_from_spec(gs)
        gs.loader.exec_module(gp)
        spec = {"op": "export", "out": os.path.abspath(req["out"]), "label": req.get("label"), "preview": bool(req.get("preview", True)),
                **{k: req[k] for k in ("frames", "resolution", "threads", "resume") if req.get(k) is not None}}
        try:
            receipt = gp.run(spec)
            out.update({"ok": True, "package": spec["out"], "validation": receipt.get("validation"), "seconds": receipt.get("seconds"), "rendered": receipt.get("rendered"),
                        "schema_version": receipt.get("schema_version"), "geopack": receipt.get("geopack"), "cpu_only": receipt.get("cpu_only"),
                        "snapshot_sha256": receipt.get("snapshot_sha256"), "stages": receipt.get("stages")})
        except gp.PackageError as error:
            out.update({"ok": True, "package": None, "error": {"code": str(error).split(":")[0], "message": str(error)[:600]}})
        write_whole(a.result, out)
        print("SCENE_STEP " + json.dumps({"op": op, "ok": True, "validation": (out.get("validation") or {}).get("pass")}), flush=True)
        return 0

    def state_now(path=None):
        with rt.quiet("state"):
            state = ss.read_state(bpy.context.scene)        # asked for now: a reverted edit replaced the scene's data-blocks
        if path:
            ss.write_json(path, state)
        return state

    if op == "new":
        state = state_now(req.get("state_out"))
        out.update({"ok": True, "out": blend, "out_sha256": sha256_file(blend), "snapshot_sha256": state["snapshot_sha256"], "input_snapshot_sha256": state["snapshot_sha256"],
                    "objects": 0, "identity": {"property": 0, "name": 0}, "names": {}})
    elif op == "open":
        ident = ss.identities(scene)
        found = state_now()["snapshot_sha256"]          # the scene as given, where it lies: what a later call knows it by
        sha = save_as(os.path.abspath(req["out"]), os.path.dirname(os.path.abspath(req["out"])) != os.path.dirname(blend) and not req.get("same_paths"))
        # the state is the saved step's, read where it lies: external files are named by where the scene's own file is
        bpy.ops.wm.open_mainfile(filepath=os.path.abspath(req["out"]))
        bpy.context.view_layer.update()
        rt.ensure_identity()
        scene = bpy.context.scene
        state = state_now(req.get("state_out"))
        out.update({"ok": True, "out": os.path.abspath(req["out"]), "out_sha256": sha, "snapshot_sha256": state["snapshot_sha256"],
                    "input_snapshot_sha256": found,
                    "objects": len(state["objects"]), "identity": {s: sum(1 for v in ident.values() if v[1] == s) for s in ("property", "name")},
                    "names": {v[0]: n for n, v in ident.items()}})
    elif op == "observe":
        kind = fault("observe")
        if kind == "crash":
            os.kill(os.getpid(), 9)
        if kind == "hang":
            time.sleep(3600)
        state = state_now(req.get("state_out"))
        out.update({"ok": True, "snapshot_sha256": state["snapshot_sha256"], "objects": len(state["objects"]),
                    "names": {u: o["name"] for u, o in state["objects"].items()},
                    "parents": {u: o["parent"] for u, o in state["objects"].items() if o.get("parent")}})
        # what a repair may not change without saying so: each mesh's counts and the box of its own vertices (local)
        ident = ss.identities(bpy.context.scene)
        out["meshes"] = {}
        for o in bpy.context.scene.objects:
            if o.type == "MESH" and o.data is not None:
                box = [[round(min(c[i] for c in o.bound_box), 5) for i in range(3)], [round(max(c[i] for c in o.bound_box), 5) for i in range(3)]]
                from mathutils import Vector as _V
                wc = [o.matrix_world @ _V(c) for c in o.bound_box]
                world_box = [[round(min(c[i] for c in wc), 5) for i in range(3)], [round(max(c[i] for c in wc), 5) for i in range(3)]]
                out["meshes"][ident[o.name][0]] = {"verts": len(o.data.vertices), "edges": len(o.data.edges), "faces": len(o.data.polygons), "box": box,
                                                   "world_box": world_box}
        # and each animation channel's keys (frame, value), so that a key repair is held to the keys it needed to touch
        out["keys"] = {}
        for o in bpy.context.scene.objects:
            chans = {}
            for label, block in (("", o), ("data.", getattr(o, "data", None))):
                for fc in ss.fcurves_of(block):
                    pts = sorted((round(kp.co[0], 3), round(kp.co[1], 6)) for kp in fc.keyframe_points)
                    if pts:
                        chans[f"{label}{fc.data_path}[{fc.array_index}]"] = [list(p) for p in pts[:600]]
            if chans:
                out["keys"][ident[o.name][0]] = chans
        if req.get("spec") is not None or req.get("gates") is not None:
            spec = dict(req.get("spec") or {})
            if req.get("stage"):
                spec["stage"] = str(req["stage"])
            with rt.quiet("gates"):
                out["gates"] = gates.run(spec, req.get("gates") or None)
        want = req.get("graph")
        if want:
            names = None
            if want is not True:
                look = gates.Look({})
                names = [o.name for o in (look.find(r) for r in want) if o is not None]
            g = ss.graph(scene, names, keys=bool(req.get("graph_keys")))
            out["graph"] = g["objects"] if names is not None else g
        if req.get("diff_from"):
            before = ss.read_json(req["diff_from"])
            out["diff"] = si.compact_diff(si.diff2(before, state))
            out["diff_from_snapshot"] = before.get("snapshot_sha256")
        lk = req.get("look")
        if lk:
            # last: the render changes colours and settings in memory (this process saves nothing)
            if lk.get("when", "gates_pass") == "gates_pass" and (out.get("gates") or {}).get("pass") is not True:
                out["look"] = {"rendered": False, "why": "not every measured gate passes: the photo is compared once they do"}
            else:
                with rt.quiet("look"):
                    out["look"] = gates.look_render(dict(req.get("spec") or {}), lk)
    elif op == "suggest":
        with rt.quiet("suggest"):
            out.update({"ok": True, "suggestions": gates.photo_suggestions(dict(req.get("spec") or {}), req)})
    elif op == "apply":
        before = state_now()
        n = [0]
        p = {"operation_id": str(req["operation_id"]), "session": req.get("session") or "scene-loop", "client": "scene_step.py",
             "subgoal": req.get("subgoal") or "repair", "intent": req.get("intent") or "repair", "expected_scene_revision": rt.REV.scene,
             "observe": False, "allow_while_human": True, "trace": req.get("trace") or {}}
        for k in ("ops", "code", "justification", "deadline_s", "verify", "targets"):
            if req.get(k) is not None:
                p[k] = req[k]
        kind = fault("apply")
        if kind == "raise":
            p["code"] = (p.get("code") or "") + "\nraise RuntimeError('injected: bpy exception in the repair')\n"
            p.setdefault("justification", "fault injection")
        t0 = time.perf_counter()
        r = ed.edit(p)
        if kind == "crash":
            os.kill(os.getpid(), 9)             # after the change, before anything is saved: the step it started from stands
        if kind == "hang":
            time.sleep(3600)
        state = r.get("state")
        error = r.get("error") or None
        applied = state in ("ACCEPTED", "VERIFYING") and not error
        verification = r.get("verification") or {}
        out["edit"] = {"state": state, "txn": r.get("txn"), "step": r.get("step"), "level": r.get("level"), "ms": round((time.perf_counter() - t0) * 1000, 1),
                       "error": error, "revert": r.get("revert"), "kept": r.get("kept"), "notes": r.get("notes"),
                       "verdict": verification.get("verdict"), "results": r.get("results"),
                       "refuted": [x for x in verification.get("results") or [] if x.get("verdict") not in ("SUPPORTED",)][:8],
                       "audit": {k: (r.get("audit") or {}).get(k) for k in ("errors", "warnings", "caused")} if r.get("audit") else None}
        after = state_now()
        d = si.compact_diff(si.diff2(before, after, link={"operation_id": p["operation_id"], "txn": r.get("txn"), **{k: v for k, v in (req.get("trace") or {}).items() if k in ("trace_id", "span_id")}}))
        out.update({"ok": True, "applied": bool(applied), "before_snapshot_sha256": before["snapshot_sha256"], "snapshot_sha256": after["snapshot_sha256"],
                    "changed": after["snapshot_sha256"] != before["snapshot_sha256"]})
        if applied:
            if kind == "tamper_diff" and d.get("touched"):
                d["touched"] = d["touched"][1:]                 # the record now says less than the files do
                d["objects"] = {u: v for u, v in (d.get("objects") or {}).items() if u in d["touched"]}
            out["diff"] = d
            out["touched"] = d.get("touched") or []
            out["out"] = os.path.abspath(req["out"])
            out["out_sha256"] = save_as(out["out"], False)
            if req.get("state_out"):
                ss.write_json(req["state_out"], after)
        else:
            # not applied: nothing is saved. What the add-on's own revert left is reported; the file is the way back either way.
            out["left_changed"] = out["changed"]
    elif op == "export":
        dest = os.path.abspath(req["out"])
        sha = save_as(dest, os.path.dirname(dest) != os.path.dirname(blend) and not req.get("same_paths"))
        bpy.ops.wm.open_mainfile(filepath=dest)         # read back where it lies: the snapshot its owner's tools will see
        bpy.context.view_layer.update()
        rt.ensure_identity()
        out.update({"ok": True, "out": dest, "out_sha256": sha, "snapshot_sha256": state_now()["snapshot_sha256"]})
    else:
        raise ValueError(f"unknown op {op!r}: new, open, observe, apply, export, package, suggest")
    write_whole(a.result, out)
    print("SCENE_STEP " + json.dumps({k: out.get(k) for k in ("op", "ok", "applied", "snapshot_sha256") if k in out}), flush=True)
    return 0


if __name__ == "__main__":
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    try:
        code = main(argv)
    except Exception as error:
        traceback.print_exc()
        print(f"SCENE_STEP could not run: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        try:
            i = argv.index("--result")
            write_whole(argv[i + 1], {"schema": "opencode.scene-step/1", "ok": False, "error": {"code": "STEP_FAILED", "message": f"{type(error).__name__}: {error}"[:600]}})
        except Exception:
            pass
        code = 2
    sys.stdout.flush()
    os._exit(code)      # Blender's own exit code is 0 whatever a script returns
