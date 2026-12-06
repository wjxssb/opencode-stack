"""Quality gates: is the scene what it should be, stage by stage, as numbers (2026-11-12, the user: "为每个阶段建立独立
Quality Gate … 尽可能采用可计算的指标 … 真正值得重点验收的是：opencode 能否 … 自己发现 Blender 场景里的错误，准确定位并修正，
同时不破坏已经完成的部分").

  run(spec, gates=None)   every gate asked for (default: all five), each
      {gate, stage, scene_snapshot, pass, checks[{key, pass, measure{metric, value, threshold, comparator},
       objects[uid], evidence[…], say, repair?}], coverage{complete, checked}}
    object     the objects the spec names: there, of the type, under the parent, at the place, of the size, facing
               what they should; and the counts
    geometry   the measured audit (penetration, below the ground, z-fighting, missing image data), inverted normals,
               non-manifold and loose geometry, constraints that are invalid, cyclic or fight each other, and the
               constraints the spec expects
    camera     the scene camera is there; each subject's share in the picture and share not hidden by others, over the
               frames; who is in front of whom; the lens; a camera path without a jump
    animation  no jump in any object's motion, what must move moves, what must stand still does, no pair that must
               not run into each other does, the camera does not shake, expected keyframes are there
    output     resolution, frame rate and range, engine, file format and depth, passes, every external file present;
               with a package directory, the Geometry Package's own validation
  signals(result)         the same as acceptance signals, one per gate: key blender_gate:<scene>#<stage>.<gate>,
                          state scene:<snapshot12>, the failing checks as findings

A failing check names the objects by uid, carries the measurement that failed as evidence and, where one typed op
would put it right, that op as `repair` (a suggestion a repair plan may take; nothing here changes the scene).
pass is None when a check could not be measured: not a pass.

The spec (opencode.gate-spec/1) says what should be: objects[{uid | name, type?, semantic_type?, parent?, position?,
size_m?, facing?{toward | direction}, on_ground?}], relations[{object, to, kind: on | above | below | left_of | right_of |
in_front_of | behind | near | apart, gap?, tol?}], count{total?, by_type?}, geometry{closed?[…], accepted?[keys]},
constraints[{object, type, target?}], camera{subjects[…], min_in_frame?, min_visible?, occlusion?[{front, behind}],
lens_mm?[min, max]}, animation{frames[start, end], moving?[{object, min_travel_m}], static?[…], no_penetration?[[a, b]],
keyframes?[{object, path, frame, value}]}, output{resolution?, fps?, frames?, engine?, file_format?, color_depth?,
color_mode?, passes?{…}, package?}, thresholds{…}. A gate with nothing in the spec to hold the scene against checks
what needs no spec (the audit, anomalies, conflicts, missing files, jumps) and says what it did not check.

Reads only. Frames are stepped through to measure motion and put back; inside the add-on the caller keeps the
scene's handlers quiet meanwhile (runtime.quiet). Standalone (no relative imports, no bridge state): the add-on
imports it; ops/verify_scene.py and a headless job load it by path and recompute every gate from the file alone.
"""
import math
import os
import time

import bpy
from mathutils import Vector

GATES = ("object", "geometry", "camera", "animation", "output")
SPEC_SCHEMA = "opencode.gate-spec/1"
RESULT_SCHEMA = "opencode.quality-gates/1"
DEFAULTS = {
    "position_m": 0.02,             # an object is where the spec says within this
    "size_rel": 0.05,               # its size within this share
    "facing_deg": 5.0,
    "rotation_deg": 2.0,
    "ground_m": 0.01,
    "min_in_frame": 1.0,            # share of a subject's points inside the picture
    "min_visible": 0.5,             # share of them no other object hides
    "wrong_order": 0.02,            # share of rays that find the "behind" object in front of the "front" one
    "aim_deg": 3.0,
    "jump_ratio": 6.0,              # a step this many times the median step of the same motion is a jump …
    "jump_floor_m": 0.05,           # … if it is also larger than this
    "jump_floor_deg": 5.0,
    "drift_m": 0.001,
    "drift_deg": 0.05,
    "shake_deg": 0.3,               # a turn back and forth larger than this per frame …
    "shake_reversals": 2,           # … more often than this is a shaking camera
    "penetration_m": 0.02,
    "audit_budget_s": 30.0,
    "frame_limit": 240,             # frames evaluated for motion (thinned evenly beyond that)
    "camera_frames": 12,            # frames at which framing and visibility are measured
    "penetration_frames": 8,
}
ROTATION_DRIVERS = {"TRACK_TO", "DAMPED_TRACK", "LOCKED_TRACK", "COPY_ROTATION", "COPY_TRANSFORMS"}
LOCATION_DRIVERS = {"COPY_LOCATION", "FOLLOW_PATH", "COPY_TRANSFORMS"}
NEEDS_TARGET = ROTATION_DRIVERS | LOCATION_DRIVERS | {"CHILD_OF", "LIMIT_DISTANCE", "STRETCH_TO", "CLAMP_TO", "SHRINKWRAP", "FLOOR", "PIVOT"}


