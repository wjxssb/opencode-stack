"""Scene state: what the scene's objects are, one row per object under its uid, read from bpy data (2026-11-12, the
user: "建立稳定、可查询的场景图 … 确保 LLM 可以通过对象 ID 精确修改目标，而不是反复猜测对象名称").

  graph(scene)     opencode.scene-graph/1: per object its uid, name, semantic type, parent and children, collections,
                   world matrix, world bounds, data reference, material slots, modifiers (with a digest of their
                   settings), constraints (with their targets as uids), animation channels with keyframe counts and
                   ranges, and what it depends on (parent, constraint targets, modifier objects, drivers).
  read_state(scene)  opencode.scene-snapshot/2: the snapshot a step of the live scene keeps. Per uid the six hashes of
                   snapshot/1 (geometry, deform, material and visibility by the same recipe; transform at the frame
                   the scene is at; animation from the keyframes, drivers and constraints instead of an evaluation of
                   every frame, so it costs no frame stepping) and, new, the values a diff reports: translation,
                   rotation, scale, parent, modifier and constraint lists, keyframe channels. Plus the camera's
                   values and the render settings. scene_identity.diff2 turns two of them into opencode.scene-diff/2.
  check_steps(spec)  the consistency check of a recorded step diff: both step checkpoints are opened, read again, and
                   the diff recomputed from the files must equal the one the step recorded.

Reading never writes: an object without an opencode_uid of its own is known by the uid its name gives
(scene_identity.name_uid, uid_source "name"), exactly as a snapshot and a Geometry Package know it. The add-on gives
objects their uid before it reads (runtime.ensure_identity); a headless reading of a saved file finds what the file has.

Standalone (no relative imports, no bridge state): the add-on imports it, and a headless job
(`blender -b file.blend --python`) loads it by path, like audit.py and geopack.py. scene_identity.py and geopack.py
are loaded from beside it.
"""
import hashlib
import math
import os

import bpy
from mathutils import Matrix, Vector

GRAPH_SCHEMA = "opencode.scene-graph/1"
STATE_SCHEMA = "opencode.scene-snapshot/2"
STATE_RECIPE = 2                # hashes of another recipe say nothing about these (scene_identity.diff compares recipes)
SEMANTIC_PROPERTY = "opencode_semantic"
NO_BOUNDS = {"EMPTY", "LIGHT", "CAMERA", "SPEAKER", "LIGHT_PROBE", "ARMATURE"}
# constraint settings that are bookkeeping, not what the constraint does
CONSTRAINT_SKIP = {"rna_type", "name", "type", "show_expanded", "is_valid", "is_override_data", "active", "error_location",
                   "error_rotation", "is_proxy_local"}
MODIFIER_SKIP = ("rna_type", "name", "show_expanded", "is_active", "persistent_uid")


