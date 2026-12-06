"""Read-only inspection and API introspection (main thread; never changes the scene)."""
import math
import re

import bpy

from . import runtime as rt
from . import edit as ed
from . import history as hist
from . import scene_state as ss


def _limit(items, p, default=50):
    lim = max(1, min(int(p.get("limit") or default), 500))
    off = max(0, int(p.get("offset") or 0))
    return items[off:off + lim], {"total": len(items), "offset": off, "shown": min(lim, max(0, len(items) - off))}


def _material_view(m):
    out = {"name": m.name, "users": m.users, "use_nodes": bool(m.use_nodes)}
    if m.use_nodes and m.node_tree:
        nodes = []
        for n in m.node_tree.nodes:
            row = {"name": n.name, "type": n.bl_idname}
            if n.type == "BSDF_PRINCIPLED":
                vals = {}
                for s in n.inputs:
                    if s.is_linked or not hasattr(s, "default_value"):
                        continue
                    v = s.default_value
                    vals[s.name] = [round(x, 4) for x in v] if hasattr(v, "__len__") else round(v, 4) if isinstance(v, float) else v
                row["inputs"] = {k: vals[k] for k in list(vals)[:24]}
            nodes.append(row)
        out["nodes"] = nodes[:40]
        out["links"] = [f"{l.from_node.name}.{l.from_socket.name} -> {l.to_node.name}.{l.to_socket.name}" for l in m.node_tree.links][:60]
    else:
        out["diffuse_color"] = [round(x, 4) for x in m.diffuse_color]
    return out


def _mesh_audit(o):
    import bmesh
    if o.type != "MESH":
        return {"name": o.name, "type": o.type, "error": "not a mesh"}
    if o.mode == "EDIT":
        o.update_from_editmode()
    bm = bmesh.new()
    try:
        bm.from_mesh(o.data)
        edges = list(bm.edges)
        faces = list(bm.faces)
        return {"name": o.name, "verts": len(bm.verts), "edges": len(edges), "faces": len(faces),
                "tris": sum(1 for f in faces if len(f.verts) == 3), "quads": sum(1 for f in faces if len(f.verts) == 4),
                "ngons": sum(1 for f in faces if len(f.verts) > 4),
                "non_manifold_edges": sum(1 for e in edges if not e.is_manifold and not e.is_boundary),
                "boundary_edges": sum(1 for e in edges if e.is_boundary),
                "loose_verts": sum(1 for v in bm.verts if not v.link_edges),
                "loose_edges": sum(1 for e in edges if not e.link_faces),
                "degenerate_faces": sum(1 for f in faces if f.calc_area() < 1e-12),
                "closed": all(e.is_manifold for e in edges) if edges else False}
    finally:
        bm.free()


WHAT_ALIASES = {"scene": "capsule", "state": "capsule", "scene state": "capsule", "overview": "capsule", "summary": "capsule",
                "status": "capsule", "all": "capsule", "context": "capsule", "list": "objects", "material": "materials",
                "modifier": "modifiers", "topology": "mesh", "audit": "mesh", "code": "python", "diff": "changes"}


def graph(p):
    """The scene graph (scene_state.graph), a page of it: rows by name, each with who made and who changed it."""
    scene = bpy.context.scene
    targets = p.get("targets") or []
    names = [rt._require(t).name for t in targets] if targets else None
    if names is None:
        q = (p.get("query") or "").lower()
        kind = str(p["type"]).upper() if p.get("type") else None
        objs = sorted((o for o in scene.objects if q in o.name.lower() and (kind is None or o.type == kind)), key=lambda o: o.name)
        page_objs, page = _limit(objs, p, 40)
        names = [o.name for o in page_objs]
    else:
        page = {"total": len(names), "offset": 0, "shown": len(names)}
    g = ss.graph(scene, names=names)
    prov = hist.provenance()
    for row in g["objects"]:
        rt.UID_NAMES[row["uid"]] = row["name"]
        who = prov.get(row["uid"]) or {}
        row["created_by"] = who.get("created_by")
        row["modified_by"] = who.get("modified_by") or []
    return {**g, **page, "scene_revision": rt.REV.scene, "header": rt.capsule_header()}