def _beside(name):
    """A module next to this file, loaded by path as this one may be (one instance per process)."""
    import importlib.util
    import sys
    key = "opencode_blender_" + name
    if key not in sys.modules:
        s = importlib.util.spec_from_file_location(key, os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py"))
        sys.modules[key] = importlib.util.module_from_spec(s)
        s.loader.exec_module(sys.modules[key])
    return sys.modules[key]


ms = _beside("measure")
ss = _beside("scene_state")
si = ss.si


def r4(v):
    return None if v is None else round(float(v), 4) + 0.0


def vec(v, digits=4):
    return [round(float(x), digits) + 0.0 for x in v]


# ---- the scene a gate looks at -----------------------------------------------------------------------------------------------
class Look:
    """The loaded scene with its identities, the spec and the thresholds; finds an object by uid or name."""

    def __init__(self, spec):
        self.spec = spec or {}
        self.scene = bpy.context.scene
        self.th = {**DEFAULTS, **(self.spec.get("thresholds") or {})}
        self.ident = ss.identities(self.scene)
        self.uid = {name: v[0] for name, v in self.ident.items()}
        self.by_uid = {v[0]: self.scene.objects[name] for name, v in self.ident.items()}
        anim = self.spec.get("animation") or {}
        self.frames = [int(v) for v in (anim.get("frames") or (self.scene.frame_start, self.scene.frame_end))]
        self.frame = int(self.spec.get("frame", self.frames[0] if anim.get("frames") else self.scene.frame_current))
        self._tracks = None

    def find(self, ref):
        """An object by {uid} / {name} / a uid string (or a unique prefix of 8+) / a name; None when absent."""
        if ref is None:
            return None
        if isinstance(ref, dict):
            return self.find(ref.get("uid")) or self.find(ref.get("name"))
        s = str(ref)
        if s in self.by_uid:
            return self.by_uid[s]
        o = self.scene.objects.get(s)
        if o is None and len(s) >= 8 and all(c in "0123456789abcdef" for c in s):
            hits = [x for u, x in self.by_uid.items() if u.startswith(s)]
            o = hits[0] if len(hits) == 1 else None
        return o

    def u(self, o):
        return self.uid.get(o.name) if o is not None else None

    def label(self, ref):
        return str(ref.get("name") or ref.get("uid")) if isinstance(ref, dict) else str(ref)

    def dg(self):
        bpy.context.view_layer.update()
        return bpy.context.evaluated_depsgraph_get()

    def at(self, frame):
        if self.scene.frame_current != frame:
            self.scene.frame_set(frame)
        bpy.context.view_layer.update()

    def tracks(self):
        """Every object's world matrix over the frames (thinned to the limit), read once for all the motion checks."""
        if self._tracks is None:
            frames = ms.frames_between(self.frames[0], self.frames[1], int(self.th["frame_limit"]))
            objects = list(self.scene.objects)
            self._tracks = (frames, ms.track(self.scene, objects, frames))
        return self._tracks


def check(key, ok, metric, value, threshold, comparator, objects=(), evidence=None, say=None, repair=None):
    out = {"key": key, "pass": None if ok is None else bool(ok),
           "measure": {"metric": metric, "value": value, "threshold": threshold, "comparator": comparator},
           "objects": [u for u in objects if u], "evidence": evidence or [], "say": say}
    if repair:
        out["repair"] = repair
    return out


def gate_result(look, gate, checks, checked, snapshot, started, notes=None):
    verdicts = [c["pass"] for c in checks]
    return {"gate": gate, "stage": str(look.spec.get("stage") or "unspecified"), "scene_snapshot": snapshot,
            "pass": False if False in verdicts else None if None in verdicts else True,
            "checks": checks, "coverage": {"complete": None not in verdicts, "checked": checked},
            "failed": sorted({c["key"] for c in checks if c["pass"] is False}),
            **({"notes": notes} if notes else {}), "ms": round((time.perf_counter() - started) * 1000, 1)}


def keyed(o, paths=("location",)):
    return any(fc.data_path in paths for fc in ss.fcurves_of(o))


def body_points(o, dg, without=None, own=False):
    """Points of an object for a relation: its own body alone (own, when it has one), or it and its parts without
    those that belong to `without`."""
    if own and o.type in ms.MESHLIKE:
        pts = ms.object_points(o, dg)
        if pts:
            return pts
    skip = {x.name for x in ms.family(without)} if without is not None else set()
    pts = []
    for x in ms.family(o):
        if (x is o or x.name not in skip) and x.type != "CAMERA":
            pts += ms.object_points(x, dg)
    return pts or [tuple(o.matrix_world.translation)]


# ---- object gate ---------------------------------------------------------------------------------------------------------------
def gate_object(look, snapshot):
    t0 = time.perf_counter()
    spec, th, scene = look.spec, look.th, look.scene
    checks, notes = [], []
    look.at(look.frame)
    dg = look.dg()
    count = spec.get("count") or {}
    if count.get("total") is not None:
        n = len(scene.objects)
        checks.append(check("object.count", n == int(count["total"]), "objects", n, int(count["total"]), "==",
                            say=None if n == int(count["total"]) else f"the scene has {n} objects, the spec says {count['total']}"))
    for kind, want in sorted((count.get("by_type") or {}).items()):
        have = [o for o in scene.objects if o.type == kind.upper()]
        checks.append(check("object.count", len(have) == int(want), f"objects of type {kind.upper()}", len(have), int(want), "==",
                            objects=[] if len(have) == int(want) else [look.u(o) for o in have][:16],
                            say=None if len(have) == int(want) else f"{len(have)} {kind.upper()} object(s), the spec says {want}"))
    for kind, want in sorted((count.get("by_semantic") or {}).items()):
        have = [o for o in scene.objects if ss.semantic_type(o) == kind]
        checks.append(check("object.count", len(have) == int(want), f"objects that are a {kind}", len(have), int(want), "==",
                            objects=[] if len(have) == int(want) else [look.u(o) for o in have][:16],
                            say=None if len(have) == int(want) else f"{len(have)} {kind} object(s), the spec says {want}"))
    wanted = spec.get("objects") or []
    good = {k: [] for k in ("exists", "type", "hierarchy", "position", "size", "facing", "rotation", "on_ground")}
    for w in wanted:
        o = look.find(w)
        name = look.label(w)
        if o is None:
            checks.append(check("object.exists", False, "found", 0, 1, "==", objects=[w.get("uid")] if isinstance(w, dict) else [],
                                evidence=[{"wanted": w.get("name") if isinstance(w, dict) else w, "uid": w.get("uid") if isinstance(w, dict) else None}],
                                say=f"{name} is not in the scene"))
            continue
        uid = look.u(o)
        good["exists"].append(uid)
        if w.get("type") or w.get("semantic_type"):
            bad = (w.get("type") and o.type != str(w["type"]).upper()) or (w.get("semantic_type") and ss.semantic_type(o) != w["semantic_type"])
            if bad:
                only_semantic = not (w.get("type") and o.type != str(w["type"]).upper())
                checks.append(check("object.type", False, "type", f"{o.type}/{ss.semantic_type(o)}", f"{w.get('type') or '*'}/{w.get('semantic_type') or '*'}", "==",
                                    objects=[uid], say=f"{o.name} is a {o.type} ({ss.semantic_type(o)}), the spec says {w.get('type') or '*'} ({w.get('semantic_type') or '*'})",
                                    repair={"op": "set", "uid": uid, "path": "semantic", "value": w["semantic_type"]} if only_semantic and w.get("semantic_type") else None))
            else:
                good["type"].append(uid)
        if "parent" in w:
            want_parent = look.find(w["parent"]) if w["parent"] is not None else None
            ok = (o.parent is None and w["parent"] is None) or (want_parent is not None and o.parent is want_parent)
            if ok:
                good["hierarchy"].append(uid)
            else:
                checks.append(check("object.hierarchy", False, "parent", look.u(o.parent), look.u(want_parent) if want_parent is not None else None, "==",
                                    objects=[uid], evidence=[{"parent": o.parent.name if o.parent else None, "wanted": look.label(w["parent"]) if w["parent"] is not None else None}],
                                    say=f"{o.name}'s parent is {o.parent.name if o.parent else 'nothing'}, the spec says {look.label(w['parent']) if w['parent'] is not None else 'nothing'}",
                                    repair={"op": "parent", "child_uid": uid, "parent_uid": look.u(want_parent)} if want_parent is not None else None))
        if w.get("position") is not None:
            want = Vector([float(v) for v in w["position"]])
            have = o.matrix_world.translation
            tol = float(w.get("position_tol", th["position_m"]))
            off = (have - want).length
            if off <= tol:
                good["position"].append(uid)
            else:
                local = (o.parent.matrix_world.inverted() @ want) if o.parent is not None else want
                fix = {"op": "keyframe", "uid": uid, "path": "location", "frame": look.frame, "value": vec(local)} if keyed(o) else \
                    {"op": "transform", "uid": uid, "location": vec(local)}
                checks.append(check("object.position", False, "distance_m", r4(off), tol, "<=", objects=[uid],
                                    evidence=[{"frame": look.frame, "at": vec(have), "wanted": vec(want), "offset": vec(have - want)}],
                                    say=f"{o.name} is {off:.3f} m from where the spec puts it ({vec(have, 3)} instead of {vec(want, 3)})", repair=fix))
        pts = ms.points_of([o], dg) if any(w.get(k) is not None for k in ("size_m", "on_ground")) else None
        if w.get("size_m") is not None:
            lo, hi = ms.bounds(pts)
            have = [b - a for a, b in zip(lo, hi)]
            tol = float(w.get("size_tol", th["size_rel"]))
            worst = max(abs(h - float(s)) / max(float(s), 1e-6) for h, s in zip(have, w["size_m"]) if s is not None)
            if worst <= tol:
                good["size"].append(uid)
            else:
                checks.append(check("object.size", False, "relative_error", r4(worst), tol, "<=", objects=[uid],
                                    evidence=[{"size_m": vec(have), "wanted": w["size_m"]}],
                                    say=f"{o.name} measures {vec(have, 3)} m, the spec says {w['size_m']}"))
        if w.get("on_ground") is not None and w.get("on_ground") is not False:
            z = 0.0 if w["on_ground"] is True else float(w["on_ground"])
            bottom = ms.bounds(pts)[0][2]
            if abs(bottom - z) <= th["ground_m"]:
                good["on_ground"].append(uid)
            else:
                checks.append(check("object.on_ground", False, "height_above_ground_m", r4(bottom - z), th["ground_m"], "<=", objects=[uid],
                                    evidence=[{"bottom_z": r4(bottom), "ground_z": z}],
                                    say=f"{o.name}'s lowest point is {bottom - z:+.3f} m from the ground at z = {z:g}",
                                    repair={"op": "transform", "uid": uid, "translate": [0.0, 0.0, r4(z - bottom)]}))
        facing = w.get("facing")
        if facing:
            limit = float(facing.get("max_angle_deg", th["facing_deg"]))
            yaw_only = bool(facing.get("yaw_only", True))
            target = look.find(facing["toward"]) if facing.get("toward") is not None and not isinstance(facing["toward"], (list, tuple)) else None
            if facing.get("direction") is not None:
                angle = ms.facing_error(o, direction=facing["direction"], axis=facing.get("axis"), yaw_only=yaw_only)
                fix = {"op": "face", "uid": uid, "direction": facing["direction"]}
            elif target is not None:
                pts = ms.points_of([target], dg)
                # a target with no surface of its own (a camera: Test A r8 run 1 faced a sideboard toward it) is
                # faced at its origin; this used to stop the whole object gate (min() of nothing)
                angle = ms.facing_error(o, point=ms.center(pts) if pts else tuple(target.matrix_world.translation), axis=facing.get("axis"), yaw_only=yaw_only)
                fix = {"op": "face", "uid": uid, "target_uid": look.u(target)}
            elif isinstance(facing.get("toward"), (list, tuple)):
                angle = ms.facing_error(o, point=facing["toward"], axis=facing.get("axis"), yaw_only=yaw_only)
                fix = {"op": "face", "uid": uid, "toward": facing["toward"]}
            else:
                angle, fix = None, None
            if angle is None and facing.get("direction") is not None:
                # the object's front points straight up or down: its heading about the vertical is not defined; that is
                # far off any horizontal direction, and face{direction} turns it (Test A round 10 run 13: a faucet arm
                # stopped the object gate as "what it should face (None) is not in the scene")
                checks.append(check("object.facing", False, "angle_deg", 90.0, limit, "<=", objects=[uid],
                                    say=f"{o.name}'s front points straight up or down; the spec wants it facing {facing['direction']}",
                                    repair={"op": "face", "uid": uid, "direction": facing["direction"]}))
            elif angle is None:
                checks.append(check("object.facing", None, "angle_deg", None, limit, "<=", objects=[uid],
                                    say=f"{o.name}: what it should face ({facing.get('toward')!r}) is not in the scene, or it stands on it"))
            elif angle <= limit:
                good["facing"].append(uid)
            else:
                if keyed(o, ("rotation_euler", "rotation_quaternion")):
                    fix["frame"] = look.frame
                checks.append(check("object.facing", False, "angle_deg", r4(angle), limit, "<=", objects=[uid, look.u(target)] if target is not None else [uid],
                                    evidence=[{"frame": look.frame, "forward": vec(ms.world_forward(o, facing.get("axis"))), "toward": target.name if target is not None else facing.get("toward") or facing.get("direction")}],
                                    say=f"{o.name}'s front is {angle:.1f}° off {'the way to ' + target.name if target is not None else 'the direction asked for'}", repair=fix))
        if w.get("rotation_quat") is not None:
            angle = si.quat_angle_deg(list(o.matrix_world.to_quaternion()), [float(v) for v in w["rotation_quat"]])
            limit = float(w.get("rotation_tol_deg", th["rotation_deg"]))
            if angle <= limit:
                good["rotation"].append(uid)
            else:
                checks.append(check("object.rotation", False, "angle_deg", r4(angle), limit, "<=", objects=[uid],
                                    evidence=[{"rotation_quat": vec(o.matrix_world.to_quaternion(), 6), "wanted": w["rotation_quat"]}],
                                    say=f"{o.name} is turned {angle:.1f}° from the orientation the spec gives"))
    # relations between two objects, measured on their bounds (metres; left = smaller X, in front = smaller Y, above = larger Z)
    held = []
    for rel in spec.get("relations") or []:
        a, b = look.find(rel.get("object")), look.find(rel.get("to"))
        kind = str(rel.get("kind"))
        tol = float(rel.get("tol", th["position_m"]))
        if a is None or b is None:
            checks.append(check("object.relation", None, "violation_m", None, tol, "<=", objects=[look.u(a), look.u(b)],
                                say=f"relation {kind}: {look.label(rel.get('object'))} or {look.label(rel.get('to'))} is not in the scene"))
            continue
        # `on`: the thing with its parts, on the support's own body (what stands on a bench does not raise the bench);
        # otherwise each with its parts, without the other's (a child is not part of what it is compared with)
        (alo, ahi), (blo, bhi) = ms.bounds(body_points(a, dg, without=b)), ms.bounds(body_points(b, dg, without=a, own=kind == "on"))
        ac, bc = [(x + y) / 2 for x, y in zip(alo, ahi)], [(x + y) / 2 for x, y in zip(blo, bhi)]
        gap = float(rel.get("gap", 0.0))
        apart = max(max(blo[k] - ahi[k], alo[k] - bhi[k], 0.0) for k in range(3))      # the largest gap between the bounds along an axis
        fix = None
        if kind == "on":
            off = (alo[2] - bhi[2]) - gap
            inside = all(blo[k] - tol <= ac[k] <= bhi[k] + tol for k in (0, 1))
            violation = abs(off) if inside else max(abs(off), max(max(blo[k] - ac[k], ac[k] - bhi[k]) for k in (0, 1)))
            if inside and abs(off) > tol:
                fix = {"op": "transform", "uid": look.u(a), "translate": [0.0, 0.0, r4(-off)]}
        elif kind in ("above", "below"):
            violation = max(0.0, (bhi[2] - alo[2]) if kind == "above" else (ahi[2] - blo[2]))
        elif kind in ("left_of", "right_of", "in_front_of", "behind"):
            k = 0 if kind in ("left_of", "right_of") else 1
            violation = max(0.0, (ac[k] - bc[k]) if kind in ("left_of", "in_front_of") else (bc[k] - ac[k]))
        elif kind == "near":
            violation = max(0.0, apart - float(rel.get("gap", 0.5)))
        elif kind == "apart":
            violation = max(0.0, float(rel.get("gap", 0.5)) - apart)
        else:
            checks.append(check("object.relation", None, "violation_m", None, tol, "<=", objects=[look.u(a), look.u(b)], say=f"unknown relation {kind!r}"))
            continue
        if violation <= tol:
            held.append(look.u(a))
        else:
            checks.append(check("object.relation", False, "violation_m", r4(violation), tol, "<=", objects=[look.u(a), look.u(b)],
                                evidence=[{"relation": kind, "to": b.name, "gap": rel.get("gap"), "frame": look.frame,
                                           "bounds": {"object": [vec(alo), vec(ahi)], "to": [vec(blo), vec(bhi)]}}],
                                say=f"{a.name} should be {kind.replace('_', ' ')} {b.name}: off by {violation:.3f} m", repair=fix))
    if held:
        checks.append(check("object.relation", True, "violation_m", 0.0, th["position_m"], "<=", objects=held))
    limits = {"exists": ("found", 1, 1, "=="), "type": ("type", "as specified", "as specified", "=="), "hierarchy": ("parent", "as specified", "as specified", "=="),
              "position": ("distance_m", 0.0, th["position_m"], "<="), "size": ("relative_error", 0.0, th["size_rel"], "<="),
              "facing": ("angle_deg", 0.0, th["facing_deg"], "<="), "rotation": ("angle_deg", 0.0, th["rotation_deg"], "<="),
              "on_ground": ("height_above_ground_m", 0.0, th["ground_m"], "<=")}
    for k, uids in good.items():
        if uids:
            m = limits[k]
            checks.append(check(f"object.{k}", True, m[0], m[1], m[2], m[3], objects=uids))
    if not wanted and not count:
        notes.append("the spec names no objects and no counts: nothing to hold the objects against")
    return gate_result(look, "object", checks, len(wanted), snapshot, t0, notes)


# ---- geometry gate -------------------------------------------------------------------------------------------------------------
def mesh_anomalies(o):
    """{non_manifold, loose_verts, loose_edges, degenerate_faces, boundary_edges, closed, inverted} of a mesh object as modelled."""
    import bmesh
    bm = bmesh.new()
    try:
        bm.from_mesh(o.data)
        edges, faces = list(bm.edges), list(bm.faces)
        out = {"non_manifold": sum(1 for e in edges if not e.is_manifold and not e.is_boundary and e.link_faces),
               "loose_verts": sum(1 for v in bm.verts if not v.link_edges), "loose_edges": sum(1 for e in edges if not e.link_faces),
               "degenerate_faces": sum(1 for f in faces if f.calc_area() < 1e-12), "boundary_edges": sum(1 for e in edges if e.is_boundary),
               "faces": len(faces)}
        out["closed"] = bool(faces) and all(e.is_manifold for e in edges)
        out["inverted"] = bool(out["closed"] and bm.calc_volume(signed=True) < 0)
        return out
    finally:
        bm.free()


def constraint_problems(look, o):
    """[(kind, constraint name, say, evidence, repair)] for one object's constraints."""
    out = []
    uid = look.u(o)
    own = {x.name for x in ms.family(o)}
    live = [c for c in o.constraints if not c.mute and c.influence > 0]
    for c in live:
        targets = ss.constraint_targets(c)
        if c.type in NEEDS_TARGET and not targets:
            out.append(("invalid", c.name, f"{o.name}'s {c.type} constraint '{c.name}' has no target", {"constraint": c.name, "type": c.type},
                        {"op": "constraint", "action": "remove", "uid": uid, "name": c.name}))
        elif not getattr(c, "is_valid", True):
            out.append(("invalid", c.name, f"{o.name}'s {c.type} constraint '{c.name}' is not valid (Blender disables it)", {"constraint": c.name, "type": c.type},
                        {"op": "constraint", "action": "remove", "uid": uid, "name": c.name}))
        for t, _ in targets:
            if t.name in own:
                out.append(("cycle", c.name, f"{o.name}'s {c.type} constraint '{c.name}' targets {t.name}, which is {o.name} itself or a child of it",
                            {"constraint": c.name, "type": c.type, "target": t.name}, {"op": "constraint", "action": "remove", "uid": uid, "name": c.name}))
    expected = [e for e in (look.spec.get("constraints") or []) if look.find(e.get("object")) is o]
    for group, kinds in (("rotation", ROTATION_DRIVERS), ("location", LOCATION_DRIVERS)):
        drivers = [c for c in live if c.type in kinds or (group == "rotation" and c.type == "FOLLOW_PATH" and c.use_curve_follow)]
        targets = {t.name for c in drivers for t, _ in ss.constraint_targets(c)}
        if len(drivers) > 1 and len(targets) > 1:
            # the one the spec does not expect is the one to remove; without a spec, the later one
            wanted = [c for c in drivers if any(str(e.get("type", "")).upper() == c.type and
                                                (e.get("target") is None or look.find(e["target"]) in [t for t, _ in ss.constraint_targets(c)]) for e in expected)]
            extra = [c for c in drivers if c not in wanted] if wanted else drivers[1:]
            out.append(("conflict", extra[0].name if extra else drivers[-1].name,
                        f"{o.name}'s {group} is driven by {len(drivers)} constraints with different targets: " +
                        ", ".join(f"{c.name} [{c.type}] → {', '.join(t.name for t, _ in ss.constraint_targets(c)) or '—'}" for c in drivers),
                        {"group": group, "constraints": [{"name": c.name, "type": c.type, "targets": [look.u(t) for t, _ in ss.constraint_targets(c)]} for c in drivers]},
                        {"op": "constraint", "action": "remove", "uid": uid, "name": extra[0].name} if extra else None))
    return out


def gate_geometry(look, snapshot):
    t0 = time.perf_counter()
    spec, th, scene = look.spec, look.th, look.scene
    g = spec.get("geometry") or {}
    checks, notes = [], []
    look.at(look.frame)
    dg = look.dg()
    # the measured audit of the whole scene
    if g.get("audit", True):
        try:
            res = _beside("audit").geometry_audit(targets=None, budget_s=float(th["audit_budget_s"]), dg=dg, scene=scene)
        except Exception as e:
            res = None
            checks.append(check("geometry.audit", None, "errors", None, 0, "<=", say=f"the audit failed: {type(e).__name__}: {e}"[:300]))
        if res is not None:
            accepted = set(g.get("accepted") or [])
            errors = [f for f in res["findings"] if f["severity"] == "error" and f["key"] not in accepted]
            for f in errors[:24]:
                objs = [look.uid.get(n) for n in f.get("objects") or []]
                value = f.get("depth") if f.get("depth") is not None else f.get("area_cm2")
                checks.append(check(f"geometry.{f['kind']}", False, "depth_m" if f.get("depth") is not None else "area_cm2" if f.get("area_cm2") is not None else "findings",
                                    r4(value) if value is not None else 1, th["penetration_m"] if f["kind"] == "penetration" else 0, "<", objects=objs,
                                    evidence=[{"finding": f["key"], "where": f.get("where"), "frame": look.frame}], say=f["say"]))
            if not errors:
                checks.append(check("geometry.audit", None if res.get("truncated") else True, "errors", 0, 0, "<=",
                                    objects=[look.uid.get(n) for n in res.get("complete") or []],
                                    evidence=[{"warnings": res.get("warnings"), "objects": res.get("objects"), "truncated": bool(res.get("truncated"))}],
                                    say="the audit ran out of its time budget: not every object was measured" if res.get("truncated") else None))
    # anomalies of the meshes as modelled
    closed = {look.u(look.find(r)) for r in g.get("closed") or [] if look.find(r) is not None}
    meshes = [o for o in scene.objects if o.type == "MESH" and o.data is not None]
    clean, sound = [], []
    for o in meshes:
        uid = look.u(o)
        a = mesh_anomalies(o)
        bad = a["non_manifold"] + a["loose_verts"] + a["loose_edges"] + a["degenerate_faces"] + (a["boundary_edges"] if uid in closed else 0)
        if bad:
            what = ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in a.items() if k in ("non_manifold", "loose_verts", "loose_edges", "degenerate_faces") and v)
            if uid in closed and a["boundary_edges"]:
                what = (what + ", " if what else "") + f"{a['boundary_edges']} open edges (it should be closed)"
            # the minimal repair of each kind of anomaly, in the order that leaves the least to the next one; an edge that
            # three faces share has no minimal repair, and none is suggested
            fix = [{"op": "mesh_repair", "uid": uid, "action": act} for act, n in
                   (("delete_loose", a["loose_verts"] + a["loose_edges"]), ("merge_doubles", a["degenerate_faces"]),
                    ("fill_holes", a["boundary_edges"] if uid in closed else 0)) if n] if not a["non_manifold"] else None
            checks.append(check("geometry.non_manifold", False, "anomalies", bad, 0, "<=", objects=[uid], evidence=[a], say=f"{o.name}: {what}",
                                repair=(fix[0] if len(fix) == 1 else fix) if fix else None))
        else:
            clean.append(uid)
        if a["inverted"]:
            checks.append(check("geometry.normals", False, "signed_volume", "negative", "positive", "==", objects=[uid], evidence=[a],
                                say=f"{o.name} is a closed mesh whose faces point inwards (its signed volume is negative)",
                                repair={"op": "mesh_repair", "uid": uid, "action": "normals_outward"}))
        elif a["closed"]:
            sound.append(uid)
    if clean:
        checks.append(check("geometry.non_manifold", True, "anomalies", 0, 0, "<=", objects=clean))
    if sound:
        checks.append(check("geometry.normals", True, "signed_volume", "positive", "positive", "==", objects=sound))
    # constraints
    constrained, fine = 0, []
    for o in scene.objects:
        if not len(o.constraints):
            continue
        constrained += 1
        problems = constraint_problems(look, o)
        for kind, cname, say, evidence, fix in problems:
            checks.append(check("geometry.constraint_conflict", False, f"constraint_{kind}", 1, 0, "<=", objects=[look.u(o)], evidence=[evidence], say=say, repair=fix))
        if not problems:
            fine.append(look.u(o))
    if fine:
        checks.append(check("geometry.constraint_conflict", True, "constraint_problems", 0, 0, "<=", objects=fine))
    missing = []
    for e in spec.get("constraints") or []:
        o = look.find(e.get("object"))
        target = look.find(e["target"]) if e.get("target") is not None else None
        have = [c for c in (o.constraints if o is not None else []) if c.type == str(e.get("type", "")).upper() and not c.mute and
                (e.get("target") is None or target in [t for t, _ in ss.constraint_targets(c)])]
        if not have:
            missing.append(e)
            checks.append(check("geometry.constraint_expected", False, "found", 0, 1, "==", objects=[look.u(o), look.u(target)],
                                evidence=[{"wanted": {"type": e.get("type"), "target": look.label(e["target"]) if e.get("target") is not None else None},
                                           "have": [{"name": c.name, "type": c.type, "target": getattr(getattr(c, "target", None), "name", None), "enabled": not c.mute}
                                                    for c in (o.constraints if o is not None else [])]}],
                                say=f"{look.label(e.get('object'))} should have a {e.get('type')} constraint" + (f" on {look.label(e['target'])}" if e.get("target") is not None else "") + ": it has none like that",
                                repair={"op": "constraint", "action": "add", "uid": look.u(o), "type": str(e.get("type", "")).upper(),
                                        **({"target_uid": look.u(target)} if target is not None else {})} if o is not None else None))
    if (spec.get("constraints") or []) and not missing:
        checks.append(check("geometry.constraint_expected", True, "found", len(spec["constraints"]), len(spec["constraints"]), "==",
                            objects=[look.u(look.find(e.get("object"))) for e in spec["constraints"]]))
    return gate_result(look, "geometry", checks, len(meshes) + constrained, snapshot, t0, notes)


