"""Verification predicates, evaluated in Blender against the current scene.

Each predicate returns SUPPORTED (the fact holds), REFUTED (it does not: actual values attached) or UNRESOLVED (it
could not be evaluated, or it needs eyes: kind "visual"). A result is never "probably": UNRESOLVED is not success.

Every object a predicate names (object, support, to, objects[…]) may be a name, {"uid": …} or a uid string; a
result names the object it found and its uid.

kinds:
  exists {object, type?}                     absent {object | uid}
  prop {object | datablock, path, equals | min | max, tol?}
  bbox {object, min?, max?, center?, dims?, tol?}      (evaluated world AABB)
  location {object, equals, tol?, world?}
  mesh {object, verts?, edges?, faces?, *_min?, *_max?}
  material {object, slot?, name?, name_prefix?, inputs {socket: value}, tol?}
  rests_on {object, support, tol?, centered?}  (object's bottom on the support's top, footprint inside)
  count {type?, name_prefix?, equals | min | max}
  expr {expr, equals? | true? , tol?}        (read-only Python expression, bpy/Vector available)
  visual {question, views?}                  (always UNRESOLVED here; the model judges the returned frames)
  in_frame {objects | object, camera?, min_fraction?, margin?, frames?}   (the share of each object's points the camera frames;
                                             frames [start, end]: the worst of the frames sampled between them)
  aims_at {object, toward | point, max_angle_deg?}        (the object's front against the way to the target, in degrees)
  faces {object, toward | point | direction, axis?, yaw_only?, max_angle_deg?}
  keyframes {object, path, index?, keys [{frame, value?}], absent [frames], tol?}
  constraint {object, name? | type?, target?, enabled?, absent?}
  in_collection {object, collection, only?, absent?}
  on_path {object, curve, frames [start, end], tol?}       (how far from the curve the object is over those frames)
  bones {object, names}                      assembly_bbox {objects, min?, max?, center?, dims?, tol?}
"""
import math

import bpy
from mathutils import Vector

from . import runtime as rt

SUPPORTED, REFUTED, UNRESOLVED = "SUPPORTED", "REFUTED", "UNRESOLVED"


def _num(x):
    if isinstance(x, bool):
        return x
    if isinstance(x, (int, float)):
        return float(x)
    if hasattr(x, "__len__") and not isinstance(x, str):
        return [_num(v) for v in x]
    return x


def _close(actual, expected, tol):
    if expected is None:  # a wildcard inside an expected vector, e.g. min [null, null, 0]
        return True
    if isinstance(expected, (list, tuple)):
        if not hasattr(actual, "__len__") or len(actual) < len(expected):
            return False
        return all(_close(a, e, tol) for a, e in zip(actual, expected))
    if isinstance(expected, bool) or isinstance(actual, bool):
        return bool(actual) == bool(expected)
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(float(actual) - float(expected)) <= tol
    return str(actual) == str(expected)


def _datablock(p):
    if p.get("object") is not None or p.get("uid") is not None:
        o = rt._obj(p.get("object") if p.get("uid") is None else {"uid": p["uid"]})
        alias = rt.datablock_alias(p.get("object")) if o is None and p.get("uid") is None else None
        return alias[0] if alias else o
    path = p.get("datablock")
    if path:
        return eval(path, {"bpy": bpy})  # e.g. bpy.data.materials["Red"] / bpy.context.scene
    return bpy.context.scene


def _resolve_prop(owner, path):
    try:
        return owner.path_resolve(path)
    except Exception:
        cur = owner
        for part in path.split("."):
            cur = getattr(cur, part)
        return cur


def _bbox_of(p):
    o = rt._obj(p["object"])
    if o is None:
        return None, None, None
    lo, hi = rt.world_bbox(o)
    return o, lo, hi


KINDS = ("exists", "absent", "prop", "location", "bbox", "mesh", "material", "rests_on", "count", "expr", "visual", "attached", "connected",
         "in_frame", "aims_at", "faces", "keyframes", "constraint", "in_collection", "on_path", "bones", "assembly_bbox")
