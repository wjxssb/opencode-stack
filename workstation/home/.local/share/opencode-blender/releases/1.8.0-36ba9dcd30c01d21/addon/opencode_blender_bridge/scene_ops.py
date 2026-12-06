"""Typed scene operations: what a model should ask for instead of computing it by hand (2026-11-12, the user:
"相机控制 … 关键帧 … 路径动画 … 约束 … Parent / Collection 层级 … 对象合并与拆分 … 可重复执行的 Scene Operations").

The 2026-11-11 session shows why: a camera that framed nothing until its Euler angle was recomputed, parts that lost
their scale to a matrix_world assignment, 51 code edits against 42 ops edits with 11 Python failures. Each op here
does the geometry itself and adds its own checks to the edit's verification, like the ops in edit.py:

  camera            aim (look_at a point or an object), frame objects (stands where all of them are in the picture),
                    lens or field of view, clip range, which camera is the scene's
  keyframe          key a property at one or several frames (location, rotation_deg, scale, data.lens, any path)
  path_follow       move an object along a curve (given, or made from points) over a frame range
  constraint        add, change or remove a constraint
  collection        make a collection, put objects in it, move them there, take them out
  join / separate   several meshes into one; one mesh into its loose parts or its materials
  duplicate         a copy (its own uid; the original's is kept as its origin)
  proxy_character   a stand-in person: an armature with named bones and one capsule per bone, a height, a facing
  face              turn an object so that its front points at another object or a point

Every object an op names may be a name or a uid (edit.resolve_op). Runs on the main thread inside an edit's write
bracket; never called outside one.
"""
import math

import bmesh
import bpy
from mathutils import Matrix, Quaternion, Vector

from . import measure as ms
from . import runtime as rt
from . import see

LEVELS = {"camera": 1, "keyframe": 1, "face": 1, "collection": 1, "duplicate": 1, "path_follow": 2, "constraint": 2,
          "proxy_character": 2, "join": 3, "separate": 3, "mesh_repair": 3, "recipe": 3,
          "mirror_layout": 3}
ROTATION_PATHS = ("rotation_euler", "rotation_quaternion", "rotation_axis_angle", "delta_rotation_euler")
POSE_PATHS = ("location", "delta_location") + ROTATION_PATHS


def invalid(message, **details):
    return rt.OBBError("VALIDATION_FAILED", message, details or None)


def named(o):
    return {"name": o.name, "uid": rt.uid_of(o)}


def point_or_object(value):
    """(world point, object or None) of a `look_at` / `toward`: [x, y, z], or an object (the middle of its bounds,
    its parts included)."""
    if isinstance(value, (list, tuple)):
        if len(value) != 3:
            raise invalid("a point is [x, y, z]", given=list(value))
        return Vector([float(v) for v in value]), None
    o = rt._require(value)
    bpy.context.view_layer.update()
    pts = ms.points_of([o], bpy.context.evaluated_depsgraph_get())
    return ms.center(pts), o


def animated_paths(o, paths):
    """Which of `paths` have keyframes on this object (a value set there without a key is gone at the next frame)."""
    from . import scene_state as ss
    return sorted({fc.data_path for fc in ss.fcurves_of(o) if fc.data_path in paths})


def pose_guard(o, what, op, paths=POSE_PATHS):
    """An op that sets a pose on channels that are keyframed must key it, or the next frame change undoes it."""
    hit = animated_paths(o, paths)
    if hit and not op.get("keyframe") and op.get("frame") is None:
        raise invalid(f"{o.name}'s {', '.join(hit)} is keyframed: a {what} set without a key is lost at the next frame change. "
                      f"Pass keyframe:true (keys the new pose at the current frame {bpy.context.scene.frame_current}) or frame:<n>.",
                      animated=hit)
    return hit


def supersede_keys(preds, name, paths, frames):
    """A later op of the same edit keys these paths of `name` at these frames again: an earlier op's check of the
    value it wrote there no longer describes the intended end state (edit._supersede does the same for placement)."""
    for q in preds:
        if q.get("kind") == "keyframes" and q.get("object") == name and q.get("path") in paths:
            if q.get("keys"):
                q["keys"] = [k for k in q["keys"] if float(k["frame"]) not in frames]
            if q.get("absent"):         # removed first, keyed again by a later op (2026-11-12, GLM's wave re-key): not absent any more
                q["absent"] = [f for f in q["absent"] if float(f) not in frames]
    preds[:] = [q for q in preds if not (q.get("kind") == "keyframes" and q.get("object") == name and not q.get("keys") and not q.get("absent")
                                         and ("keys" in q or "absent" in q))]


def key_pose(o, op, preds, location=True):
    """Key the pose an op set at the op's frame (rotation, and location unless the op turned the object only), when
    asked or when the channels are keyframed already."""
    if not op.get("keyframe") and op.get("frame") is None:
        return None
    frame = int(op.get("frame") if op.get("frame") is not None else bpy.context.scene.frame_current)
    rot = "rotation_quaternion" if o.rotation_mode == "QUATERNION" else "rotation_axis_angle" if o.rotation_mode == "AXIS_ANGLE" else "rotation_euler"
    paths = (("location",) if location else ()) + (rot,)
    for path in paths:
        o.keyframe_insert(path, frame=frame)
    supersede_keys(preds, o.name, (*paths, "rotation_deg"), {float(frame)})
    preds.append({"kind": "keyframes", "object": o.name, "path": rot, "keys": [{"frame": frame}]})
    return frame


def aim_anchor(target):
    """What a camera tracks when it should look at an object: the object itself when its origin is its middle, else
    an empty at the middle of its bounds, parented to it (a character's origin is between its feet). The empty moves
    with the object and is reused by the next op that aims at it."""
    bpy.context.view_layer.update()
    mid = ms.center(ms.points_of([target], bpy.context.evaluated_depsgraph_get()))
    if (mid - target.matrix_world.translation).length < 0.05:
        return target
    name = f"{target.name}.aim"
    anchor = bpy.data.objects.get(name)
    if anchor is None or anchor.parent is not target:
        anchor = bpy.data.objects.new(name, None)
        anchor.empty_display_size = 0.15
        (target.users_collection[0] if target.users_collection else bpy.context.scene.collection).objects.link(anchor)
        anchor.parent = target
        anchor[rt.SEMANTIC_PROPERTY] = "aim"
        rt.ensure_identity()
    anchor.matrix_parent_inverse = Matrix.Identity(4)
    anchor.location = target.matrix_world.inverted() @ mid
    bpy.context.view_layer.update()
    return anchor


def set_world(o, location=None, rotation=None):
    """Give an object a world position and/or orientation, keeping its world scale and whatever it is parented to."""
    bpy.context.view_layer.update()
    loc, rot, scale = o.matrix_world.decompose()
    o.matrix_world = Matrix.LocRotScale(Vector(location) if location is not None else loc, rotation if rotation is not None else rot, scale)
    bpy.context.view_layer.update()