# ---- camera gate ---------------------------------------------------------------------------------------------------------------
def hits_family(objects, dg, origin, direction, reach):
    """The nearest distance at which a ray meets any of `objects` (each with its family), within `reach`; None for a miss."""
    best = None
    for o in objects:
        for x in ms.family(o):
            if x.type not in ms.MESHLIKE:
                continue
            e = x.evaluated_get(dg)
            inv = e.matrix_world.inverted()
            lo = inv @ origin
            ld = (inv.to_3x3() @ direction)
            scale = ld.length
            if scale < 1e-12:
                continue
            ok, loc, _n, _i = e.ray_cast(lo, ld / scale, distance=reach * scale + 1e-6)
            if ok:
                d = ((e.matrix_world @ loc) - origin).length
                if d <= reach and (best is None or d < best):
                    best = d
    return best


def reframe(look, cam, subjects, boxes, c):
    """The op that would bring the subjects back into the picture. A camera that something else places or aims (a
    path, a constraint, keyframes) cannot be moved to frame them: there the lens is widened by what the measured boxes
    need (held inside the spec's lens range). A free camera is moved: frame_objects. (2026-11-12: frame_objects was
    suggested for a camera that a TRACK_TO aims; the op's own aim check refuted it and the edit was reverted.)"""
    placed = any(con.type in (LOCATION_DRIVERS | ROTATION_DRIVERS) and not con.mute for con in cam.constraints) or keyed(cam, ("location", "rotation_euler", "rotation_quaternion"))
    uids = [look.u(x) for x in subjects]
    if not placed or cam.data.type == "ORTHO":
        return {"op": "camera", "uid": look.u(cam), "frame_objects": uids}
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    reach = max(max(abs(b[0] - 0.5), abs(b[2] - 0.5), abs(b[1] - 0.5), abs(b[3] - 0.5)) for b in boxes)
    if reach <= 0:
        return None
    lens = cam.data.lens * (0.5 * 0.92) / reach         # a picture's extent goes with the lens: 8 % of the half-frame to spare
    if c.get("lens_mm") is not None:
        lens = min(max(lens, float(c["lens_mm"][0])), float(c["lens_mm"][1]))
    return {"op": "camera", "uid": look.u(cam), "lens": r4(lens)}