REF_KEYS = ("object", "support", "to", "toward", "camera", "curve")   # fields that name one object
REF_LIST_KEYS = ("objects",)


def resolve_refs(p):
    """The predicate with every object reference as the object's current name: {"uid": …} and uid strings are looked
    up now, so a check written before a rename still finds the object. One that finds nothing stays as a label
    ("uid:…") and the check refutes it as missing."""
    out = None
    for k in REF_KEYS:
        v = p.get(k)
        if isinstance(v, dict) or (isinstance(v, str) and bpy.data.objects.get(v) is None and rt._obj(v) is not None):
            out = out or dict(p)
            out[k] = rt.name_of(v)
    for k in REF_LIST_KEYS:
        v = p.get(k)
        if isinstance(v, (list, tuple)) and any(isinstance(x, dict) or (isinstance(x, str) and bpy.data.objects.get(x) is None) for x in v):
            out = out or dict(p)
            out[k] = [rt.name_of(x) for x in v]
    if p.get("object") is None and p.get("uid") is not None and p.get("kind") != "absent":
        out = out or dict(p)
        out["object"] = rt.name_of({"uid": p["uid"]})
    return out or p
MESH_KEYS = ("verts", "faces", "edges", "verts_min", "verts_max", "faces_min", "faces_max", "edges_min", "edges_max")


def normalize(p):
    """The same unambiguous shape repairs as the orchestrator's (lib/normalize.mjs), for every client."""
    if not isinstance(p, dict) or isinstance(p.get("kind"), str):
        return p
    keys = list(p)
    if len(keys) == 1 and keys[0] in KINDS and isinstance(p[keys[0]], dict):
        return {"kind": keys[0], **p[keys[0]]}
    if isinstance(p.get("type"), str) and p["type"] in KINDS:
        return {"kind": p["type"], **{k: v for k, v in p.items() if k != "type"}}
    for test, kind in ((lambda: "expr" in p, "expr"), (lambda: "support" in p, "rests_on"),
                       (lambda: any(k in p for k in MESH_KEYS), "mesh"),
                       (lambda: any(k in p for k in ("min", "max", "center", "dims")) and "object" in p, "bbox"),
                       (lambda: "path" in p, "prop"), (lambda: "inputs" in p and "object" in p, "material"),
                       (lambda: "question" in p, "visual")):
        if test():
            return {"kind": kind, **p}
    return p