# ---- camera ---------------------------------------------------------------------------------------------------------------
def op_camera(o, preds, ctx):
    scene = bpy.context.scene
    made = False
    if o.get("target") is not None:
        cam = rt._require(o["target"])
    elif scene.camera is not None and not o.get("name"):
        cam = scene.camera
    else:
        name = o.get("name") or "Camera"
        if bpy.data.objects.get(name) is not None:
            cam = bpy.data.objects[name]
        else:
            cam = bpy.data.objects.new(name, bpy.data.cameras.new(name))
            scene.collection.objects.link(cam)
            cam.location = (0.0, -6.0, 1.6)
            made = True
            rt.ensure_identity()
    if cam.type != "CAMERA":
        raise invalid(f"{cam.name} is a {cam.type}, not a camera")
    d = cam.data
    if o.get("type"):
        d.type = str(o["type"]).upper()
    if o.get("sensor_width") is not None:
        d.sensor_width = float(o["sensor_width"])
    if o.get("lens") is not None:
        d.lens = float(o["lens"])
        preds.append({"kind": "prop", "object": cam.name, "path": "data.lens", "equals": float(o["lens"]), "tol": 1e-3})
    elif o.get("fov_deg") is not None:
        fov = float(o["fov_deg"])
        if not 1.0 <= fov <= 175.0:
            raise invalid("fov_deg is the camera's field of view in degrees, 1 to 175", given=fov)
        d.angle = math.radians(fov)       # along the sensor's fitted side: the wider side of the picture
        preds.append({"kind": "prop", "object": cam.name, "path": "data.angle", "equals": math.radians(fov), "tol": 1e-4})
    if o.get("clip") is not None:
        near, far = (float(v) for v in o["clip"])
        if not 0 < near < far:
            raise invalid("clip is [start, end] with 0 < start < end", given=list(o["clip"]))
        d.clip_start, d.clip_end = near, far
        preds.append({"kind": "prop", "object": cam.name, "path": "data.clip_start", "equals": near, "tol": 1e-5})
        preds.append({"kind": "prop", "object": cam.name, "path": "data.clip_end", "equals": far, "tol": 1e-4})
    posing = any(o.get(k) is not None for k in ("location", "look_at", "frame_objects"))
    if posing:
        pose_guard(cam, "camera pose", o)
    if o.get("location") is not None:
        set_world(cam, location=[float(v) for v in o["location"]])
    notes = ctx.setdefault("notes", [])
    result = {"camera": cam.name, "uid": rt.uid_of(cam), **({"created": True} if made else {})}
    aim = aim_object = None
    if o.get("look_at") is not None:
        aim, aim_object = point_or_object(o["look_at"])
    subjects = [rt._require(x) for x in (o.get("frame_objects") or [])]
    if subjects:
        bpy.context.view_layer.update()
        dg = bpy.context.evaluated_depsgraph_get()
        pts = ms.points_of(subjects, dg)
        if aim is None:
            aim = ms.center(pts)
        pos = cam.matrix_world.translation.copy()
        if o.get("view") is not None:
            view = str(o["view"]).lower()
            if view not in ms.VIEW_DIRECTIONS:
                raise invalid(f"unknown view '{o['view']}'", valid=sorted(ms.VIEW_DIRECTIONS))
            forward = Vector(ms.VIEW_DIRECTIONS[view]).normalized()
        elif o.get("from_direction") is not None:
            forward = -Vector([float(v) for v in o["from_direction"]])
            if forward.length < 1e-9:
                raise invalid("from_direction is the direction from the subject to the camera, [x, y, z], not zero")
            forward.normalize()
        elif (aim - pos).length > 1e-6:
            forward = (aim - pos).normalized()      # from where the camera stands now
        else:
            forward = Vector(ms.VIEW_DIRECTIONS["iso"]).normalized()
        margin = float(o.get("margin", 0.08))
        if not 0 <= margin < 0.45:
            raise invalid("margin is the share of the picture left free on each side, 0 to 0.45", given=margin)
        dist, ortho_scale = ms.fit_distance(scene, cam, pts, aim, forward, margin)
        if ortho_scale is not None:
            d.ortho_scale = ortho_scale
        for _ in range(12):     # the fit ignores lens shift: measured, and stepped back until every point is in
            set_world(cam, location=aim - forward * dist, rotation=ms.look_rotation(aim - forward * dist, aim, float(o.get("roll_deg") or 0.0)))
            reach = dist + max((Vector(p) - aim).dot(forward) for p in pts)
            if reach > d.clip_end * 0.98:
                d.clip_end = round(reach * 1.5, 3)
                notes.append(f"op #{ctx.get('index', 0)}: {cam.name}'s clip end was raised to {d.clip_end} m so the framed objects are inside it")
            if ms.framing(scene, cam, pts)["fraction"] >= 1.0:
                break
            dist *= 1.1
            if ortho_scale is not None:
                d.ortho_scale *= 1.1
        result.update({"framed": [x.name for x in subjects], "distance": rt._r(dist), "margin": margin})
        preds.append({"kind": "in_frame", "camera": cam.name, "objects": [x.name for x in subjects], "min_fraction": 1.0})
    elif aim is not None:
        pos = cam.matrix_world.translation.copy()
        q = ms.look_rotation(pos, aim, float(o.get("roll_deg") or 0.0))
        if q is None:
            raise invalid(f"{cam.name} stands on the point it should look at: move it first (location), or give frame_objects")
        set_world(cam, rotation=q)
    if aim is not None:
        result["looks_at"] = aim_object.name if aim_object is not None else rt._vec(aim)
        # with constraints on the camera the check measures what they leave of the aim: one that overrides it refutes it
        preds.append({"kind": "aims_at", "object": cam.name, **({"toward": aim_object.name} if aim_object is not None and not subjects else {"point": ms.vec(aim)}),
                      "max_angle_deg": 0.5})
        if cam.constraints:
            notes.append(f"op #{ctx.get('index', 0)}: {cam.name} has constraints ({', '.join(c.type for c in cam.constraints)}) that also drive it; "
                         "the aim check measures the result with them")
    if made or o.get("active") or (scene.camera is None and o.get("active") is not False):
        scene.camera = cam
        preds.append({"kind": "expr", "expr": f"bpy.context.scene.camera is not None and bpy.context.scene.camera.name == {cam.name!r}"})
    frame = key_pose(cam, o, preds) if posing else None
    bpy.context.view_layer.update()
    tx, ty, ortho = ms.frame_tangents(scene, cam)
    result.update({"location": rt._vec(cam.matrix_world.translation), "forward": rt._vec(ms.world_forward(cam)), "lens_mm": rt._r(d.lens),
                   "fov_deg": None if ortho else [rt._r(math.degrees(2 * math.atan(tx)), 3), rt._r(math.degrees(2 * math.atan(ty)), 3)],
                   "clip": [rt._r(d.clip_start), rt._r(d.clip_end)], "active": scene.camera is cam,
                   **({"keyed_at": frame} if frame is not None else {})})
    return result


# ---- keyframes ------------------------------------------------------------------------------------------------------------
def key_owner(obj, path):
    """(the data-block that owns the property, the path on it, degrees?) for an object and a path as a model writes it."""
    deg = False
    if path == "rotation_deg":
        if obj.rotation_mode in ("QUATERNION", "AXIS_ANGLE"):
            raise invalid(f"{obj.name} rotates by {obj.rotation_mode}: key rotation_quaternion / rotation_axis_angle, or set its rotation_mode to XYZ first")
        path, deg = "rotation_euler", True
    if path.startswith("data."):
        if obj.data is None:
            raise invalid(f"{obj.name} has no data to key {path} on")
        return obj.data, path[5:], deg
    return obj, path, deg