# ---- the scene through its camera, for a model to compare with a photo (round 8) ------------------------------------
# Round 5-7 held the scene's silhouettes against masks a separate vision worker cut from the photo. That worker is gone
# (2026-11-13, the user: vision is one model's, local or cloud). What stays here is deterministic: the scene's own
# silhouettes, rasterised exactly from its meshes through its camera (a depth buffer per pixel, no render), give each
# object's visible box, centre and hidden share; a Workbench render gives the picture a model looks at; and a box a
# model draws around an object in the photo becomes one measured transform of that object (target_transform).
SEMANTIC = "opencode_semantic"        # runtime.SEMANTIC_PROPERTY (gates.py loads without the runtime)
RECIPE_OF = {"table": "table", "desk": "desk", "dining_table": "table", "bench": "bench", "stool": "stool", "chair": "chair", "armchair": "chair"}
# one colour per object of the specification (its parts take its colour): only to tell objects apart in the picture
PALETTE = ((0.90, 0.32, 0.30), (0.30, 0.55, 0.95), (0.35, 0.78, 0.40), (0.95, 0.78, 0.25), (0.72, 0.42, 0.90), (0.25, 0.82, 0.85),
           (0.96, 0.56, 0.20), (0.95, 0.48, 0.76), (0.58, 0.74, 0.25), (0.62, 0.45, 0.30), (0.60, 0.62, 0.98), (0.40, 0.40, 0.40))
COLOUR_NAMES = ("red", "blue", "green", "yellow", "purple", "cyan", "orange", "pink", "olive", "brown", "lavender", "dark grey")


def silhouettes(look, cam, owners, size, frame, alone=False, ids_out=None):
    """{owner index: bool mask} at size [w, h]: every visible mesh rasterised through `cam`, nearest wins; a mesh that
    belongs to no owner still hides what is behind it (alone=True: only the owners' meshes, nothing hides them but each
    other). ids_out: a list that receives the id buffer (owner index per pixel, -1 another object, -2 nothing)."""
    import numpy as np
    w, h = int(size[0]), int(size[1])
    scene = look.scene
    here = scene.frame_current
    look.at(int(frame))
    dg = look.dg()
    try:
        P = cam.calc_matrix_camera(dg, x=w, y=h)
        PV = np.array(P @ cam.matrix_world.inverted(), dtype=np.float64)
        owner_of = {}
        for k, members in owners.items():
            for m in members:
                owner_of[m.name] = k
        zbuf = np.zeros((h, w), np.float64)            # 1/depth of the nearest surface; 0 = nothing
        ids = np.full((h, w), -2, np.int32)
        for o in scene.objects:
            if o.type not in ("MESH", "CURVE", "SURFACE", "META", "FONT") or o.hide_render or not o.visible_get():
                continue
            if alone and o.name not in owner_of:
                continue
            ev = o.evaluated_get(dg)
            try:
                me = ev.to_mesh()
            except RuntimeError:
                continue
            try:
                me.calc_loop_triangles()
                n = len(me.vertices)
                if not n or not len(me.loop_triangles):
                    continue
                co = np.empty(n * 3, np.float64)
                me.vertices.foreach_get("co", co)
                co = co.reshape(n, 3)
                M = np.array(ev.matrix_world, dtype=np.float64)
                world = co @ M[:3, :3].T + M[:3, 3]
                clip = np.c_[world, np.ones(n)] @ PV.T
                wv = clip[:, 3]
                tris = np.empty(len(me.loop_triangles) * 3, np.int64)
                me.loop_triangles.foreach_get("vertices", tris)
                tris = tris.reshape(-1, 3)
            finally:
                ev.to_mesh_clear()
            ok = wv > 1e-3
            sx = np.where(ok, (clip[:, 0] / np.where(ok, wv, 1) + 1) * 0.5 * w, 0)
            sy = np.where(ok, (1 - clip[:, 1] / np.where(ok, wv, 1)) * 0.5 * h, 0)
            inv = np.where(ok, 1.0 / np.where(ok, wv, 1), 0)
            k = owner_of.get(o.name, -1)
            for a, b, c in tris:
                if not (ok[a] and ok[b] and ok[c]):
                    continue
                x0, x1 = int(max(0, np.floor(min(sx[a], sx[b], sx[c])))), int(min(w - 1, np.ceil(max(sx[a], sx[b], sx[c]))))
                y0, y1 = int(max(0, np.floor(min(sy[a], sy[b], sy[c])))), int(min(h - 1, np.ceil(max(sy[a], sy[b], sy[c]))))
                if x0 > x1 or y0 > y1:
                    continue
                area = (sx[b] - sx[a]) * (sy[c] - sy[a]) - (sx[c] - sx[a]) * (sy[b] - sy[a])
                if abs(area) < 1e-12:
                    continue
                X, Y = np.meshgrid(np.arange(x0, x1 + 1) + 0.5, np.arange(y0, y1 + 1) + 0.5)
                l0 = ((sx[b] - X) * (sy[c] - Y) - (sx[c] - X) * (sy[b] - Y)) / area
                l1 = ((sx[c] - X) * (sy[a] - Y) - (sx[a] - X) * (sy[c] - Y)) / area
                l2 = 1 - l0 - l1
                inside = (l0 >= 0) & (l1 >= 0) & (l2 >= 0)
                if not inside.any():
                    continue
                z = l0 * inv[a] + l1 * inv[b] + l2 * inv[c]
                sub = zbuf[y0:y1 + 1, x0:x1 + 1]
                win = inside & (z > sub)
                sub[win] = z[win]
                ids[y0:y1 + 1, x0:x1 + 1][win] = k
    finally:
        look.at(here)
    if ids_out is not None:
        ids_out.append(ids)
    return {k: ids == k for k in owners}


def mask_stats(m):
    import numpy as np
    ys, xs = np.nonzero(m)
    if not len(xs):
        return {"px": 0, "box": None, "fill": 0.0, "center": None}
    box = [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())]
    area = (box[2] - box[0] + 1) * (box[3] - box[1] + 1)
    return {"px": int(len(xs)), "box": box, "fill": round(len(xs) / area, 4), "center": [round(float(xs.mean()), 1), round(float(ys.mean()), 1)]}


def box_iou(a, b):
    if a is None or b is None:
        return 0.0
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]) + 1)
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]) + 1)
    inter = ix * iy
    union = (a[2] - a[0] + 1) * (a[3] - a[1] + 1) + (b[2] - b[0] + 1) * (b[3] - b[1] + 1) - inter
    return round(inter / union, 4) if union else 0.0


def target_transform(look, cam, o, sp, sm, size):
    """The one-object repair the photo asks for, measured: the photo mask's box against the model's, at the object's
    depth through the camera, gives the size (width along the picture, height) and the sideways shift; the object keeps
    its bottom where it is (on the ground). Factors are held to 0.5..2. None when the object hangs on another."""
    from mathutils import Vector
    if o.parent is not None or not sp["box"] or not sm["box"]:
        return None
    w, h = int(size[0]), int(size[1])
    dg = look.dg()
    P = cam.calc_matrix_camera(dg, x=w, y=h)
    fx, fy = P[0][0] * w / 2.0, P[1][1] * h / 2.0
    pts = [m.matrix_world @ Vector(c) for m in ms.family(o) if m.type == "MESH" for c in m.bound_box]
    if not pts:
        return None
    lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
    hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
    centre = (lo + hi) / 2
    cw = cam.matrix_world
    fwd = -Vector(cw.col[2][:3]).normalized()
    right = Vector(cw.col[0][:3])
    right.z = 0.0
    if right.length < 1e-6:
        return None
    right.normalize()
    depth = (centre - cw.translation).dot(fwd)
    if depth <= 0.05:
        return None
    pw, ph = sp["box"][2] - sp["box"][0] + 1, sp["box"][3] - sp["box"][1] + 1
    mw, mh = sm["box"][2] - sm["box"][0] + 1, sm["box"][3] - sm["box"][1] + 1
    sx = max(0.5, min(2.0, pw / mw))
    sz = max(0.5, min(2.0, ph / mh))
    dx = ((sp["box"][0] + sp["box"][2]) - (sm["box"][0] + sm["box"][2])) / 2.0 * depth / fx
    R = o.matrix_world.to_3x3()
    axes = [Vector(R.col[i][:3]).normalized() for i in range(3)]
    ax_right = max(range(3), key=lambda i: abs(axes[i].dot(right)))
    ax_up = max(range(3), key=lambda i: abs(axes[i].z))
    scale = list(o.scale)
    scale[ax_right] *= sx
    if ax_up != ax_right:
        scale[ax_up] *= sz
    z0 = o.matrix_world.translation.z
    dz = lo.z - (z0 + (lo.z - z0) * sz)
    loc = o.location + right * dx + Vector((0.0, 0.0, dz))
    width = abs((hi - lo).dot(right)) if abs((hi - lo).dot(right)) > 1e-6 else (hi - lo).x
    return {"op": {"op": "transform", "uid": look.u(o), "location": [round(v, 4) for v in loc], "scale": [round(v, 4) for v in scale]},
            "target": {"width_m": round(width * sx, 3), "height_m": round((hi.z - lo.z) * sz, 3), "shift_m": round(dx, 3),
                       "factors": {"width": round(sx, 3), "height": round(sz, 3)}, "depth_m": round(depth, 3),
                       "from": "the photo mask's box against the model's, at the object's depth through the camera; bottom kept"}}


BACKGROUND_EDGES, BACKGROUND_SHARE = 3, 0.5      # round 10: what is background is measured, not named (below)


def look_objects(look):
    """The objects of the specification a look is about: [(uid, object, spec row)]; those not in the scene come back with
    object None (a look says they are missing; it never guesses a stand-in). Round 9 (one look took 508 s for 36
    labels): an object of the specification that hangs on another one of it is that one's part (its family), not a label
    of its own. What is background (a floor, a road, a wall, a backdrop) is decided in look_render from the picture."""
    rows = [w_ for w_ in look.spec.get("objects") or [] if isinstance(w_, dict) and str(w_.get("type") or "").upper() not in ("CAMERA", "LIGHT")]
    found = {id(w_): look.find(w_.get("uid") or w_.get("name")) for w_ in rows}
    named = {o.name for o in found.values() if o is not None}
    out = []
    for w_ in rows:
        o = found[id(w_)]
        if o is not None and o.type in ("CAMERA", "LIGHT"):
            continue
        if o is not None:
            up, part = o.parent, False
            while up is not None:
                if up.name in named:
                    part = True
                    break
                up = up.parent
            if part:
                continue
        out.append((look.u(o) if o is not None else None, o, w_))
    return out