def _beside(name):
    """A module next to this file, loaded by path as this one may be (one instance per process, shared with geopack)."""
    import importlib.util
    import sys
    key = "opencode_blender_" + name
    if key not in sys.modules:
        s = importlib.util.spec_from_file_location(key, os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py"))
        sys.modules[key] = importlib.util.module_from_spec(s)
        s.loader.exec_module(sys.modules[key])
    return sys.modules[key]


si = _beside("scene_identity")


def geopack():
    return _beside("geopack")


def r6(v):
    return round(float(v), 6) + 0.0


def vec(v, digits=6):
    return [round(float(x), digits) + 0.0 for x in v]


def mat16(m, digits=6):
    """A 4x4 as 16 numbers, row-major."""
    return [round(float(v), digits) + 0.0 for row in m for v in row]


# ---- identity -----------------------------------------------------------------------------------------------------------
def identities(scene):
    """{object name: (uid, uid_source, uid_origin)}: geopack.identities, the one rule for who an object is."""
    return geopack().identities(scene)


def semantic_type(o):
    """What the object is in the scene's own terms: the opencode_semantic property an op wrote, else what Blender says."""
    given = o.get(SEMANTIC_PROPERTY)
    if isinstance(given, str) and given:
        return given
    kind = o.type.lower()
    if o.type == "LIGHT" and o.data is not None:
        return f"light:{o.data.type.lower()}"
    if o.type == "EMPTY":
        return "empty:image" if o.empty_display_type == "IMAGE" else "empty"
    return kind


# ---- what an object carries -----------------------------------------------------------------------------------------------
def world_bounds(o, dg):
    """Evaluated world-space box (modifiers included); an object without geometry: its origin."""
    if o.type in NO_BOUNDS or not o.bound_box:
        p = o.matrix_world.translation
        return vec(p), vec(p)
    e = o.evaluated_get(dg)
    pts = [e.matrix_world @ Vector(c) for c in e.bound_box]
    return vec([min(p[i] for p in pts) for i in range(3)]), vec([max(p[i] for p in pts) for i in range(3)])


def settings_digest(struct, skip):
    """One short hash of a modifier's or a constraint's settings: pointers by the name they point at, floats rounded."""
    vals = []
    for p in struct.bl_rna.properties:
        if p.identifier in skip:
            continue
        if p.type in ("POINTER", "COLLECTION"):
            v = getattr(struct, p.identifier, None)
            vals.append(f"{p.identifier}={getattr(v, 'name', None)}" if p.type == "POINTER" else p.identifier)
            continue
        try:
            v = getattr(struct, p.identifier)
            if hasattr(v, "__len__") and not isinstance(v, str):
                v = [round(x, 5) if isinstance(x, float) else x for x in v]
            elif isinstance(v, float):
                v = round(v, 5)
            vals.append(f"{p.identifier}={v}")
        except Exception:
            pass
    return hashlib.blake2b("|".join(vals).encode(), digest_size=4).hexdigest()


def modifier_rows(o):
    """[{name, type, on, digest}]: the recipe of runtime._modifier_summary, so a fingerprint and a graph row agree."""
    return [{"name": m.name, "type": m.type, "on": bool(m.show_viewport), "digest": settings_digest(m, MODIFIER_SKIP)}
            for m in o.modifiers]


def _plain(v):
    if isinstance(v, bool) or isinstance(v, int) or isinstance(v, str) or v is None:
        return v
    if isinstance(v, float):
        return round(v, 5) + 0.0
    if isinstance(v, (set, frozenset)):
        return sorted(v)
    try:
        return [_plain(x) for x in v]
    except TypeError:
        return str(v)


def constraint_targets(c):
    """[(object, subtarget)] a constraint points at: its target, or an Armature constraint's bones' targets."""
    out = []
    t = getattr(c, "target", None)
    if isinstance(t, bpy.types.Object):
        out.append((t, getattr(c, "subtarget", "") or None))
    for sub in getattr(c, "targets", None) or []:
        t = getattr(sub, "target", None)
        if isinstance(t, bpy.types.Object):
            out.append((t, getattr(sub, "subtarget", "") or None))
    return out


def constraint_rows(o, uid_of_name):
    """[{name, type, target_uid, target, subtarget, enabled, influence, valid, props, digest}] in stack order."""
    rows = []
    for c in o.constraints:
        targets = constraint_targets(c)
        first = targets[0] if targets else (None, None)
        props = {}
        for p in c.bl_rna.properties:
            if p.identifier in CONSTRAINT_SKIP or p.identifier in ("target", "subtarget", "mute", "influence", "targets") or \
                    p.type in ("POINTER", "COLLECTION"):
                continue
            try:
                props[p.identifier] = _plain(getattr(c, p.identifier))
            except Exception:
                pass
        row = {"name": c.name, "type": c.type, "target_uid": uid_of_name.get(first[0].name) if first[0] else None,
               "target": first[0].name if first[0] else None, "subtarget": first[1], "enabled": not c.mute,
               "influence": r6(c.influence), "valid": bool(getattr(c, "is_valid", True)), "props": props,
               "digest": settings_digest(c, CONSTRAINT_SKIP)}
        if len(targets) > 1:
            row["targets"] = [{"uid": uid_of_name.get(t.name), "name": t.name, "subtarget": s} for t, s in targets]
        rows.append(row)
    return rows


def action_fcurves(action):
    """Every f-curve of an action, whatever slot it animates."""
    layers = getattr(action, "layers", None)
    if layers is not None and len(layers):
        out = []
        for layer in layers:
            for strip in layer.strips:
                for bag in getattr(strip, "channelbags", None) or []:
                    out += list(bag.fcurves)
        return out
    try:
        return list(action.fcurves)
    except Exception:
        return []


def fcurves_of(id_block):
    """The f-curves that animate a data-block: of its action's slot (Blender 4.4+ layered actions), else the action's own."""
    ad = getattr(id_block, "animation_data", None) if id_block is not None else None
    action = ad.action if ad is not None else None
    if action is None:
        return []
    slot = getattr(ad, "action_slot", None)
    if slot is not None and getattr(action, "layers", None) is not None:
        out = []
        for layer in action.layers:
            for strip in layer.strips:
                try:
                    bag = strip.channelbag(slot)
                except Exception:
                    bag = None
                if bag is not None:
                    out += list(bag.fcurves)
        return out
    try:
        return list(action.fcurves)
    except Exception:
        return []


def animated_blocks(o):
    """[(owner label, data-block)] whose animation moves or changes this object: itself, its data, its shape keys."""
    out = [("object", o)]
    if o.data is not None:
        out.append(("data", o.data))
        keys = getattr(o.data, "shape_keys", None)
        if keys is not None:
            out.append(("shape_keys", keys))
    return out


def channel_rows(o, keys=False):
    """One row per f-curve: {owner, path, index, keys, frame_range, interpolation, digest}; with keys=True also the
    keyframes themselves as [frame, value, interpolation]."""
    rows = []
    for owner, block in animated_blocks(o):
        for fc in fcurves_of(block):
            pts = [(r6(k.co[0]), r6(k.co[1]), k.interpolation, vec(k.handle_left, 4), vec(k.handle_right, 4)) for k in fc.keyframe_points]
            row = {"owner": owner, "path": fc.data_path, "index": fc.array_index, "keys": len(pts),
                   "frame_range": [pts[0][0], pts[-1][0]] if pts else None,
                   "interpolation": sorted({p[2] for p in pts}), "mute": bool(fc.mute),
                   "extrapolation": fc.extrapolation, "modifiers": [m.type for m in fc.modifiers],
                   "digest": si.digest([list(p) for p in pts] + [fc.extrapolation, bool(fc.mute), [m.type for m in fc.modifiers]])[:16]}
            if keys:
                row["keyframes"] = [[p[0], p[1], p[2]] for p in pts]
            rows.append(row)
    rows.sort(key=lambda r: (r["owner"], r["path"], r["index"]))
    return rows


def driver_rows(o, uid_of_name):
    """[{owner, path, index, expression, targets[uid]}] of the object's own drivers and its data's."""
    rows = []
    for owner, block in animated_blocks(o):
        ad = getattr(block, "animation_data", None)
        for fc in (ad.drivers if ad is not None else []):
            ids = []
            for var in fc.driver.variables:
                for t in var.targets:
                    if isinstance(t.id, bpy.types.Object):
                        ids.append(uid_of_name.get(t.id.name))
            rows.append({"owner": owner, "path": fc.data_path, "index": fc.array_index, "expression": fc.driver.expression,
                         "targets": sorted({u for u in ids if u})})
    return rows


def animation_of(o, uid_of_name, keys=False):
    """{action, channels, keyframes, frame_range, drivers, nla} or None when nothing animates the object."""
    channels = channel_rows(o, keys)
    drivers = driver_rows(o, uid_of_name)
    ad = o.animation_data
    nla = sum(len(t.strips) for t in ad.nla_tracks) if ad is not None else 0
    if not channels and not drivers and not nla:
        return None
    ranges = [c["frame_range"] for c in channels if c["frame_range"]]
    return {"action": ad.action.name if ad is not None and ad.action is not None else None,
            "channels": channels, "keyframes": sum(c["keys"] for c in channels),
            "frame_range": [min(r[0] for r in ranges), max(r[1] for r in ranges)] if ranges else None,
            "drivers": drivers, "nla_strips": nla}


def dependencies(o, uid_of_name):
    """[(uid, via)] of the objects this one's place, shape or look depends on."""
    out = []

    def add(other, via):
        if isinstance(other, bpy.types.Object) and other is not o and other.name in uid_of_name:
            out.append((uid_of_name[other.name], via))

    if o.parent is not None:
        add(o.parent, "parent" + (f":bone:{o.parent_bone}" if o.parent_type == "BONE" and o.parent_bone else ""))
    for c in o.constraints:
        for t, _ in constraint_targets(c):
            add(t, f"constraint:{c.type}")
    for m in o.modifiers:
        for p in m.bl_rna.properties:
            if p.type == "POINTER" and p.identifier != "rna_type":
                add(getattr(m, p.identifier, None), f"modifier:{m.type}")
    for owner, block in animated_blocks(o):
        ad = getattr(block, "animation_data", None)
        for fc in (ad.drivers if ad is not None else []):
            for var in fc.driver.variables:
                for t in var.targets:
                    add(t.id, "driver")
    data = o.data
    if o.type == "CAMERA" and data is not None:
        add(data.dof.focus_object, "camera:focus")
    if o.type == "CURVE" and data is not None:
        add(data.bevel_object, "curve:bevel")
        add(data.taper_object, "curve:taper")
    seen, unique = set(), []
    for uid, via in out:
        if (uid, via) not in seen:
            seen.add((uid, via))
            unique.append((uid, via))
    return unique


def data_ref(o):
    d = o.data
    if d is None:
        return None
    out = {"type": type(d).__name__, "name": d.name, "users": d.users}
    if o.type == "MESH":
        out.update({"verts": len(d.vertices), "edges": len(d.edges), "faces": len(d.polygons)})
    elif o.type == "ARMATURE":
        out["bones"] = [b.name for b in d.bones][:64]
    elif o.type == "CAMERA":
        out.update({"lens_mm": r6(d.lens), "projection": d.type})
    elif o.type == "LIGHT":
        out["light"] = d.type
    elif o.type == "CURVE":
        out["splines"] = len(d.splines)
    return out


def object_row(o, ident, dg, keys=False):
    """One object's graph row. ident: {name: (uid, uid_source, uid_origin)}."""
    uid_of_name = {n: v[0] for n, v in ident.items()}
    uid, source, origin = ident[o.name]
    lo, hi = world_bounds(o, dg)
    loc, rot, scale = o.matrix_world.decompose()
    deps = dependencies(o, uid_of_name)
    row = {"uid": uid, "uid_source": source, "name": o.name, "type": o.type, "semantic_type": semantic_type(o),
           "parent_uid": uid_of_name.get(o.parent.name) if o.parent is not None else None,
           "parent": o.parent.name if o.parent is not None else None,
           "parent_type": o.parent_type if o.parent is not None else None,
           "parent_bone": (o.parent_bone or None) if o.parent is not None else None,
           "children": sorted(uid_of_name[c.name] for c in o.children if c.name in uid_of_name),
           "collections": sorted(c.name for c in o.users_collection),
           "matrix_world": mat16(o.matrix_world), "location": vec(loc), "rotation_quat": vec(rot), "scale": vec(scale),
           "bbox_world": {"min": lo, "max": hi}, "dimensions": vec([b - a for a, b in zip(lo, hi)]),
           "data_ref": data_ref(o),
           "material_slots": [s.material.name if s.material else None for s in o.material_slots],
           "modifiers": modifier_rows(o), "constraints": constraint_rows(o, uid_of_name),
           "animation": animation_of(o, uid_of_name, keys),
           "depends_on": sorted({u for u, _ in deps}),
           "visible": {"viewport": not o.hide_viewport, "render": not o.hide_render}}
    if origin:
        row["uid_origin"] = origin
    if deps:
        row["depends_via"] = [{"uid": u, "via": via} for u, via in deps]
    return row


def graph(scene=None, names=None, keys=False):
    """The scene graph: every object of the scene (or the named ones) as a row, by name order, and what the scene is
    set to. Reads only."""
    scene = scene or bpy.context.scene
    ident = identities(scene)
    dg = bpy.context.evaluated_depsgraph_get()
    wanted = set(names) if names is not None else None
    rows = [object_row(o, ident, dg, keys) for o in sorted(scene.objects, key=lambda o: o.name)
            if wanted is None or o.name in wanted]
    by_type = {}
    for o in scene.objects:
        by_type[o.type] = by_type.get(o.type, 0) + 1
    return {"schema": GRAPH_SCHEMA, "scene": scene.name, "objects": rows, "object_count": len(scene.objects),
            "by_type": by_type, "roots": sorted(ident[o.name][0] for o in scene.objects if o.parent is None),
            "camera_uid": ident[scene.camera.name][0] if scene.camera is not None and scene.camera.name in ident else None,
            "frames": {"start": scene.frame_start, "end": scene.frame_end, "current": scene.frame_current,
                       "fps": round(scene.render.fps / scene.render.fps_base, 6)},
            "units": {"system": scene.unit_settings.system, "scale_length": scene.unit_settings.scale_length},
            "identity": {"by_source": {s: sum(1 for v in ident.values() if v[1] == s) for s in ("property", "name")}}}


# ---- the state a step keeps (opencode.scene-snapshot/2) --------------------------------------------------------------------
FILE_HASH = {}      # (path, size, mtime_ns) -> sha256: a texture is hashed once per process, not once per step


class _FilesThere(dict):
    """SceneReader.place's `copies` for a checkpoint read back: the file a path names, where the scene's own file was."""

    def get(self, path, default=None):
        return path if os.path.isfile(path) else default


def reader(scene, view_layer, origin_dir=None):
    """geopack.SceneReader with a file hash that is remembered while the file's size and time stay. origin_dir: the
    directory of the file this scene was a step of. A step's checkpoint lies elsewhere and keeps the scene's relative
    paths as they were, so read from there they would name files beside the checkpoint; with origin_dir they are named
    and read where the scene had them."""
    gp = geopack()

    class Reader(gp.SceneReader):
        def file(self, path):
            if not path:
                return None
            try:
                st = os.stat(path)
            except OSError:
                return None
            key = (path, st.st_size, st.st_mtime_ns)
            if key not in FILE_HASH:
                if len(FILE_HASH) > 4096:
                    FILE_HASH.clear()
                FILE_HASH[key] = gp.sha256_file(path)
            return FILE_HASH[key]

    return Reader(scene, view_layer, (origin_dir, _FilesThere()) if origin_dir else None)


def render_values(scene):
    """The render and output settings as plain values (what an output gate and a diff's render section read)."""
    r = scene.render
    im = r.image_settings
    vl = bpy.context.view_layer
    out = {"engine": r.engine, "resolution": [r.resolution_x, r.resolution_y], "resolution_percentage": r.resolution_percentage,
           "pixel_aspect": [r6(r.pixel_aspect_x), r6(r.pixel_aspect_y)], "fps": r.fps, "fps_base": r6(r.fps_base),
           "frame_start": scene.frame_start, "frame_end": scene.frame_end, "frame_step": scene.frame_step,
           "filepath": r.filepath, "file_format": im.file_format, "color_mode": im.color_mode, "color_depth": im.color_depth,
           "film_transparent": bool(r.film_transparent), "use_border": bool(r.use_border),
           "view_transform": scene.view_settings.view_transform, "look": scene.view_settings.look,
           "display_device": scene.display_settings.display_device}
    for key in ("exr_codec", "compression", "quality"):
        try:
            out[key] = getattr(im, key)
        except Exception:
            pass
    out["passes"] = {k: bool(getattr(vl, k)) for k in ("use_pass_combined", "use_pass_z", "use_pass_normal", "use_pass_vector",
                                                        "use_pass_object_index", "use_pass_mist") if hasattr(vl, k)}
    cy = getattr(scene, "cycles", None)
    if cy is not None:
        out["cycles"] = {"samples": cy.samples, "device": cy.device}
    return out


def camera_values(scene, ident, dg):
    """The scene camera's lens and pose as values, or None without a camera."""
    cam = scene.camera
    if cam is None or cam.type != "CAMERA" or cam.name not in ident:
        return None
    d = cam.data
    loc, rot, _ = cam.matrix_world.decompose()
    r = scene.render
    W, H = r.resolution_x * r.pixel_aspect_x, r.resolution_y * r.pixel_aspect_y
    frame = d.view_frame(scene=scene)       # the corners of the picture one unit in front of the lens, camera space
    half_w = max(abs(c.x) for c in frame)
    half_h = max(abs(c.y) for c in frame)
    depth = abs(frame[0].z) or 1.0
    out = {"uid": ident[cam.name][0], "name": cam.name, "type": d.type, "lens_mm": r6(d.lens),
           "sensor_mm": [r6(d.sensor_width), r6(d.sensor_height)], "sensor_fit": d.sensor_fit,
           "shift": [r6(d.shift_x), r6(d.shift_y)], "clip": [r6(d.clip_start), r6(d.clip_end)],
           "ortho_scale": r6(d.ortho_scale), "aspect": r6(W / H) if H else None,
           "fov_deg": [r6(math.degrees(2 * math.atan(half_w / depth))), r6(math.degrees(2 * math.atan(half_h / depth)))]
           if d.type != "ORTHO" else None,
           "translation": vec(loc), "rotation_quat": vec(rot), "forward": vec(rot @ Vector((0.0, 0.0, -1.0))),
           "up": vec(rot @ Vector((0.0, 1.0, 0.0))),
           "dof": {"use": bool(d.dof.use_dof), "focus_distance": r6(d.dof.focus_distance),
                   "focus_uid": ident[d.dof.focus_object.name][0] if d.dof.focus_object is not None and d.dof.focus_object.name in ident else None}}
    return out


INTRINSICS = ("type", "lens_mm", "sensor_mm", "sensor_fit", "shift", "clip", "ortho_scale", "aspect")


def object_state(o, ident, row, hashes):
    """One object of a state: the snapshot/1 record (name, type, parent, six hashes, surface, rendered) and its values."""
    uid_of_name = {n: v[0] for n, v in ident.items()}
    gp = geopack()
    anim = row["animation"]
    moves = {"channels": [[c["owner"], c["path"], c["index"], c["digest"]] for c in (anim or {}).get("channels", [])],
             "drivers": (anim or {}).get("drivers", []), "nla": (anim or {}).get("nla_strips", 0),
             "constraints": [[c["type"], c["target_uid"], c["subtarget"], c["enabled"], c["influence"], c["digest"]] for c in row["constraints"]]}
    rec = {"name": o.name, "type": o.type, "uid_source": ident[o.name][1], "parent": row["parent_uid"],
           "geometry_sha256": hashes["geometry"], "deform_sha256": hashes["deform"],
           "transform_sha256": si.digest(gp.mat(o.matrix_world)), "animation_sha256": si.digest(moves),
           "material_sha256": hashes["material"], "visibility_sha256": hashes["visibility"],
           "surface": "uv" if hashes.get("uv") else "none",
           "rendered": o.type in gp.RENDERABLE and not o.hide_render,
           "semantic_type": row["semantic_type"],
           "values": {"translation": row["location"], "rotation_quat": row["rotation_quat"], "scale": row["scale"],
                      "dimensions": row["dimensions"], "parent_type": row["parent_type"], "parent_bone": row["parent_bone"],
                      "collections": row["collections"], "hide": [not row["visible"]["viewport"], not row["visible"]["render"]],
                      "modifiers": [[m["name"], m["type"], m["on"], m["digest"]] for m in row["modifiers"]],
                      "constraints": [[c["name"], c["type"], c["target_uid"], c["enabled"], c["influence"], c["digest"]] for c in row["constraints"]],
                      "keyframes": None if not anim or not anim["channels"] else {
                          "count": anim["keyframes"], "frame_range": anim["frame_range"],
                          "channels": [[f"{c['owner']}:{c['path']}[{c['index']}]", c["keys"], c["frame_range"], c["digest"]] for c in anim["channels"]]}}}
    if ident[o.name][2]:
        rec["uid_origin"] = ident[o.name][2]
    return rec


def read_state(scene=None, blend_sha256=None, origin_dir=None):
    """The sealed state of the scene as it is now, at the frame it is at. Reads only; nothing is stepped or rendered.
    origin_dir: see reader()."""
    scene = scene or bpy.context.scene
    vl = bpy.context.view_layer
    gp = geopack()
    ident = identities(scene)
    dg = bpy.context.evaluated_depsgraph_get()
    rd = reader(scene, vl, origin_dir)
    id_base = rd.skip(bpy.types.ID)
    objects, lights = {}, []
    for o in sorted(scene.objects, key=lambda o: ident[o.name][0]):
        row = object_row(o, ident, dg)
        hashes = {"geometry": rd.geometry(o), "deform": rd.deform(o), "material": rd.materials(o),
                  "visibility": rd.visibility(o), "uv": o.type == "MESH" and bool(o.data.uv_layers)}
        rec = object_state(o, ident, row, hashes)
        objects[ident[o.name][0]] = rec
        if o.type == "LIGHT":
            lights.append([si.digest({"data": rd.props(o.data, id_base), "hide_render": o.hide_render}), rec["animation_sha256"],
                           rec["transform_sha256"]])
    cam = camera_values(scene, ident, dg)
    W, H = gp.render_size(scene)
    us = scene.unit_settings
    state = {
        "schema": STATE_SCHEMA, "recipe": STATE_RECIPE,
        "scene": {"blend_sha256": blend_sha256, "name": scene.name,
                  "frames": {"start": scene.frame_start, "end": scene.frame_end, "fps": round(scene.render.fps / scene.render.fps_base, 6)},
                  "frame": scene.frame_current, "resolution": [W, H],
                  "unit_scale": us.scale_length if us.system != "NONE" else 1.0},
        "objects": objects,
        "camera": {"uid": cam["uid"] if cam else None,
                   "intrinsics_sha256": si.digest({k: cam[k] for k in INTRINSICS}) if cam else None,
                   "trajectory_sha256": si.digest([cam["translation"], cam["rotation_quat"], objects[cam["uid"]]["animation_sha256"]]) if cam else None,
                   "values": cam},
        "lights_sha256": si.digest(sorted(lights, key=si.canonical)),
        "world_sha256": si.digest(rd.props(scene.world, id_base) if scene.world else None),
        "external": external_files(rd),
        "render": render_values(scene),
    }
    return si.seal(state)


def external_files(rd):
    """The files the scene depends on. A .blend that no library of the scene is, is not one of them: Blender notes on
    every appended data-block which file it came from (a weak reference, kept for re-use on a later append), so after
    a history restore the step's checkpoint is listed among the scene's paths though nothing reads it."""
    libraries = {os.path.normpath(bpy.path.abspath(lib.filepath)) for lib in bpy.data.libraries}
    # Nor is a file that only a data-block nothing uses names: a save does not keep such a block, so the scene read
    # back from its own file never names that file (2026-11-12: an image made before any material used it put its
    # path into two steps' states that their checkpoints could not reproduce).
    kept, orphaned = set(), set()
    for kind in ("images", "movieclips", "sounds", "fonts", "cache_files", "volumes"):
        for block in getattr(bpy.data, kind, []):
            fp = getattr(block, "filepath", "")
            if fp and fp != "<builtin>":
                path = os.path.normpath(bpy.path.abspath(fp, library=block.library))
                (kept if block.users or block.use_fake_user else orphaned).add(path)
    orphaned -= kept
    return [e for e in rd.external() if os.path.normpath(e["path"]) not in orphaned and
            not (e["path"].lower().endswith(".blend") and os.path.normpath(e["path"]) not in libraries)]


def write_json(path, value):
    import json
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(value, f, separators=(",", ":"), ensure_ascii=False)
    os.replace(tmp, path)


def read_json(path):
    import json
    with open(path) as f:
        return json.load(f)


# ---- the consistency check: a recorded diff against the two files it is about --------------------------------------------
def state_of_file(path, origin_dir=None):
    """Open a .blend and read its state (this process's scene is replaced: a headless job's work)."""
    bpy.ops.wm.open_mainfile(filepath=path)
    bpy.context.view_layer.update()
    return read_state(bpy.context.scene, origin_dir=origin_dir)


def check_steps(spec):
    """spec: {from_blend, to_blend, recorded: the step's diff_from_prev | None, snapshots: {from, to} recorded hashes,
    origin_dir: where the scene's own file was (reader())}.
    Reads both files again and recomputes the diff. consistent: the recomputed diff says what the recorded one says
    (compared without its link, which names the edit, not the scene) and each file reads back as the snapshot the
    step recorded for it."""
    a = state_of_file(spec["from_blend"], spec.get("origin_dir"))
    b = state_of_file(spec["to_blend"], spec.get("origin_dir"))
    fresh = si.compact_diff(si.diff2(a, b))
    recorded = spec.get("recorded")
    want = spec.get("snapshots") or {}
    problems = []
    if want.get("from") and want["from"] != a["snapshot_sha256"]:
        problems.append({"what": "from_snapshot", "recorded": want["from"], "file": a["snapshot_sha256"],
                         "fields": si.snapshot_differences_v2(spec.get("from_state"), a) if spec.get("from_state") else None})
    if want.get("to") and want["to"] != b["snapshot_sha256"]:
        problems.append({"what": "to_snapshot", "recorded": want["to"], "file": b["snapshot_sha256"],
                         "fields": si.snapshot_differences_v2(spec.get("to_state"), b) if spec.get("to_state") else None})
    if recorded is not None:
        differing = si.diff_differences(recorded, fresh)
        if differing:
            problems.append({"what": "diff", "fields": differing})
    return {"schema": "opencode.scene-diff-check/1", "consistent": not problems, "problems": problems,
            "from": {"blend": spec["from_blend"], "snapshot_sha256": a["snapshot_sha256"]},
            "to": {"blend": spec["to_blend"], "snapshot_sha256": b["snapshot_sha256"]},
            "recomputed": fresh, "compared_with_recorded": recorded is not None, "blender": bpy.app.version_string}


def job(spec):
    """A headless job's entry: {op: "diff_check", …} | {op: "state", out}."""
    if spec.get("op") == "diff_check":
        return check_steps(spec)
    if spec.get("op") == "state":
        state = read_state(bpy.context.scene)
        if spec.get("out"):
            write_json(spec["out"], state)
        return {"snapshot_sha256": state["snapshot_sha256"], "objects": len(state["objects"]), "out": spec.get("out")}
    raise ValueError(f"unknown scene_state job {spec.get('op')!r}")
