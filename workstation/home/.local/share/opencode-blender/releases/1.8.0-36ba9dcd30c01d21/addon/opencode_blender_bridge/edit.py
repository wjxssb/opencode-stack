"""Writes: one edit = one transaction, run in one main-thread slice.

  PROPOSED ──gates──▶ EXECUTING ──ok──▶ CHANGED ──▶ VERIFYING ──all SUPPORTED──▶ ACCEPTED
     │ (refused:            │ exception           │ no change      │ REFUTED (on_refuted=revert) ──▶ REVERTED
     │  REJECTED, no        ▼                     ▼                │ UNRESOLVED ──▶ stays VERIFYING (pending)
     │  change)          REVERTED            (verified like       └ revert impossible ──▶ NEEDS_HUMAN
     ▼                   (or NEEDS_HUMAN)     any other edit)
  EXECUTING → ACCEPTED never happens without VERIFYING.

Gates (refuse before any change): AI pause, write lease, a user operating Blender, a render/bake, stale
scene/context revision, stale target digests, a pending unverified edit of the same session, missing targets.
Checkpoint: memfile undo step before (skipped when nothing changed since our own last step) and after — the edit is
one named undo step the user can undo; level 3 also saves a .blend copy first (failure refuses the edit). Revert =
one undo, then fingerprints must equal the pre-state; anything else is NEEDS_HUMAN, never a silent partial revert.
"""
import hashlib
import io
import json
import math
import os
import re
import sys
import time
import traceback
from contextlib import contextmanager, redirect_stdout

import bmesh
import bpy
import mathutils
from mathutils import Euler, Matrix, Quaternion, Vector

from . import audit
from . import history as hist
from . import runtime as rt
from . import scene_state as ss
from . import see
from . import verify as vf

LEVEL_OF_OP = {"create": 1, "set": 1, "transform": 1, "rename": 1, "parent": 1, "select": 1,
               "material": 2, "modifier": 2, "delete": 3,
               # scene_ops.py: camera, keyframe, face, collection, duplicate 1 · path_follow, constraint, proxy_character 2 · join, separate 3
               "camera": 1, "keyframe": 1, "face": 1, "collection": 1, "duplicate": 1, "path_follow": 2, "constraint": 2,
               "proxy_character": 2, "join": 3, "separate": 3, "mesh_repair": 3, "recipe": 3,
               "mirror_layout": 3}
L3_CODE = re.compile(r"\.delete\(|objects\.remove|meshes\.remove|data\.\w+\.remove|\.remove\(\s*\w+\s*,\s*do_unlink|"
                     r"modifier_apply|\bboolean\b|BOOLEAN|\.join\(|transform_apply|from_pydata|bmesh\.ops\.(delete|dissolve|"
                     r"bisect|split|weld|remove_doubles|bridge_loops|convex_hull|extrude\w*|inset\w*|subdivide\w*|bevel|"
                     r"triangulate|spin|duplicate|create_\w+)|mesh\.(delete|dissolve|merge|remove_doubles|separate|split|bisect|"
                     r"knife|fill|bridge|extrude\w*|inset|subdivide|bevel|loopcut\w*|poke|triangulate|spin|duplicate\w*)|"
                     r"object\.convert|\.clear\(\)|mesh\.clear_geometry|apply_all|bm\.to_mesh",
                     re.I)
L2_CODE = re.compile(r"modifiers\.new|node_tree|nodes\.new|links\.new|materials\.(new|append)|material_slot|uv_layers|"
                     r"vertex_groups|shape_key|constraints\.new|\.data\.vertices|bmesh\.", re.I)
CONTEXT_CODE = re.compile(r"bpy\.context\.(selected|active_object|object\b|view_layer\.objects\.active)|select_get|bpy\.ops\.")


def infer_level(params):
    ops = params.get("ops") or []
    level = max([LEVEL_OF_OP.get(o.get("op"), 2) for o in ops] or [1])
    if any(o.get("op") == "modifier" and o.get("apply") for o in ops):
        level = 3
    code = params.get("code") or ""
    if code:
        level = max(level, 3 if L3_CODE.search(code) else 2 if L2_CODE.search(code) else 1)
        if len([ln for ln in code.splitlines() if ln.strip() and not ln.strip().startswith("#")]) > 120:
            level = 3  # a large generated script is destructive-class by policy
    declared = params.get("risk")
    return max(level, int(declared)) if declared else level


def _win():
    try:
        return see.find_view3d()[0]
    except rt.OBBError:
        wins = bpy.context.window_manager.windows
        return wins[0] if len(wins) else None


def undo_push(message):
    win = _win()
    if win is None:
        return
    with bpy.context.temp_override(window=win):
        bpy.ops.ed.undo_push(message=message[:63])


def undo_once():
    win = _win()
    if win is None:
        raise rt.OBBError("REVERT_FAILED", "no window: undo is unavailable here", next_action=rt.NEXT_ACTION["REVERT_FAILED"])
    with bpy.context.temp_override(window=win):
        bpy.ops.ed.undo()


@contextmanager
def write_bracket(op_id):
    rt.REV.bracket = {"kind": "write", "op": op_id, "ids": {}}
    try:
        yield rt.REV.bracket
    finally:
        rt.REV.bracket = None
        rt.ACT.agent_last = time.time()


@contextmanager
def read_bracket(op_id=None):
    prev = rt.REV.bracket
    rt.REV.bracket = {"kind": "read", "op": op_id, "ids": {}}
    try:
        yield rt.REV.bracket
    finally:
        rt.REV.bracket = prev


# ----------------------------------------------------------------------------------------------- gates

def gate_write(p):
    session = p.get("session")
    if rt.SHARED.data.get("paused"):
        raise rt.OBBError("AI_PAUSED", "the user paused AI writes in Blender", next_action=rt.NEXT_ACTION["AI_PAUSED"])
    if rt.SHARED.data["render"]["active"]:
        raise rt.OBBError("RENDER_BUSY", "a render or bake is running", {"since": rt.SHARED.data["render"]["since"]},
                          rt.NEXT_ACTION["RENDER_BUSY"])
    rt.ACT.tick(force=True)
    if rt.ACT.human_active() and not p.get("allow_while_human"):
        raise rt.OBBError("HUMAN_ACTIVE", "the user is operating Blender right now",
                          {"modal": rt.ACT.modal, "last": rt.ACT.human_kind}, rt.NEXT_ACTION["HUMAN_ACTIVE"])
    ok, holder = rt.LEASE.acquire(session, p.get("client"), p.get("operation_id"))
    if not ok:
        raise rt.OBBError("LEASED", f"session {holder['session']} holds the write lease", {"holder": holder},
                          rt.NEXT_ACTION["LEASED"])


def gate_state(p, targets):
    inst = p.get("expected_instance")
    if inst and inst != rt.INSTANCE:
        raise rt.OBBError("STALE_CONTEXT", "Blender was restarted since you looked (another process: revisions start over)",
                          {"expected_instance": inst, "actual_instance": rt.INSTANCE, "actual": rt.REV.scene,
                           "capsule": rt.capsule(targets or None), "required_action": "re-inspect"},
                          rt.NEXT_ACTION["STALE_CONTEXT"])
    exp = p.get("expected_scene_revision")
    if exp is None:
        raise rt.OBBError("VALIDATION_FAILED", "expected_scene_revision is required for every write",
                          {"scene_revision": rt.REV.scene}, "Inspect first; pass the scene_revision you planned from.")
    if int(exp) != rt.REV.scene:
        raise rt.OBBError("STALE_CONTEXT", f"scene changed: you planned from revision {exp}, it is now {rt.REV.scene}",
                          {"expected": int(exp), "actual": rt.REV.scene, "changed_since": rt.REV.since(int(exp)),
                           "capsule": rt.capsule(targets or None), "required_action": "re-inspect"},
                          rt.NEXT_ACTION["STALE_CONTEXT"])
    expc = p.get("expected_context_revision")
    uses_ctx = p.get("uses_selection") or bool(CONTEXT_CODE.search(p.get("code") or ""))
    if uses_ctx and expc is not None and int(expc) != rt.REV.context:
        raise rt.OBBError("STALE_CONTEXT", f"selection/mode changed: context revision {expc} → {rt.REV.context}",
                          {"expected_context": int(expc), "actual_context": rt.REV.context,
                           "changed_since": rt.REV.context_since(int(expc)), "context": rt._context_facts(),
                           "required_action": "re-inspect"}, rt.NEXT_ACTION["STALE_CONTEXT"])
    digests = p.get("expected_target_digests") or {}
    stale = {}
    for name, want in digests.items():
        o = rt._obj(name)
        if o is None:
            stale[name] = {"missing": True, "closest": rt._close(name, [x.name for x in bpy.data.objects])}
            continue
        f = rt.fingerprint(o)
        if f["digest"] != want:
            stale[name] = {"expected_digest": want, "current": f}
    if stale:
        raise rt.OBBError("STALE_TARGET", f"target(s) changed since you inspected them: {', '.join(stale)}",
                          {"targets": stale, "required_action": "re-inspect"}, rt.NEXT_ACTION["STALE_TARGET"])
    pend = [t for t in rt.TXN.pending(p.get("session")) if t["txn_id"] != p.get("operation_id") and not _audit_only_kept(t)]
    if pend:
        t = pend[-1]
        raise rt.OBBError("PENDING_EDIT", f"edit {t['txn_id']} ({t.get('intent')}) is still unverified",
                          {"txn": t["txn_id"], "verification": t.get("verification", {}).get("verdict")},
                          rt.NEXT_ACTION["PENDING_EDIT"])


# ----------------------------------------------------------------------------------------------- structured ops

PRIMITIVES = {
    "cube": ("mesh.primitive_cube_add", lambda a: {"size": a.get("size", 2.0)}),
    "plane": ("mesh.primitive_plane_add", lambda a: {"size": a.get("size", 2.0)}),
    "uv_sphere": ("mesh.primitive_uv_sphere_add", lambda a: {"radius": a.get("radius", 1.0),
                                                              "segments": a.get("segments", 32), "ring_count": a.get("rings", 16)}),
    "ico_sphere": ("mesh.primitive_ico_sphere_add", lambda a: {"radius": a.get("radius", 1.0), "subdivisions": a.get("subdivisions", 2)}),
    "cylinder": ("mesh.primitive_cylinder_add", lambda a: {"radius": a.get("radius", 1.0), "depth": a.get("depth", 2.0),
                                                            "vertices": a.get("vertices", 32)}),
    "cone": ("mesh.primitive_cone_add", lambda a: {"radius1": a.get("radius", a.get("radius1", 1.0)), "radius2": a.get("radius2", 0.0),
                                                    "depth": a.get("depth", 2.0), "vertices": a.get("vertices", 32)}),
    "torus": ("mesh.primitive_torus_add", lambda a: {"major_radius": a.get("major_radius", 1.0), "minor_radius": a.get("minor_radius", 0.25),
                                                    "major_segments": a.get("major_segments", 48), "minor_segments": a.get("minor_segments", 12)}),
    "monkey": ("mesh.primitive_monkey_add", lambda a: {"size": a.get("size", 2.0)}),
    "empty": ("object.empty_add", lambda a: {"type": a.get("empty_type", "PLAIN_AXES")}),
    "camera": ("object.camera_add", lambda a: {}),
    "light_point": ("object.light_add", lambda a: {"type": "POINT"}),
    "light_sun": ("object.light_add", lambda a: {"type": "SUN"}),
    "light_spot": ("object.light_add", lambda a: {"type": "SPOT"}),
    "light_area": ("object.light_add", lambda a: {"type": "AREA"}),
}