def animation(p):
    """What moves: the scene's frame range and, per animated or constrained object (or the targets), its channels with
    their keyframes, its constraints and drivers."""
    scene = bpy.context.scene
    ident = ss.identities(scene)
    uid_of_name = {n: v[0] for n, v in ident.items()}
    targets = p.get("targets") or []
    objs = [rt._require(t) for t in targets] if targets else sorted(scene.objects, key=lambda o: o.name)
    rows = []
    for o in objs:
        anim = ss.animation_of(o, uid_of_name, keys=True)
        cons = ss.constraint_rows(o, uid_of_name)
        if anim is None and not cons and not targets:
            continue
        if anim is not None:
            for c in anim["channels"]:
                if len(c.get("keyframes") or []) > 64:      # a baked channel: its ends and how many
                    c["keyframes"] = c["keyframes"][:32] + [["…", len(c["keyframes"]) - 64, "omitted"]] + c["keyframes"][-32:]
        rows.append({"name": o.name, "uid": rt.uid_of(o), "type": o.type, "animation": anim,
                     "constraints": [{k: c[k] for k in ("name", "type", "target", "target_uid", "subtarget", "enabled", "influence", "valid")} for c in cons]})
    page, info = _limit(rows, p, 24)
    return {"frames": {"start": scene.frame_start, "end": scene.frame_end, "current": scene.frame_current,
                       "fps": round(scene.render.fps / scene.render.fps_base, 6)},
            "objects": page, **info, "scene_revision": rt.REV.scene, "header": rt.capsule_header()}


def camera(p):
    """The camera (the scene's, or the target): lens, field of view, clip, pose, what drives it, and how much of each
    object (the targets after the first, else every visible geometry object, up to 64) it frames at this frame."""
    from . import measure as ms
    scene = bpy.context.scene
    targets = p.get("targets") or []
    cam = rt._require(targets[0]) if targets and rt._require(targets[0]).type == "CAMERA" else scene.camera
    if cam is None:
        return {"camera": None, "note": "the scene has no camera: blender_edit ops [{op:\"camera\", frame_objects:[…]}] makes one that frames them",
                "header": rt.capsule_header()}
    ident = ss.identities(scene)
    uid_of_name = {n: v[0] for n, v in ident.items()}
    dg = rt._depsgraph()
    d = cam.data
    tx, ty, ortho = ms.frame_tangents(scene, cam)
    subjects = [rt._require(t) for t in targets if rt._require(t) is not cam] or \
        [o for o in scene.objects if o.type in ms.MESHLIKE and o.visible_get()][:64]
    framed = []
    for o in subjects:
        f = ms.framing(scene, cam, ms.object_points(o, dg))
        framed.append({"name": o.name, "uid": rt.uid_of(o), "in_frame": f["fraction"], **({"outside": f["outside"]} if f["outside"] else {}),
                       "box": f["box"], "depth": f["depth"]})
    return {"camera": {"name": cam.name, "uid": rt.uid_of(cam), "active": scene.camera is cam, "type": d.type, "lens_mm": rt._r(d.lens),
                       "fov_deg": None if ortho else [rt._r(math.degrees(2 * math.atan(tx)), 3), rt._r(math.degrees(2 * math.atan(ty)), 3)],
                       "ortho_scale": rt._r(d.ortho_scale) if ortho else None, "sensor_mm": [rt._r(d.sensor_width), rt._r(d.sensor_height)],
                       "sensor_fit": d.sensor_fit, "shift": [rt._r(d.shift_x), rt._r(d.shift_y)], "clip": [rt._r(d.clip_start), rt._r(d.clip_end)],
                       "location": rt._vec(cam.matrix_world.translation), "forward": rt._vec(ms.world_forward(cam)),
                       "rotation_deg": [rt._r(math.degrees(a), 3) for a in cam.matrix_world.to_euler()],
                       "constraints": [{k: c[k] for k in ("name", "type", "target", "target_uid", "enabled", "valid")} for c in ss.constraint_rows(cam, uid_of_name)],
                       "animation": ss.animation_of(cam, uid_of_name), "resolution": [scene.render.resolution_x, scene.render.resolution_y]},
            "frame": scene.frame_current, "framed": framed, "scene_revision": rt.REV.scene, "header": rt.capsule_header()}