def look_render(spec, req):
    """The scene as its camera sees it, for a model to compare with a photo. req {size: [w, h], frame?, out: png path,
    camera?}. Returns {rendered, png, size, frame, camera{uid, name, lens_mm, sensor_mm, angle_x_deg}, objects{uid:
    {name, label_colour, visible_px, box, centre, whole_box, hidden, semantic, type, parts}}, missing[names]}. The
    boxes and the hidden share are the exact rasteriser's (deterministic); the picture is a Workbench render, one flat
    colour per object of the specification (its parts take its colour), everything else light grey. The scene is
    changed in memory only (render settings, object colours): call this last, on a process that saves nothing."""
    look = Look(spec)
    scene = look.scene
    w, h = int(req["size"][0]), int(req["size"][1])
    frame = int(req.get("frame") or look.frames[0])
    c = spec.get("camera") or {}
    cam = look.find(req.get("camera") or c.get("object")) or scene.camera
    if cam is None or cam.type != "CAMERA":
        return {"rendered": False, "why": "the scene has no camera to look through"}
    rows = look_objects(look)
    present = [(u, o, w_) for u, o, w_ in rows if o is not None]
    owners = {i: ms.family(o) for i, (_, o, _) in enumerate(present)}
    shapes = silhouettes(look, cam, owners, (w, h), frame)
    whole = silhouettes(look, cam, owners, (w, h), frame, alone=True)
    objects, background = {}, []
    for i, (u, o, w_) in enumerate(present):
        st, wh = mask_stats(shapes[i]), mask_stats(whole[i])
        # round 10 (no room words: 「要有通用性」): background is what the picture says it is, in any kind of scene: a
        # surface whose visible part reaches BACKGROUND_EDGES or more of the picture's four edges (a floor, a road, a
        # wall, a sky, a backdrop) or covers BACKGROUND_SHARE of the picture. Rendered, not labelled, not judged.
        if st["box"]:
            edges = (st["box"][0] <= 0) + (st["box"][1] <= 0) + (st["box"][2] >= w - 1) + (st["box"][3] >= h - 1)
            if edges >= BACKGROUND_EDGES or st["px"] >= BACKGROUND_SHARE * w * h:
                background.append(o.name)
                continue
        objects[u] = {"name": o.name, "spec_id": w_.get("name") or w_.get("uid"), "label_colour": COLOUR_NAMES[i % len(COLOUR_NAMES)],
                      "visible_px": st["px"], "box": st["box"], "centre": st["center"], "whole_box": wh["box"],
                      "hidden": round(1.0 - st["px"] / wh["px"], 3) if wh["px"] else None, "semantic": o.get(SEMANTIC), "type": o.type,
                      "parts": len(owners[i]) - 1}
    look.at(frame)
    colour_of = {}
    for i, (_, o, _) in enumerate(present):
        if o.name in background:
            continue
        for m in owners[i]:
            colour_of[m.name] = PALETTE[i % len(PALETTE)]
    for o in scene.objects:
        if o.type in ("MESH", "CURVE", "SURFACE", "META", "FONT"):
            o.color = (*colour_of.get(o.name, (0.82, 0.82, 0.80)), 1.0)
    r = scene.render
    scene.camera = cam
    r.engine = "BLENDER_WORKBENCH"
    sh = scene.display.shading
    sh.light = "STUDIO"
    sh.color_type = "OBJECT"
    sh.show_shadows = False
    sh.show_cavity = False
    sh.show_object_outline = True
    sh.object_outline_color = (0.05, 0.05, 0.05)
    scene.display.render_aa = "8"
    if scene.world is None:
        scene.world = bpy.data.worlds.new("look_world")
    scene.world.color = (0.62, 0.64, 0.68)
    r.film_transparent = False
    r.resolution_x, r.resolution_y, r.resolution_percentage = w, h, 100
    r.use_border = False
    r.image_settings.file_format = "PNG"
    r.image_settings.color_mode = "RGB"
    r.image_settings.color_depth = "8"
    vs = scene.view_settings
    vs.view_transform = "Standard"
    vs.look = "None"
    r.filepath = os.path.abspath(req["out"])
    os.makedirs(os.path.dirname(r.filepath), exist_ok=True)
    t0 = time.perf_counter()
    bpy.ops.render.render(write_still=True)
    d = cam.data
    return {"rendered": os.path.isfile(r.filepath), "png": r.filepath, "size": [w, h], "frame": frame, "seconds": round(time.perf_counter() - t0, 2),
            "camera": {"uid": look.u(cam), "name": cam.name, "lens_mm": r4(d.lens), "sensor_mm": r4(d.sensor_width), "angle_x_deg": r4(math.degrees(d.angle_x)),
                       "location": vec(cam.matrix_world.translation), "right": vec(Vector(cam.matrix_world.col[0][:3])),
                       "forward": vec(-Vector(cam.matrix_world.col[2][:3]))},
            "objects": objects, "background": background, "missing": [str(w_.get("name") or w_.get("uid")) for u, o, w_ in rows if o is None]}


def photo_suggestions(spec, req):
    """What a model's reading of the photo turns into, measured here: req {size: [w, h], frame?, boxes: {uid: [x0, y0,
    x1, y1] in the photo's pixels (at size)}, shape: [uids the model says have another shape than the photo's]}.
    Returns {uid: {repair, target?, why}}. A box gives ONE transform of that object (target_transform: width along the
    picture, height, sideways shift at the object's depth; bottom kept; factors 0.5..2), not when the object hangs on
    another, when more than 20 % of it is hidden in the scene (that hides its true outline), or when the box asks for
    a height more than half off the specification's own. A solid box said to have another shape, whose kind is a
    table, desk, bench, stool or chair, gets recipe (made of its parts in the same place and outer box)."""
    look = Look(spec)
    w, h = int(req["size"][0]), int(req["size"][1])
    frame = int(req.get("frame") or look.frames[0])
    c = spec.get("camera") or {}
    cam = look.find(c.get("object")) or look.scene.camera
    out = {}
    if cam is None or cam.type != "CAMERA":
        return out
    boxes = {u: b for u, b in (req.get("boxes") or {}).items() if isinstance(b, (list, tuple)) and len(b) == 4}
    wanted = sorted(set(boxes) | set(req.get("shape") or []))
    objs = {u: look.find(u) for u in wanted}
    objs = {u: o for u, o in objs.items() if o is not None}
    if not objs:
        return out
    order = sorted(objs)
    owners = {i: ms.family(objs[u]) for i, u in enumerate(order)}
    shapes = silhouettes(look, cam, owners, (w, h), frame)
    whole = silhouettes(look, cam, owners, (w, h), frame, alone=True)
    for i, u in enumerate(order):
        o = objs[u]
        sm, wh = mask_stats(shapes[i]), mask_stats(whole[i])
        hidden = 1.0 - sm["px"] / wh["px"] if wh["px"] else 1.0
        row = {"uid": u, "name": o.name, "scene_box": sm["box"], "hidden": round(hidden, 3)}
        if u in (req.get("shape") or []):
            kind = RECIPE_OF.get(str(o.get(SEMANTIC) or "").lower()) or RECIPE_OF.get(o.name.lower().rstrip("_0123456789"))
            solid = o.type == "MESH" and not any(ch.get(SEMANTIC) == "furniture_part" for ch in o.children)
            if kind and solid:
                row.update(repair={"op": "recipe", "uid": u, "kind": kind}, why=f"a solid box where the photo shows a {kind}: made of its parts (same place, same outer box)")
                out[u] = row
                continue
        b = boxes.get(u)
        if b is None:
            continue
        x0, y0, x1, y1 = (float(v) for v in b)
        sp = {"box": [int(round(min(x0, x1))), int(round(min(y0, y1))), int(round(max(x0, x1))), int(round(max(y0, y1)))]}
        row["photo_box"] = sp["box"]
        if not sm["px"]:
            row["why"] = "the object is not in the scene's picture at all (outside the frame, or hidden): no size can be measured"
            out[u] = row
            continue
        if hidden > 0.2:
            row["why"] = f"{hidden:.0%} of it is hidden in the scene's picture: its outline is not measurable while hidden (repair what hides it first)"
            out[u] = row
            continue
        t = target_transform(look, cam, o, sp, sm, (w, h))
        if t is None:
            row["why"] = "no one-object transform: the object hangs on another, or stands behind the camera"
            out[u] = row
            continue
        spec_size = next((w_.get("size_m") for w_ in look.spec.get("objects") or [] if isinstance(w_, dict) and look.find(w_.get("uid") or w_.get("name")) is o), None)
        if spec_size and spec_size[2] and abs(t["target"]["height_m"] / float(spec_size[2]) - 1) > 0.5:
            row.update(why=f"the box asks for {t['target']['height_m']:.2f} m high, the specification says {float(spec_size[2]):.2f} m: they disagree by more than half, "
                           "so no size is suggested", target_refused=t["target"])
            out[u] = row
            continue
        f = t["target"]["factors"]
        if abs(f["width"] - 1) > 0.08 or abs(f["height"] - 1) > 0.08 or abs(t["target"]["shift_m"]) > 0.05:
            row.update(repair=t["op"], target=t["target"], why=(f"measured from the photo box: {t['target']['width_m']:.2f} m wide, {t['target']['height_m']:.2f} m high, "
                                                                 f"{t['target']['shift_m']:+.2f} m sideways (this object only; the box is a model's reading)"))
        else:
            row.update(target=t["target"], why="the photo box and the scene's agree within 8 % and 5 cm: no transform")
        out[u] = row
    return out