def op_keyframe(o, preds, ctx):
    obj = rt._require(o["target"])
    if not o.get("path"):
        raise invalid("keyframe needs path: location | rotation_deg | scale | data.lens | any animatable property path")
    owner, path, deg = key_owner(obj, str(o["path"]))
    keys = o.get("keys") or [{"frame": o.get("frame"), "value": o.get("value"), "interpolation": o.get("interpolation")}]
    index = int(o.get("index", -1))
    done, removed = [], []
    for k in keys:
        if k.get("frame") is None:
            raise invalid("every key needs a frame", key=k)
        frame = float(k["frame"])
        if o.get("remove") or k.get("remove"):
            try:
                owner.keyframe_delete(path, index=index, frame=frame)
            except RuntimeError as e:
                raise invalid(f"no key to remove on {obj.name} {o['path']} at frame {frame:g}: {e}")
            removed.append(frame)
            continue
        value = k.get("value")
        if value is not None:
            if deg:
                value = [math.radians(float(v)) for v in value] if isinstance(value, (list, tuple)) else math.radians(float(value))
            try:
                current = owner.path_resolve(path)
            except ValueError:
                raise rt.OBBError("BPY_API_MISMATCH", f"{type(owner).__name__} has no property '{path}'",
                                  {"closest": rt._close(path, [p.identifier for p in owner.bl_rna.properties], 6)}, rt.NEXT_ACTION["BPY_API_MISMATCH"])
            if index >= 0 and hasattr(current, "__len__"):
                current[index] = float(value[index] if isinstance(value, (list, tuple)) else value)
            else:
                from . import edit as ed
                ed._set_rna(owner, path, value)
        try:
            ok = owner.keyframe_insert(path, index=index, frame=frame)
        except (TypeError, RuntimeError) as e:
            raise invalid(f"{obj.name} {o['path']} cannot be keyed: {e}")
        if not ok:
            raise invalid(f"{obj.name} {o['path']} cannot be keyed (keyframe_insert returned False)")
        done.append({"frame": frame, **({"value": k["value"]} if k.get("value") is not None else {}),
                     "interpolation": str(k.get("interpolation") or o.get("interpolation") or "").upper() or None})
    from . import scene_state as ss
    curves = [fc for fc in ss.fcurves_of(owner) if fc.data_path == path and (index < 0 or fc.array_index == index)]
    for k in done:
        if k["interpolation"]:
            for fc in curves:
                for kp in fc.keyframe_points:
                    if abs(kp.co[0] - k["frame"]) < 1e-3:
                        try:
                            kp.interpolation = k["interpolation"]
                        except TypeError:
                            raise invalid(f"unknown interpolation '{k['interpolation']}'", valid=["BEZIER", "LINEAR", "CONSTANT"])
    for fc in curves:
        fc.update()
    scene = bpy.context.scene
    scene.frame_set(scene.frame_current)        # the object shows its value at the frame the scene is at, not the last key written
    supersede_keys(preds, obj.name, (str(o["path"]),), {k["frame"] for k in done} | set(removed))
    if done:
        preds.append({"kind": "keyframes", "object": obj.name, "path": str(o["path"]), "index": index,
                      "keys": [{"frame": k["frame"], **({"value": k["value"]} if "value" in k else {})} for k in done], "tol": float(o.get("tol", 1e-4))})
    if removed:
        preds.append({"kind": "keyframes", "object": obj.name, "path": str(o["path"]), "index": index, "absent": removed})
    span = [min(fc.range()[0] for fc in curves), max(fc.range()[1] for fc in curves)] if curves else None
    return {"keyframed": obj.name, "uid": rt.uid_of(obj), "path": str(o["path"]), "frames": [k["frame"] for k in done],
            **({"removed": removed} if removed else {}), "channels": len(curves), "range": [rt._r(v) for v in span] if span else None}


# ---- constraints ----------------------------------------------------------------------------------------------------------
TRACK_AXIS = {"-Z": "TRACK_NEGATIVE_Z", "Z": "TRACK_Z", "-Y": "TRACK_NEGATIVE_Y", "Y": "TRACK_Y", "-X": "TRACK_NEGATIVE_X", "X": "TRACK_X"}
FORWARD_AXIS = {"-Z": "TRACK_NEGATIVE_Z", "Z": "FORWARD_Z", "-Y": "TRACK_NEGATIVE_Y", "Y": "FORWARD_Y", "-X": "TRACK_NEGATIVE_X", "X": "FORWARD_X"}


def new_constraint(obj, ctype, name=None):
    try:
        c = obj.constraints.new(str(ctype).upper())
    except TypeError as e:
        m = rt._ENUM.search(str(e))
        raise rt.OBBError("BPY_API_MISMATCH", f"no constraint type '{ctype}'",
                          {"valid": [v.strip(" '") for v in m.group(2).split(",")] if m else None}, rt.NEXT_ACTION["BPY_API_MISMATCH"])
    if name:
        c.name = str(name)
    return c


def aim_axes(obj, c):
    """A tracking constraint points the object's own front at its target (a camera's -Z with +Y up)."""
    axis = ms.forward_axis(obj)
    if c.type in ("TRACK_TO", "DAMPED_TRACK", "LOCKED_TRACK") and hasattr(c, "track_axis"):
        c.track_axis = TRACK_AXIS[axis]
    if c.type == "TRACK_TO":
        c.up_axis = "UP_Y" if axis in ("-Z", "Z") else "UP_Z"


def op_constraint(o, preds, ctx):
    from . import edit as ed
    obj = rt._require(o["target"])
    action = str(o.get("action") or ("remove" if o.get("remove") else "add")).lower()
    if action == "add":
        if not o.get("type"):
            raise invalid("constraint add needs type (TRACK_TO, COPY_LOCATION, FOLLOW_PATH, LIMIT_DISTANCE, CHILD_OF, …)")
        c = new_constraint(obj, o["type"], o.get("name"))
        aim_axes(obj, c)
        to = rt._require(o["to"]) if o.get("to") is not None else None
        if to is not None:
            if not hasattr(c, "target"):
                raise invalid(f"a {c.type} constraint has no target")
            c.target = to
        if o.get("subtarget"):
            c.subtarget = str(o["subtarget"])
        for k, v in (o.get("props") or {}).items():
            if isinstance(v, (str, dict)) and k in ("target", "object", "pole_target") and rt._obj(v) is not None:
                v = rt._obj(v)
            ed._set_rna(c, k, v)
        if o.get("influence") is not None:
            c.influence = float(o["influence"])
        bpy.context.view_layer.update()
        preds.append({"kind": "constraint", "object": obj.name, "name": c.name, "type": c.type, **({"target": to.name} if to is not None else {})})
        return {"constraint": c.name, "type": c.type, "on": obj.name, "uid": rt.uid_of(obj),
                **({"target": to.name, "target_uid": rt.uid_of(to)} if to is not None else {}), "valid": bool(c.is_valid)}
    found = [c for c in obj.constraints if (o.get("name") and c.name == o["name"]) or (not o.get("name") and o.get("type") and c.type == str(o["type"]).upper())]
    if not found:
        raise invalid(f"{obj.name} has no constraint {o.get('name') or o.get('type')!r}", have=[{"name": c.name, "type": c.type} for c in obj.constraints])
    if len(found) > 1 and not o.get("all"):
        raise invalid(f"{obj.name} has {len(found)} {found[0].type} constraints: name one, or pass all:true", have=[c.name for c in found])
    if action == "remove":
        names = [c.name for c in found]
        keep = bool(o.get("keep_transform"))       # stay where the constraint held it
        if keep:
            bpy.context.view_layer.update()
            world = obj.matrix_world.copy()
        for c in found:
            obj.constraints.remove(c)
        if keep:
            obj.matrix_world = world
        bpy.context.view_layer.update()
        for n in names:
            preds.append({"kind": "constraint", "object": obj.name, "name": n, "absent": True})
        return {"constraint_removed": names, "on": obj.name, "uid": rt.uid_of(obj)}
    if action == "set":
        c = found[0]
        if o.get("to") is not None:
            c.target = rt._require(o["to"])
        if o.get("enabled") is not None:
            c.mute = not bool(o["enabled"])
        if o.get("influence") is not None:
            c.influence = float(o["influence"])
        for k, v in (o.get("props") or {}).items():
            ed._set_rna(c, k, v)
        bpy.context.view_layer.update()
        preds.append({"kind": "constraint", "object": obj.name, "name": c.name, "type": c.type,
                      **({"target": c.target.name} if getattr(c, "target", None) is not None else {}),
                      **({"enabled": bool(o["enabled"])} if o.get("enabled") is not None else {})})
        return {"constraint": c.name, "type": c.type, "on": obj.name, "uid": rt.uid_of(obj), "enabled": not c.mute}
    raise invalid(f"unknown constraint action '{action}'", valid=["add", "set", "remove"])