def inspect(p):
    what = (p.get("what") or "capsule").lower().strip()
    what = WHAT_ALIASES.get(what, what)
    targets = p.get("targets") or []
    if what == "capsule":
        return rt.capsule(targets or None)
    rt.ensure_identity()
    if what == "graph":
        return graph(p)
    if what == "animation":
        return animation(p)
    if what == "camera":
        return camera(p)
    if what == "objects":
        q = (p.get("query") or "").lower()
        objs = [o for o in bpy.context.scene.objects if q in o.name.lower() and (not p.get("type") or o.type == str(p["type"]).upper())]
        rows, page = _limit(objs, p)
        dg = rt._depsgraph()
        out = []
        for o in rows:
            rt.remember(o)
            lo, hi = rt.world_bbox(o, dg)
            out.append({"name": o.name, "type": o.type, "uid": rt.uid_of(o), "session_uid": o.session_uid, "location": rt._vec(o.matrix_world.translation, 3),
                        "dims": rt._vec([b - a for a, b in zip(lo, hi)], 3), "parent": o.parent.name if o.parent else None,
                        "hidden": bool(o.hide_get()), "materials": [s.material.name if s.material else None for s in o.material_slots][:4]})
        return {"objects": out, **page, "header": rt.capsule_header()}
    if what == "object":
        res = []
        for t in targets or [bpy.context.view_layer.objects.active.name if bpy.context.view_layer.objects.active else None]:
            o = rt._require(t)
            f = rt.fingerprint(o)
            f["custom_properties"] = {k: (v if isinstance(v, (int, float, str, bool)) else str(v))[:200] if isinstance(v, str) else v
                                      for k, v in o.items() if not k.startswith("_")}
            ident = {x.name: rt.uid_of(x) for x in bpy.data.objects}
            f["constraints"] = [{"name": c["name"], "type": c["type"], "target": c["target"], "target_uid": c["target_uid"],
                                 "enabled": c["enabled"], "influence": c["influence"]} for c in ss.constraint_rows(o, ident)]
            f["semantic_type"] = ss.semantic_type(o)
            if o.type == "MESH":
                me = o.data
                f["uv_layers"] = [u.name for u in me.uv_layers]
                f["vertex_groups"] = [g.name for g in o.vertex_groups][:24]
                f["shape_keys"] = [k.name for k in me.shape_keys.key_blocks] if me.shape_keys else []
            res.append(f)
        return {"objects": res, "header": rt.capsule_header()}
    if what == "materials":
        mats = []
        if targets:
            for t in targets:
                o = rt._require(t)
                mats += [s.material for s in o.material_slots if s.material]
        names = p.get("names") or []
        mats += [bpy.data.materials[n] for n in names if n in bpy.data.materials]
        if not mats and not targets and not names:
            mats = list(bpy.data.materials)
        rows, page = _limit(list(dict.fromkeys(mats)), p, 12)
        return {"materials": [_material_view(m) for m in rows], **page, "header": rt.capsule_header()}
    if what == "modifiers":
        out = []
        for t in targets:
            o = rt._require(t)
            mods = []
            for m in o.modifiers:
                props = {}
                for prop in m.bl_rna.properties:
                    if prop.identifier in ("rna_type",) or prop.type == "COLLECTION":
                        continue
                    try:
                        v = getattr(m, prop.identifier)
                    except Exception:
                        continue
                    if prop.type == "POINTER":
                        v = getattr(v, "name", None)
                    elif hasattr(v, "__len__") and not isinstance(v, str):
                        v = [round(x, 5) if isinstance(x, float) else x for x in v]
                    elif isinstance(v, float):
                        v = round(v, 5)
                    props[prop.identifier] = v
                mods.append({"name": m.name, "type": m.type, "props": props})
            out.append({"object": o.name, "modifiers": mods})
        return {"modifiers": out, "header": rt.capsule_header()}
    if what == "mesh":
        return {"audit": [_mesh_audit(rt._require(t)) for t in targets], "header": rt.capsule_header()}
    if what == "selection":
        c = rt.capsule()
        return {k: c.get(k) for k in ("mode", "active_object", "selected", "selected_count", "selected_sub_elements",
                                      "context_revision", "scene_revision")}
    if what == "changes":
        since = int(p.get("since_revision") or 0)
        return {"since_revision": since, "scene_revision": rt.REV.scene, "changes": rt.REV.since(since),
                "context_changes": rt.REV.context_since(int(p.get("since_context_revision") or 0))[-6:]}
    if what == "render":
        s = bpy.context.scene
        r = s.render
        out = {"engine": r.engine, "resolution": [r.resolution_x, r.resolution_y, r.resolution_percentage],
               "frame_range": [s.frame_start, s.frame_end, s.frame_current], "fps": r.fps, "filepath": r.filepath,
               "file_format": r.image_settings.file_format, "camera": s.camera.name if s.camera else None,
               "world": s.world.name if s.world else None, "view_transform": s.view_settings.view_transform,
               "engines": sorted({e.bl_idname for e in bpy.types.RenderEngine.__subclasses__() if getattr(e, "bl_idname", None)} | {"BLENDER_WORKBENCH", "BLENDER_EEVEE_NEXT"})}
        if r.engine.startswith("BLENDER_EEVEE"):
            out["eevee"] = {"taa_render_samples": s.eevee.taa_render_samples, "taa_samples": s.eevee.taa_samples}
        if r.engine == "CYCLES" and hasattr(s, "cycles"):
            out["cycles"] = {"samples": s.cycles.samples, "device": s.cycles.device}
        return out
    if what == "collections":
        def walk(c, depth=0):
            rows = [{"name": c.name, "depth": depth, "objects": len(c.objects)}]
            for ch in c.children:
                rows += walk(ch, depth + 1)
            return rows
        return {"collections": walk(bpy.context.scene.collection)[:200]}
    if what == "python":
        return ed.exec_read(p)
    raise rt.OBBError("VALIDATION_FAILED", f"unknown inspect '{what}'",
                      {"valid": ["capsule", "graph", "animation", "camera", "objects", "object", "materials", "modifiers", "mesh", "selection",
                                 "changes", "render", "collections", "python"]})