def gate_camera(look, snapshot):
    t0 = time.perf_counter()
    spec, th, scene = look.spec, look.th, look.scene
    c = spec.get("camera") or {}
    checks, notes = [], []
    cam = look.find(c["object"]) if c.get("object") is not None else scene.camera
    if cam is None or cam.type != "CAMERA" or scene.camera is None:
        checks.append(check("camera.exists", False, "scene_camera", 0, 1, "==", objects=[look.u(cam)] if cam is not None else [],
                            say="the scene has no camera" if scene.camera is None else f"{look.label(c.get('object'))} is not a camera in the scene",
                            repair={"op": "camera", "name": "Camera", "frame_objects": [look.u(look.find(s)) for s in c.get("subjects") or [] if look.find(s) is not None]}
                            if scene.camera is None and c.get("subjects") else None))
        return gate_result(look, "camera", checks, 0, snapshot, t0, notes)
    cam_uid = look.u(cam)
    active = scene.camera is cam
    checks.append(check("camera.exists", active, "scene_camera", look.u(scene.camera), cam_uid, "==", objects=[cam_uid],
                        say=None if active else f"the scene's camera is {scene.camera.name}, the spec says {cam.name}",
                        repair=None if active else {"op": "camera", "uid": cam_uid, "active": True}))
    if c.get("lens_mm") is not None:
        lo, hi = (float(v) for v in c["lens_mm"])
        lens = cam.data.lens
        checks.append(check("camera.lens", lo - 1e-6 <= lens <= hi + 1e-6, "lens_mm", r4(lens), [lo, hi], "in", objects=[cam_uid],
                            say=None if lo - 1e-6 <= lens <= hi + 1e-6 else f"{cam.name}'s lens is {lens:.1f} mm, the spec allows {lo:g}–{hi:g} mm",
                            repair=None if lo - 1e-6 <= lens <= hi + 1e-6 else {"op": "camera", "uid": cam_uid, "lens": r4(min(max(lens, lo), hi))}))
    subjects = [(s, look.find(s)) for s in c.get("subjects") or []]
    for s, o in subjects:
        if o is None:
            checks.append(check("camera.in_frame", None, "fraction", None, th["min_in_frame"], ">=", say=f"the subject {look.label(s)} is not in the scene"))
    subjects = [o for _, o in subjects if o is not None]
    span = c.get("frames") or ((spec.get("animation") or {}).get("frames")) or [look.frame, look.frame]
    frames = ms.frames_between(span[0], span[1], int(th["camera_frames"]))
    need_in, need_seen = float(c.get("min_in_frame", th["min_in_frame"])), float(c.get("min_visible", th["min_visible"]))
    worst_in, worst_seen, worst_aim = {}, {}, None
    order = {i: {"rays": 0, "wrong": 0, "frame": None} for i, _ in enumerate(c.get("occlusion") or [])}
    aim_target = look.find(c["aims_at"]) if c.get("aims_at") is not None else None
    here = scene.frame_current
    try:
        for f in frames:
            look.at(f)
            dg = look.dg()
            pos = cam.matrix_world.translation.copy()
            for o in subjects:
                fr = ms.framing(scene, cam, ms.points_of([o], dg))
                if o.name not in worst_in or fr["fraction"] < worst_in[o.name][1]["fraction"]:
                    worst_in[o.name] = (f, fr)
                seen = ms.visible_fraction(scene, cam, [o], dg)
                if seen is not None and (o.name not in worst_seen or seen["fraction"] < worst_seen[o.name][1]["fraction"]):
                    worst_seen[o.name] = (f, seen)
            if aim_target is not None:
                angle = ms.facing_error(cam, point=ms.center(ms.points_of([aim_target], dg)))
                if angle is not None and (worst_aim is None or angle > worst_aim[1]):
                    worst_aim = (f, angle)
            for i, pair in enumerate(c.get("occlusion") or []):
                front, behind = look.find(pair.get("front")), look.find(pair.get("behind"))
                if front is None or behind is None:
                    continue
                pts = ms.points_of([front], dg, 48)
                for p, (x, y, z) in zip(pts, ms.view_coords(scene, cam, pts)):
                    if not (0 <= x <= 1 and 0 <= y <= 1 and z > cam.data.clip_start):
                        continue
                    d = Vector(p) - pos
                    dist = d.length
                    hit = hits_family([behind], dg, pos, d.normalized(), dist - 1e-3)
                    order[i]["rays"] += 1
                    if hit is not None:
                        order[i]["wrong"] += 1
                        order[i]["frame"] = order[i]["frame"] or f
    finally:
        look.at(here)
    ok_in, ok_seen = [], []
    for o in subjects:
        uid = look.u(o)
        f, fr = worst_in[o.name]
        if fr["fraction"] >= need_in - 1e-9:
            ok_in.append(uid)
        else:
            checks.append(check("camera.in_frame", False, "fraction_in_frame", fr["fraction"], need_in, ">=", objects=[uid, cam_uid],
                                evidence=[{"frame": f, "outside": fr["outside"], "box": fr["box"], "camera": cam.name, "lens_mm": r4(cam.data.lens)}],
                                say=f"{o.name}: {fr['fraction'] * 100:.0f}% of it is in the picture at frame {f} (cut at " +
                                    ", ".join(f"{k} {v}" for k, v in fr["outside"].items()) + ")",
                                repair=reframe(look, cam, subjects, [worst_in[x.name][1]["box"] for x in subjects], c)))
        if o.name in worst_seen:
            f, seen = worst_seen[o.name]
            if seen["fraction"] >= need_seen - 1e-9:
                ok_seen.append(uid)
            else:
                checks.append(check("camera.visible", False, "fraction_visible", seen["fraction"], need_seen, ">=",
                                    objects=[uid, *[look.uid.get(n) for n in seen["blockers"]]],
                                    evidence=[{"frame": f, "blockers": seen["blockers"], "points": seen["points"]}],
                                    say=f"{o.name}: the camera sees {seen['fraction'] * 100:.0f}% of what is in the picture at frame {f}; hidden by " + ", ".join(seen["blockers"])))
    if ok_in:
        checks.append(check("camera.in_frame", True, "fraction_in_frame", min(worst_in[look.by_uid[u].name][1]["fraction"] for u in ok_in), need_in, ">=", objects=ok_in,
                            evidence=[{"frames": [frames[0], frames[-1]], "sampled": len(frames)}]))
    if ok_seen:
        checks.append(check("camera.visible", True, "fraction_visible", min(worst_seen[look.by_uid[u].name][1]["fraction"] for u in ok_seen), need_seen, ">=", objects=ok_seen))
    for i, pair in enumerate(c.get("occlusion") or []):
        front, behind = look.find(pair.get("front")), look.find(pair.get("behind"))
        if front is None or behind is None:
            checks.append(check("camera.occlusion_order", None, "wrong_order_fraction", None, th["wrong_order"], "<=", say=f"occlusion pair {pair}: an object is not in the scene"))
            continue
        share = order[i]["wrong"] / order[i]["rays"] if order[i]["rays"] else 0.0
        checks.append(check("camera.occlusion_order", share <= th["wrong_order"], "wrong_order_fraction", r4(share), th["wrong_order"], "<=",
                            objects=[look.u(front), look.u(behind)], evidence=[{"rays": order[i]["rays"], "wrong": order[i]["wrong"], "frame": order[i]["frame"]}],
                            say=None if share <= th["wrong_order"] else f"{behind.name} is in front of {front.name} for {share * 100:.0f}% of {front.name} as the camera sees it (the spec says {front.name} is in front)"))
    if worst_aim is not None:
        limit = float(c.get("max_aim_deg", th["aim_deg"]))
        checks.append(check("camera.aim", worst_aim[1] <= limit, "angle_deg", r4(worst_aim[1]), limit, "<=", objects=[cam_uid, look.u(aim_target)],
                            evidence=[{"frame": worst_aim[0]}],
                            say=None if worst_aim[1] <= limit else f"{cam.name} looks {worst_aim[1]:.1f}° past {aim_target.name} at frame {worst_aim[0]}",
                            repair=None if worst_aim[1] <= limit else {"op": "camera", "uid": cam_uid, "look_at": {"uid": look.u(aim_target)}}))
    # the camera's path: no jump
    frames_all, tracks = look.tracks()
    if len(frames_all) > 2:
        sizes = [s[0] for s in ms.steps(tracks[cam.name])]
        found = ms.jumps(sizes, float(c.get("max_jump_ratio", th["jump_ratio"])), th["jump_floor_m"])
        if found:
            i, size, med = max(found, key=lambda j: j[1])
            checks.append(check("camera.path_jerk", False, "step_over_median", r4(size / med) if med else None, float(c.get("max_jump_ratio", th["jump_ratio"])), "<=",
                                objects=[cam_uid], evidence=[{"frame": frames_all[i + 1], "step_m": r4(size), "median_step_m": r4(med), "jumps": len(found)}],
                                say=f"{cam.name} jumps {size:.2f} m between frames {frames_all[i]} and {frames_all[i + 1]} (its usual step is {med:.3f} m)"))
        else:
            moving = [s for s in sizes if s > 1e-9]
            checks.append(check("camera.path_jerk", True, "step_over_median", r4(max(moving) / ms.median(moving)) if moving else 0.0,
                                float(c.get("max_jump_ratio", th["jump_ratio"])), "<=", objects=[cam_uid], evidence=[{"frames": [frames_all[0], frames_all[-1]]}]))
    if not subjects:
        notes.append("the spec names no camera subjects: framing and visibility were not checked")
    return gate_result(look, "camera", checks, len(subjects) + 1, snapshot, t0, notes)


# ---- animation gate ------------------------------------------------------------------------------------------------------------
def drives(o):
    """The objects whose motion moves this one: its parent and what its constraints point at."""
    out = [o.parent] if o.parent is not None else []
    for c in o.constraints:
        if not c.mute:
            out += [t for t, _ in ss.constraint_targets(c)]
    return out


def outlier_key(o, first, last, paths=("location",)):
    """The key of the object's own channels between frames `first` and `last` that lies furthest off the straight
    line between its neighbouring keys: (path, key frame, the value on that line per component, the key's value per
    component) or None when the object has no key of its own there."""
    out = {}
    for fc in ss.fcurves_of(o):
        if fc.data_path not in paths:
            continue
        pts = sorted((kp.co[0], kp.co[1]) for kp in fc.keyframe_points)
        for i, (f, v) in enumerate(pts):
            if first <= f <= last and 0 < i < len(pts) - 1:
                (f0, v0), (f1, v1) = pts[i - 1], pts[i + 1]
                out.setdefault((fc.data_path, f), {})[fc.array_index] = (v, v0 + (v1 - v0) * (f - f0) / (f1 - f0))
    if not out:
        return None
    (path, f), comps = max(out.items(), key=lambda kv: max(abs(a - b) for a, b in kv[1].values()))
    n = max(comps) + 1
    return path, f, [r4(comps[i][1]) if i in comps else None for i in range(n)], [r4(comps[i][0]) if i in comps else None for i in range(n)]


def stray_keys(o, first, last, paths=("location",), tol=1e-3):
    """Keys of the object's own channels that lie off the line between the nearest keys outside frames first..last:
    [(path, index, [frames])] for each channel that has two or more such keys in a row (a burst of keys that does not
    belong to the motion). One displaced key is not a burst: outlier_key puts it back on its neighbours' line."""
    out = []
    for fc in ss.fcurves_of(o):
        if fc.data_path not in paths:
            continue
        pts = sorted((kp.co[0], kp.co[1]) for kp in fc.keyframe_points)
        lo, hi = first, last
        while True:         # keys packed right next to the window (two frames or less apart) belong to the same burst
            grow_lo = [p[0] for p in pts if lo - 2 <= p[0] < lo]
            grow_hi = [p[0] for p in pts if hi < p[0] <= hi + 2]
            if not grow_lo and not grow_hi:
                break
            lo, hi = min(grow_lo + [lo]), max(grow_hi + [hi])
        first, last = lo, hi
        left = [p for p in pts if p[0] < first]
        right = [p for p in pts if p[0] > last]
        inside = [p for p in pts if first <= p[0] <= last]
        if not left or not right or len(inside) < 2:
            continue
        (f0, v0), (f1, v1) = left[-1], right[0]
        off = [f for f, v in inside if abs(v - (v0 + (v1 - v0) * (f - f0) / (f1 - f0))) > tol]
        if len(off) >= 2:
            out.append((fc.data_path, fc.array_index, off))
    return out