def _ring_extent(n):
    """(sin-extent, cos-extent) of a ring of n evenly spaced vertices starting at angle 0: 2.0 each for any multiple
    of 4, less otherwise (6 vertices: 1.732 on the sine axis). Blender puts the first vertex of a cylinder / cone /
    uv-sphere ring on +Y (x = r·sin φ, y = r·cos φ) and of a torus ring on +X (measured on 4.5.14, tools probe)."""
    n = max(3, int(n))
    ss = [math.sin(2 * math.pi * k / n) for k in range(n)]
    cs = [math.cos(2 * math.pi * k / n) for k in range(n)]
    return max(ss) - min(ss), max(cs) - min(cs)


def _expected_dims(kind, a):
    """World-AABB dimensions a freshly created primitive must have: its local extents (vertex counts included),
    scaled, then the extents of the rotated box — for an axis-aligned local box AABB_i = Σ_j |R_ij| · local_j, which
    is exactly what Blender's bound_box-based world bbox gives. None when the AABB is not a simple function of the
    parameters (ico sphere, monkey, data-less objects). A plane rotated 90° about X is 8×0×8, not 8×8×0: the
    2026-10-22 room-shell edits were reverted twice by a check that ignored rotation."""
    if kind == "cube":
        local = [float(a.get("size", 2.0))] * 3
    elif kind == "plane":
        local = [float(a.get("size", 2.0))] * 2 + [0.0]
    elif kind == "uv_sphere":
        r = float(a.get("radius", 1.0))
        sx, cy = _ring_extent(a.get("segments", 32))
        rings = max(3, int(a.get("rings", 16)))
        eq = math.sin(math.pi * (rings // 2) / rings)  # the widest ring (the equator when rings is even)
        local = [r * sx * eq, r * cy * eq, 2 * r]
    elif kind == "cylinder":
        r = float(a.get("radius", 1.0))
        sx, cy = _ring_extent(a.get("vertices", 32))
        local = [r * sx, r * cy, float(a.get("depth", 2.0))]
    elif kind == "cone":
        r = max(float(a.get("radius", a.get("radius1", 1.0))), float(a.get("radius2", 0.0)))
        sx, cy = _ring_extent(a.get("vertices", 32))
        local = [r * sx, r * cy, float(a.get("depth", 2.0))]
    elif kind == "torus":
        big = float(a.get("major_radius", 1.0)) + float(a.get("minor_radius", 0.25))
        sy, cx = _ring_extent(a.get("major_segments", 48))
        sz, _ = _ring_extent(a.get("minor_segments", 12))
        local = [big * cx, big * sy, float(a.get("minor_radius", 0.25)) * sz]
    else:
        return None
    sc = a.get("scale") or (1, 1, 1)
    local = [abs(l * float(v)) for l, v in zip(local, sc)]
    rot = a.get("rotation_deg")
    if rot:
        m = Euler([math.radians(float(v)) for v in rot], "XYZ").to_matrix()
        return [sum(abs(m[i][j]) * local[j] for j in range(3)) for i in range(3)]
    return local


def _same_value(a, b, tol=1e-4):
    """Two material input values mean the same look (a colour given as RGB or RGBA alike)."""
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        n = min(len(a), len(b))
        return n > 0 and all(_same_value(x, y, tol) for x, y in zip(a[:n], b[:n]))
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        return abs(float(a) - float(b)) <= tol
    return a == b


def _call_op(path, kwargs):
    mod, name = path.split(".")
    fn = getattr(getattr(bpy.ops, mod), name)
    with bpy.context.temp_override(**see.view3d_override()):
        res = fn(**kwargs)
    if "FINISHED" not in res:
        raise rt.OBBError("CONTEXT_INCORRECT", f"bpy.ops.{path} returned {res}", {"context": rt._context_facts()},
                          rt.NEXT_ACTION["CONTEXT_INCORRECT"])


def _set_rna(owner, path, value):
    if "." in path:
        head, attr = path.rsplit(".", 1)
        owner = owner.path_resolve(head)
    else:
        attr = path
    if not hasattr(owner, attr):
        t = type(owner).__name__
        props = [p.identifier for p in owner.bl_rna.properties] if hasattr(owner, "bl_rna") else dir(owner)
        raise rt.OBBError("BPY_API_MISMATCH", f"{t} has no property '{attr}'",
                          {"type": t, "missing": attr, "closest": rt._close(attr, props, 6)}, rt.NEXT_ACTION["BPY_API_MISMATCH"])
    try:
        setattr(owner, attr, value)
    except TypeError as e:
        m = rt._ENUM.search(str(e))
        if m:
            raise rt.OBBError("BPY_API_MISMATCH", f"'{value}' is not a valid value for {type(owner).__name__}.{attr}",
                              {"valid": [v.strip(" '") for v in m.group(2).split(",")]}, rt.NEXT_ACTION["BPY_API_MISMATCH"])
        raise rt.OBBError("VALIDATION_FAILED", f"cannot set {attr}: {e}", {"value": value})


def _owner(o):
    if o.get("target") is not None:
        if rt._obj(o["target"]) is None and rt.datablock_alias(o["target"]):
            return rt.datablock_alias(o["target"])[0]  # target "scene" / "world" / "render"
        return rt._require(o["target"])
    if o.get("datablock"):
        return eval(o["datablock"], {"bpy": bpy})
    return bpy.context.scene


def _place(obj, a):
    """Optional placement after creation: rests_on (on a support's top, centered) or bottom_at (z of the bottom)."""
    bpy.context.view_layer.update()
    if a.get("rests_on"):
        sup = rt._require(a["rests_on"])
        lo, hi = rt.world_bbox(obj)
        slo, shi = rt.world_bbox(sup)
        dx = (slo[0] + shi[0]) / 2 - (lo[0] + hi[0]) / 2
        dy = (slo[1] + shi[1]) / 2 - (lo[1] + hi[1]) / 2
        obj.location += Vector((dx, dy, shi[2] - lo[2]))
    elif a.get("bottom_at") is not None:
        lo, _ = rt.world_bbox(obj)
        obj.location.z += float(a["bottom_at"]) - lo[2]
    bpy.context.view_layer.update()


PLACEMENT_PATHS = ("location", "rotation_euler", "rotation_quaternion", "rotation_axis_angle", "scale", "dimensions",
                   "delta_location", "delta_rotation_euler", "delta_scale", "matrix_world", "matrix_basis", "parent")


def _aspect(pred):
    k = pred.get("kind")
    if k in ("location", "rests_on"):
        return "place"
    if k == "bbox":
        return "place" if any(pred.get(x) is not None for x in ("min", "max", "center")) else "dims"
    return None


def _supersede(preds, name, aspects):
    """A later op of the same edit changes `aspects` of `name`: the earlier ops' automatic checks of them no longer
    describe the intended end state (create at A, then move to B: only B is checked). `preds` holds automatic
    checks only; the caller's verify predicates are never dropped."""
    preds[:] = [p for p in preds if not (p.get("object") == name and _aspect(p) in aspects)]


# Which fields of an op name an object: (one object, a list of objects). Each may be a name, {"uid": …} or a uid
# string; `uid` alone means the op's subject (`target`; for parent: `child`), and <field>_uid means that field.
OP_REFS = {
    "create": (("rests_on",), ()), "transform": (("target", "rests_on"), ()), "set": (("target",), ()),
    "material": (("target",), ()), "modifier": (("target",), ()), "rename": (("target",), ()),
    "delete": (("target",), ("targets",)), "parent": (("child", "parent"), ()), "select": (("active",), ("targets",)),
    "camera": (("target", "look_at"), ("frame_objects",)), "keyframe": (("target",), ()),
    "path_follow": (("target", "path", "look_at"), ()), "constraint": (("target", "to"), ()),
    "collection": ((), ("objects",)), "join": (("into",), ("targets",)), "separate": (("target",), ()),
    "duplicate": (("target",), ()), "proxy_character": (("toward",), ()), "face": (("target", "toward"), ()),
    "recipe": (("target",), ()),
    "mirror_layout": (("target",), ()),
}
OP_SUBJECT = {"parent": "child", "create": None, "collection": None, "proxy_character": None, "join": "into", "select": "active"}
OP_UID_ALIAS = {"face": {"target_uid": "toward"}, "constraint": {"target_uid": "to"}, "camera": {"target_uid": "look_at"}}


def resolve_op(o):
    """The op with every object reference as that object's current name (looked up when the op runs, so an op after
    a rename in the same edit still finds the object by its uid). A uid that finds nothing refuses the op."""
    if not isinstance(o, dict):
        return o
    kind = o.get("op")
    single, many = OP_REFS.get(kind, (("target",), ("targets",)))
    out = dict(o)
    subject = OP_SUBJECT.get(kind, "target")
    if out.get("uid") is not None and subject and out.get(subject) is None:
        out[subject] = {"uid": out.pop("uid")}
    for k in list(out):
        if k.endswith("_uid") and out[k] is not None:
            field = OP_UID_ALIAS.get(kind, {}).get(k, k[:-4])
            if field in single and out.get(field) is None:
                out[field] = {"uid": out.pop(k)}
    for k in single:
        if not isinstance(out.get(k), (list, tuple)):      # a list here is a point, not an object
            out[k] = _ref_name(out.get(k))
    for k in many:
        if isinstance(out.get(k), (list, tuple)):
            out[k] = [_ref_name(x) for x in out[k]]
    return out


def _ref_name(v):
    """One reference as the object's current name. A name that finds nothing is left for the op to report, as
    before; a uid that finds nothing is an error here."""
    if isinstance(v, dict) and (v.get("uid") is not None or v.get("name") or v.get("object")):
        return rt._require(v).name
    if isinstance(v, str) and bpy.data.objects.get(v) is None:
        if rt.is_uid_ref(v):
            return rt._require(v).name
        found = rt._obj(v)                  # a bare uid string
        return found.name if found is not None else v
    return v


def _named(o):
    """{name, uid} of an object, for a result."""
    return {"name": o.name, "uid": rt.uid_of(o)}


def apply_op(o, preds, ctx=None):
    ctx = ctx if ctx is not None else {"materials": {}, "notes": [], "index": 0}
    o = resolve_op(o)
    kind = o.get("op")
    if kind == "create":
        prim = o.get("kind") or o.get("type")
        if prim not in PRIMITIVES:
            raise rt.OBBError("VALIDATION_FAILED", f"unknown primitive '{prim}'", {"valid": sorted(PRIMITIVES)})
        path, args = PRIMITIVES[prim]
        kw = args(o)
        kw["location"] = tuple(o.get("location") or (0, 0, 0))
        if o.get("rotation_deg"):
            kw["rotation"] = tuple(math.radians(v) for v in o["rotation_deg"])
        _call_op(path, kw)
        obj = bpy.context.view_layer.objects.active
        if o.get("scale"):
            obj.scale = o["scale"]
        if o.get("name"):
            obj.name = o["name"]
            if obj.data is not None and getattr(obj.data, "users", 2) == 1:
                obj.data.name = o["name"]
        if o.get("collection"):
            coll = bpy.data.collections.get(o["collection"]) or bpy.data.collections.new(o["collection"])
            if coll.name not in bpy.context.scene.collection.children and coll is not bpy.context.scene.collection:
                try:
                    bpy.context.scene.collection.children.link(coll)
                except RuntimeError:
                    pass
            for c in list(obj.users_collection):
                c.objects.unlink(obj)
            coll.objects.link(obj)
        _place(obj, o)
        rt.ensure_identity()                # the new object is known by its uid from the moment it exists
        if o.get("semantic"):
            obj[rt.SEMANTIC_PROPERTY] = str(o["semantic"])[:64]
        preds.append({"kind": "exists", "object": obj.name, "type": obj.type})
        dims = _expected_dims(prim, o)
        if dims:
            preds.append({"kind": "bbox", "object": obj.name, "dims": dims, "tol": 1e-3})
        if o.get("rests_on"):
            preds.append({"kind": "rests_on", "object": obj.name, "support": o["rests_on"], "tol": 1e-3, "centered": True})
        elif o.get("bottom_at") is not None:
            preds.append({"kind": "bbox", "object": obj.name, "min": [None, None, float(o["bottom_at"])], "tol": 1e-3})
        elif o.get("location") is not None:
            preds.append({"kind": "location", "object": obj.name, "equals": list(o["location"]), "tol": 1e-4})
        if o.get("name") and obj.name != o["name"]:
            # the name was taken: Blender added a suffix, so later ops and the caller's checks would miss this object
            raise rt.OBBError("NAME_TAKEN", f"an object named '{o['name']}' already exists; the new one would be '{obj.name}'",
                              {"name": o["name"], "existing": {"type": bpy.data.objects[o["name"]].type, "uid": rt.uid_of(bpy.data.objects[o["name"]]),
                                                               "session_uid": bpy.data.objects[o["name"]].session_uid}},
                              "Give the new object another name (or no name), or target the existing object instead; nothing was kept.")
        return {"created": obj.name, "uid": rt.uid_of(obj), "session_uid": obj.session_uid, "type": obj.type}
    if kind == "set" and str(o.get("path")) == "semantic" and o.get("target") is not None and rt._obj(o["target"]) is not None:
        # what the object is said to be (its semantic type: create/recipe {semantic}); round 8, Test A: a recipe built a
        # stove as a "table", the specification says "appliance", and nothing else could say it again
        obj = rt._require(o["target"])
        obj[rt.SEMANTIC_PROPERTY] = str(o["value"])[:64]
        preds.append({"kind": "prop", "object": o["target"], "path": f'["{rt.SEMANTIC_PROPERTY}"]', "equals": str(o["value"])[:64], "tol": 0.0})
        return {"set": "semantic", "on": obj.name}
    if kind == "set":
        owner = _owner(o)
        root = str(o.get("path", "")).split(".")[0].split("[")[0]
        if o.get("target") is not None and root in PLACEMENT_PATHS:
            _supersede(preds, o["target"], {"place"} if root in ("location", "delta_location") else {"place", "dims"})
        _set_rna(owner, o["path"], o["value"])
        pred = {"kind": "prop", "path": o["path"], "equals": o["value"], "tol": float(o.get("tol", 1e-5))}
        alias = rt.datablock_alias(o["target"]) if o.get("target") is not None and rt._obj(o["target"]) is None else None
        if alias:
            pred["datablock"] = alias[1]
        elif o.get("target") is not None:
            pred["object"] = o["target"]
        elif o.get("datablock"):
            pred["datablock"] = o["datablock"]
        preds.append(pred)
        return {"set": o["path"], "on": getattr(owner, "name", str(owner))}
    if kind == "transform":
        obj = rt._require(o["target"])
        reshaped = any(o.get(k) is not None for k in ("rotation_deg", "rotate_deg", "scale", "scale_by"))
        _supersede(preds, obj.name, {"place", "dims"} if reshaped else {"place"})
        if o.get("location") is not None:
            obj.location = o["location"]
        if o.get("rotation_deg") is not None:
            obj.rotation_euler = [math.radians(v) for v in o["rotation_deg"]]
        if o.get("scale") is not None:
            obj.scale = o["scale"]
        if o.get("translate"):
            obj.location += Vector(o["translate"])
        if o.get("rotate_deg"):
            obj.rotation_euler = [a + math.radians(d) for a, d in zip(obj.rotation_euler, o["rotate_deg"])]
        if o.get("scale_by"):
            obj.scale = [a * b for a, b in zip(obj.scale, o["scale_by"])]
        if o.get("rests_on") or o.get("bottom_at") is not None:
            _place(obj, o)
        preds.append({"kind": "location", "object": obj.name, "equals": [rt._r(v, 6) for v in obj.location], "tol": 1e-5})
        if o.get("rests_on"):
            preds.append({"kind": "rests_on", "object": obj.name, "support": o["rests_on"], "tol": 1e-3, "centered": True})
        return {"moved": obj.name, "uid": rt.uid_of(obj), "location": rt._vec(obj.location)}
    if kind == "rename":
        obj = rt._require(o["target"])
        uid = obj.session_uid
        old = obj.name
        obj.name = o["name"]
        for p in preds:
            if p.get("object") == old:
                p["object"] = obj.name
        preds.append({"kind": "exists", "object": o["name"]})
        preds.append({"kind": "expr", "expr": f"bpy.data.objects.get({o['name']!r}) is not None and bpy.data.objects[{o['name']!r}].session_uid == {uid}"})
        return {"renamed": old, "to": obj.name, "uid": rt.uid_of(obj)}
    if kind == "delete":
        names = o.get("targets") or [o["target"]]
        gone = []
        for n in names:
            obj = rt._require(n)
            gone.append((obj.name, obj.session_uid, rt.uid_of(obj)))
            preds[:] = [p for p in preds if p.get("object") != obj.name]
            bpy.data.objects.remove(obj, do_unlink=True)
        for n, uid, _ in gone:
            preds.append({"kind": "absent", "uid": uid, "object": n})
        return {"deleted": [n for n, _, _ in gone], "uids": [u for _, _, u in gone]}
    if kind == "parent":
        child, parent = rt._require(o["child"]), rt._require(o["parent"])
        _supersede(preds, child.name, {"place"})  # local location is now relative to the parent
        bpy.context.view_layer.update()     # an earlier op of this edit may have moved either: matrix_world is as of the last update
        mw = child.matrix_world.copy()
        child.parent = parent
        if o.get("keep_transform", True):
            child.matrix_world = mw
        preds.append({"kind": "expr", "expr": f"bpy.data.objects[{child.name!r}].parent.name == {parent.name!r}"})
        return {"parented": child.name, "to": parent.name, "uid": rt.uid_of(child), "parent_uid": rt.uid_of(parent)}
    if kind == "select":
        names = o.get("targets") or []
        for x in bpy.context.view_layer.objects:
            x.select_set(x.name in names)
        if o.get("active") or names:
            bpy.context.view_layer.objects.active = rt._require(o.get("active") or names[0])
        return {"selected": names}
    if kind == "material":
        obj = rt._require(o["target"])
        name = o.get("name") or f"{obj.name}_mat"
        inputs = dict(o.get("inputs") or {})
        for key, sock in (("base_color", "Base Color"), ("metallic", "Metallic"), ("roughness", "Roughness"),
                          ("specular", "Specular IOR Level"), ("alpha", "Alpha"), ("emission_color", "Emission Color"),
                          ("emission_strength", "Emission Strength"), ("ior", "IOR")):
            if o.get(key) is not None:
                inputs[sock] = o[key]
        wanted = {rt.SOCKET_ALIASES.get(k, k): v for k, v in inputs.items()}
        # One material name = one look. Within one edit, a second op that gives an existing name different inputs
        # would silently repaint every object the earlier op dressed (measured 2026-10-22: "WoodWalnut" with three
        # roughness values reverted a 38-op edit twice), so such an op gets its own material (<name>.001) and says so.
        registry = ctx.setdefault("materials", {})
        notes = ctx.setdefault("notes", [])
        index = ctx.get("index", 0)
        existing = bpy.data.materials.get(name) if not o.get("new") else None
        mat = existing
        forked = None
        if existing is not None and name in registry:
            prev = registry[name]
            clash = sorted(k for k, v in wanted.items() if k in prev and not _same_value(prev[k], v))
            if clash:
                twin = next((m for m, vals in registry.items() if vals.get("_base") == name and m != name
                             and all(k in vals and _same_value(vals[k], v) for k, v in wanted.items())), None)
                mat = bpy.data.materials.get(twin) if twin else bpy.data.materials.new(name)
                forked = {"from": name, "sockets": clash, "earlier_op": prev.get("_op")}
        if mat is None:
            mat = bpy.data.materials.new(name)
        mat.use_nodes = True
        node = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
        if node is None:
            node = mat.node_tree.nodes.new("ShaderNodeBsdfPrincipled")
        before = {}
        applied = {}
        for real, value in wanted.items():
            sock = node.inputs.get(real)
            if sock is None:
                raise rt.OBBError("BPY_API_MISMATCH", f"Principled BSDF has no input '{real}'",
                                  {"valid": [s.name for s in node.inputs]}, rt.NEXT_ACTION["BPY_API_MISMATCH"])
            if isinstance(value, (list, tuple)) and len(value) == 3 and len(sock.default_value) == 4:
                value = list(value) + [1.0]
            dv = sock.default_value
            before[real] = list(dv) if hasattr(dv, "__len__") else dv
            sock.default_value = value
            applied[real] = value
        shared = []
        if existing is not None and forked is None and mat.name not in registry:
            # a material from before this edit: changing its inputs changes every object that wears it
            changed_sockets = [k for k, v in applied.items() if not _same_value(before[k], v)]
            if changed_sockets:
                shared = [x.name for x in bpy.data.objects if x is not obj and x.data is not None
                          and hasattr(x.data, "materials") and any(m is mat for m in x.data.materials)][:24]
        entry = registry.setdefault(mat.name, {"_base": name, "_op": index})
        entry.update({k: v for k, v in applied.items()})
        if o.get("replace", True):
            obj.data.materials.clear()
            obj.data.materials.append(mat)
        else:
            slot = int(o.get("slot", 0))
            while len(obj.data.materials) <= slot:
                obj.data.materials.append(None)
            obj.data.materials[slot] = mat
        preds.append({"kind": "material", "object": obj.name, "name": mat.name,
                      "inputs": {k: (v[:3] if isinstance(v, list) and len(v) == 4 and k.endswith("Color") else v) for k, v in applied.items()},
                      "tol": 1e-4})
        res = {"material": mat.name, "on": obj.name, "uid": rt.uid_of(obj), "inputs": list(applied)}
        if forked:
            res["forked_from"] = name
            notes.append(f"op #{index}: material '{name}' already got different {', '.join(forked['sockets'])} from op "
                         f"#{forked['earlier_op']} in this edit; one material is one look, so {obj.name} wears its own '{mat.name}'")
        if shared:
            res["also_changed"] = shared
            notes.append(f"op #{index}: '{mat.name}' is shared — its new {', '.join(changed_sockets)} also changed the look of "
                         f"{', '.join(shared[:8])}{' …' if len(shared) > 8 else ''}")
        return res
    if kind == "modifier":
        obj = rt._require(o["target"])
        mtype = str(o.get("type", "")).upper()
        try:
            mod = obj.modifiers.new(o.get("name") or mtype.title(), mtype)
        except TypeError as e:
            m = rt._ENUM.search(str(e))
            raise rt.OBBError("BPY_API_MISMATCH", f"no modifier type '{mtype}'",
                              {"valid": [v.strip(" '") for v in m.group(2).split(",")] if m else None}, rt.NEXT_ACTION["BPY_API_MISMATCH"])
        for k, v in (o.get("props") or {}).items():
            if isinstance(v, str) and k in ("object", "target", "offset_object") and bpy.data.objects.get(v):
                v = bpy.data.objects[v]
            _set_rna(mod, k, v)
        if o.get("apply"):
            with bpy.context.temp_override(**see.view3d_override(), object=obj, active_object=obj):
                bpy.ops.object.modifier_apply(modifier=mod.name)
            preds.append({"kind": "expr", "expr": f"len(bpy.data.objects[{obj.name!r}].modifiers) == {len(obj.modifiers)}"})
        else:
            preds.append({"kind": "expr", "expr": f"bpy.data.objects[{obj.name!r}].modifiers.get({mod.name!r}) is not None"})
        return {"modifier": mod.name if not o.get("apply") else f"{mtype} applied", "on": obj.name, "uid": rt.uid_of(obj)}
    from . import scene_ops
    if kind in scene_ops.OPS:
        return scene_ops.apply(kind, o, preds, ctx)
    raise rt.OBBError("VALIDATION_FAILED", f"unknown op '{kind}'", {"valid": sorted(LEVEL_OF_OP)})


# ----------------------------------------------------------------------------------------------- code

class Helpers:
    """`obb` inside agent code."""

    def __init__(self):
        self.value = None

    def obj(self, name):
        return rt._require(name)

    def view3d(self):
        return see.view3d_override()

    def select(self, names, active=None):
        for x in bpy.context.view_layer.objects:
            x.select_set(x.name in names)
        if active or names:
            bpy.context.view_layer.objects.active = rt._require(active or names[0])

    def result(self, **kw):
        self.value = kw


def _bounded(text):
    lines = text.splitlines()
    tail = lines[-rt.STDOUT_TAIL_LINES:]
    out = "\n".join(tail)
    if len(out.encode()) > rt.STDOUT_TAIL_BYTES:
        out = out.encode()[-rt.STDOUT_TAIL_BYTES:].decode("utf-8", "ignore")
    return {"stdout": out, "stdout_lines": len(lines), "stdout_truncated": len(lines) > len(tail) or len(out) < len("\n".join(tail))}


def load_script(p):
    if p.get("script_path"):
        path = os.path.expanduser(p["script_path"])
        try:
            src = open(path, "rb").read()
        except OSError as e:
            raise rt.OBBError("IO_PATH", f"cannot read {path}: {e}", {"path": path}, rt.NEXT_ACTION["IO_PATH"])
        sha = hashlib.sha256(src).hexdigest()
        if p.get("script_sha256") and p["script_sha256"] != sha:
            raise rt.OBBError("STALE_FILE", f"{path} changed since you read it", {"expected": p["script_sha256"], "actual": sha},
                              rt.NEXT_ACTION["STALE_FILE"])
        return src.decode("utf-8"), path, sha
    code = p.get("code") or ""
    return code, f"<obb-edit:{p.get('operation_id')}>", hashlib.sha256(code.encode()).hexdigest()


def compile_code(src, filename):
    try:
        return compile(src, filename, "exec")
    except SyntaxError as e:
        raise rt.classify(e, "", filename)


CODE_DEADLINE_S = float(os.environ.get("OBB_CODE_DEADLINE_S") or 30.0)     # how long code of one edit may run
CODE_DEADLINE_MAX_S = 300.0


class CodeDeadline(BaseException):
    """Raised inside agent code that ran past its deadline. Not an Exception: the code's own `except Exception`
    does not swallow it."""


def deadline_tracer(deadline, filename, state):
    """A trace function that stops Python code once `deadline` (time.monotonic) has passed: checked when a function
    is entered and every 64th line. It sees Python only: one long call into Blender's own code (a boolean on a huge
    mesh, a simulation bake) runs to its end, and the code is stopped at the next Python line after it returns."""
    def on_line(frame, event, arg):
        state["events"] += 1
        if frame.f_code.co_filename == filename:
            state["line"] = frame.f_lineno
        if not state["events"] & 0x3F and time.monotonic() > deadline:
            raise CodeDeadline()
        return on_line

    def on_call(frame, event, arg):
        if time.monotonic() > deadline:
            raise CodeDeadline()
        return on_line

    return on_call


def run_code(compiled, filename, readonly=False, source=None, deadline_s=None):
    helpers = Helpers()
    env = {"bpy": bpy, "bmesh": bmesh, "mathutils": mathutils, "Vector": Vector, "Matrix": Matrix, "Euler": Euler,
           "Quaternion": Quaternion, "math": math, "obb": helpers, "C": bpy.context, "D": bpy.data,
           "__name__": "__obb__", "__file__": filename}
    buf = io.StringIO()
    try:
        limit = min(CODE_DEADLINE_MAX_S, max(0.05, float(deadline_s))) if deadline_s else CODE_DEADLINE_S
    except (TypeError, ValueError):
        limit = CODE_DEADLINE_S
    state = {"events": 0, "line": None}
    started = time.monotonic()
    previous = sys.gettrace()
    try:
        with redirect_stdout(buf), bpy.context.temp_override(**see.view3d_override()):
            sys.settrace(deadline_tracer(started + limit, filename, state))
            try:
                exec(compiled, env)
            finally:
                sys.settrace(previous)
    except CodeDeadline:
        lines = (source or "").splitlines()
        at = state["line"]
        raise rt.OBBError("CODE_DEADLINE", f"the code ran for {time.monotonic() - started:.1f} s, past its {limit:g} s deadline, and was stopped",
                          {"deadline_s": limit, "elapsed_s": round(time.monotonic() - started, 2),
                           "stopped_at": {"line": at, "code": lines[at - 1].strip()[:200] if at and 0 < at <= len(lines) else None},
                           "stdout": _bounded(buf.getvalue())["stdout"],
                           "limit": "a single long call into Blender itself is not interrupted: the stop comes at the next Python line after it"},
                          rt.NEXT_ACTION["CODE_DEADLINE"])
    except rt.OBBError as e:
        e.details.setdefault("stdout", _bounded(buf.getvalue())["stdout"])
        raise
    except Exception as e:
        err = rt.classify(e, traceback.format_exc(), filename, source)
        err.details["stdout"] = _bounded(buf.getvalue())["stdout"]
        raise err
    value = helpers.value if helpers.value is not None else env.get("result")
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        value = repr(value)[:2000]
    return {"result": value, **_bounded(buf.getvalue()), "full_stdout": buf.getvalue()}


def exec_read(p):
    """Read-only Python (inspection drill-down). Any data change it makes is reported and bumps the revision."""
    src, filename, sha = load_script(p)
    code = compile_code(src, filename)
    digest0, _ = rt.scene_objects_digest()
    with read_bracket(p.get("operation_id")) as b:
        out = run_code(code, filename, readonly=True, source=src, deadline_s=p.get("deadline_s"))
        bpy.context.view_layer.update()
    digest1, _ = rt.scene_objects_digest()
    mutated = bool(b.get("read_side_effects")) or digest0 != digest1
    if mutated:
        rt.REV.bump("agent-read", op=p.get("operation_id"))
        out["warning"] = "this read-only code changed the scene; use blender_edit for changes (revision bumped)"
    out["mutated"] = mutated
    out["scene_revision"] = rt.REV.scene
    return out


# ----------------------------------------------------------------------------------------------- checkpoints

def save_snapshot(op_id):
    d = os.path.join(rt.state_dir(), "snapshots")
    os.makedirs(d, exist_ok=True)
    stem = os.path.splitext(os.path.basename(bpy.data.filepath))[0] if bpy.data.filepath else "unsaved"
    path = os.path.join(d, f"{stem}-{op_id}.blend")
    try:
        out = hist.save_copy(path)
    except Exception as e:
        raise rt.OBBError("SNAPSHOT_FAILED", f"could not save a checkpoint copy: {e}", {"path": path}, rt.NEXT_ACTION["SNAPSHOT_FAILED"])
    snaps = sorted((os.path.join(d, f) for f in os.listdir(d) if f.endswith(".blend")), key=os.path.getmtime)
    for old in snaps[:-rt.SNAPSHOT_KEEP]:
        try:
            os.remove(old)
        except OSError:
            pass
    return out


def ensure_object_mode():
    mode = bpy.context.mode
    if mode == "OBJECT":
        return None
    act = bpy.context.view_layer.objects.active
    try:
        override = see.view3d_override()
    except rt.OBBError:
        override = {}
    with bpy.context.temp_override(**override):
        bpy.ops.object.mode_set(mode="OBJECT")
    return {"mode": mode, "object": act.name if act else None, "object_mode": act.mode if act else None}


def restore_mode(saved):
    if not saved:
        return None
    obj = bpy.data.objects.get(saved["object"]) if saved.get("object") else None
    if obj is None:
        return {"restored": False, "why": "object gone"}
    target = {"EDIT_MESH": "EDIT", "EDIT_CURVE": "EDIT", "EDIT_ARMATURE": "EDIT", "POSE": "POSE", "SCULPT": "SCULPT",
              "PAINT_WEIGHT": "WEIGHT_PAINT", "PAINT_VERTEX": "VERTEX_PAINT", "PAINT_TEXTURE": "TEXTURE_PAINT"}.get(saved["mode"], "OBJECT")
    try:
        bpy.context.view_layer.objects.active = obj
        with bpy.context.temp_override(**see.view3d_override()):
            bpy.ops.object.mode_set(mode=target)
        return {"restored": True, "mode": target}
    except Exception as e:
        return {"restored": False, "why": str(e)[:200]}


def _fps(names):
    dg = rt._depsgraph()
    out = {}
    for n in names:
        o = rt._obj(n)
        out[n] = rt.fingerprint(o, dg) if o else None
    return out


def _uid_rows():
    return {uid: (name, typ) for uid, name, typ in rt.scene_objects_digest()[1]}


def revert_precondition(txn):
    """(why not, blocking changes) — None when undoing this txn removes exactly this txn. That holds when every scene
    change after it came from later agent edits that are reverted since, and their reverts: the content is back at
    this txn's result and the undo stack's current step is its own (measured: create → hide → revert hide → revert
    create restores the pre-state). The user's changes, undo/redo, a load, a frame change, a read with side effects
    or a later live edit would be undone with it, so they refuse; so does a change log that no longer reaches back."""
    if not txn.get("undo_checkpoint"):
        return "no undo checkpoint (undo disabled in preferences)", []
    after = txn["revision_after"]
    if rt.REV.scene == after or not txn.get("changed"):
        return None, []
    first = min((e.get("scene_revision", 0) for e in rt.REV.log if e.get("cause") != "context"), default=None)
    if first is None or first > after + 1:
        return "too much happened since this edit to prove what an undo would remove", []
    later = [e for e in rt.REV.log if e.get("cause") != "context" and e.get("scene_revision", 0) > after]
    blocking = [e for e in later if e.get("cause") not in ("agent", "agent-revert")
                or (rt.TXN.get(e.get("op")) or {}).get("state") != "REVERTED"]
    if blocking:
        return "the scene changed after this edit (not only by agent edits that were reverted since)", blocking[-12:]
    return None, []


def revert_checkpoint(txn, pre_rows):
    """Undo back to the txn's checkpoint and prove it: target fingerprints and the object list equal the pre-state.
    A refusal (precondition) changes nothing and says so: {"ok": False, "refused": True, ...}."""
    why, blocking = revert_precondition(txn)
    if why:
        return {"ok": False, "refused": True, "why": why, "changed_since": blocking}
    with write_bracket(txn["txn_id"] + ":revert"):
        undo_once()
        bpy.context.view_layer.update()
    rt.REV.bump("agent-revert", op=txn["txn_id"])
    rt.REV.last_undo_push_rev = rt.REV.scene  # the active undo step is the checkpoint, i.e. the current state
    now = _fps(txn["pre"].keys())
    mismatch = [n for n, f in txn["pre"].items() if (f or {}).get("digest") != (now.get(n) or {}).get("digest")]
    rows = _uid_rows()
    created = sorted(rows.keys() - pre_rows.keys())
    deleted = sorted(pre_rows.keys() - rows.keys())
    ok = not mismatch and not created and not deleted
    return {"ok": ok, "mismatch": mismatch, "still_created": [rows[u][0] for u in created],
            "still_deleted": [pre_rows[u][0] for u in deleted]}


def pre_edit_file(op_id):
    """Where the scene as it is before an edit lies on disk, for a Blender with no undo stack (headless: no window):
    the checkpoint of this process's newest step when nothing changed since it was taken, else a copy saved now.
    {path, source} or None when neither can be had (the edit then runs as before: a failure is not reverted)."""
    try:
        last = hist.STEPS.latest()
        cp = (last or {}).get("checkpoint")
        if (last and cp and last.get("instance") == rt.INSTANCE and last.get("file", "") == (bpy.data.filepath or "")
                and last.get("rev_after") == rt.REV.scene and last.get("state") not in ("REVERTED", "REJECTED", "NEEDS_HUMAN")
                and os.path.isfile(cp["path"])):
            return {"path": cp["path"], "source": f"step {last['step']}"}
        d = os.path.join(rt.state_dir(), "rollback")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"pre-{op_id[-24:]}.blend".replace(os.sep, "_"))
        hist.save_copy(path)
        for old in sorted((os.path.join(d, f) for f in os.listdir(d) if f.endswith(".blend")), key=os.path.getmtime)[:-rt.SNAPSHOT_KEEP]:
            try:
                os.remove(old)
            except OSError:
                pass
        return {"path": path, "source": "copy"}
    except Exception:
        traceback.print_exc()
        return None


def revert_from_file(txn, pre_rows):
    """Bring the scene back to the state before the txn from the file that holds it (pre_edit_file), and prove it as an
    undo is proven: the targets' fingerprints and the object list equal the pre-state. For a Blender without undo
    (2026-11-12: a failed headless edit ended NEEDS_HUMAN with its partial change left in the scene)."""
    held = txn.get("rollback_file") or {}
    path = held.get("path")
    if not path or not os.path.isfile(path):
        return {"ok": False, "why": "undo unavailable", "via": "none"}
    try:
        with write_bracket(txn["txn_id"] + ":revert"):
            report = hist.replace_from(path)
            bpy.context.view_layer.update()
    except Exception as e:
        traceback.print_exc()
        return {"ok": False, "why": f"undo unavailable, and the pre-edit file could not be read back: {type(e).__name__}: {e}"[:300],
                "via": "file", "file": path}
    rt.KNOWN.clear()
    rt.FORMER.clear()
    rt.UIDS.clear()             # every object is a new data-block; its uid came back with it from the file
    rt.ensure_identity()
    rt.REV.bump("agent-revert", op=txn["txn_id"])
    now = _fps(txn["pre"].keys())
    # the objects are new data-blocks with new session ids: what must be the same is everything else a fingerprint holds
    plain = lambda f: {k: v for k, v in (f or {}).items() if k not in ("session_uid", "digest")}
    mismatch = [n for n, f in txn["pre"].items() if plain(f) != plain(now.get(n))]
    rows = _uid_rows()
    was = {v[0] for v in pre_rows.values()}
    have = {v[0] for v in rows.values()}
    created, deleted = sorted(have - was), sorted(was - have)
    ok = not mismatch and not created and not deleted
    return {"ok": ok, "via": "file", "file": path, "source": held.get("source"), "mismatch": mismatch, "still_created": created,
            "still_deleted": deleted, "appended": report.get("appended")}


# ----------------------------------------------------------------------------------------------- the edit

def _implied_targets(p):
    """Objects the structured ops act on that must exist before the edit (not ones an earlier op of the same edit
    creates), so the existence gate, fingerprints, the change report and the revert proof cover them even when the
    caller gave no `targets`."""
    out, made = [], set()
    for o in p.get("ops") or []:
        if not isinstance(o, dict):
            continue
        if o.get("op") == "create":
            made.add(o.get("name"))
            continue
        subject = OP_SUBJECT.get(o.get("op"), "target")
        refs = [o.get("target"), o.get("child"), o.get("parent"), *(o.get("targets") or [])]
        if o.get("uid") is not None and subject and o.get(subject) is None:
            refs.append({"uid": o["uid"]})
        refs += [{"uid": o[k]} for k in ("child_uid", "parent_uid") if o.get(k) is not None]
        for v in refs:
            if isinstance(v, dict):
                v = rt.name_of(v)           # a uid as the name it has now, or as "uid:…" when it finds nothing
            if isinstance(v, str) and v and v not in out and v not in made and not (
                    o.get("op") == "set" and rt._obj(v) is None and rt.datablock_alias(v)):
                found = rt._obj(v)
                v = found.name if found is not None else v
                if v not in out and v not in made:
                    out.append(v)
    return out


def gate_targets(p):
    missing = [n for n in _implied_targets(p) if rt._obj(n) is None]
    if missing:
        errs = {n: (rt.uid_not_found(n) if rt.is_uid_ref(n) else rt.not_found(n)) for n in missing}
        raise rt.OBBError("OBJECT_NOT_FOUND", "; ".join(str(e) for e in errs.values()),
                          {"missing": missing, "closest": {n: e.details["closest"] for n, e in errs.items()},
                           "whereabouts": {n: e.details["whereabouts"] for n, e in errs.items() if e.details.get("whereabouts")}},
                          rt.NEXT_ACTION["OBJECT_NOT_FOUND"])


OBDATA_KINDS = {"Mesh", "Curve", "TextCurve", "SurfaceCurve", "Light", "Camera"}  # reported with their created object
DATA_KINDS = ("materials", "meshes", "node_groups", "images", "textures", "worlds", "collections", "curves", "lights",
              "cameras")


def _data_uids():
    return {id_.session_uid for kind in DATA_KINDS for id_ in getattr(bpy.data, kind)}


def _observe_focus(targets, created):
    """Automatic post-edit focus contains only surviving visible geometry."""
    focus = []
    for n in [*targets, *created]:
        o = rt._obj(n)
        if o is not None and o.type in see.GEOMETRY_TYPES and n not in focus and o.visible_get():
            focus.append(n)
    return focus


def _auto_observe(targets, created):
    """Default frames: scene camera plus a close-up of surviving changed geometry."""
    focus = _observe_focus(targets, created)
    views = []
    if bpy.context.scene.camera is not None:
        views.append("camera")
    if focus:
        try:
            _, r, _ = see.frame_bounds(focus)
            _, big, _ = see.frame_bounds(None)
            if not views or r < 0.45 * big:
                views.append({"kind": "iso", "name": "closeup", "targets": focus, "auto": True})
        except rt.OBBError:
            pass
    if not views:
        views.append("iso")
    return views, focus


def _record_attempt(p, txn, state, level, extra=None):
    try:
        row = hist.record_step(kind="edit", intent=p.get("intent"), session=p.get("session"), txn=txn["txn_id"], state=state,
                               level=level, rev_before=txn["revision_before"], checkpoint=False, trace=p.get("trace"),
                               extra={"subgoal": p.get("subgoal"), "ops": len(p.get("ops") or []), **(extra or {})})
        txn["step"] = row["step"]
        return row["step"]
    except Exception:
        traceback.print_exc()
        return None


AUDIT_BUDGET_S = 1.5   # main-thread time for one geometry audit (the objects an edit touches vs the scene)
CONTACT_BUDGET_S = 2.0   # main-thread time for one contact graph (before an edit: the scene; after: the pairs it involved)
SINGLE_KINDS = ("below_ground", "floating", "material")


def _audit_only_kept(t):
    """Pending only for audit findings while the caller's checks hold: such an edit does not block the next one
    (the fix comes as a new edit)."""
    k = t.get("kept") or {}
    if not k.get("audit") or k.get("refuted"):
        return False
    res = (t.get("verification") or {}).get("results") or []
    return bool(res) and all(r.get("verdict") == vf.SUPPORTED for r in res)


def _audit_summary(res):
    if not res:
        return None
    keep = ("kind", "ground", "checked", "missing", "truncated", "unchecked", "errors", "warnings", "ms", "error", "skipped",
            "joints", "merges", "contacts", "caused", "preexisting", "fixed")
    return {k: res.get(k) for k in keep if res.get(k) is not None} | {"findings": (res.get("findings") or [])[:16]}


def _mesh_names(names):
    out = []
    for n in names:
        o = rt._obj(n)
        if o is not None and o.type in audit.MESHLIKE and o.name not in out:
            out.append(o.name)
    return out


def _geometry(names):
    names = _mesh_names(names)
    if not names:
        return {"kind": "geometry", "findings": [], "checked": [], "complete": [], "skipped": "no mesh object", "errors": 0, "warnings": 0}
    try:
        # every object the edit changed or moved, within the budget: a cut list hid two moved pods (2026-11-08); what the budget
        # leaves out comes back as `truncated` and keeps the edit pending
        return audit.geometry_audit(targets=names, budget_s=AUDIT_BUDGET_S)
    except Exception as e:
        traceback.print_exc()
        return {"kind": "geometry", "findings": [], "checked": [], "complete": [], "error": f"{type(e).__name__}: {e}"[:200], "errors": 0, "warnings": 0}


def _value(f):
    return float(f.get("depth") or f.get("area_cm2") or f.get("gap") or 0.0)


def _fixed(res, findings):
    """Which of `findings` the audit `res` re-examined and no longer finds (or whose object is gone)."""
    present = {f["key"] for f in res.get("findings", [])}
    complete = set(res.get("complete") or [])
    out = []
    for f in findings:
        objs = f.get("objects") or []
        if any(bpy.data.objects.get(o) is None for o in objs):
            out.append({**f, "fixed_by": "deleted"})
            continue
        if f["key"] in present:
            continue
        subject = objs[:1] if f["kind"] in SINGLE_KINDS else objs
        if any(o in complete for o in subject):
            out.append(f)
    return out


def _compare(before, after, changed=None, accepted=None):
    """Label the after-audit's findings: caused (new, or worse than before the edit) or pre-existing; and list what
    the edit fixed. Objects the before-audit did not cover (created, or touched by code) count as caused, with two
    exceptions the before-audit cannot see: a relation between objects the edit did not change (`changed`: created,
    changed or moved by it) cannot be new, and a finding the session accepted with a reason (`accepted`: [{key,
    value}]) stays accepted while it is no worse than when it was accepted. 2026-11-07: one intended strut/tank
    overlap held every later wing and tail edit pending, each needing its own accept."""
    prev = {f["key"]: f for f in (before or {}).get("findings", [])}
    covered = set((before or {}).get("complete") or [])
    changed = set(changed) if changed is not None else None
    ok_before = {}
    for a in accepted or []:
        if isinstance(a, dict) and a.get("key"):
            try:
                ok_before[str(a["key"])] = float(a.get("value") or 0.0)
            except (TypeError, ValueError):
                pass
    caused, pre = [], []
    for f in after.get("findings", []):
        b = prev.get(f["key"])
        objs = f.get("objects") or []
        subject = objs[:1] if f["kind"] in SINGLE_KINDS else objs
        if b is not None and (_value(f) <= _value(b) * 1.1 + 0.002) and not (b["severity"] == "warn" and f["severity"] == "error"):
            f["status"] = "pre-existing"
            pre.append(f)
        elif b is not None:
            f["status"] = "worse"
            f["was"] = _value(b)
            caused.append(f)
        elif f["key"] in ok_before and _value(f) <= ok_before[f["key"]] * 1.1 + 0.002:
            f["status"] = "accepted earlier"
            pre.append(f)
        elif changed is not None and f["kind"] not in SINGLE_KINDS and objs and not any(o in changed for o in objs):
            f["status"] = "pre-existing (involves no object this edit changed)"
            pre.append(f)
        else:
            f["status"] = "new" if any(o in covered for o in subject) else "new (not audited before this edit)"
            caused.append(f)
    fixed = _fixed(after, list(prev.values())) if before else []
    after["caused"] = sum(1 for f in caused if f["severity"] == "error")
    after["preexisting"] = sum(1 for f in pre if f["severity"] == "error")
    after["fixed"] = [{"key": f["key"], "say": f["say"], **({"by": f["fixed_by"]} if f.get("fixed_by") else {})} for f in fixed][:12]
    return [f for f in caused if f["severity"] == "error"]


def _detached(before, changed, deleted, accepted=None):
    """Pairs that touched before the edit, one of them changed or moved by it, and no longer touch: each an error with the gap
    measured, unless accepted earlier at no smaller gap. Nothing is said for a pair the before-graph did not cover."""
    if not before or not changed:
        return []
    involved = [pair for pair in before.get("pairs") or [] if (pair[0] in changed or pair[1] in changed) and not (set(pair) & set(deleted or []))]
    if not involved:
        return []
    names = sorted({o for pair in involved for o in pair})
    after = audit.contact_graph(names=names, budget_s=CONTACT_BUDGET_S)
    still = {tuple(pair) for pair in after["pairs"]}
    ok = {str(a.get("key")): float(a.get("value") or 0.0) for a in accepted or [] if isinstance(a, dict) and a.get("key")}
    dg = audit._dg()
    bodies = audit.bodies_of(dg)
    out = []
    for a, b in involved:
        if (a, b) in still or a not in bodies or b not in bodies:
            continue
        gap = audit.gap_between(bodies[a], bodies[b], dg)
        key = f"detached:{a}|{b}"
        if key in ok and gap is not None and gap <= ok[key] * 1.1 + 0.002:
            continue
        out.append({"kind": "detached", "key": key, "severity": "error", "objects": [a, b], "gap": gap, "status": "new",
                    "say": f"{a} no longer touches {b}: they touched before this edit, now {'more than 5 m' if gap is None else f'{gap:.3f} m'} apart. "
                           "Move them back together, or accept with the reason if they are meant to part"})
    return out[:24]


def _resolve_audit_pending(session, current_id, res):
    """Earlier edits of this session kept pending for audit findings: when an audit (a later edit's, or blender_audit)
    re-examined their objects and none of their findings is left, they are accepted."""
    resolved = []
    for t in rt.TXN.pending(session):
        if t["txn_id"] == current_id or not _audit_only_kept(t):
            continue
        open_ = t["kept"].get("findings") or []
        done = _fixed(res, open_)
        if not done:
            continue
        left = [f for f in open_ if f["key"] not in {d["key"] for d in done}]
        t["kept"]["findings"] = left
        if left:
            continue
        rt.TXN.transition(t, "ACCEPTED", audit_resolved_by=current_id, audit_now=_audit_summary(res))
        hist.update_state(t)
        resolved.append({"txn": t["txn_id"], "intent": t.get("intent"), "findings_were": [f["say"] for f in done[:4]]})
    return resolved


def audit_op(p):
    """blender_audit: geometry (targets vs the scene) or render (an image of this scene: dark spots, crops, diff)."""
    kind = str(p.get("kind") or "geometry")
    if kind == "geometry":
        res = audit.geometry_audit(targets=p.get("targets") or None, budget_s=min(60.0, float(p.get("budget_s") or 3.0)))
        res["resolved_pending"] = _resolve_audit_pending(p.get("session"), p.get("operation_id"), res)
    elif kind == "render":
        if not p.get("image") or not os.path.isfile(str(p["image"])):
            raise rt.OBBError("IO_PATH", f"no image at {p.get('image')!r}", next_action="Give the path of a finished render (blender_job wait returns it).")
        with read_bracket(p.get("operation_id")):
            res = audit.render_audit(str(p["image"]), focus=p.get("focus") or p.get("targets") or None,
                                     max_crops=int(p.get("max_crops") or 6), previous=p.get("previous") or None)
    else:
        raise rt.OBBError("VALIDATION_FAILED", f"unknown audit kind '{kind}'", {"valid": ["geometry", "render"]})
    res["header"] = rt.capsule_header()
    return res


def animation_signature():
    """One value that changes when any keyframe of the file is added, removed or moved."""
    import numpy as np
    h = hashlib.blake2b(digest_size=8)
    for action in bpy.data.actions:
        for fc in ss.action_fcurves(action):
            n = len(fc.keyframe_points)
            co = np.empty(n * 2, np.float32)
            fc.keyframe_points.foreach_get("co", co)
            h.update(f"{action.name}|{fc.data_path}|{fc.array_index}|{n};".encode())
            h.update(co.tobytes())
    return h.hexdigest()


def settle_animation():
    """After an edit that changed keyframes: what is animated shows its value at the frame the scene is at. Keying a
    property leaves it at the last value written, whatever the curve says for this frame, until the next frame
    change; the edit's checks, its checkpoint and its recorded state would describe a scene that reads back
    differently from its own file (a file load evaluates the animation). Only such an edit does this: an edit that
    leaves keyframes alone never steps the frame, so a pose the user has not keyed yet stays as they left it."""
    scene = bpy.context.scene
    scene.frame_set(scene.frame_current)


def _uid_map():
    """{session uid: opencode_uid} of every object now."""
    return {o.session_uid: rt.uid_of(o) for o in bpy.data.objects}


GATE_FRAMES_LIVE = 96      # frames a gate run evaluates for motion in the GUI (the main thread is the user's too); a headless run takes 240


def gates_op(p):
    """Quality gates on the live scene (gates.py): read-only; frames are stepped through to measure motion and put back."""
    from . import gates
    rt.ensure_identity()
    spec = p.get("spec")
    if spec is None and p.get("spec_path"):
        try:
            with open(os.path.expanduser(str(p["spec_path"]))) as f:
                spec = json.load(f)
        except (OSError, ValueError) as e:
            raise rt.OBBError("IO_PATH", f"cannot read the gate spec {p['spec_path']}: {e}", {"path": p["spec_path"]}, rt.NEXT_ACTION["IO_PATH"])
    spec = dict(spec or {})
    if p.get("stage"):
        spec["stage"] = str(p["stage"])
    spec["thresholds"] = {"frame_limit": GATE_FRAMES_LIVE, "audit_budget_s": 5.0, **(spec.get("thresholds") or {})}
    names = p.get("gates") if isinstance(p.get("gates"), (list, tuple)) and p.get("gates") else None
    try:
        with rt.quiet("gates"):
            res = gates.run(spec, names)
    except ValueError as e:
        raise rt.OBBError("VALIDATION_FAILED", str(e), {"valid": list(gates.GATES)})
    res["scene_revision"] = rt.REV.scene
    res["header"] = rt.capsule_header()
    return res


def edit(p):
    op_id = p["operation_id"]
    rt.ensure_identity()
    targets = list(dict.fromkeys([*[rt.name_of(t) for t in (p.get("targets") or [])], *_implied_targets(p)]))
    txn = {"txn_id": op_id, "session": p.get("session"), "subgoal": p.get("subgoal"), "intent": p.get("intent"), "kind": "edit",
           "targets": targets, "t0": round(time.time(), 3), "revision_before": rt.REV.scene,
           "context_before": rt.REV.context, "transitions": [["PROPOSED", round(time.time(), 3)]], "state": "PROPOSED"}
    try:
        gate_write(p)
        gate_state(p, targets)
        gate_targets(p)
        if not p.get("ops") and not p.get("code") and not p.get("script_path"):
            raise rt.OBBError("VALIDATION_FAILED", "nothing to do: give ops, code or script_path")
        compiled = filename = sha = src = None
        if p.get("code") or p.get("script_path"):  # ops and code may both be given: the ops run first, then the code
            src, filename, sha = load_script(p)
            compiled = compile_code(src, filename)  # syntax errors refuse before any checkpoint or change
        level = infer_level(p)
    except rt.OBBError as e:
        rt.TXN.transition(txn, "REJECTED", error=e.as_dict())
        rt.TXN.put(txn)
        return {"state": "REJECTED", "txn": op_id, "error": e.as_dict(), "transitions": txn["transitions"],
                "header": rt.capsule_header()}
    txn["level"] = level
    rt.TXN.put(txn)
    pre = _fps(targets)
    pre_rows = _uid_rows()
    pre_uids = _uid_map()
    pre_data = _data_uids()
    snapshot = None
    if level >= 3:
        try:
            snapshot = save_snapshot(op_id)
        except rt.OBBError as e:
            rt.TXN.transition(txn, "REJECTED", error=e.as_dict())
            return {"state": "REJECTED", "txn": op_id, "error": e.as_dict(), "level": level, "header": rt.capsule_header()}
    initial = None
    try:
        initial = hist.ensure_initial(p.get("session"))  # the first change of this process / file starts from a checkpoint
    except Exception:
        traceback.print_exc()
    undo_ok = rt.undo_available()
    txn.update({"pre": pre, "pre_rows": pre_rows, "undo_checkpoint": undo_ok, "snapshot": snapshot})
    if not undo_ok:
        txn["rollback_file"] = pre_edit_file(op_id)     # no undo stack here: the way back is a file
    # the declared targets as they are before the change: what the edit causes is told apart from what was there
    audit_before = _geometry(targets) if p.get("audit") is not False and targets else None
    # what touches what before the change, the whole visible scene within its budget: a part that comes off is told from the
    # edit's own audit only against this (an edit's code can move anything, not only its targets)
    contacts_before = None
    if p.get("audit") is not False:
        try:
            contacts_before = audit.contact_graph(budget_s=CONTACT_BUDGET_S)
        except Exception:
            traceback.print_exc()
    preds = []
    op_results = []
    notes = []
    ctx = {"materials": {}, "notes": notes, "index": 0}
    run = None
    failure = None
    with write_bracket(op_id) as bracket:
        # Edits run in object mode (memfile undo); the mode the user was in comes back afterwards. Mode switches are
        # the agent's context changes, never "human activity" and never scene data changes.
        mode_saved = ensure_object_mode()
        if undo_ok and rt.REV.last_undo_push_rev != rt.REV.scene:
            undo_push(f"OBB checkpoint {op_id[-6:]}")
        bracket["ids"].clear()
        rt.TXN.transition(txn, "EXECUTING")
        t_exec = time.perf_counter()
        anim_before = animation_signature()
        anim_changed = False
        try:
            for i, o in enumerate(p.get("ops") or []):
                ctx["index"] = i
                op_results.append(apply_op(o, preds, ctx))
            if compiled is not None:
                # code after ops: an object the code changes afterwards is no longer described by its op's automatic
                # placement / shading checks (create at A, code moves it to B: the caller's verify says what B is)
                watched = list(dict.fromkeys(q["object"] for q in preds if q.get("object") and rt._obj(q["object"]) is not None))
                bpy.context.view_layer.update()
                mid = _fps(watched)
                run = run_code(compiled, filename, source=src, deadline_s=p.get("deadline_s"))
                bpy.context.view_layer.update()
                for n, f in _fps(watched).items():
                    if (mid.get(n) or {}).get("digest") != (f or {}).get("digest"):
                        preds[:] = [q for q in preds if not (q.get("object") == n and q.get("kind") not in ("exists", "absent"))]
            if bpy.context.mode != "OBJECT":
                ensure_object_mode()
            anim_changed = animation_signature() != anim_before
            if anim_changed:
                settle_animation()
            bpy.context.view_layer.update()
            rt.ensure_identity()            # what the edit made has its uid before the edit's undo step is taken
        except rt.OBBError as e:
            failure = e
        except Exception as e:  # a structured op hit something unexpected
            failure = rt.classify(e, traceback.format_exc(), "<obb-op>")
        if failure is not None and p.get("ops") and run is None and ctx["index"] < len(p["ops"]):
            o = p["ops"][ctx["index"]]
            failure.details["failed_op"] = {"index": ctx["index"], "op": o.get("op") if isinstance(o, dict) else None,
                                            "target": (o.get("target") or o.get("name")) if isinstance(o, dict) else None}
        exec_ms = round((time.perf_counter() - t_exec) * 1000, 1)
        partial = False
        if failure is not None:
            bpy.context.view_layer.update()
            exec_ids = dict(bracket["ids"])
            now_fp = _fps(targets)
            partial = bool(exec_ids) or _uid_rows().keys() != pre_rows.keys() or animation_signature() != anim_before or any(
                (pre.get(n) or {}).get("digest") != (now_fp.get(n) or {}).get("digest") for n in targets)
            if partial and undo_ok:
                undo_push(f"OBB failed {op_id[-6:]}")
        exec_ids = dict(bracket["ids"])
    if failure is not None:
        txn["revision_after"] = rt.REV.scene
        txn["changed"] = partial
        if not partial:
            rev = {"ok": True, "noop": True, "why": "the edit failed before changing anything"}
        else:
            rev = revert_checkpoint(txn, pre_rows) if undo_ok else revert_from_file(txn, pre_rows)
        state = "REVERTED" if rev["ok"] else "NEEDS_HUMAN"
        if not rev["ok"] and exec_ids:
            rt.REV.bump("agent", list(exec_ids.values()), op=op_id)
        rt.TXN.transition(txn, state, error=failure.as_dict(), revert=rev, revertible=False)
        with write_bracket(op_id + ":mode"):
            mode_info = restore_mode(mode_saved)
        step = _record_attempt(p, txn, state, level, {"error": failure.code})
        return {"state": state, "txn": op_id, "error": failure.as_dict(), "revert": rev, "level": level,
                "transitions": txn["transitions"], "exec_ms": exec_ms, "snapshot": snapshot, "mode": mode_info, "step": step,
                "notes": notes, "pre_digests": {n: (f or {}).get("digest") for n, f in pre.items()}, "header": rt.capsule_header()}
    rt.TXN.transition(txn, "CHANGED")
    rows = _uid_rows()
    now_uids = _uid_map()
    created = [rows[u][0] for u in sorted(rows.keys() - pre_rows.keys())]
    deleted = [pre_rows[u][0] for u in sorted(pre_rows.keys() - rows.keys())]
    post = _fps(targets + [n for n in created if n not in targets])
    changed_targets = [n for n in targets if (pre.get(n) or {}).get("digest") != (post.get(n) or {}).get("digest")]
    # A key moved at another frame than the one the scene is at changes no object now, and Blender's update list may not
    # name the action: it is a change all the same (2026-11-12: such an edit got no revision, no undo step and no history step).
    changed = bool(exec_ids or created or deleted or changed_targets or anim_changed)
    # new data-blocks (a material, a mesh, a node group) by kind; the raw depsgraph list also names every object
    # that only got a shading re-evaluation, which reads as if they had changed
    post_data = _data_uids()  # embedded trees (a material's node tree) are not in bpy.data: never listed
    created_data = [[v[0], v[1]] for v in exec_ids.values() if v[2] in post_data and v[2] not in pre_data
                    and not (created and v[0] in OBDATA_KINDS)][:12]
    moved = [v[1] for v in exec_ids.values() if v[0] == "Object" and (set(v[3]) & {"g", "t"})]  # geometry or transform
    touched = moved
    if changed:
        undo_push(f"AI: {p.get('intent') or op_id}")
        rt.REV.bump("agent", list(exec_ids.values()) or ([["Action", "keyframes", None, "a"]] if anim_changed else []), op=op_id)
        rt.REV.last_undo_push_rev = rt.REV.scene
    if bracket.get("context_changed"):
        rt.REV.bump("context", op=op_id, context_only=True)
    # the same three lists by uid: what a record keeps of an object must still find it after a rename
    uids = {"created": {rows[u][0]: now_uids.get(u) for u in sorted(rows.keys() - pre_rows.keys())},
            "deleted": {pre_rows[u][0]: pre_uids.get(u) for u in sorted(pre_rows.keys() - rows.keys())},
            "changed": {n: rt.uid_of(rt._obj(n)) for n in dict.fromkeys([*changed_targets, *moved]) if rt._obj(n) is not None}}
    txn.update({"revision_after": rt.REV.scene, "context_after": rt.REV.context, "post": post, "changed": changed, "uids": uids,
                "created": created, "deleted": deleted, "changed_targets": changed_targets, "created_data": created_data,
                "touched_objects": touched, "changed_ids": [v[:2] for v in list(exec_ids.values())[:24]],
                "revertible": changed and undo_ok, "notes": notes})
    rt.TXN.transition(txn, "VERIFYING")
    predicates = preds + list(p.get("verify") or [])
    verification = vf.run(predicates)
    for i, r in enumerate(verification["results"]):
        r["source"] = "op" if i < len(preds) else "yours"  # the ops' own checks vs the caller's expectations
    txn["verification"] = verification
    state = "VERIFYING"
    revert = None
    kept = None
    refuted = [r for r in verification["results"] if r["verdict"] == vf.REFUTED]
    only_yours = bool(refuted) and all(r.get("source") == "yours" for r in refuted)
    on_refuted = p.get("on_refuted")
    if verification["verdict"] == vf.SUPPORTED:
        state = "ACCEPTED"
    elif refuted and changed and (on_refuted == "revert" or (on_refuted != "keep" and not only_yours)):
        revert = revert_checkpoint(txn, pre_rows) if undo_ok else revert_from_file(txn, pre_rows)
        state = "REVERTED" if revert["ok"] else "NEEDS_HUMAN"
    elif refuted and only_yours and changed:
        # The ops did what was asked (their own checks hold); only the caller's expectations differ. Reverting would
        # throw away correct work over a miscounted camera or a wrong bbox guess (both seen 2026-10-22: 20-object
        # edits redone), so the result stays, pending the caller's decision.
        kept = {"why": "the ops ran as asked (their own checks hold); only your own checks differ, so the result is kept, pending",
                "refuted": [{"kind": r.get("kind"), "object": r.get("object"), "actual": r.get("actual"),
                             "expected": r.get("expected", r.get("min", r.get("max")))} for r in refuted][:12]}
    # What the edit touched, measured against the scene. An error the edit CAUSED (new or worse: a penetration ≥ 2 cm,
    # z-fighting the camera sees, an object below the ground) keeps it pending — not blocking: the next edit that fixes
    # it accepts it, or blender_txn accept takes a reason. Pre-existing errors are reported, and fixes are named.
    audit_res = None
    if changed and state in ("ACCEPTED", "VERIFYING") and p.get("audit") is not False:
        audit_res = _geometry([*targets, *changed_targets, *created, *touched])
        caused = _compare(audit_before, audit_res, changed={*changed_targets, *created, *moved},
                          accepted=p.get("accepted_findings"))
        detached = _detached(contacts_before, {*changed_targets, *created, *moved}, deleted, p.get("accepted_findings"))
        # that structure was measured at all, and how far: an older add-on says nothing, and nothing is then claimed for it
        audit_res["structure"] = {"measured": contacts_before is not None, "complete": bool(contacts_before and contacts_before.get("complete")),
                                  "pairs_before": len((contacts_before or {}).get("pairs") or [])}
        if detached:
            audit_res["detached"] = detached
            gone = {tuple(f["objects"]) for f in detached}
            # a penetration that went because the parts came apart was not fixed
            audit_res["fixed"] = [f for f in audit_res.get("fixed") or [] if not any(all(o in f["say"] for o in pair) for pair in gone)]
            caused = [*caused, *detached]
        # pairs that came apart in earlier edits and are still open: touching again closes them, so the structure stays a standing fact, not a per-edit diff
        watched = [pair for pair in (p.get("watch_pairs") or [])[:64] if isinstance(pair, (list, tuple)) and len(pair) == 2]
        if watched:
            dg = audit._dg()
            bodies = audit.bodies_of(dg)
            apart, rejoined = [], []
            for a, b in watched:
                if a not in bodies or b not in bodies:
                    rejoined.append([a, b])   # a part deleted is no longer a part that is off
                    continue
                if audit.touching(bodies[a], bodies[b], dg):
                    rejoined.append([a, b])
                else:
                    apart.append({"objects": [a, b], "gap": audit.gap_between(bodies[a], bodies[b], dg)})
            audit_res["watched"] = {"apart": apart, "rejoined": rejoined}
        if audit_res.get("truncated"):
            caused = [*caused, {"kind": "audit_incomplete", "key": f"audit_incomplete:{op_id}", "severity": "error", "objects": [],
                                "say": f"the audit ran out of its {AUDIT_BUDGET_S:g} s budget with {len(audit_res.get('unchecked') or [])} pair(s) unchecked: "
                                       "run blender_audit on the moved objects before relying on this edit"}]
        txn["audit"] = _audit_summary(audit_res)
        if caused:
            state = "VERIFYING"
            why = f"this edit caused {len(caused)} audit error(s): " + "; ".join(f["say"] for f in caused[:3])
            kept = {**(kept or {}), "why": (kept["why"] + " · " if kept else "") + why, "audit": True,
                    "findings": [{k: f.get(k) for k in ("kind", "key", "severity", "objects", "say", "depth", "area_cm2", "where", "status")} for f in caused[:12]]}
    txn["kept"] = kept
    if state != "VERIFYING":
        rt.TXN.transition(txn, state, revert=revert)
    resolved_pending = []
    if audit_res is not None:
        try:
            resolved_pending = _resolve_audit_pending(p.get("session"), op_id, audit_res)
        except Exception:
            traceback.print_exc()
    with write_bracket(op_id + ":mode"):
        mode_info = restore_mode(mode_saved)
    out = {"state": state, "txn": op_id, "level": level, "changed": changed, "transitions": txn["transitions"],
           "revision_before": txn["revision_before"], "revision_after": rt.REV.scene, "uids": uids,
           "created": created, "deleted": deleted, "changed_targets": changed_targets, "created_data": created_data,
           "touched_objects": touched, "changed_ids": txn["changed_ids"], "results": op_results, "verification": verification,
           "post": {n: f for n, f in post.items()}, "exec_ms": exec_ms, "snapshot": snapshot, "notes": notes, "kept": kept,
           "undo_step": changed, "mode": mode_info, "pre_digests": {n: (f or {}).get("digest") for n, f in pre.items()},
           "audit": audit_res, "resolved_pending": resolved_pending, "header": rt.capsule_header()}
    if run is not None:
        out["run"] = {k: v for k, v in run.items() if k != "full_stdout"}
        out["log"] = run["full_stdout"]
    if revert is not None:
        out["revert"] = revert
    # every change is a numbered step with a checkpoint of its result (the way back, also after a Blender restart)
    if changed and state in ("ACCEPTED", "VERIFYING"):
        try:
            step = hist.record_step(kind="edit", intent=p.get("intent"), session=p.get("session"), txn=op_id, state=state,
                                    level=level, rev_before=txn["revision_before"], trace=p.get("trace"),
                                    extra={"subgoal": p.get("subgoal"), "created": created[:40], "deleted": deleted[:40],
                                           "changed_targets": changed_targets[:40], "ops": len(p.get("ops") or []),
                                           "uids": {k: sorted(u for u in v.values() if u)[:200] for k, v in uids.items()},
                                           "code_lines": len((src or "").splitlines()) if src else 0,
                                           "audit": _audit_summary(audit_res)})
            txn["step"] = step["step"]
            out["step"] = step["step"]
            out["step_checkpoint"] = step.get("checkpoint")
            # what this edit changed, per uid and by how much, against the step before (opencode.scene-diff/2)
            out["snapshot_sha256"] = step.get("snapshot_sha256")
            out["scene_diff"] = step.get("diff_from_prev")
            if step.get("state_error"):
                out["scene_diff_error"] = step["state_error"]
            if step.get("checkpoint_error"):
                out["step_error"] = step["checkpoint_error"]
            if initial:
                out["initial_step"] = initial["step"]
        except Exception as e:
            traceback.print_exc()
            out["step_error"] = str(e)[:200]
    elif state in ("REVERTED", "NEEDS_HUMAN"):
        out["step"] = _record_attempt(p, txn, state, level, {"error": "VERIFY_REFUTED"})
    observe = p.get("observe", "auto")
    visual = [x for x in predicates if x.get("kind") == "visual"]
    if observe is not False and state != "REVERTED" and (changed or visual or isinstance(observe, dict)):
        spec = dict(observe) if isinstance(observe, dict) else {}
        views = spec.get("views")
        if not views and visual:
            views = visual[0].get("views")
        focus = _observe_focus(targets, created)
        if not views:
            views, focus = _auto_observe(targets, created)
        try:
            out["observe"] = see.see({"views": views, "targets": spec.get("targets") or focus or None,
                                      "max_size": spec.get("max_size"), "shading": spec.get("shading") or see.default_shading(),
                                      "isolate": spec.get("isolate", "auto")})
        except rt.OBBError as e:
            out["observe_error"] = e.as_dict()
    return out


# ----------------------------------------------------------------------------------------------- txn ops

def txn_op(p):
    op = p.get("op") or "status"
    if op == "list":
        return {"txns": [{k: t.get(k) for k in ("txn_id", "state", "intent", "level", "revision_before", "revision_after", "changed", "kind", "step")}
                         for t in (rt.TXN.items[i] for i in rt.TXN.order if i in rt.TXN.items)][-12:], "header": rt.capsule_header()}
    if op == "checkpoint":
        # a manual checkpoint is a history step too (restorable, listed with the edits)
        row = hist.record_step(kind="checkpoint", intent=p.get("reason") or "manual checkpoint", session=p.get("session"),
                               txn=p.get("operation_id") or f"manual-{int(time.time())}", rev_before=rt.REV.scene, trace=p.get("trace"))
        if not row.get("checkpoint"):
            raise rt.OBBError("SNAPSHOT_FAILED", f"could not save a checkpoint copy: {row.get('checkpoint_error')}",
                              {"step": row["step"]}, rt.NEXT_ACTION["SNAPSHOT_FAILED"])
        return {"snapshot": row["checkpoint"], "step": row["step"], "header": rt.capsule_header()}
    t = rt.TXN.get(p.get("txn")) if p.get("txn") else (rt.TXN.pending(p.get("session")) or [rt.TXN.latest_agent()])[-1]
    if not t:
        raise rt.OBBError("TXN_NOT_FOUND", f"no transaction {p.get('txn')}", next_action=rt.NEXT_ACTION["TXN_NOT_FOUND"])
    view = {k: t.get(k) for k in ("txn_id", "state", "intent", "subgoal", "level", "revision_before", "revision_after",
                                   "changed", "created", "deleted", "changed_targets", "verification", "snapshot", "transitions",
                                   "revertible", "error", "kind", "step", "notes", "kept", "restored_step", "audit",
                                   "audit_resolved_by", "audit_now")}
    if op == "status":
        return {"txn": view, "header": rt.capsule_header()}
    if op == "revert":
        if t["state"] in ("REVERTED", "REJECTED"):
            return {"txn": view, "already": t["state"], "header": rt.capsule_header()}
        if t.get("kind") == "restore":
            raise rt.OBBError("VALIDATION_FAILED", f"{t['txn_id']} restored step {t.get('restored_step')}: a restore is undone through history",
                              {"restored_step": t.get("restored_step")},
                              "Use blender_history {op:\"restore\", step:<the step saved before it>} (blender_history list shows it).")
        if t.get("invalidated"):
            raise rt.OBBError("STALE_CONTEXT", f"cannot revert {t['txn_id']}: {t['invalidated']}", {"txn": t["txn_id"], "state": t["state"]},
                              "Nothing was undone. Use blender_history (list / restore) to go back to an earlier step.")
        latest = rt.TXN.latest_agent()
        if latest is not None and latest["txn_id"] != t["txn_id"]:
            raise rt.OBBError("VALIDATION_FAILED", f"revert the newer edit {latest['txn_id']} first (edits revert newest-first, like undo)",
                              {"newer": latest["txn_id"]})
        gate_write(p)
        res = revert_checkpoint(t, t.get("pre_rows") or {})
        if res.get("refused"):
            # nothing was undone: the transaction keeps its state (never NEEDS_HUMAN for a refusal)
            raise rt.OBBError("STALE_CONTEXT", f"cannot revert {t['txn_id']}: {res['why']}",
                              {"txn": t["txn_id"], "state": t["state"], "changed_since": res.get("changed_since")},
                              "Nothing was undone; the edit stays. Undoing it now would also undo the changes listed: "
                              "fix forward with a new edit, or ask the user.")
        if res["ok"]:
            rt.TXN.transition(t, "REVERTED", revert=res, reason=p.get("reason"))
        else:
            rt.TXN.transition(t, "NEEDS_HUMAN", revert=res, reason=p.get("reason"))
        hist.update_state(t)
        view["state"] = t["state"]
        return {"txn": view, "revert": res, "header": rt.capsule_header()}
    if op == "accept":
        if t["state"] != "VERIFYING":
            return {"txn": view, "already": t["state"], "header": rt.capsule_header()}
        ver = t.get("verification") or {"results": []}
        refuted = [r for r in ver["results"] if r["verdict"] == vf.REFUTED]
        unresolved = [r for r in ver["results"] if r["verdict"] == vf.UNRESOLVED]
        visual = p.get("visual_verdicts") or []
        accepted_despite = None
        if refuted:
            # Only the caller's own checks refuted and the caller, having looked, says the result is right: accept
            # with the reason on record. An op's own refuted check never passes this way.
            if all(r.get("source") == "yours" for r in refuted) and str(p.get("reason") or "").strip():
                accepted_despite = {"refuted": refuted, "audit": [], "reason": str(p["reason"])[:500]}
            else:
                raise rt.OBBError("VALIDATION_FAILED", "cannot accept: some checks are REFUTED", {"refuted": refuted},
                                  "If only your own checks refuted and the result is right, accept with a reason; "
                                  "otherwise re-verify with corrected predicates (blender_verify {txn, predicates}) or revert.")
        unresolved = [r for r in unresolved if r.get("verdict") == vf.UNRESOLVED]
        non_visual = [r for r in unresolved if r.get("kind") != "visual"]
        if non_visual:
            raise rt.OBBError("VALIDATION_FAILED", "cannot accept: some machine checks are UNRESOLVED; re-run them with blender_verify",
                              {"unresolved": non_visual})
        good_visual = [v for v in visual if v.get("verdict") == vf.SUPPORTED and v.get("scene_revision") == t.get("revision_after")]
        if not ver["results"] and not good_visual:
            raise rt.OBBError("VALIDATION_FAILED", "cannot accept an edit with no verification; give predicates (blender_verify) "
                                                   "or a visual verdict on a frame of this revision")
        bad = [v for v in visual if v.get("verdict") != vf.SUPPORTED or v.get("scene_revision") != t.get("revision_after")]
        if unresolved and (not visual or bad):
            raise rt.OBBError("VALIDATION_FAILED", "visual checks need a SUPPORTED verdict on a frame of revision "
                                                   f"{t.get('revision_after')}", {"given": visual})
        audit_now = None
        if (t.get("kept") or {}).get("audit") and t["kept"].get("findings"):
            # the scene may have been fixed since: measure the objects the open findings name, now
            open_ = t["kept"]["findings"]
            audit_now = _geometry(sorted({o for f in open_ for o in (f.get("objects") or [])[:1 if f["kind"] in SINGLE_KINDS else 2]}))
            done = {f["key"] for f in _fixed(audit_now, open_)}
            left = [f for f in open_ if f["key"] not in done]
            if left and not str(p.get("reason") or "").strip():
                raise rt.OBBError("VALIDATION_FAILED", "cannot accept: the audit still finds " + "; ".join(f["say"] for f in left[:3]),
                                  {"audit": left[:8]}, "Fix it with a new edit (this pending edit does not block that), "
                                                       "or accept with a reason that says why it is intended.")
            if left:
                # the same shape either way: refuted checks, audit findings, or both (a missing list crashed the host)
                accepted_despite = {"refuted": [], **(accepted_despite or {}), "audit": left[:8], "reason": str(p["reason"])[:500]}
            t["kept"]["findings"] = left
            t["audit_now"] = _audit_summary(audit_now)
        rt.TXN.transition(t, "ACCEPTED", accepted_with=visual or None, accepted_despite=accepted_despite)
        hist.update_state(t)
        view["state"] = "ACCEPTED"
        view["audit_now"] = t.get("audit_now")
        return {"txn": view, "accepted_despite": accepted_despite, "audit_now": t.get("audit_now"), "header": rt.capsule_header()}
    if op == "reject_visual":
        rt.TXN.transition(t, "VERIFYING", visual_refuted=p.get("visual_verdicts"))
        return {"txn": view, "header": rt.capsule_header()}
    raise rt.OBBError("VALIDATION_FAILED", f"unknown txn op '{op}'", {"valid": ["status", "list", "accept", "revert", "checkpoint"]})


def verify_op(p):
    """Re-check predicates now; with `txn`, results are recorded on that pending edit."""
    rt.ensure_identity()
    t = rt.TXN.get(p.get("txn")) if p.get("txn") else None
    res = vf.run(p.get("predicates") or [])
    if t is not None and t["state"] == "VERIFYING":
        if rt.REV.scene != t.get("revision_after"):
            res["note"] = f"the scene changed after edit {t['txn_id']} (rev {t.get('revision_after')} → {rt.REV.scene}); results describe now"
        prev = t.get("verification") or {"results": []}
        merged = [r for r in prev["results"] if r.get("kind") == "visual"] + res["results"]
        verdicts = {r["verdict"] for r in merged}
        t["verification"] = {"verdict": vf.REFUTED if vf.REFUTED in verdicts else vf.UNRESOLVED if vf.UNRESOLVED in verdicts else vf.SUPPORTED,
                             "results": merged}
        if t["verification"]["verdict"] == vf.SUPPORTED and t.get("kept"):
            t["kept"].pop("refuted", None)   # the caller's corrected checks hold now
        if t["verification"]["verdict"] == vf.SUPPORTED and rt.REV.scene == t.get("revision_after"):
            if (t.get("kept") or {}).get("audit") and t["kept"].get("findings"):
                res["note"] = ("your checks hold, but the edit stays pending for its audit findings "
                               f"({'; '.join(f['say'] for f in t['kept'].get('findings', [])[:2])}): fix them with a new edit, "
                               "or blender_txn {op:\"accept\", txn, reason}")
            else:
                rt.TXN.transition(t, "ACCEPTED")
                hist.update_state(t)
        res["txn"] = {"txn_id": t["txn_id"], "state": t["state"], "verdict": t["verification"]["verdict"], "kept": t.get("kept")}
    res["header"] = rt.capsule_header()
    return res