# ----------------------------------------------------------------------------------------------- lookup

def _prop_view(prop):
    v = {"identifier": prop.identifier, "type": prop.type, "description": prop.description[:200]}
    if prop.subtype and prop.subtype != "NONE":
        v["subtype"] = prop.subtype
    if prop.is_readonly:
        v["readonly"] = True
    if prop.type == "ENUM":
        v["items"] = [i.identifier for i in prop.enum_items][:64]
        v["flag"] = bool(prop.is_enum_flag)
    if prop.type in ("INT", "FLOAT"):
        if getattr(prop, "array_length", 0):
            v["array_length"] = prop.array_length
        v["range"] = [prop.hard_min, prop.hard_max]
        try:
            v["default"] = list(prop.default_array) if getattr(prop, "array_length", 0) else prop.default
        except Exception:
            pass
    if prop.type == "POINTER":
        v["fixed_type"] = prop.fixed_type.identifier if prop.fixed_type else None
    if prop.type == "COLLECTION":
        v["of"] = prop.fixed_type.identifier if prop.fixed_type else None
    return v


def _struct_view(t, limit=80):
    rna = t.bl_rna
    props = [_prop_view(p) for p in rna.properties if p.identifier != "rna_type"]
    funcs = [f.identifier for f in rna.functions]
    return {"type": rna.identifier, "base": rna.base.identifier if rna.base else None, "description": rna.description[:300],
            "properties": props[:limit], "properties_total": len(props), "functions": funcs[:60]}