# ---- a path to follow -----------------------------------------------------------------------------------------------------
def make_path(name, points, closed=False, collection=None):
    """A curve object through world points: straight between two, a smooth Bezier through more."""
    pts = [Vector([float(v) for v in p]) for p in points]
    if len(pts) < 2:
        raise invalid("a path needs at least two points")
    data = bpy.data.curves.new(name, "CURVE")
    data.dimensions = "3D"
    data.resolution_u = 24
    if len(pts) == 2:
        spline = data.splines.new("POLY")
        spline.points.add(1)
        for sp, p in zip(spline.points, pts):
            sp.co = (p.x, p.y, p.z, 1.0)
    else:
        spline = data.splines.new("BEZIER")
        spline.bezier_points.add(len(pts) - 1)
        for bp, p in zip(spline.bezier_points, pts):
            bp.co = p
            bp.handle_left_type = bp.handle_right_type = "AUTO"
    spline.use_cyclic_u = bool(closed)
    data.use_path = True
    obj = bpy.data.objects.new(name, data)
    (collection or bpy.context.scene.collection).objects.link(obj)
    obj[rt.SEMANTIC_PROPERTY] = "path"
    return obj


def op_path_follow(o, preds, ctx):
    scene = bpy.context.scene
    obj = rt._require(o["target"])
    frames = o.get("frames") or [scene.frame_start, scene.frame_end]
    start, end = int(frames[0]), int(frames[1])
    if end <= start:
        raise invalid("frames is [start, end] with end after start", given=list(frames))
    made = None
    if isinstance(o.get("path"), (list, tuple)) or o.get("points"):
        name = o.get("path_name") or f"{obj.name}.path"
        if bpy.data.objects.get(name) is not None:
            raise rt.OBBError("NAME_TAKEN", f"an object named '{name}' already exists", {"name": name},
                              "Give path_name, or pass the existing curve as path.")
        curve = made = make_path(name, o.get("points") or o["path"], bool(o.get("closed")), obj.users_collection[0] if obj.users_collection else None)
        rt.ensure_identity()
    elif o.get("path") is not None:
        curve = rt._require(o["path"])
    else:
        raise invalid("path_follow needs path (a curve object) or points ([[x,y,z], …])")
    if curve.type != "CURVE":
        raise invalid(f"{curve.name} is a {curve.type}, not a curve")
    for c in [c for c in obj.constraints if c.type == "FOLLOW_PATH"]:
        obj.constraints.remove(c)       # one path at a time: a second would add its offset to the first
    aim, aim_object = point_or_object(o["look_at"]) if o.get("look_at") is not None else (None, None)
    follow = bool(o.get("follow", aim is None and obj.type != "CAMERA"))
    con = new_constraint(obj, "FOLLOW_PATH", o.get("name") or "FollowPath")
    con.target = curve
    con.use_fixed_location = True
    con.use_curve_follow = follow
    con.forward_axis = FORWARD_AXIS[ms.forward_axis(obj)]
    con.up_axis = "UP_Y" if ms.forward_axis(obj) in ("-Z", "Z") else "UP_Z"
    # what the object is offset by from the path: nothing (its own location would be added to the path's)
    was = rt._vec(obj.location)
    obj.location = (0.0, 0.0, 0.0)
    if follow:
        obj.rotation_euler = (0.0, 0.0, 0.0)
    for frame, factor in ((start, 0.0), (end, 1.0)):
        con.offset_factor = factor
        con.keyframe_insert("offset_factor", frame=frame)
    from . import scene_state as ss
    for fc in ss.fcurves_of(obj):
        if fc.data_path == f'constraints["{con.name}"].offset_factor':
            for kp in fc.keyframe_points:
                kp.interpolation = str(o.get("interpolation") or "LINEAR").upper()
            fc.update()
    result = {"follows": obj.name, "uid": rt.uid_of(obj), "path": curve.name, "path_uid": rt.uid_of(curve), "frames": [start, end],
              "constraint": con.name, "follow_direction": follow, "location_was": was, **({"path_created": True} if made else {})}
    if aim is not None:
        target = aim_anchor(aim_object) if aim_object is not None else None
        if target is None:
            target = bpy.data.objects.new(f"{obj.name}.aim", None)
            target.empty_display_size = 0.2
            (obj.users_collection[0] if obj.users_collection else scene.collection).objects.link(target)
            target.location = aim
            target[rt.SEMANTIC_PROPERTY] = "aim"
            rt.ensure_identity()
        for c in [c for c in obj.constraints if c.type == "TRACK_TO"]:
            obj.constraints.remove(c)
        track = new_constraint(obj, "TRACK_TO", "LookAt")
        track.target = target
        aim_axes(obj, track)
        result.update({"looks_at": target.name, "looks_at_uid": rt.uid_of(target),
                       **({"looks_at_object": aim_object.name} if aim_object is not None and target is not aim_object else {})})
        preds.append({"kind": "constraint", "object": obj.name, "name": track.name, "type": "TRACK_TO", "target": target.name})
    scene.frame_set(scene.frame_current)
    bpy.context.view_layer.update()
    try:
        length = sum(s.calc_length() for s in curve.data.splines) * max(abs(v) for v in curve.matrix_world.to_scale())
        result.update({"length_m": rt._r(length), "speed_m_per_frame": rt._r(length / (end - start))})
    except Exception:
        pass
    preds.append({"kind": "constraint", "object": obj.name, "name": con.name, "type": "FOLLOW_PATH", "target": curve.name})
    preds.append({"kind": "on_path", "object": obj.name, "curve": curve.name, "frames": [start, end], "tol": float(o.get("tol", 0.02))})
    return result


# ---- collections ----------------------------------------------------------------------------------------------------------
def collection_named(name, parent=None, create=True):
    coll = bpy.data.collections.get(name)
    if coll is None:
        if not create:
            raise invalid(f"no collection named '{name}'", closest=rt._close(name, [c.name for c in bpy.data.collections]))
        coll = bpy.data.collections.new(name)
    scene_root = bpy.context.scene.collection
    in_scene = any(c is coll for c in scene_root.children_recursive)
    if parent:
        home = collection_named(str(parent))
        if not any(c is coll for c in home.children):
            for other in [scene_root, *bpy.data.collections]:       # one place in the tree: under the parent asked for
                if any(c is coll for c in other.children):
                    other.children.unlink(coll)
            try:
                home.children.link(coll)
            except RuntimeError as e:
                raise invalid(f"cannot put collection {coll.name} under {home.name}: {e}")
    elif not in_scene:
        scene_root.children.link(coll)
    return coll


def op_collection(o, preds, ctx):
    if not o.get("name"):
        raise invalid("collection needs name")
    action = str(o.get("action") or "link").lower()
    objects = [rt._require(x) for x in (o.get("objects") or [])]
    if action in ("link", "move", "create"):
        coll = collection_named(str(o["name"]), o.get("parent"))
        for obj in objects:
            if action == "move":
                for c in list(obj.users_collection):
                    if c is not coll:
                        c.objects.unlink(obj)
            if not any(x is obj for x in coll.objects):
                coll.objects.link(obj)
            preds.append({"kind": "in_collection", "object": obj.name, "collection": coll.name, **({"only": True} if action == "move" else {})})
        for key in ("hide_render", "hide_viewport"):
            if o.get(key) is not None:
                setattr(coll, key, bool(o[key]))
        preds.append({"kind": "expr", "expr": f"bpy.data.collections.get({coll.name!r}) is not None"})
        return {"collection": coll.name, "action": action, "objects": [named(x) for x in objects], "holds": len(coll.objects)}
    coll = collection_named(str(o["name"]), create=False)
    if action == "unlink":
        scene_root = bpy.context.scene.collection
        for obj in objects:
            if any(x is obj for x in coll.objects):
                coll.objects.unlink(obj)
            if not obj.users_collection:
                scene_root.objects.link(obj)        # an object in no collection is in no scene: it stays in this one
            preds.append({"kind": "in_collection", "object": obj.name, "collection": coll.name, "absent": True})
        return {"collection": coll.name, "action": action, "objects": [named(x) for x in objects], "holds": len(coll.objects)}
    if action == "remove":
        if len(coll.objects) or len(coll.children):
            raise invalid(f"collection {coll.name} still holds {len(coll.objects)} object(s) and {len(coll.children)} collection(s): "
                          "move them out first (collection action:move into another), or delete the objects")
        name = coll.name
        bpy.data.collections.remove(coll)
        preds.append({"kind": "expr", "expr": f"bpy.data.collections.get({name!r}) is None"})
        return {"collection_removed": name}
    raise invalid(f"unknown collection action '{action}'", valid=["link", "move", "unlink", "remove"])