def gate_animation(look, snapshot):
    t0 = time.perf_counter()
    spec, th, scene = look.spec, look.th, look.scene
    a = spec.get("animation") or {}
    checks, notes = [], []
    frames, tracks = look.tracks()
    ratio = float(a.get("max_jump_ratio", th["jump_ratio"]))
    cam = scene.camera
    jumping = {}
    if len(frames) > 2:
        for o in scene.objects:
            st = ms.steps(tracks[o.name])
            moved = ms.jumps([s[0] for s in st], ratio, th["jump_floor_m"])
            turned = ms.jumps([s[1] for s in st], ratio, th["jump_floor_deg"])
            if moved or turned:
                jumping[o.name] = (moved, turned)
        smooth, calm = [], 0.0
        for o in scene.objects:
            if o is cam:
                continue                                    # the camera's path is the camera gate's
            if o.name not in jumping:
                moving = [s[0] for s in ms.steps(tracks[o.name]) if s[0] > 1e-9]
                if moving or any(s[1] > 1e-6 for s in ms.steps(tracks[o.name])):
                    smooth.append(look.u(o))
                    if len(moving) >= 3:
                        calm = max(calm, max(moving) / ms.median(moving))
                continue
            moved, turned = jumping[o.name]
            at = {frames[i + 1] for i, _, _ in moved + turned}
            # a part that jumps because what carries it jumps is not a second error: the cause is reported
            if any(d.name in jumping and at & {frames[i + 1] for i, _, _ in jumping[d.name][0] + jumping[d.name][1]} for d in drives(o)):
                continue
            kind, (i, size, med) = ("m", max(moved, key=lambda j: j[1])) if moved else ("°", max(turned, key=lambda j: j[1]))
            frame = frames[i + 1]
            evidence = {"frame": frame, "from_frame": frames[i], "step": r4(size), "unit": "m" if kind == "m" else "deg", "median_step": r4(med),
                        "jumps": len(moved) + len(turned)}
            fix = None
            span = [frames[j + 1] for j, _, _ in (moved if moved else turned)]
            paths = ("location",) if kind == "m" else ("rotation_euler",)
            near = outlier_key(o, min(span) - 1, max(span) + 1, paths)
            # keys that do not belong to the motion (a burst off the line of the keys around it): removed, each by its
            # frame, and nothing else touched. Re-keying the whole channel would also smooth it, and is not minimal.
            burst = stray_keys(o, min(span) - 1, max(span), paths)
            if burst:
                evidence.update({"stray_keys": [{"channel": p, "index": i, "frames": fs} for p, i, fs in burst]})
                ops = [{"op": "keyframe", "uid": look.u(o), "path": p if p == "location" else "rotation_deg", "index": i,
                        "keys": [{"frame": f, "remove": True} for f in fs]} for p, i, fs in burst]
                fix = ops[0] if len(ops) == 1 else ops
            elif near is not None:
                path, kf, value, was = near
                evidence.update({"channel": path, "key_frame": kf, "key_value": was, "between_neighbours": value})
                if all(v is not None for v in value):
                    fix = {"op": "keyframe", "uid": look.u(o), "path": path, "frame": kf, "value": value}
            if near is not None:
                evidence.setdefault("key_frame", near[1])
            checks.append(check("animation.discontinuity", False, "step_over_median", r4(size / med) if med else None, ratio, "<=", objects=[look.u(o)],
                                evidence=[evidence], say=f"{o.name} jumps {size:.2f} {kind} between frames {frames[i]} and {frame} (its usual step is {med:.3f} {kind})" +
                                (f"; {sum(len(fs) for _, _, fs in burst)} key(s) at frames {', '.join(f'{f:g}' for f in burst[0][2][:8])}{' …' if len(burst[0][2]) > 8 else ''} lie off the line of the keys around them"
                                 if burst else f"; its {near[0]} key at frame {near[1]:g} is off the line between its neighbours" if near else ""), repair=fix))
        if smooth:
            checks.append(check("animation.discontinuity", True, "step_over_median", r4(calm), ratio, "<=", objects=smooth,
                                evidence=[{"frames": [frames[0], frames[-1]], "evaluated": len(frames)}]))
        if not smooth and not jumping:
            notes.append("nothing moves over the frames: no motion to judge")
    else:
        notes.append("fewer than three frames: motion was not judged")
    for m in a.get("moving") or []:
        o = look.find(m.get("object"))
        if o is None:
            checks.append(check("animation.moving", None, "travel_m", None, m.get("min_travel_m", 0.01), ">=", say=f"{look.label(m.get('object'))} is not in the scene"))
            continue
        tr = tracks[o.name]
        travel = (tr[-1].translation - tr[0].translation).length
        path_len = sum(s[0] for s in ms.steps(tr))
        need = float(m.get("min_travel_m", 0.01))
        checks.append(check("animation.moving", max(travel, path_len) >= need, "travel_m", r4(max(travel, path_len)), need, ">=", objects=[look.u(o)],
                            evidence=[{"frames": [frames[0], frames[-1]], "from": vec(tr[0].translation), "to": vec(tr[-1].translation)}],
                            say=None if max(travel, path_len) >= need else f"{o.name} should move at least {need:g} m over frames {frames[0]}–{frames[-1]}; it moves {max(travel, path_len):.3f} m"))
    static = [look.find(r) for r in a.get("static") or []] + [look.find(w) for w in spec.get("objects") or [] if isinstance(w, dict) and w.get("static")]
    still = []
    for o in [x for x in static if x is not None]:
        tr = tracks[o.name]
        far = max(range(len(tr)), key=lambda i: (tr[i].translation - tr[0].translation).length)
        off = (tr[far].translation - tr[0].translation).length
        turn = max(si.quat_angle_deg(list(tr[0].to_quaternion()), list(m.to_quaternion())) for m in tr)
        if off <= th["drift_m"] and turn <= th["drift_deg"]:
            still.append(look.u(o))
        else:
            # keys of its own on what should not move: removed (never overwritten: a flat curve is still an animation)
            own = {p: sorted({kp.co[0] for fc in ss.fcurves_of(o) if fc.data_path == p for kp in fc.keyframe_points}) for p in ("location", "rotation_euler")}
            fix = [{"op": "keyframe", "uid": look.u(o), "path": "location" if p == "location" else "rotation_deg", "keys": [{"frame": f, "remove": True} for f in ks]}
                   for p, ks in own.items() if ks and len(ks) <= 96]
            checks.append(check("animation.drift", False, "drift_m", r4(off), th["drift_m"], "<=", objects=[look.u(o)],
                                evidence=[{"frame": frames[far], "drift_m": r4(off), "turn_deg": r4(turn), "own_keys": {p: len(ks) for p, ks in own.items() if ks}}],
                                say=f"{o.name} should stand still; it is {off:.3f} m away (turned {turn:.2f}°) at frame {frames[far]}" +
                                    (f"; it has {sum(len(k) for k in own.values())} key(s) of its own" if any(own.values()) else ""),
                                repair=(fix[0] if len(fix) == 1 else fix) if fix else None))
    if still:
        checks.append(check("animation.drift", True, "drift_m", 0.0, th["drift_m"], "<=", objects=still))
    # pairs that must not run into each other, at frames spread over the range
    pairs = [(look.find(p[0]), look.find(p[1])) for p in a.get("no_penetration") or []]
    pairs = [(x, y) for x, y in pairs if x is not None and y is not None]
    if pairs:
        audit = _beside("audit")
        deepest = {}
        here = scene.frame_current
        try:
            for f in ms.frames_between(look.frames[0], look.frames[1], int(th["penetration_frames"])):
                look.at(f)
                dg = look.dg()
                for x, y in pairs:
                    fam_x, fam_y = {m.name for m in ms.family(x)}, {m.name for m in ms.family(y)}
                    res = audit.geometry_audit(targets=sorted(fam_x), budget_s=5.0, dg=dg, materials=False, scene=scene)
                    for fd in res["findings"]:
                        objs = fd.get("objects") or []
                        if fd["kind"] in ("penetration", "overlap") and len(objs) == 2 and ((objs[0] in fam_x and objs[1] in fam_y) or (objs[1] in fam_x and objs[0] in fam_y)):
                            depth = float(fd.get("depth") or 0.0)
                            if depth > deepest.get((x.name, y.name), (0.0,))[0]:
                                deepest[(x.name, y.name)] = (depth, f, objs)
        finally:
            look.at(here)
        for x, y in pairs:
            depth, f, objs = deepest.get((x.name, y.name), (0.0, None, []))
            ok = depth < th["penetration_m"]
            checks.append(check("animation.penetration", ok, "depth_m", r4(depth), th["penetration_m"], "<", objects=[look.u(x), look.u(y)],
                                evidence=[{"frame": f, "parts": objs}] if f is not None else [],
                                say=None if ok else f"{x.name} and {y.name} run {depth:.3f} m into each other at frame {f} ({' / '.join(objs)})"))
    # the camera: no shaking
    if cam is not None and len(frames) > 3:
        tr = tracks[cam.name]
        turns = []
        for m0, m1 in zip(tr, tr[1:]):
            q = m0.to_quaternion().rotation_difference(m1.to_quaternion())
            axis, angle = q.to_axis_angle()
            turns.append(Vector(axis) * math.degrees(angle))
        reversals = [frames[i + 1] for i, (p, q) in enumerate(zip(turns, turns[1:])) if p.length > th["shake_deg"] and q.length > th["shake_deg"] and p.dot(q) < 0]
        ok = len(reversals) <= int(th["shake_reversals"])
        checks.append(check("animation.camera_shake", ok, "turn_reversals", len(reversals), int(th["shake_reversals"]), "<=", objects=[look.u(cam)],
                            evidence=[{"frames": reversals[:12]}] if reversals else [],
                            say=None if ok else f"{cam.name} turns back and forth {len(reversals)} times (first at frame {reversals[0]})"))
    for k in a.get("keyframes") or []:
        o = look.find(k.get("object"))
        if o is None:
            checks.append(check("animation.keyframes", None, "value", None, k.get("value"), "==", say=f"{look.label(k.get('object'))} is not in the scene"))
            continue
        path = str(k["path"])
        owner, data_path = (o.data, path[5:]) if path.startswith("data.") else (o, path)
        curves = sorted((fc for fc in ss.fcurves_of(owner) if fc.data_path == data_path), key=lambda fc: fc.array_index)
        frame = float(k["frame"])
        have = [next((kp.co[1] for kp in fc.keyframe_points if abs(kp.co[0] - frame) < 1e-3), None) for fc in curves]
        want = k["value"] if isinstance(k.get("value"), (list, tuple)) else [k.get("value")]
        tol = float(k.get("tol", 1e-3))
        ok = bool(have) and all(h is not None for h in have) and (k.get("value") is None or
                                                                 (len(have) >= len(want) and all(abs(h - float(w)) <= tol for h, w in zip(have, want))))
        checks.append(check("animation.keyframes", ok, "value", [r4(h) for h in have], k.get("value"), "==", objects=[look.u(o)],
                            evidence=[{"path": path, "frame": frame}],
                            say=None if ok else f"{o.name} {path} at frame {frame:g}: " + ("no key" if not have or any(h is None for h in have) else f"{[r4(h) for h in have]} instead of {k.get('value')}"),
                            repair=None if ok or k.get("value") is None else {"op": "keyframe", "uid": look.u(o), "path": path, "frame": frame, "value": k["value"]}))
    return gate_result(look, "animation", checks, len(tracks), snapshot, t0, notes)


# ---- output gate ---------------------------------------------------------------------------------------------------------------
def image_users(image):
    """Names of the objects whose materials use an image."""
    mats = [m for m in bpy.data.materials if m.node_tree is not None and any(getattr(n, "image", None) is image for n in m.node_tree.nodes)]
    return sorted({o.name for o in bpy.data.objects for s in o.material_slots if s.material in mats})