def _resolve_path(expr):
    """'Object.location' | 'bpy.types.Object' | 'scene.render.engine' | 'context.scene.eevee' → (owner_struct, prop|None)."""
    s = expr.strip().removeprefix("bpy.types.").removeprefix("bpy.")
    parts = s.split(".")
    t = getattr(bpy.types, parts[0], None)
    if t is not None:
        if len(parts) == 1:
            return t, None
        rna = t.bl_rna
        for i, part in enumerate(parts[1:], 1):
            prop = rna.properties.get(part)
            if prop is None:
                return t, ("missing", part, rna)
            if i == len(parts) - 1:
                return t, prop
            if prop.type not in ("POINTER", "COLLECTION") or prop.fixed_type is None:
                return t, ("missing", ".".join(parts[i + 1:]), rna)
            rna = prop.fixed_type
            t = getattr(bpy.types, rna.identifier, t)
        return t, None
    roots = {"context": bpy.context, "C": bpy.context, "data": bpy.data, "D": bpy.data, "scene": bpy.context.scene,
             "object": bpy.context.view_layer.objects.active}
    cur = roots.get(parts[0])
    if cur is None:
        return None, None
    owner = cur
    for i, part in enumerate(parts[1:], 1):
        if i == len(parts) - 1 and hasattr(owner, "bl_rna"):
            prop = owner.bl_rna.properties.get(part)
            if prop is not None:
                return type(owner), prop
            return type(owner), ("missing", part, owner.bl_rna)
        owner = getattr(owner, part, None)
        if owner is None:
            return None, None
    return type(owner), None


def _node_view(idname):
    tree = bpy.data.node_groups.new("_obb_lookup", "ShaderNodeTree")
    try:
        n = tree.nodes.new(idname)
        sock = lambda s: {"name": s.name, "identifier": s.identifier, "type": s.type,
                          **({"default": ([round(x, 4) for x in s.default_value] if hasattr(s.default_value, "__len__") else s.default_value)}
                             if hasattr(s, "default_value") else {})}
        props = [_prop_view(p) for p in n.bl_rna.properties if not p.is_readonly and p.identifier not in
                 {"name", "label", "location", "width", "height", "hide", "mute", "select", "show_options", "show_preview",
                  "show_texture", "use_custom_color", "color", "parent", "rna_type", "width_hidden"}]
        return {"node": idname, "label": n.bl_label, "inputs": [sock(s) for s in n.inputs], "outputs": [sock(s) for s in n.outputs],
                "properties": props[:30]}
    finally:
        bpy.data.node_groups.remove(tree)


def _node_idname(name):
    if hasattr(bpy.types, name) and issubclass(getattr(bpy.types, name), bpy.types.Node):
        return name
    want = name.lower().replace(" ", "")
    for t in dir(bpy.types):
        cls = getattr(bpy.types, t, None)
        try:
            if isinstance(cls, type) and issubclass(cls, bpy.types.ShaderNode) and cls.bl_rna.name.lower().replace(" ", "") == want:
                return t
        except Exception:
            continue
    return None


def _operator_view(path):
    mod, _, name = path.removeprefix("bpy.ops.").partition(".")
    sub = getattr(bpy.ops, mod, None)
    fn = getattr(sub, name, None) if sub else None
    if fn is None:
        ops = [f"{m}.{o}" for m in dir(bpy.ops) if not m.startswith("_") for o in dir(getattr(bpy.ops, m)) if not o.startswith("_")]
        return {"operator": path, "exists": False, "closest": rt._close(path, ops, 8)}
    rna = fn.get_rna_type()
    props = [_prop_view(p) for p in rna.properties if p.identifier != "rna_type"]
    poll_here = poll_view3d = None
    try:
        poll_here = bool(fn.poll())
    except Exception:
        pass
    try:
        from . import see
        with bpy.context.temp_override(**see.view3d_override()):
            poll_view3d = bool(fn.poll())
    except Exception:
        pass
    return {"operator": f"{mod}.{name}", "exists": True, "description": rna.description[:300], "properties": props[:40],
            "poll_now": poll_here, "poll_in_3d_view": poll_view3d, "context": rt._context_facts(),
            "note": "poll_* say whether it can run in the current mode/selection; edit code runs inside the 3D View context"}


def _search(q, limit=20):
    ql = q.lower()
    hits = []
    for t in dir(bpy.types):
        if ql in t.lower():
            hits.append({"kind": "type", "name": t})
        if len(hits) > limit * 3:
            break
    for m in dir(bpy.ops):
        if m.startswith("_"):
            continue
        for o in dir(getattr(bpy.ops, m)):
            if ql in o.lower() or ql in m.lower():
                hits.append({"kind": "operator", "name": f"{m}.{o}"})
    common = ("Object", "Mesh", "Scene", "RenderSettings", "SceneEEVEE", "Material", "Modifier", "Camera", "Light", "World",
              "ToolSettings", "View3DShading", "Node", "ShaderNodeBsdfPrincipled")
    for tn in common:
        t = getattr(bpy.types, tn, None)
        if t is None:
            continue
        for prop in t.bl_rna.properties:
            if ql in prop.identifier.lower() or ql in prop.name.lower():
                hits.append({"kind": "property", "name": f"{tn}.{prop.identifier}", "type": prop.type})
    return hits[:limit]


