"""Exact silhouettes for blender_target: the targets drawn alone, flat white on black, in an orthographic axis view
fitted tightly to them. Read-only (no revision moves); the shading the user sees is put back exactly.

A silhouette, not a shaded frame, because the comparison with a reference picture must not depend on materials,
lights or the viewport's shading (2026-11-08: a shuttle "matched" its NASA three-view by eye at a third of its height).
"""
import base64
import hashlib

import bpy
from mathutils import Vector

from . import runtime as rt
from . import see as sv

PLANE = {"front": (0, 2), "back": (0, 2), "left": (1, 2), "right": (1, 2), "top": (0, 1), "bottom": (0, 1)}
FIT = 1.04   # frame margin around the targets' projected bounds


def _objects(names):
    """Named objects; a collection name stands for its visible geometry."""
    out = []
    for n in names:
        o = bpy.data.objects.get(n)
        if o is not None:
            out.append(o)
            continue
        c = bpy.data.collections.get(n)
        if c is None:
            raise rt.OBBError("VALIDATION_FAILED", f"no object or collection named '{n}'",
                              {"closest": rt._close(n, [*bpy.data.objects.keys(), *bpy.data.collections.keys()])})
        out += [o for o in c.all_objects if o.type in sv.GEOMETRY_TYPES and o.visible_get()]
    return list({o.name: o for o in out}.values())


def silhouette_op(params):
    view = str(params.get("view") or "").lower()
    if view not in PLANE:
        raise rt.OBBError("VALIDATION_FAILED", f"view must be one of {sorted(PLANE)} (orthographic axis views)")
    objs = _objects(params.get("targets") or [])
    if not objs:
        objs = [o for o in bpy.context.view_layer.objects if o.type in sv.GEOMETRY_TYPES and o.visible_get()]
    names = [o.name for o in objs]
    dg = rt._depsgraph()
    lo = [float("inf")] * 3
    hi = [float("-inf")] * 3
    for o in objs:
        a, b = rt.world_bbox(o, dg)
        lo = [min(lo[i], a[i]) for i in range(3)]
        hi = [max(hi[i], b[i]) for i in range(3)]
    u, v = PLANE[view]
    width, height = max(1e-4, hi[u] - lo[u]), max(1e-4, hi[v] - lo[v])
    size = max(128, min(int(params.get("size") or 1024), 2048))
    aspect = width / height
    spec = {"kind": view, "ortho": True, "aspect": aspect, "targets": names,
            "ortho_scale": (width if aspect >= 1 else height) * FIT}
    vl = sv.find_view3d()[0].view_layer
    view_ = sv.resolve_view(spec, names, size)
    plan, _why = sv.isolation_plan(vl, names, True)
    space = sv.find_view3d()[3]
    sh = space.shading
    keep = {k: getattr(sh, k) for k in ("type", "light", "color_type", "background_type", "show_xray", "show_shadows",
                                         "show_cavity", "show_object_outline", "show_specular_highlight")}
    keep_col = (tuple(sh.single_color), tuple(sh.background_color))
    try:
        sh.type = "SOLID"
        sh.light = "FLAT"
        sh.color_type = "SINGLE"
        sh.single_color = (1.0, 1.0, 1.0)
        sh.background_type = "VIEWPORT"
        sh.background_color = (0.0, 0.0, 0.0)
        for k in ("show_xray", "show_shadows", "show_cavity", "show_object_outline", "show_specular_highlight"):
            setattr(sh, k, False)
        with sv.hidden(vl, plan):
            rgb, timing = sv.draw(view_, shading=None, overlays=False)
    finally:
        for k, val in keep.items():
            try:
                setattr(sh, k, val)
            except Exception:
                pass
        sh.single_color, sh.background_color = keep_col
    mask = (rgb.max(axis=2) > 40)
    h, w = mask.shape
    gray = (mask * 255).astype("uint8")
    png = sv._png(gray.repeat(3).reshape(h, w, 3), w, h)
    extent = view_["describe"].get("extent") or [None, None]
    # pixel → world for this orthographic frame: world = origin + px * dx + py * dy (px right, py down, pixel centres),
    # so a comparison can name where the reference's outline lies in the scene's own coordinates
    inv = view_["vm"].inverted()
    right, up = inv.col[0].xyz.normalized(), inv.col[1].xyz.normalized()
    centre = Vector(view_["describe"]["look_at"])   # an axis view looks straight at its frame's centre
    ex, ey = extent
    dx, dy = right * (ex / w), -up * (ey / h)
    origin = centre - right * (ex / 2) + up * (ey / 2) + dx * 0.5 + dy * 0.5
    return {"scene_revision": rt.REV.scene, "view": view, "targets": names[:50], "width": w, "height": h,
            "meters_per_px": (extent[0] / w) if extent[0] else None, "bbox_world": [lo, hi],
            "pixel_to_world": {"origin": list(origin), "dx": list(dx), "dy": list(dy)},
            "extent_m": [round(width, 4), round(height, 4)], "coverage": round(float(mask.mean()), 4),
            "mask_png_b64": base64.b64encode(png).decode(), "mask_sha256": hashlib.sha256(png).hexdigest(), **timing}