def check(p, dg=None):
    p = normalize(p)
    kind = p.get("kind")
    tol = float(p.get("tol", 1e-3))
    try:
        p = resolve_refs(p)
    except Exception:
        pass
    base = {"kind": kind, **({"object": p["object"]} if "object" in p else {})}
    found = rt._obj(p["object"]) if isinstance(p.get("object"), str) else None
    if found is not None:
        base["uid"] = rt.uid_of(found)
    try:
        if kind == "exists":
            o = rt._obj(p["object"])
            if o is None:
                return {**base, "verdict": REFUTED, "actual": None,
                        "closest": rt._close(p["object"], [x.name for x in bpy.data.objects])}
            ok = p.get("type") is None or o.type == str(p["type"]).upper()
            return {**base, "verdict": SUPPORTED if ok else REFUTED, "actual": {"type": o.type, "uid": rt.uid_of(o), "session_uid": o.session_uid}}
        if kind == "absent":
            o = rt._obj({"uid": p["uid"]} if p.get("uid") is not None else p["object"])
            return {**base, "verdict": SUPPORTED if o is None else REFUTED, "actual": None if o is None else o.name}
        if kind == "prop":
            owner = _datablock(p)
            if owner is None:
                return {**base, "verdict": REFUTED, "actual": "owner missing"}
            v = _num(_resolve_prop(owner, p["path"]))
            return _compare(base | {"path": p["path"]}, v, p, tol)
        if kind == "location":
            o = rt._obj(p["object"])
            if o is None:
                return {**base, "verdict": REFUTED, "actual": "missing"}
            v = list(o.matrix_world.translation) if p.get("world") else list(o.location)
            return _compare(base, [rt._r(x, 6) for x in v], p, tol)
        if kind == "bbox":
            o, lo, hi = _bbox_of(p)
            if o is None:
                return {**base, "verdict": REFUTED, "actual": "missing"}
            actual = {"min": rt._vec(lo, 5), "max": rt._vec(hi, 5),
                      "center": rt._vec([(a + b) / 2 for a, b in zip(lo, hi)], 5), "dims": rt._vec([b - a for a, b in zip(lo, hi)], 5)}
            fails = [k for k in ("min", "max", "center", "dims") if k in p and not _close(actual[k], p[k], tol)]
            return {**base, "verdict": REFUTED if fails else SUPPORTED, "actual": actual,
                    **({"failed": fails} if fails else {})}
        if kind == "mesh":
            o = rt._obj(p["object"])
            if o is None or o.type != "MESH":
                return {**base, "verdict": REFUTED, "actual": None if o is None else o.type}
            c = rt._mesh_counts(o)
            fails = []
            for k in ("verts", "edges", "faces"):
                if k in p and c[k] != int(p[k]):
                    fails.append(k)
                if f"{k}_min" in p and c[k] < int(p[f"{k}_min"]):
                    fails.append(f"{k}_min")
                if f"{k}_max" in p and c[k] > int(p[f"{k}_max"]):
                    fails.append(f"{k}_max")
            return {**base, "verdict": REFUTED if fails else SUPPORTED, "actual": c, **({"failed": fails} if fails else {})}
        if kind == "material":
            return _material(base, p, tol)
        if kind == "rests_on":
            return _rests_on(base, p, tol)
        # Structure (2026-11-08: engine bells, a wing and a body flap left floating 0.6-2.6 m off a fuselage passed every check, since no
        # predicate could say a part is attached). attached {object, to, max_gap?}: they touch (within max_gap, default 5 mm, or one inside
        # the other). connected {objects}: those parts form one touching assembly; the result names the separate groups.
        if kind in ("attached", "connected"):
            from . import audit
            dg = audit._dg()
            bodies = audit.bodies_of(dg)
            names = [p["object"], p["to"]] if kind == "attached" else list(dict.fromkeys(p.get("objects") or []))
            missing = [n for n in names if n not in bodies]
            if missing or len(names) < 2:
                return {**base, "verdict": REFUTED, "actual": {"missing": missing} if missing else "give two or more objects"}
            if kind == "attached":
                A, B = bodies[names[0]], bodies[names[1]]
                gap = 0.0 if audit.touching(A, B, dg) else audit.gap_between(A, B, dg)
                limit = float(p.get("max_gap", audit.ATTACH))
                ok = gap is not None and gap <= limit
                return {**base, "to": names[1], "verdict": SUPPORTED if ok else REFUTED,
                        "actual": {"gap": gap if gap is not None else "more than 5 m", "max_gap": limit}}
            graph = audit.contact_graph(names=names, budget_s=float(p.get("budget_s", 3.0)), dg=dg)
            link = {n: {n} for n in names}
            for a, b in graph["pairs"]:
                if a in link and b in link and link[a] is not link[b]:
                    merged = link[a] | link[b]
                    for n in merged:
                        link[n] = merged
            groups = sorted({frozenset(g) for g in link.values()}, key=len, reverse=True)
            ok = len(groups) == 1 and graph["complete"]
            return {**base, "verdict": SUPPORTED if ok else REFUTED,
                    "actual": {"groups": [sorted(g) for g in groups][:8], "complete": graph["complete"]}}
        if kind == "count":
            objs = [o for o in bpy.context.scene.objects
                    if (p.get("type") is None or o.type == str(p["type"]).upper())
                    and (p.get("name_prefix") is None or o.name.startswith(p["name_prefix"]))]
            res = _compare(base, len(objs), p, 0)
            by = {}
            for o in bpy.context.scene.objects:
                by[o.type] = by.get(o.type, 0) + 1
            res["by_type"] = by  # a refuted count is nearly always a forgotten camera or light: show what is counted
            if res["verdict"] == REFUTED and p.get("type") is None:
                res["note"] = "count covers every object in the scene (cameras and lights included); filter with type/name_prefix"
            return res
        if kind == "expr":
            env = {"bpy": bpy, "Vector": Vector, "math": math, "C": bpy.context, "D": bpy.data}
            v = _num(eval(compile(p["expr"], "<obb-verify>", "eval"), env))
            if "equals" not in p and "min" not in p and "max" not in p:
                return {**base, "expr": p["expr"], "verdict": SUPPORTED if bool(v) else REFUTED, "actual": v}
            return _compare(base | {"expr": p["expr"]}, v, p, tol)
        if kind in SCENE_CHECKS:
            return SCENE_CHECKS[kind](base, p, tol)
        if kind == "visual":
            return {**base, "verdict": UNRESOLVED, "question": p.get("question"), "needs": "eyes",
                    "how": "Look at the frames returned with this result and record your verdict with blender_verify visual_verdict."}
        return {**base, "verdict": UNRESOLVED, "error": f"unknown predicate kind '{kind}': predicates are objects like "
                "{\"kind\": \"bbox\", \"object\": \"Crate\", \"min\": [...]}", "valid": list(KINDS)}
    except Exception as e:
        return {**base, "verdict": UNRESOLVED, "error": f"{type(e).__name__}: {e}"[:300]}