def _bmesh_api(query, limit):
    import bmesh
    path = query.removeprefix('bmesh.').removeprefix('types.').split('.')
    if len(path) > 2 or any(not name.isidentifier() or name.startswith('_') for name in path):
        return {'found': False, 'note': 'Use bmesh.types.Type or bmesh.types.Type.public_attribute.'}
    owner = getattr(bmesh.types, path[0], None)
    if not isinstance(owner, type):
        return {'found': False, 'closest': rt._close(path[0], dir(bmesh.types), 8)}

    def describe(name):
        value = getattr(owner, name)
        doc = getattr(value, '__doc__', None) or ''
        match = re.search(r':type:\s*([^\n]+)', doc)
        return {'identifier': name, 'type': match.group(1).strip() if match else 'METHOD' if callable(value) else 'ATTRIBUTE',
                'description': ' '.join(doc.split())[:400], 'readonly': 'read-only' in doc.lower()}

    out = {'api': 'bmesh', 'type': 'bmesh.types.' + path[0]}
    names = [name for name in dir(owner) if not name.startswith('_')]
    if len(path) == 2:
        if path[1] not in names:
            return {**out, 'found': False, 'closest': rt._close(path[1], names, 8)}
        return {**out, 'property': describe(path[1])}
    return {**out, 'properties': [describe(name) for name in names[:limit]], 'properties_total': len(names)}


def lookup(p):
    q = str(p.get("query") or "").strip()
    kind = (p.get("kind") or "auto").lower()
    if not q:
        raise rt.OBBError("VALIDATION_FAILED", "query is required")
    out = {"query": q, "blender": bpy.app.version_string}
    # BMesh is a Python C API, outside bpy.types/RNA. Looking it up as RNA used
    # to falsely report valid attributes as absent and send agents into rewrites.
    if q.startswith('bmesh.'):
        return {**out, **_bmesh_api(q, max(1, min(int(p.get('limit') or 80), 200)))}
    if kind in ("operator", "op") or (kind == "auto" and (q.startswith("bpy.ops.") or (q.count(".") == 1 and q.split(".")[0] in dir(bpy.ops) and q.split(".")[0] not in dir(bpy.types)))):
        return {**out, **_operator_view(q)}
    if kind == "node" or (kind == "auto" and _node_idname(q)):
        idn = _node_idname(q)
        if idn is None:
            return {**out, "found": False, "closest": rt._close(q, [t for t in dir(bpy.types) if t.startswith("ShaderNode")], 8)}
        return {**out, **_node_view(idn)}
    if kind == "search":
        return {**out, "hits": _search(q)}
    if q in ("RenderSettings.engine", "scene.render.engine", "render.engine"):
        engines = sorted({e.bl_idname for e in bpy.types.RenderEngine.__subclasses__() if getattr(e, "bl_idname", None)} | {"BLENDER_WORKBENCH", "BLENDER_EEVEE_NEXT"})
        return {**out, "property": "RenderSettings.engine", "type": "ENUM", "items": engines,
                "current": bpy.context.scene.render.engine, "note": "dynamic enum: the registered render engines"}
    owner, prop = _resolve_path(q)
    if owner is None:
        return {**out, "found": False, "hits": _search(q.split(".")[-1])}
    if prop is None:
        return {**out, **_struct_view(owner, int(p.get("limit") or 80))}
    if isinstance(prop, tuple):
        _, missing, rna = prop
        names = [x.identifier for x in rna.properties]
        return {**out, "found": False, "type": rna.identifier, "missing": missing, "closest": rt._close(missing, names, 8),
                "note": f"{rna.identifier} has no '{missing}' in Blender {bpy.app.version_string}"}
    return {**out, "type": owner.bl_rna.identifier, "property": _prop_view(prop)}