# ---- join, separate, duplicate ------------------------------------------------------------------------------------------------
def object_override(active, selected):
    return {**see.view3d_override(), "active_object": active, "object": active, "selected_objects": selected,
            "selected_editable_objects": selected}


def op_join(o, preds, ctx):
    objs = [rt._require(x) for x in (o.get("targets") or [])]
    into = rt._require(o["into"]) if o.get("into") is not None else (objs[0] if objs else None)
    if into is None:
        raise invalid("join needs targets (two or more objects) and optionally into (the one that stays)")
    objs = [into] + [x for x in objs if x is not into]
    if len(objs) < 2:
        raise invalid("join needs two or more objects")
    kinds = {x.type for x in objs}
    if len(kinds) != 1 or into.type not in ("MESH", "CURVE", "ARMATURE"):
        raise invalid(f"join takes objects of one kind (mesh, curve or armature), got {sorted(kinds)}")
    verts = sum(len(x.data.vertices) for x in objs) if into.type == "MESH" else None
    faces = sum(len(x.data.polygons) for x in objs) if into.type == "MESH" else None
    gone = [(x.name, rt.uid_of(x)) for x in objs[1:]]
    with bpy.context.temp_override(**object_override(into, objs)):
        res = bpy.ops.object.join()
    if "FINISHED" not in res:
        raise rt.OBBError("CONTEXT_INCORRECT", f"bpy.ops.object.join returned {res}", {"context": rt._context_facts()}, rt.NEXT_ACTION["CONTEXT_INCORRECT"])
    if o.get("name"):
        into.name = str(o["name"])
    for p in preds:
        if p.get("object") in [n for n, _ in gone]:
            p["object"] = into.name
    preds.append({"kind": "exists", "object": into.name, "type": into.type})
    for n, uid in gone:
        preds.append({"kind": "absent", "uid": uid, "object": n})
    if verts is not None:
        preds.append({"kind": "mesh", "object": into.name, "verts": verts, "faces": faces})
    return {"joined": into.name, "uid": rt.uid_of(into), "absorbed": [n for n, _ in gone], "absorbed_uids": [u for _, u in gone],
            **({"verts": verts, "faces": faces} if verts is not None else {})}


def op_separate(o, preds, ctx):
    obj = rt._require(o["target"])
    if obj.type != "MESH":
        raise invalid(f"separate takes a mesh, {obj.name} is a {obj.type}")
    by = str(o.get("by") or "loose").upper()
    if by not in ("LOOSE", "MATERIAL"):
        raise invalid("separate by: loose (unconnected parts) | material", given=o.get("by"))
    before = {x.session_uid for x in bpy.data.objects}
    verts = len(obj.data.vertices)
    vl = bpy.context.view_layer
    for x in vl.objects:
        x.select_set(x is obj)
    vl.objects.active = obj
    with bpy.context.temp_override(**object_override(obj, [obj])):
        bpy.ops.object.mode_set(mode="EDIT")
        try:
            bpy.ops.mesh.select_all(action="SELECT")
            bpy.ops.mesh.separate(type=by)
        finally:
            bpy.ops.object.mode_set(mode="OBJECT")
    parts = [x for x in bpy.data.objects if x.session_uid not in before]
    rt.ensure_identity()        # a part is a copy with the original's uid: it gets its own, and names the original
    names = list(o.get("names") or [])
    for part, name in zip(sorted(parts, key=lambda x: x.name), names):
        part.name = str(name)
    everyone = [obj, *parts]
    preds.append({"kind": "exists", "object": obj.name, "type": "MESH"})
    for part in parts:
        preds.append({"kind": "exists", "object": part.name, "type": "MESH"})
    preds.append({"kind": "expr", "expr": "sum(len(bpy.data.objects[n].data.vertices) for n in " + repr([x.name for x in everyone]) + f") == {verts}"})
    if not parts:
        ctx.setdefault("notes", []).append(f"op #{ctx.get('index', 0)}: {obj.name} is one piece by {by.lower()}: nothing was separated")
    return {"separated": obj.name, "uid": rt.uid_of(obj), "by": by.lower(), "parts": [named(x) for x in sorted(parts, key=lambda x: x.name)]}


def copy_object(obj, linked, collections=None):
    new = obj.copy()
    if not linked and obj.data is not None:
        new.data = obj.data.copy()
    for coll in (collections or obj.users_collection or [bpy.context.scene.collection]):
        coll.objects.link(new)
    return new


def op_duplicate(o, preds, ctx):
    obj = rt._require(o["target"])
    count = int(o.get("count", 1))
    if not 1 <= count <= 200:
        raise invalid("count is 1 to 200", given=count)
    linked = bool(o.get("linked"))
    bpy.context.view_layer.update()
    lo, hi = rt.world_bbox(obj)
    dims = [b - a for a, b in zip(lo, hi)]
    copies = []
    names = list(o.get("names") or ([o["name"]] if o.get("name") and count == 1 else []))
    for i in range(count):
        new = copy_object(obj, linked)
        if i < len(names):
            new.name = str(names[i])
        elif o.get("name"):
            new.name = f"{o['name']}.{i + 1:03d}"
        if o.get("location") is not None and count == 1:
            new.location = [float(v) for v in o["location"]]
        if o.get("translate") is not None:
            new.location = new.location + Vector([float(v) for v in o["translate"]])
        if o.get("offset") is not None:
            new.location = new.location + Vector([float(v) for v in o["offset"]]) * (i + 1)
        if o.get("with_children"):
            stack = [(obj, new)]
            while stack:
                src, dst = stack.pop()
                for child in src.children:
                    twin = copy_object(child, linked)
                    twin.parent = dst
                    twin.parent_type, twin.parent_bone = child.parent_type, child.parent_bone
                    twin.matrix_parent_inverse = child.matrix_parent_inverse.copy()
                    stack.append((child, twin))
        copies.append(new)
    rt.ensure_identity()
    bpy.context.view_layer.update()
    for new in copies:
        preds.append({"kind": "exists", "object": new.name, "type": new.type})
        if obj.type in ms.MESHLIKE:
            preds.append({"kind": "bbox", "object": new.name, "dims": [rt._r(v, 5) for v in dims], "tol": 1e-3})
    return {"duplicated": obj.name, "uid": rt.uid_of(obj), "copies": [named(x) for x in copies], "linked": linked}


# ---- a stand-in person ----------------------------------------------------------------------------------------------------
# Joint heights and widths as shares of the body height H; the figure stands on z = 0, faces -Y, its left is +X.
# (name, parent, head, tail, capsule radius; x is for the left side: a ".L" bone is mirrored into its ".R")
SKELETON = [
    ("hips", None, (0, 0, 0.50), (0, 0, 0.58), 0.080),
    ("spine", "hips", (0, 0, 0.58), (0, 0, 0.70), 0.075),
    ("chest", "spine", (0, 0, 0.70), (0, 0, 0.83), 0.085),
    ("neck", "chest", (0, 0, 0.83), (0, 0, 0.87), 0.030),
    ("head", "neck", (0, 0, 0.87), (0, 0, 1.00), 0.062),
    ("shoulder.L", "chest", (0.02, 0, 0.80), (0.105, 0, 0.805), 0.0),
    ("upper_arm.L", "shoulder.L", (0.105, 0, 0.805), (0.150, 0, 0.640), 0.027),
    ("forearm.L", "upper_arm.L", (0.150, 0, 0.640), (0.175, -0.010, 0.490), 0.023),
    ("hand.L", "forearm.L", (0.175, -0.010, 0.490), (0.185, -0.015, 0.400), 0.019),
    ("thigh.L", "hips", (0.055, 0, 0.52), (0.055, 0, 0.285), 0.045),
    ("shin.L", "thigh.L", (0.055, 0, 0.285), (0.055, 0, 0.045), 0.034),
    ("foot.L", "shin.L", (0.055, 0.030, 0.026), (0.055, -0.105, 0.026), 0.026),
]
T_POSE_ARM = {"upper_arm.L": ((0.105, 0, 0.805), (0.275, 0, 0.805)), "forearm.L": ((0.275, 0, 0.805), (0.425, 0, 0.805)),
              "hand.L": ((0.425, 0, 0.805), (0.515, 0, 0.805))}