def _compare(base, v, p, tol):
    if "equals" in p:
        ok = _close(v, p["equals"], tol)
        return {**base, "verdict": SUPPORTED if ok else REFUTED, "actual": v, "expected": p["equals"], "tol": tol}
    lo, hi = p.get("min"), p.get("max")
    if lo is None and hi is None:
        return {**base, "verdict": UNRESOLVED, "actual": v, "error": "give equals, min or max"}
    ok = (lo is None or v >= lo - tol) and (hi is None or v <= hi + tol)
    return {**base, "verdict": SUPPORTED if ok else REFUTED, "actual": v, "min": lo, "max": hi}


def _material(base, p, tol):
    o = rt._obj(p["object"])
    if o is None:
        return {**base, "verdict": REFUTED, "actual": "missing object"}
    slots = [s.material for s in o.material_slots]
    idx = int(p.get("slot", o.active_material_index if slots else 0))
    m = slots[idx] if 0 <= idx < len(slots) else None
    if m is None:
        return {**base, "verdict": REFUTED, "actual": {"slots": [s.name if s else None for s in slots]}}
    fails = []
    actual = {"material": m.name}
    if p.get("name") and m.name != p["name"]:
        fails.append("name")
    if p.get("name_prefix") and not m.name.startswith(p["name_prefix"]):
        fails.append("name_prefix")
    inputs = p.get("inputs") or {}
    if inputs:
        node = next((n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None) if m.use_nodes and m.node_tree else None
        if node is None:
            return {**base, "verdict": REFUTED, "actual": {**actual, "principled": None}}
        for name, want in inputs.items():
            sock = node.inputs.get(rt.SOCKET_ALIASES.get(name, name)) or node.inputs.get(name)
            if sock is None:
                fails.append(f"no input {name}")
                continue
            have = _num(sock.default_value)
            if isinstance(want, (list, tuple)) and isinstance(have, list):
                have = have[:len(want)]
            actual[name] = [rt._r(x, 4) for x in have] if isinstance(have, list) else rt._r(have, 4)
            if not _close(have, want, tol if p.get("tol") is not None else 0.02):
                fails.append(name)
    return {**base, "verdict": REFUTED if fails else SUPPORTED, "actual": actual, **({"failed": fails} if fails else {})}


def _rests_on(base, p, tol):
    o = rt._obj(p["object"])
    s = rt._obj(p["support"])
    if o is None or s is None:
        return {**base, "verdict": REFUTED, "actual": {"object": o is not None, "support": s is not None}}
    lo, hi = rt.world_bbox(o)
    slo, shi = rt.world_bbox(s)
    gap = lo[2] - shi[2]
    cx, cy = (lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2
    inside = slo[0] - tol <= cx <= shi[0] + tol and slo[1] - tol <= cy <= shi[1] + tol
    centered = abs(cx - (slo[0] + shi[0]) / 2) <= max(tol, 1e-3) and abs(cy - (slo[1] + shi[1]) / 2) <= max(tol, 1e-3)
    ok = abs(gap) <= tol and inside and (centered or not p.get("centered"))
    return {**base, "support": p["support"], "verdict": SUPPORTED if ok else REFUTED,
            "actual": {"gap": rt._r(gap, 5), "footprint_inside": inside, "centered": centered,
                       "object_center_xy": [rt._r(cx, 5), rt._r(cy, 5)]}}


# ----------------------------------------------------------------------------------------------- camera, facing, animation

def _target_point(p):
    """(world point, name) a predicate aims at: toward (an object: the middle of its bounds, parts included) or point."""
    from . import measure as ms
    if p.get("toward") is not None:
        o = rt._obj(p["toward"])
        if o is None:
            return None, rt.ref_label(p["toward"])
        return ms.center(ms.points_of([o], rt._depsgraph())), o.name
    if p.get("point") is not None:
        return Vector([float(v) for v in p["point"]]), None
    return None, None


def _over_frames(frames, limit, fn):
    """fn() at the frames sampled between frames[0] and frames[1], the scene put back where it was: [(frame, result)]."""
    from . import measure as ms
    scene = bpy.context.scene
    here = scene.frame_current
    out = []
    with rt.quiet("verify"):
        try:
            for f in ms.frames_between(frames[0], frames[1], limit):
                scene.frame_set(f)
                bpy.context.view_layer.update()
                out.append((f, fn()))
        finally:
            scene.frame_set(here)
            bpy.context.view_layer.update()
    return out


def _in_frame(base, p, tol):
    from . import measure as ms
    scene = bpy.context.scene
    cam = rt._obj(p["camera"]) if p.get("camera") is not None else scene.camera
    names = list(p.get("objects") or ([p["object"]] if p.get("object") else []))
    objs = [rt._obj(n) for n in names]
    if cam is None or cam.type != "CAMERA" or not objs or any(o is None for o in objs):
        return {**base, "verdict": REFUTED, "actual": {"camera": cam.name if cam is not None else None,
                                                       "missing": [rt.ref_label(n) for n, o in zip(names, objs) if o is None]}}
    need, margin = float(p.get("min_fraction", 1.0)), float(p.get("margin", 0.0))

    def measure():
        dg = rt._depsgraph()
        return {o.name: ms.framing(scene, cam, ms.points_of([o], dg), margin) for o in objs}

    samples = _over_frames(p["frames"], 12, measure) if p.get("frames") else [(scene.frame_current, measure())]
    frame, worst = min(samples, key=lambda s: min(v["fraction"] for v in s[1].values()))
    low = min(v["fraction"] for v in worst.values())
    return {**base, "camera": cam.name, "verdict": SUPPORTED if low >= need - 1e-9 else REFUTED,
            "actual": {"fraction": low, "frame": frame, "min_fraction": need,
                       "objects": {n: {"fraction": v["fraction"], **({"outside": v["outside"]} if v["outside"] else {})} for n, v in worst.items()}}}


def _aims(base, p, tol, yaw_default=False):
    from . import measure as ms
    o = rt._obj(p["object"])
    if o is None:
        return {**base, "verdict": REFUTED, "actual": "missing"}
    limit = float(p.get("max_angle_deg", 1.0))
    yaw_only = bool(p.get("yaw_only", yaw_default))
    axis = p.get("axis")
    if p.get("direction") is not None:
        angle = ms.facing_error(o, direction=[float(v) for v in p["direction"]], axis=axis, yaw_only=yaw_only)
        where = {"direction": p["direction"]}
    else:
        point, name = _target_point(p)
        if point is None:
            return {**base, "verdict": REFUTED if name else UNRESOLVED, "actual": f"no object {name}" if name else None,
                    **({} if name else {"error": "give toward (an object), point or direction"})}
        angle = ms.facing_error(o, point=point, axis=axis, yaw_only=yaw_only)
        where = {"toward": name} if name else {"point": rt._vec(point)}
    if angle is None:
        return {**base, "verdict": UNRESOLVED, "error": "no direction to measure (the object stands on its target)"}
    return {**base, **where, "verdict": SUPPORTED if angle <= limit + 1e-9 else REFUTED,
            "actual": {"angle_deg": rt._r(angle, 3), "max_angle_deg": limit, "yaw_only": yaw_only,
                       "forward": rt._vec(ms.world_forward(o, axis))}}


def _keyframes(base, p, tol):
    import math as _math
    from . import scene_state as ss
    o = rt._obj(p["object"])
    if o is None:
        return {**base, "verdict": REFUTED, "actual": "missing"}
    path = str(p["path"])
    deg = path == "rotation_deg"
    owner, data_path = (o.data, path[5:]) if path.startswith("data.") else (o, "rotation_euler" if deg else path)
    index = int(p.get("index", -1))
    curves = {fc.array_index: fc for fc in ss.fcurves_of(owner) if fc.data_path == data_path and (index < 0 or fc.array_index == index)}
    fails, seen = [], []
    for k in p.get("keys") or []:
        f = float(k["frame"])
        at = {i: next((kp.co[1] for kp in fc.keyframe_points if abs(kp.co[0] - f) < 1e-3), None) for i, fc in curves.items()}
        values = [(_math.degrees(v) if deg and v is not None else v) for _, v in sorted(at.items())]
        seen.append({"frame": f, "value": [rt._r(v, 5) if v is not None else None for v in values]})
        if not at or any(v is None for v in at.values()):
            fails.append({"frame": f, "why": "no key"})
            continue
        if k.get("value") is not None:
            want = k["value"] if isinstance(k["value"], (list, tuple)) else [k["value"]]
            if index >= 0 and len(want) > 1:
                want = [want[index]]            # the whole vector was given for one keyed component
            have = values if index < 0 else values[:1]
            if len(have) < len(want) or any(abs(float(a) - float(b)) > max(tol, 1e-4) for a, b in zip(have, want)):
                fails.append({"frame": f, "why": "value", "expected": k["value"], "actual": have})
    for f in p.get("absent") or []:
        if any(abs(kp.co[0] - float(f)) < 1e-3 for fc in curves.values() for kp in fc.keyframe_points):
            fails.append({"frame": float(f), "why": "a key is still there"})
    return {**base, "path": path, "verdict": REFUTED if fails else SUPPORTED,
            "actual": {"channels": len(curves), "keys": seen[:24]}, **({"failed": fails[:12]} if fails else {})}


def _constraint(base, p, tol):
    o = rt._obj(p["object"])
    if o is None:
        return {**base, "verdict": REFUTED, "actual": "missing"}
    have = [{"name": c.name, "type": c.type, "target": getattr(getattr(c, "target", None), "name", None), "enabled": not c.mute,
             "valid": bool(getattr(c, "is_valid", True))} for c in o.constraints]
    found = [c for c in have if (p.get("name") is None or c["name"] == p["name"]) and (p.get("type") is None or c["type"] == str(p["type"]).upper())]
    if p.get("absent"):
        return {**base, "verdict": SUPPORTED if not found else REFUTED, "actual": have}
    fails = []
    if not found:
        fails.append("no such constraint")
    else:
        c = found[0]
        if p.get("target") is not None:
            want = rt._obj(p["target"])
            if want is None or c["target"] != want.name:
                fails.append("target")
        if p.get("enabled") is not None and c["enabled"] != bool(p["enabled"]):
            fails.append("enabled")
        if not c["valid"]:
            fails.append("invalid")
    return {**base, "verdict": REFUTED if fails else SUPPORTED, "actual": found[:4] or have, **({"failed": fails} if fails else {})}


def _in_collection(base, p, tol):
    o = rt._obj(p["object"])
    if o is None:
        return {**base, "verdict": REFUTED, "actual": "missing"}
    names = [c.name for c in o.users_collection]
    inside = str(p["collection"]) in names
    ok = (not inside) if p.get("absent") else inside and (not p.get("only") or len(names) == 1)
    return {**base, "collection": p["collection"], "verdict": SUPPORTED if ok else REFUTED, "actual": names}


def _on_path(base, p, tol):
    from . import measure as ms
    o, curve = rt._obj(p["object"]), rt._obj(p["curve"])
    if o is None or curve is None or curve.type != "CURVE":
        return {**base, "verdict": REFUTED, "actual": {"object": o is not None, "curve": None if curve is None else curve.type}}
    limit = float(p.get("tol", 0.02))

    def measure():
        return ms.distance_to_polyline(o.matrix_world.translation, ms.curve_polyline(curve, rt._depsgraph())), rt._vec(o.matrix_world.translation)

    samples = _over_frames(p["frames"], 9, measure)
    worst = max(samples, key=lambda s: s[1][0])
    moved = (Vector(samples[0][1][1]) - Vector(samples[-1][1][1])).length
    closed = any(s.use_cyclic_u for s in curve.data.splines)
    ok = worst[1][0] <= limit and (moved > 1e-4 or closed)
    return {**base, "curve": curve.name, "verdict": SUPPORTED if ok else REFUTED,
            "actual": {"max_distance": rt._r(worst[1][0], 5), "at_frame": worst[0], "tol": limit, "start": samples[0][1][1], "end": samples[-1][1][1],
                       "travelled": rt._r(moved, 4)}}


def _bones(base, p, tol):
    o = rt._obj(p["object"])
    if o is None or o.type != "ARMATURE":
        return {**base, "verdict": REFUTED, "actual": None if o is None else o.type}
    have = [b.name for b in o.data.bones]
    missing = [n for n in p.get("names") or [] if n not in have]
    return {**base, "verdict": REFUTED if missing else SUPPORTED, "actual": {"bones": len(have)}, **({"missing": missing} if missing else {})}


def _assembly_bbox(base, p, tol):
    names = list(p.get("objects") or [])
    objs = [rt._obj(n) for n in names]
    if not objs or any(o is None for o in objs):
        return {**base, "verdict": REFUTED, "actual": {"missing": [rt.ref_label(n) for n, o in zip(names, objs) if o is None]}}
    dg = rt._depsgraph()
    boxes = [rt.world_bbox(o, dg) for o in objs if o.type not in ("ARMATURE", "EMPTY", "CAMERA", "LIGHT")] or [rt.world_bbox(o, dg) for o in objs]
    lo = [min(b[0][i] for b in boxes) for i in range(3)]
    hi = [max(b[1][i] for b in boxes) for i in range(3)]
    actual = {"min": rt._vec(lo, 5), "max": rt._vec(hi, 5), "center": rt._vec([(a + b) / 2 for a, b in zip(lo, hi)], 5),
              "dims": rt._vec([b - a for a, b in zip(lo, hi)], 5)}
    fails = [k for k in ("min", "max", "center", "dims") if k in p and not _close(actual[k], p[k], tol)]
    return {**base, "verdict": REFUTED if fails else SUPPORTED, "actual": actual, "objects": len(objs), **({"failed": fails} if fails else {})}


SCENE_CHECKS = {"in_frame": _in_frame, "aims_at": _aims, "faces": lambda base, p, tol: _aims(base, p, tol, yaw_default=True),
                "keyframes": _keyframes, "constraint": _constraint, "in_collection": _in_collection, "on_path": _on_path,
                "bones": _bones, "assembly_bbox": _assembly_bbox}


def run(predicates):
    results = [check(p) for p in predicates or []]
    verdicts = {r["verdict"] for r in results}
    overall = REFUTED if REFUTED in verdicts else UNRESOLVED if (UNRESOLVED in verdicts or not results) else SUPPORTED
    return {"verdict": overall, "results": results}
