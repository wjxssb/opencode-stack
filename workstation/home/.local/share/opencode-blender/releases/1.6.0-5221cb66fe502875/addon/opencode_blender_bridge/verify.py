"""Verification predicates, evaluated in Blender against the current scene.

Each predicate returns SUPPORTED (the fact holds), REFUTED (it does not: actual values attached) or UNRESOLVED (it
could not be evaluated, or it needs eyes: kind "visual"). A result is never "probably": UNRESOLVED is not success.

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


KINDS = ("exists", "absent", "prop", "location", "bbox", "mesh", "material", "rests_on", "count", "expr", "visual", "attached", "connected")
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
    base = {"kind": kind, **({"object": p["object"]} if "object" in p else {})}
    try:
        if kind == "exists":
            o = rt._obj(p["object"])
            if o is None:
                return {**base, "verdict": REFUTED, "actual": None,
                        "closest": rt._close(p["object"], [x.name for x in bpy.data.objects])}
            ok = p.get("type") is None or o.type == str(p["type"]).upper()
            return {**base, "verdict": SUPPORTED if ok else REFUTED, "actual": {"type": o.type, "uid": o.session_uid}}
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


def run(predicates):
    results = [check(p) for p in predicates or []]
    verdicts = {r["verdict"] for r in results}
    overall = REFUTED if REFUTED in verdicts else UNRESOLVED if (UNRESOLVED in verdicts or not results) else SUPPORTED
    return {"verdict": overall, "results": results}