def skeleton(pose="a"):
    """[(name, parent, head, tail, radius)] for both sides, in shares of the height."""
    rows = []
    for name, parent, head, tail, radius in SKELETON:
        if pose == "t" and name in T_POSE_ARM:
            head, tail = T_POSE_ARM[name]
        rows.append((name, parent, head, tail, radius))
        if name.endswith(".L"):
            mirror = lambda p: (-p[0], p[1], p[2])
            rows.append((name[:-2] + ".R", parent[:-2] + ".R" if parent.endswith(".L") else parent, mirror(head), mirror(tail), radius))
    return rows


def capsule_mesh(name, length, radius, segments=12, rings=6):
    """A capsule along +Y from y = 0 to y = length (a bone's own axis), its ends rounded."""
    radius = min(radius, length / 2.0)
    bm = bmesh.new()
    bmesh.ops.create_uvsphere(bm, u_segments=segments, v_segments=rings, radius=radius, matrix=Matrix.Rotation(math.radians(-90.0), 4, "X"))
    for v in bm.verts:
        v.co.y += (length - radius) if v.co.y >= 0 else radius
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    return me


def op_proxy_character(o, preds, ctx):
    name = str(o.get("name") or "Character")
    if bpy.data.objects.get(name) is not None:
        raise rt.OBBError("NAME_TAKEN", f"an object named '{name}' already exists", {"name": name},
                          "Give the character another name; nothing was kept.")
    H = float(o.get("height", 1.75))
    if not 0.2 <= H <= 4.0:
        raise invalid("height is the character's height in metres, 0.2 to 4", given=H)
    pose = str(o.get("pose") or "a").lower()
    if pose not in ("a", "t"):
        raise invalid("pose is a (arms down) or t (arms out)", given=o.get("pose"))
    ground = Vector([float(v) for v in (o.get("location") or (0.0, 0.0, 0.0))])
    scene = bpy.context.scene
    coll = collection_named(str(o.get("collection") or name))
    rows = skeleton(pose)
    arm_data = bpy.data.armatures.new(name)
    arm = bpy.data.objects.new(name, arm_data)
    coll.objects.link(arm)
    vl = bpy.context.view_layer
    vl.update()
    for x in vl.objects:
        x.select_set(x is arm)
    vl.objects.active = arm
    with bpy.context.temp_override(**object_override(arm, [arm])):
        bpy.ops.object.mode_set(mode="EDIT")
        try:
            made = {}
            for bone, parent, head, tail, _ in rows:
                eb = arm_data.edit_bones.new(bone)
                eb.head, eb.tail = Vector(head) * H, Vector(tail) * H
                eb.roll = 0.0
                if parent:
                    eb.parent = made[parent]
                    eb.use_connect = (eb.head - made[parent].tail).length < 1e-6
                made[bone] = eb
        finally:
            bpy.ops.object.mode_set(mode="OBJECT")
    arm.location = ground
    arm[rt.SEMANTIC_PROPERTY] = "character"
    arm[ms.FORWARD_PROPERTY] = "-Y"
    arm["opencode_height"] = H
    arm.show_in_front = True
    # one material for the whole figure: its parts overlap at every joint and are one body, not objects inside each other
    body = bpy.data.materials.new(f"{name}.body")
    colour = [float(v) for v in (o.get("color") or (0.8, 0.8, 0.8))][:3]
    body.diffuse_color = (*colour, 1.0)
    parts = []
    for bone, _parent, head, tail, radius in rows:
        if radius <= 0:
            continue
        b = arm_data.bones[bone]
        part = bpy.data.objects.new(f"{name}.{bone}", capsule_mesh(f"{name}.{bone}", b.length, radius * H))
        coll.objects.link(part)
        part.parent = arm
        part.parent_type = "BONE"
        part.parent_bone = bone
        # a bone's child sits at the bone's tail, in the bone's own axes: the capsule starts at the head
        part.matrix_parent_inverse = Matrix.Identity(4)
        part.location = (0.0, -b.length, 0.0)
        part.data.materials.append(body)
        part[rt.SEMANTIC_PROPERTY] = "character_part"
        parts.append(part)
    facing = float(o.get("facing_deg") or 0.0)
    arm.rotation_euler = (0.0, 0.0, math.radians(facing))
    vl.update()
    toward = None
    if o.get("toward") is not None:
        point, toward = point_or_object(o["toward"])
        turn_toward(arm, point, "-Y", True)
        vl.update()
    rt.ensure_identity()
    forward = ms.world_forward(arm)
    everyone = [arm.name] + [p.name for p in parts]
    preds.append({"kind": "exists", "object": arm.name, "type": "ARMATURE"})
    preds.append({"kind": "bones", "object": arm.name, "names": [r[0] for r in rows]})
    preds.append({"kind": "assembly_bbox", "objects": everyone, "min": [None, None, rt._r(ground.z)], "dims": [None, None, rt._r(H)], "tol": round(0.02 * H, 4)})
    preds.append({"kind": "faces", "object": arm.name, "yaw_only": True, "max_angle_deg": 0.5,
                  **({"toward": toward.name} if toward is not None else {"point": ms.vec(point)} if o.get("toward") is not None
                     else {"direction": [rt._r(math.sin(math.radians(facing))), rt._r(-math.cos(math.radians(facing))), 0.0]})})
    return {"character": arm.name, "uid": rt.uid_of(arm), "height": H, "location": rt._vec(ground), "forward": rt._vec(forward),
            "forward_axis": "-Y", "facing_deg": rt._r(math.degrees(math.atan2(forward.x, -forward.y)), 3), "collection": coll.name,
            "bones": [r[0] for r in rows], "parts": [{**named(p), "bone": p.parent_bone} for p in parts]}


# ---- facing ---------------------------------------------------------------------------------------------------------------
def turn_toward(obj, point, axis=None, yaw_only=True, direction=None):
    """Turn the object about its own origin so that its front points at `point` (or along `direction`). Returns the
    degrees it turned."""
    bpy.context.view_layer.update()
    loc, rot, scale = obj.matrix_world.decompose()
    front = (rot @ Vector(ms.AXES[(axis or ms.forward_axis(obj)).upper()])).normalized()
    want = Vector(direction) if direction is not None else Vector(point) - loc
    if yaw_only:
        want.z = 0.0
        flat = Vector((front.x, front.y, 0.0))
        if want.length < 1e-9:
            raise invalid(f"{obj.name} stands on (or straight under) what it should face: no direction to turn to")
        if flat.length < 1e-6:
            raise invalid(f"{obj.name}'s front points straight up or down: yaw alone cannot turn it to a target; pass yaw_only:false")
        delta = math.atan2(want.y, want.x) - math.atan2(flat.y, flat.x)
        delta = (delta + math.pi) % (2 * math.pi) - math.pi
        turn = Quaternion((0.0, 0.0, 1.0), delta)
    else:
        if want.length < 1e-9:
            raise invalid(f"{obj.name} stands on what it should face: no direction to turn to")
        turn = front.rotation_difference(want.normalized())
        delta = turn.angle
    obj.matrix_world = Matrix.LocRotScale(loc, turn @ rot, scale)
    bpy.context.view_layer.update()
    return math.degrees(delta)