def missing_files():
    """[{path, datablock, kind, users[names]}] of the external files the scene names that are not there."""
    out = []
    for img in bpy.data.images:
        if img.source not in ("FILE", "SEQUENCE", "MOVIE") or img.packed_file is not None or not img.filepath:
            continue
        path = os.path.normpath(bpy.path.abspath(img.filepath, library=img.library))
        if not os.path.isfile(path):
            out.append({"path": path, "stored": img.filepath, "datablock": img.name, "kind": "image", "users": image_users(img)})
    for lib in bpy.data.libraries:
        path = os.path.normpath(bpy.path.abspath(lib.filepath))
        if not os.path.isfile(path):
            out.append({"path": path, "stored": lib.filepath, "datablock": lib.name, "kind": "library",
                        "users": sorted(o.name for o in bpy.data.objects if o.library is lib or (o.data is not None and o.data.library is lib))})
    for kind in ("cache_files", "movieclips", "sounds", "fonts", "volumes"):
        for block in getattr(bpy.data, kind, []):
            fp = getattr(block, "filepath", "")
            if fp and fp != "<builtin>" and getattr(block, "packed_file", None) is None:
                path = os.path.normpath(bpy.path.abspath(fp, library=block.library))
                if not os.path.isfile(path):
                    out.append({"path": path, "stored": fp, "datablock": block.name, "kind": kind, "users": []})
    return out


SETTINGS = (("resolution", "output.resolution"), ("resolution_percentage", "output.resolution"), ("fps", "output.fps"),
            ("engine", "output.engine"), ("file_format", "output.format"), ("color_depth", "output.format"), ("color_mode", "output.format"))
RNA_OF = {"resolution_percentage": "resolution_percentage", "fps": "fps", "engine": "engine",
          "file_format": "image_settings.file_format", "color_depth": "image_settings.color_depth", "color_mode": "image_settings.color_mode"}


def gate_output(look, snapshot):
    t0 = time.perf_counter()
    spec, scene = look.spec, look.scene
    want = spec.get("output") or {}
    have = ss.render_values(scene)
    checks, notes = [], []
    for key, name in SETTINGS:
        if want.get(key) is None:
            continue
        ok = have.get(key) == want[key] or (isinstance(want[key], (list, tuple)) and list(have.get(key) or []) == list(want[key]))
        if key == "resolution":
            fix = [{"op": "set", "target": "render", "path": p, "value": int(v)} for p, v in zip(("resolution_x", "resolution_y"), want[key])]
        else:
            fix = {"op": "set", "target": "render", "path": RNA_OF[key], "value": want[key]}
        checks.append(check(name, ok, key, have.get(key), want[key], "==", say=None if ok else f"{key} is {have.get(key)}, the spec says {want[key]}",
                            repair=None if ok else fix))
    if want.get("frames") is not None:
        got = [scene.frame_start, scene.frame_end]
        ok = got == [int(v) for v in want["frames"]]
        checks.append(check("output.frames", ok, "frame_range", got, list(want["frames"]), "==", say=None if ok else f"the frame range is {got}, the spec says {list(want['frames'])}",
                            repair=None if ok else [{"op": "set", "target": "scene", "path": p, "value": int(v)} for p, v in zip(("frame_start", "frame_end"), want["frames"])]))
    for name, on in sorted((want.get("passes") or {}).items()):
        key = name if name.startswith("use_pass_") else f"use_pass_{name}"
        got = (have.get("passes") or {}).get(key)
        checks.append(check("output.passes", got == bool(on), key, got, bool(on), "==", say=None if got == bool(on) else f"render pass {key} is {got}, the spec says {bool(on)}",
                            repair=None if got == bool(on) else {"op": "set", "datablock": "bpy.context.view_layer", "path": key, "value": bool(on)}))
    if want.get("camera", True):
        ok = scene.camera is not None
        checks.append(check("output.camera", ok, "scene_camera", int(ok), 1, "==", objects=[look.u(scene.camera)] if ok else [],
                            say=None if ok else "the scene has no camera to render from"))
    gone = missing_files()
    limit = int(want.get("external_missing", 0))
    for m in gone[:24]:
        users = [look.uid.get(n) for n in m["users"]]
        # the file may lie where the spec says the scene's assets are
        there = next((p for p in want.get("assets") or []
                      if (os.path.basename(p) == os.path.basename(m["path"]) or os.path.splitext(os.path.basename(p))[0] == m["datablock"])
                      and os.path.isfile(bpy.path.abspath(p) if p.startswith("//") else p)), None)
        checks.append(check("output.external_assets", len(gone) <= limit, "missing_files", len(gone), limit, "<=", objects=users,
                            evidence=[{"path": m["path"], "stored": m["stored"], "datablock": m["datablock"], "kind": m["kind"], "used_by": m["users"]}],
                            say=f"{m['kind']} {m['datablock']}: the file {m['stored']} is not there" + (f" (used by {', '.join(m['users'][:6])})" if m["users"] else ""),
                            repair={"op": "set", "datablock": f"bpy.data.images[{m['datablock']!r}]", "path": "filepath", "value": there} if there and m["kind"] == "image" else None))
    # every asset the spec lists is on disk and something in the scene uses it: a scene that no longer names a missing file
    # because the image was taken out of it has not got its asset back (2026-11-12)
    used = {}
    for img in bpy.data.images:
        if img.source in ("FILE", "SEQUENCE", "MOVIE") and img.filepath and img.packed_file is None and image_users(img):
            used.setdefault(os.path.normpath(bpy.path.abspath(img.filepath, library=img.library)), []).append(img.name)
    lacking = 0
    for p in want.get("assets") or []:
        path = os.path.normpath(bpy.path.abspath(p) if p.startswith("//") else p)
        there, by = os.path.isfile(path), used.get(path) or []
        if there and by:
            continue
        lacking += 1
        checks.append(check("output.external_assets", False, "spec_asset_on_disk" if not there else "spec_asset_used", 0, 1, "==",
                            objects=[look.uid.get(n) for b in by for n in image_users(bpy.data.images[b])],
                            evidence=[{"asset": p, "path": path, "on_disk": there, "used_by_images": by}],
                            say=f"the specification lists the asset {p}: " + ("the file is not there" + ("" if by else ", and nothing in the scene uses it") if not there
                                                                             else "it is on disk, but no material of the scene uses it")))
    if not gone and not lacking:
        checks.append(check("output.external_assets", True, "missing_files", 0, limit, "<=", evidence=[{"files": len(bpy.utils.blend_paths(absolute=True))}]))
    if want.get("package"):
        try:
            rep = ss.geopack().validate(os.path.abspath(want["package"]))
            ok = bool(rep.get("pass"))
            checks.append(check("output.package", ok, "failed_checks", len(rep.get("failed") or []), 0, "<=",
                                evidence=[{"path": os.path.abspath(want["package"]), "failed": (rep.get("failed") or [])[:12]}],
                                say=None if ok else f"the Geometry Package fails its validation: {', '.join((rep.get('failed') or [])[:6])}"))
        except Exception as e:
            checks.append(check("output.package", None, "failed_checks", None, 0, "<=", evidence=[{"path": want["package"]}],
                                say=f"the package could not be validated: {type(e).__name__}: {e}"[:300]))
    if not want:
        notes.append("the spec says nothing about the output: only the camera and external files were checked")
    return gate_result(look, "output", checks, len(checks), snapshot, t0, notes)


RUN = {"object": gate_object, "geometry": gate_geometry, "camera": gate_camera, "animation": gate_animation, "output": gate_output}


# ---- all of them -----------------------------------------------------------------------------------------------------------------
def scene_name(spec):
    if spec.get("scene"):
        return str(spec["scene"])
    return os.path.splitext(os.path.basename(bpy.data.filepath))[0] if bpy.data.filepath else "unsaved"


def signal(result, gate):
    """One gate as an acceptance signal (the shape the execution kernel and Trace read: key, state, pass, measure,
    coverage, findings)."""
    failing = [c for c in gate["checks"] if c["pass"] is False]
    unknown = [c for c in gate["checks"] if c["pass"] is None]
    return {"key": f"blender_gate:{result['scene']}#{gate['stage']}.{gate['gate']}", "modality": "model",
            "state": f"scene:{(result['scene_snapshot'] or '')[:12]}", "pass": gate["pass"],
            "summary": (f"{len(failing)} check(s) fail: " + "; ".join(str(c["say"]) for c in failing[:3])) if failing else
                       (f"{len(unknown)} check(s) could not be measured: " + "; ".join(str(c["say"]) for c in unknown[:3])) if unknown else
                       f"all {len(gate['checks'])} check(s) of the {gate['gate']} gate hold",
            "measure": {"metric": "failed_checks", "value": len(failing), "threshold": 0, "comparator": "<="},
            "coverage": gate["coverage"],
            "findings": [{"where": ", ".join(c["objects"][:3]) or gate["gate"], "what": c["say"], "severity": "error", "key": c["key"],
                          "measure": c["measure"]} for c in failing[:8]]}


def run(spec=None, gates=None):
    """Every gate asked for on the loaded scene. Returns {schema, scene, stage, scene_snapshot, pass, failed, gates[…],
    signals[…]}. The scene is left at the frame it was at."""
    spec = spec or {}
    names = [g for g in (gates or GATES)]
    unknown = [g for g in names if g not in RUN]
    if unknown:
        raise ValueError(f"unknown gate(s) {unknown}: one of {list(GATES)}")
    t0 = time.perf_counter()
    scene = bpy.context.scene
    here = scene.frame_current
    look = Look(spec)
    look.at(look.frame)
    snapshot = ss.read_state(scene)["snapshot_sha256"]
    out = []
    try:
        for g in names:
            try:
                out.append(RUN[g](look, snapshot))
            except Exception as e:      # a gate that breaks is not a gate that passes
                import traceback
                traceback.print_exc()
                out.append({"gate": g, "stage": str(spec.get("stage") or "unspecified"), "scene_snapshot": snapshot, "pass": None,
                            "checks": [check(f"{g}.error", None, "error", f"{type(e).__name__}: {e}"[:300], None, "==", say=f"the {g} gate failed to run: {type(e).__name__}: {e}"[:300])],
                            "coverage": {"complete": False, "checked": 0}, "failed": [], "ms": 0.0})
    finally:
        if scene.frame_current != here:
            scene.frame_set(here)
        bpy.context.view_layer.update()
    verdicts = [g["pass"] for g in out]
    result = {"schema": RESULT_SCHEMA, "scene": scene_name(spec), "stage": str(spec.get("stage") or "unspecified"), "frame": look.frame,
              "frames": look.frames, "scene_snapshot": snapshot, "pass": False if False in verdicts else None if None in verdicts else True,
              "failed": sorted({k for g in out for k in g["failed"]}), "gates": out, "blender": bpy.app.version_string,
              "blend": bpy.data.filepath or None, "ms": round((time.perf_counter() - t0) * 1000, 1)}
    result["signals"] = [signal(result, g) for g in out]
    return result


def job(spec):
    """A headless job's entry: {spec: the gate spec | spec_path, gates?: […]} on the file this Blender opened."""
    import json
    given = spec.get("spec")
    if given is None and spec.get("spec_path"):
        with open(spec["spec_path"]) as f:
            given = json.load(f)
    return run(given or {}, spec.get("gates"))