def op_face(o, preds, ctx):
    obj = rt._require(o["target"])
    axis = str(o.get("axis") or ms.forward_axis(obj)).upper()
    if axis not in ms.AXES:
        raise invalid(f"axis is the object's own front axis: one of {sorted(ms.AXES)}", given=o.get("axis"))
    yaw_only = bool(o.get("yaw_only", obj.type not in ("CAMERA", "LIGHT")))
    pose_guard(obj, "facing", o, ROTATION_PATHS)
    target = None
    if o.get("direction") is not None:
        direction = [float(v) for v in o["direction"]]
        turned = turn_toward(obj, None, axis, yaw_only, direction=direction)
        where = {"direction": direction}
    elif o.get("toward") is not None or o.get("point") is not None:
        point, target = point_or_object(o["toward"] if o.get("toward") is not None else o["point"])
        turned = turn_toward(obj, point, axis, yaw_only)
        where = {"toward": target.name} if target is not None else {"point": ms.vec(point)}
    else:
        raise invalid("face needs toward (an object or [x,y,z]) or direction ([x,y,z])")
    if o.get("axis"):
        obj[ms.FORWARD_PROPERTY] = axis         # said once, known after: which side of this object is its front
    frame = key_pose(obj, o, preds, location=False)
    preds.append({"kind": "faces", "object": obj.name, "axis": axis, "yaw_only": yaw_only, "max_angle_deg": 0.5, **where})
    return {"faced": obj.name, "uid": rt.uid_of(obj), **where, **({"toward_uid": rt.uid_of(target)} if target is not None else {}),
            "axis": axis, "yaw_only": yaw_only, "turned_deg": rt._r(turned, 3), "forward": rt._vec(ms.world_forward(obj, axis)),
            **({"keyed_at": frame} if frame is not None else {})}


MESH_REPAIRS = ("normals_outward", "fill_holes", "merge_doubles", "delete_loose")


def op_mesh_repair(o, preds, ctx):
    """The minimal repairs of a mesh's topology, each doing one thing and nothing else (2026-11-12: with no typed way
    to turn normals outward or close a hole, a model applied Solidify modifiers: the gate held, the mesh was no longer
    the one that was modelled):
      normals_outward   every face's winding made consistent and outward; no vertex, edge or face is added or moved
      fill_holes        each open boundary loop gets a face (wound like its neighbours); no vertex is added or moved
      merge_doubles     vertices closer than `distance` (default 0.1 mm) become one; degenerate faces and edges dissolve
      delete_loose      vertices without an edge and edges without a face are removed"""
    import bmesh
    obj = rt._require(o["target"])
    if obj.type != "MESH" or obj.data is None:
        raise invalid(f"mesh_repair works on a mesh object; {obj.name} is a {obj.type}")
    action = str(o.get("action") or "").lower()
    if action not in MESH_REPAIRS:
        raise invalid(f"mesh_repair needs action: {' | '.join(MESH_REPAIRS)}", given=o.get("action"))
    me = obj.data
    bm = bmesh.new()
    try:
        bm.from_mesh(me)
        before = {"verts": len(bm.verts), "edges": len(bm.edges), "faces": len(bm.faces)}
        made = 0
        if action == "normals_outward":
            bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
        elif action == "fill_holes":
            boundary = [e for e in bm.edges if e.is_boundary]
            if not boundary:
                raise invalid(f"{obj.name} has no open boundary to fill")
            new = bmesh.ops.holes_fill(bm, edges=boundary, sides=int(o.get("sides", 0)))["faces"]
            made = len(new)
            if not made:
                raise invalid(f"{obj.name}: the open edges do not form a loop that one face closes", open_edges=len(boundary))
            for f in new:           # wound like the face on the other side of one of its edges, not by a global guess
                for loop in f.loops:
                    other = [l for l in loop.edge.link_loops if l.face is not f]
                    if other:
                        if other[0].vert is loop.vert:      # both walk the shared edge the same way: this one is inside out
                            f.normal_flip()
                        break
        elif action == "merge_doubles":
            bmesh.ops.remove_doubles(bm, verts=bm.verts[:], dist=float(o.get("distance", 1e-4)))
            bmesh.ops.dissolve_degenerate(bm, dist=1e-6, edges=bm.edges[:])
        else:
            edges = [e for e in bm.edges if not e.link_faces]
            if edges:
                bmesh.ops.delete(bm, geom=edges, context="EDGES")
            verts = [v for v in bm.verts if not v.link_edges]
            if verts:
                bmesh.ops.delete(bm, geom=verts, context="VERTS")
        bm.normal_update()
        after = {"verts": len(bm.verts), "edges": len(bm.edges), "faces": len(bm.faces)}
        bm.to_mesh(me)
    finally:
        bm.free()
    me.update()
    bpy.context.view_layer.update()
    preds.append({"kind": "mesh", "object": obj.name, "verts": after["verts"], "faces": after["faces"]})
    return {"repaired": obj.name, "uid": rt.uid_of(obj), "action": action, "before": before, "after": after, **({"faces_made": made} if made else {})}


# ---- recipes: furniture made of its parts ----------------------------------------------------------------------------
# 2026-11-12, Test A: GLM built a table and two chairs as solid boxes; a photographed table is a thin top on four legs,
# and no repair could reach its silhouette. A recipe makes the parts; on an existing box it is the repair: the object
# keeps its uid, name, place and outer box, its own mesh becomes the top (or seat), the other parts become its children.
RECIPES = ("table", "desk", "bench", "stool", "chair")


def box_mesh(name, lo, hi):
    (lx, ly, lz), (hx, hy, hz) = lo, hi
    verts = [(x, y, z) for x in (lx, hx) for y in (ly, hy) for z in (lz, hz)]
    faces = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]       # all outward
    me = bpy.data.meshes.new(name)
    me.from_pydata(verts, [], faces)
    me.validate()
    me.update()
    return me


def recipe_parts(kind, lo, hi, back="+y", leg=None, top=None, seat_height=None, inset=None):
    """[(part name, lo, hi)] in the object's own axes; the first is the object itself (top or seat). `leg` (side of a
    square leg), `top` (thickness of the top or seat) and `seat_height` (a chair's seat above its lowest point) in metres
    override the proportions."""
    (lx, ly, lz), (hx, hy, hz) = lo, hi
    W, D, H = hx - lx, hy - ly, hz - lz
    leg = float(leg) if leg else max(0.02, min(0.08, 0.08 * min(W, D)))
    if not 0.005 <= leg <= 0.5 * min(W, D):
        raise invalid(f"leg {leg:g} m does not fit a box of {W:.3f} x {D:.3f} m")
    ins = float(inset) if inset else 0.0          # how far the legs stand in from the sides (the vision draft measures it)
    if not 0.0 <= ins <= 0.5 * min(W, D) - leg:
        raise invalid(f"inset {ins:g} m leaves no room for legs of {leg:g} m in a box of {W:.3f} x {D:.3f} m")
    if kind == "chair":
        seat_top = lz + (float(seat_height) if seat_height else (0.55 * H if H > 0.6 else 0.9 * H))
        if not lz < seat_top <= hz:
            raise invalid(f"seat_height must be within the chair's height ({H:.3f} m)")
        t = float(top) if top else max(0.02, min(0.05, 0.05 * H))
        top = ("seat", (lx, ly, seat_top - t), (hx, hy, seat_top))
        under = seat_top - t
    else:
        t = float(top) if top else max(0.02, min(0.06, 0.06 * H))
        if not 0.002 <= t < H:
            raise invalid(f"top {t:g} m must be thinner than the object ({H:.3f} m)")
        top = ("seat" if kind == "stool" else "top", (lx, ly, hz - t), (hx, hy, hz))
        under = hz - t
    parts = [top]
    for tag, (x0, y0) in (("fl", (lx + ins, ly + ins)), ("fr", (hx - leg - ins, ly + ins)), ("bl", (lx + ins, hy - leg - ins)), ("br", (hx - leg - ins, hy - leg - ins))):
        parts.append((f"leg.{tag}", (x0, y0, lz), (x0 + leg, y0 + leg, under)))
    if kind == "chair":
        tb = max(0.02, min(0.06, 0.08 * (D if back in ("+y", "-y") else W)))
        b = {"+y": ((lx, hy - tb), (hx, hy)), "-y": ((lx, ly), (hx, ly + tb)), "+x": ((hx - tb, ly), (hx, hy)), "-x": ((lx, ly), (lx + tb, hy))}[back]
        parts.append(("back", (b[0][0], b[0][1], seat_top), (b[1][0], b[1][1], hz)))
    return parts


def op_recipe(o, preds, ctx):
    from mathutils import Vector as V
    kind = str(o.get("kind") or "").lower()
    if kind not in RECIPES:
        raise invalid(f"recipe kind is one of {', '.join(RECIPES)}", given=o.get("kind"))
    back = str(o.get("back") or "+y").lower()
    if back not in ("+y", "-y", "+x", "-x"):
        raise invalid("back is the side of the chair's back in its own axes: +y (it faces -Y), -y, +x or -x", given=o.get("back"))
    bpy.context.view_layer.update()
    if o.get("target"):
        obj = rt._require(o["target"])
        if obj.type != "MESH" or obj.data is None:
            raise invalid(f"{obj.name} is a {obj.type}: a recipe turns a mesh (a box) into its parts")
        if any(c.get(rt.SEMANTIC_PROPERTY) == "furniture_part" for c in obj.children):
            raise invalid(f"{obj.name} is made of its parts already")
        lo = [min(c[i] for c in obj.bound_box) for i in range(3)]
        hi = [max(c[i] for c in obj.bound_box) for i in range(3)]
        dg = rt._depsgraph()
        was = rt.world_bbox(obj, dg)
        mats = [m for m in obj.data.materials]
        made_new = False
    else:
        name = str(o.get("name") or kind.capitalize())
        if bpy.data.objects.get(name) is not None:
            raise rt.OBBError("NAME_TAKEN", f"an object named '{name}' already exists", {"name": name}, "Give it another name; nothing was kept.")
        size = o.get("size") or o.get("size_m")
        if not size or len(size) != 3 or min(float(v) for v in size) <= 0:
            raise invalid("recipe without a target needs size: [width x, depth y, height z] in metres")
        w, d, h = (float(v) for v in size)
        lo, hi = [-w / 2, -d / 2, 0.0], [w / 2, d / 2, h]
        obj = bpy.data.objects.new(name, bpy.data.meshes.new(name))
        collection_named(str(o.get("collection") or "Scene Collection")).objects.link(obj) if o.get("collection") else bpy.context.scene.collection.objects.link(obj)
        obj.location = V([float(v) for v in (o.get("location") or (0.0, 0.0, 0.0))])
        obj.rotation_euler = (0.0, 0.0, math.radians(float(o.get("facing_deg") or 0.0)))
        obj[rt.SEMANTIC_PROPERTY] = str(o.get("semantic") or kind)
        was, mats, made_new = None, [], True
    parts = recipe_parts(kind, lo, hi, back, o.get("leg"), o.get("top"), o.get("seat_height"), o.get("inset"))
    old = obj.data
    root_name, root_lo, root_hi = parts[0]
    obj.data = box_mesh(f"{obj.name}.{root_name}", root_lo, root_hi)
    for m in mats:
        obj.data.materials.append(m)
    children = []
    for pname, plo, phi in parts[1:]:
        child = bpy.data.objects.new(f"{obj.name}.{pname}", box_mesh(f"{obj.name}.{pname}", plo, phi))
        for c in obj.users_collection or [bpy.context.scene.collection]:
            c.objects.link(child)
        child.parent = obj
        child.matrix_parent_inverse = Matrix.Identity(4)
        for m in mats:
            child.data.materials.append(m)
        child[rt.SEMANTIC_PROPERTY] = "furniture_part"
        children.append(child)
    if not made_new and old is not None and old.users == 0:
        bpy.data.meshes.remove(old)
    obj["opencode_recipe"] = kind
    bpy.context.view_layer.update()
    rt.ensure_identity()
    everyone = [obj.name] + [c.name for c in children]
    if was is not None:
        # the repair keeps the object where it was and as large as it was: the parts fill the same outer box
        preds.append({"kind": "assembly_bbox", "objects": everyone, "min": rt._vec(was[0], 5), "max": rt._vec(was[1], 5), "tol": 0.005})
    else:
        preds.append({"kind": "exists", "object": obj.name, "type": "MESH"})
    return {"recipe": kind, "object": obj.name, "uid": rt.uid_of(obj), "replaced_box": was is not None,
            "parts": [{**named(c)} for c in [obj] + children], **({"back": back} if kind == "chair" else {})}


# ---- the layout mirrored (round 9): a scene built with the wrong handedness, set right in one operation ----------------
def op_mirror_layout(o, preds, ctx):
    """The whole layout mirrored about the camera's vertical plane (the plane through the camera that holds its view
    direction and the vertical): what the camera saw on its left it now sees on its right, as in a photo the scene was
    built mirrored from (Test A round 8 run 1: GLM's camera looked along -Y and every object sat on the wrong side).
    Every top-level object but the camera moves to its mirror place and turns to its mirror heading (about the vertical);
    no mesh is changed (a part's own shape is not mirrored: white-model furniture is left-right symmetric); children
    follow their parents. One operation, so one attempt, one verification and one rollback for the whole layout."""
    scene = bpy.context.scene
    cam = rt._require(o["target"]) if o.get("target") is not None else scene.camera
    if cam is None or cam.type != "CAMERA":
        raise invalid("mirror_layout mirrors about the scene camera's vertical plane: there is no camera")
    m = cam.matrix_world
    p0 = m.translation.copy()
    right = Vector(m.col[0][:3])
    right.z = 0.0
    if right.length < 1e-6:
        raise invalid("the camera looks straight down: there is no vertical plane through its view to mirror about")
    n = right.normalized()
    moved = []
    for ob in list(scene.objects):
        if ob.parent is not None or ob is cam:
            continue
        w = ob.matrix_world.copy()
        loc = w.translation.copy()
        new = loc - 2.0 * (loc - p0).dot(n) * n
        fwd = w.to_3x3() @ Vector((0.0, 1.0, 0.0))
        fwd.z = 0.0
        turn = 0.0
        if fwd.length > 1e-6:
            mf = fwd - 2.0 * fwd.dot(n) * n
            turn = math.atan2(mf.y, mf.x) - math.atan2(fwd.y, fwd.x)
        rest = w.copy()
        rest.translation = Vector((0.0, 0.0, 0.0))
        ob.matrix_world = Matrix.Translation(new) @ Matrix.Rotation(turn, 4, "Z") @ rest
        moved.append(ob.name)
        preds.append({"kind": "location", "object": ob.name, "world": True, "equals": [round(v, 6) for v in new], "tol": 1e-4})
    if not moved:
        raise invalid("nothing to mirror: the scene has no object but the camera")
    bpy.context.view_layer.update()
    return {"mirrored": len(moved), "about": {"camera": cam.name, "point": [round(v, 4) for v in p0], "normal": [round(v, 4) for v in n]}, "objects": moved[:80]}


OPS = {"camera": op_camera, "keyframe": op_keyframe, "path_follow": op_path_follow, "constraint": op_constraint,
       "collection": op_collection, "join": op_join, "separate": op_separate, "duplicate": op_duplicate,
       "proxy_character": op_proxy_character, "face": op_face, "mesh_repair": op_mesh_repair, "recipe": op_recipe,
       "mirror_layout": op_mirror_layout}


def apply(kind, o, preds, ctx):
    return OPS[kind](o, preds, ctx)
