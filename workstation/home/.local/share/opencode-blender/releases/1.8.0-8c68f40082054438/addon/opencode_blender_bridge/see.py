"""Perception: draw views of the scene offscreen (GPUOffScreen.draw_view3d) without moving the user's viewport.

Views: "viewport" (what the user sees), "camera" (scene camera, render aspect), named axis views front/back/left/
right/top/bottom (orthographic unless ortho=False), "iso", or a custom {from, look_at, lens|ortho_scale, up}.
Named and custom views are framed on `targets` (default: every visible mesh). Every image carries what it shows:
scene_revision, view/projection matrices, the frame hash (of the raw pixels, for dedupe), coverage and the
objects inside the frame, so a picture and the state it belongs to can never drift apart.

Isolation (`isolate`): a framed view of targets hides, for that capture only, the objects whose bounds enclose a target
(default "auto": a crate inside the default cube is invisible from every side) or every other object except lights
(true). Objects on the line of sight to a target are reported as possible occluders instead of being hidden.
"""
import base64
import hashlib
import math
import struct
import time
import zlib
from collections import deque
from contextlib import contextmanager

import bpy
from mathutils import Matrix, Vector

from . import runtime as rt
from . import audit

NAMED = {
    "front": ((0, -1, 0), (0, 0, 1)), "back": ((0, 1, 0), (0, 0, 1)),
    "right": ((1, 0, 0), (0, 0, 1)), "left": ((-1, 0, 0), (0, 0, 1)),
    "top": ((0, 0, 1), (0, 1, 0)), "bottom": ((0, 0, -1), (0, 1, 0)),
    "iso": ((1, -1, 0.8), (0, 0, 1)),
}
AXIS_VIEWS = {"front", "back", "left", "right", "top", "bottom"}
SHADING = {"SOLID", "MATERIAL", "RENDERED", "WIREFRAME"}
MARGIN = 1.12
DEFAULT_SIZE = 960        # px: the frames an edit returns (560 showed the 2026-10-22 cat as a 30-pixel blob)
FLAT_USELESS = 0.92       # share of one flat colour above which a close-up shows nothing of its targets
ROI_SHARE = 0.12          # targets covering less of the camera frame than this get a native-resolution crop
FALLBACK_VIEWS = ("front", "top", "right")


def find_view3d():
    """The largest 3D viewport of any window: (window, area, region, space)."""
    best = None
    for win in bpy.context.window_manager.windows:
        if win.screen is None:
            continue
        for area in win.screen.areas:
            if area.type != "VIEW_3D":
                continue
            reg = next((r for r in area.regions if r.type == "WINDOW"), None)
            if reg is None:
                continue
            size = reg.width * reg.height
            if best is None or size > best[0]:
                best = (size, win, area, reg, area.spaces.active)
    if best is None:
        raise rt.OBBError("VALIDATION_FAILED", "no 3D viewport is open in Blender (a GUI 3D View is needed to draw)",
                          next_action="Open a 3D Viewport in Blender, or use a headless render job.")
    return best[1:]


def view3d_override():
    """Context for operators that need a 3D view (the agent's code runs inside it). A Blender without windows
    (-b: a headless job, a test) has none to give: operators there run on the data alone."""
    if bpy.app.background:
        return {}
    win, area, reg, space = find_view3d()
    return {"window": win, "screen": win.screen, "area": area, "region": reg}


def look_at(eye, target, up):
    eye, target, up = Vector(eye), Vector(target), Vector(up)
    f = target - eye
    if f.length < 1e-9:
        f = Vector((0, 1, 0))
    f.normalize()
    if abs(f.dot(up.normalized())) > 0.999:
        up = Vector((0, 1, 0)) if abs(f.z) > 0.9 else Vector((0, 0, 1))
    right = f.cross(up).normalized()
    true_up = right.cross(f)
    cam = Matrix((
        (right.x, true_up.x, -f.x, eye.x),
        (right.y, true_up.y, -f.y, eye.y),
        (right.z, true_up.z, -f.z, eye.z),
        (0, 0, 0, 1)))
    return cam.inverted()


def perspective(w, h, lens, near, far, sensor=36.0):
    if w >= h:
        tx = (sensor / 2.0) / lens
        ty = tx * h / w
    else:
        ty = (sensor / 2.0) / lens
        tx = ty * w / h
    return Matrix((
        (1.0 / tx, 0, 0, 0),
        (0, 1.0 / ty, 0, 0),
        (0, 0, -(far + near) / (far - near), -2.0 * far * near / (far - near)),
        (0, 0, -1, 0))), (tx, ty)


def orthographic(w, h, scale, near, far):
    xe = scale if w >= h else scale * w / h
    ye = scale * h / w if w >= h else scale
    return Matrix((
        (2.0 / xe, 0, 0, 0),
        (0, 2.0 / ye, 0, 0),
        (0, 0, -2.0 / (far - near), -(far + near) / (far - near)),
        (0, 0, 0, 1))), (xe, ye)


def frame_bounds(targets):
    """Union world bbox of the targets (default: visible meshes; fall back to every object, then the origin)."""
    dg = rt._depsgraph()
    objs = [rt._require(t) for t in targets] if targets else [o for o in bpy.context.view_layer.objects
                                                              if o.type == "MESH" and o.visible_get()]
    if not objs:
        objs = [o for o in bpy.context.view_layer.objects if o.visible_get()]
    if not objs:
        return Vector((0, 0, 0)), 5.0, []
    lo = [math.inf] * 3
    hi = [-math.inf] * 3
    for o in objs:
        a, b = rt.world_bbox(o, dg)
        lo = [min(lo[i], a[i]) for i in range(3)]
        hi = [max(hi[i], b[i]) for i in range(3)]
    center = Vector([(lo[i] + hi[i]) / 2 for i in range(3)])
    radius = max(0.05, (Vector(hi) - Vector(lo)).length / 2)
    return center, radius, [o.name for o in objs]


def _size(max_size, aspect):
    max_size = max(64, min(int(max_size or DEFAULT_SIZE), 2048))
    if aspect >= 1:
        return max_size, max(16, int(round(max_size / aspect)))
    return max(16, int(round(max_size * aspect))), max_size


def resolve_view(spec, targets, max_size, ortho_default=None):
    """spec → dict(kind, w, h, vm, pm, describe) without drawing."""
    win, area, reg, space = find_view3d()
    if isinstance(spec, str):
        spec = {"kind": spec}
    spec = dict(spec or {"kind": "viewport"})
    kind = str(spec.get("kind") or ("custom" if "from" in spec else spec.get("name") or "viewport")).lower()
    if kind == "viewport":
        r3d = space.region_3d
        w, h = _size(max_size, reg.width / max(1, reg.height))
        return {"kind": "viewport", "w": w, "h": h, "vm": r3d.view_matrix.copy(), "pm": r3d.window_matrix.copy(),
                "describe": {"kind": "viewport", "perspective": r3d.view_perspective,
                             "distance": rt._r(r3d.view_distance, 3)}}
    if kind == "camera":
        cam = bpy.context.scene.camera
        if cam is None:
            raise rt.OBBError("VALIDATION_FAILED", "the scene has no camera", next_action="Use a named or custom view instead.")
        r = bpy.context.scene.render
        w, h = _size(max_size, (r.resolution_x * r.pixel_aspect_x) / max(1, r.resolution_y * r.pixel_aspect_y))
        dg = rt._depsgraph()
        pm = cam.calc_matrix_camera(dg, x=w, y=h, scale_x=r.pixel_aspect_x, scale_y=r.pixel_aspect_y)
        return {"kind": "camera", "w": w, "h": h, "vm": cam.matrix_world.inverted(), "pm": pm,
                "describe": {"kind": "camera", "camera": cam.name, "lens": rt._r(cam.data.lens, 2) if cam.type == "CAMERA" else None}}
    center, radius, framed = frame_bounds(spec.get("targets") or targets)
    w, h = _size(max_size, float(spec.get("aspect") or 4 / 3))
    if kind in NAMED:
        direction, up = NAMED[kind]
        ortho = spec.get("ortho", ortho_default if ortho_default is not None else kind in AXIS_VIEWS)
    elif kind == "custom":
        if "from" not in spec:
            raise rt.OBBError("VALIDATION_FAILED", "a custom view needs 'from' (and optionally 'look_at')")
        up = spec.get("up") or (0, 0, 1)
        direction = None
        ortho = bool(spec.get("ortho", False))
    else:
        raise rt.OBBError("VALIDATION_FAILED", f"unknown view '{kind}'",
                          {"valid": ["viewport", "camera", *NAMED, "custom {from, look_at}"]})
    target = Vector(spec["look_at"]) if spec.get("look_at") is not None else center
    lens = float(spec.get("lens") or 50.0)
    if direction is not None:
        d = Vector(direction).normalized()
        if ortho:
            dist = radius * 3.0 + 1.0
        else:
            tx, ty = (18.0 / lens, 18.0 / lens * h / w) if w >= h else (18.0 / lens * w / h, 18.0 / lens)
            half = min(math.atan(tx), math.atan(ty))
            dist = radius * MARGIN / math.sin(half)
        if spec.get("distance"):
            dist = float(spec["distance"])
        eye = target + d * dist
    else:
        eye = Vector(spec["from"])
        dist = (target - eye).length
    vm = look_at(eye, target, up)
    near = max(0.001, (dist - radius * 2.5) * 0.5) if not ortho else 0.001
    far = dist + radius * 4.0 + 10.0
    if ortho:
        scale = float(spec.get("ortho_scale") or 2.0 * radius * MARGIN * (max(w, h) / min(w, h)))
        pm, extent = orthographic(w, h, scale, near, far)
        lens_info = {"ortho_scale": rt._r(scale, 4), "extent": [rt._r(e, 4) for e in extent]}
    else:
        pm, _ = perspective(w, h, lens, near, far)
        lens_info = {"lens": lens}
    return {"kind": kind, "w": w, "h": h, "vm": vm, "pm": pm,
            "describe": {"kind": kind, "from": rt._vec(eye, 3), "look_at": rt._vec(target, 3), "ortho": bool(ortho),
                         **lens_info, "framed": framed[:12], "radius": rt._r(radius, 3)}}


def _png(rgb, w, h):
    """RGB8 rows (top first) → PNG bytes; 'Up' filter, zlib level 1 (≈5 ms for 560×370)."""
    import numpy as np
    rows = rgb.reshape(h, w * 3)
    up = rows.copy()
    up[1:] = rows[1:] - rows[:-1]
    raw = np.empty((h, w * 3 + 1), np.uint8)
    raw[:, 0] = 2
    raw[0, 0] = 0
    raw[0, 1:] = rows[0]
    raw[1:, 1:] = up[1:]

    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw.tobytes(), 1)) + chunk(b"IEND", b""))


def _coverage(rgb):
    """Share of sampled pixels that differ from the border colour (≈ how much of the frame shows something)."""
    import numpy as np
    s = rgb[::4, ::4].astype(np.int16)
    border = np.concatenate([s[0], s[-1], s[:, 0], s[:, -1]])
    ref = np.median(border, axis=0)
    return float((np.abs(s - ref).max(axis=2) > 12).mean())


GEOMETRY_TYPES = {"MESH", "CURVE", "SURFACE", "META", "FONT", "GPENCIL", "GREASEPENCIL", "VOLUME", "POINTCLOUD", "CURVES"}


def _corner_visible(vpm, lo, hi):
    for x in (lo[0], hi[0]):
        for y in (lo[1], hi[1]):
            for z in (lo[2], hi[2]):
                c = vpm @ Vector((x, y, z, 1.0))
                if c.w > 1e-9 and -1.05 <= c.x / c.w <= 1.05 and -1.05 <= c.y / c.w <= 1.05 and -1.0 <= c.z / c.w <= 1.0:
                    return True
    return False


def _in_frame(vm, pm):
    """Visible geometry objects with at least one bbox corner inside the view frustum."""
    vpm = pm @ vm
    dg = rt._depsgraph()
    return [o.name for o in bpy.context.view_layer.objects
            if o.type in GEOMETRY_TYPES and o.visible_get() and _corner_visible(vpm, *rt.world_bbox(o, dg))]


CAPTURE_AA = "FXAA"
_SOFTWARE_GL = [None]


def software_gl():
    """True on a software renderer (llvmpipe / softpipe / SWR), where a material-shaded frame costs 20–43 s of shader
    compilation (measured) instead of well under a second on a GPU."""
    if _SOFTWARE_GL[0] is None:
        try:
            import gpu
            name = f"{gpu.platform.renderer_get()} {gpu.platform.vendor_get()}".lower()
            _SOFTWARE_GL[0] = any(k in name for k in ("llvmpipe", "softpipe", "swrast", "swr", "software"))
        except Exception:
            _SOFTWARE_GL[0] = False
    return _SOFTWARE_GL[0]


def default_shading():
    """Shading of the frames an edit returns by default: what the scene looks like (materials) on a GPU, the
    viewport's own shading on software GL (where material frames would cost the agent half a minute each)."""
    if software_gl():
        try:
            return find_view3d()[3].shading.type
        except Exception:
            return "SOLID"
    return "MATERIAL"

# A finished render perturbs GPU state so that ONE later draw of the unchanged scene wobbles sub-visually (measured:
# 1 pixel of 76,800, delta 1/255, on the selection outline). Exact hashing would call that a new frame and the model
# would be sent a visually identical image again, so a capture whose pixels differ from a recent same-size capture
# by at most NOISE_DELTA in at most NOISE_SHARE of pixels reports that earlier frame_hash (canonical at the source,
# where the pixels are). A real change is far above this: the thresholds are taken from the measured wobble.
NOISE_DELTA = 2
NOISE_SHARE = 0.0005
_RECENT = deque(maxlen=8)   # (shape, pixels, hash) of recent captures


def canonical_hash(rgb, raw_hash):
    import numpy as np
    for shape, px, h in _RECENT:
        if shape != rgb.shape:
            continue
        if h == raw_hash:
            return raw_hash
        d = np.abs(px.astype(np.int16) - rgb.astype(np.int16)).max(axis=2)
        if d.max() <= NOISE_DELTA and int((d > 0).sum()) <= max(4, int(NOISE_SHARE * rgb.shape[0] * rgb.shape[1])):
            return h
    _RECENT.append((rgb.shape, rgb.copy(), raw_hash))
    return raw_hash
UNFRAMED = {"viewport", "camera"}       # what the user / the scene camera sees: never isolated automatically
ISOLATE_KEEP = {"LIGHT", "LIGHT_PROBE", "LIGHTPROBE"}  # lighting, not occluders: hiding it would change the look
ENCLOSE_EPS = 1e-4


def _encloses(lo, hi, a, b):
    return all(lo[i] <= a[i] + ENCLOSE_EPS and hi[i] >= b[i] - ENCLOSE_EPS for i in range(3))


def isolation_plan(vl, targets, isolate):
    """Objects to hide for a capture of `targets` → (objects, {hidden name: [targets it encloses]}).
    Never hides a target, a light, an invisible object or one in a non-object mode (the user's edit-mode mesh)."""
    if not targets or isolate is False:
        return [], {}
    dg = rt._depsgraph()
    tobjs = [rt._require(t) for t in targets]
    names = {o.name for o in tobjs}
    tboxes = [(o.name, rt.world_bbox(o, dg)) for o in tobjs]
    hide, why = [], {}
    for o in vl.objects:
        if o.name in names or o.type in ISOLATE_KEEP or o.mode != "OBJECT" or not o.visible_get(view_layer=vl):
            continue
        if isolate is True:
            hide.append(o)
            continue
        if o.type not in GEOMETRY_TYPES:
            continue
        lo, hi = rt.world_bbox(o, dg)
        inside = [n for n, (a, b) in tboxes if _encloses(lo, hi, a, b)]
        if inside:
            hide.append(o)
            why[o.name] = inside
    return hide, why


@contextmanager
def hidden(vl, objs):
    """Hide `objs` in the view layer for one capture and put everything back exactly. Runs as a read bracket, with the
    depsgraph evaluated after hiding (offscreen draws use the evaluated state) and after restoring, so no revision
    moves, the selection stays and no later redraw reports a change (measured: rev / ctx / dirty / selection
    unchanged, no bumps while idle afterwards)."""
    if not objs:
        yield
        return
    prev = rt.REV.bracket
    rt.REV.bracket = {"kind": "read", "op": "capture-isolate", "ids": {}}
    selected, done = {}, []
    try:
        for o in objs:
            selected[o.name] = o.select_get(view_layer=vl)
            o.hide_set(True, view_layer=vl)
            done.append(o)
        vl.depsgraph.update()
        yield
    finally:
        try:
            for o in done:
                o.hide_set(False, view_layer=vl)
                if o.select_get(view_layer=vl) != selected[o.name]:
                    o.select_set(selected[o.name], view_layer=vl)
            vl.depsgraph.update()
        finally:
            rt.REV.bracket = prev


def _segment_hits_box(p, q, lo, hi):
    t0, t1 = 0.0, 1.0
    for i in range(3):
        d = q[i] - p[i]
        if abs(d) < 1e-12:
            if p[i] < lo[i] or p[i] > hi[i]:
                return False
            continue
        a, b = (lo[i] - p[i]) / d, (hi[i] - p[i]) / d
        if a > b:
            a, b = b, a
        t0, t1 = max(t0, a), min(t1, b)
        if t0 > t1:
            return False
    return True


def _occluders(vl, vm, targets):
    """{target: [visible objects whose bounds lie on the line of sight from the eye to the target's centre]}."""
    if not targets:
        return {}
    dg = rt._depsgraph()
    eye = vm.inverted().translation
    names = set(targets)
    boxes = [(o.name, rt.world_bbox(o, dg)) for o in vl.objects
             if o.type in GEOMETRY_TYPES and o.name not in names and o.visible_get(view_layer=vl)]
    out = {}
    for t in targets:
        a, b = rt.world_bbox(rt._require(t), dg)
        c = [(a[i] + b[i]) / 2 for i in range(3)]
        hits = [n for n, (lo, hi) in boxes
                if not all(lo[i] <= eye[i] <= hi[i] for i in range(3)) and _segment_hits_box(eye, c, lo, hi)]
        if hits:
            out[t] = hits[:6]
    return out


def draw(view, shading=None, overlays=None, aa=CAPTURE_AA):
    """One offscreen frame of a resolved view → (rgb ndarray HxWx3 top-first, timings).

    Viewport temporal AA makes repeated draws of an unchanged scene differ between requests (its sample index
    advances with every real viewport redraw), which would defeat frame dedupe. Captures use FXAA (deterministic,
    measured identical across requests) and restore the user's setting and the preferences' dirty flag at once."""
    import gpu
    import numpy as np
    win, area, reg, space = find_view3d()
    w, h = view["w"], view["h"]
    old = {}
    prefs = bpy.context.preferences
    t0 = time.perf_counter()
    try:
        if aa and aa != "viewport" and prefs.system.viewport_aa != aa:
            old["aa"] = (prefs.system.viewport_aa, prefs.is_dirty)
            prefs.system.viewport_aa = aa
        if shading:
            s = str(shading).upper()
            if s not in SHADING:
                raise rt.OBBError("VALIDATION_FAILED", f"unknown shading '{shading}'", {"valid": sorted(SHADING)})
            old["shading"] = space.shading.type
            space.shading.type = s
        if overlays is not None:
            old["overlays"] = space.overlay.show_overlays
            space.overlay.show_overlays = bool(overlays)
        off = gpu.types.GPUOffScreen(w, h)
        # Blender 4.5's gpu.Buffer exports wrong bytes through the buffer protocol (np.asarray / memoryview of a
        # read_color or texture read: each channel's first byte repeated — measured here), and to_list() costs
        # ~90 ms at 560 px. A Buffer built on a NumPy array is filled in place correctly, so read into that.
        pixels = np.zeros((h, w, 4), np.uint8)
        target = gpu.types.Buffer("UBYTE", [h, w, 4], pixels)
        try:
            with off.bind():
                fb = gpu.state.active_framebuffer_get()
                fb.clear(color=(0.0, 0.0, 0.0, 1.0), depth=1.0)
                off.draw_view3d(win.scene, win.view_layer, space, reg, view["vm"], view["pm"],
                                do_color_management=True, draw_background=True)
                fb.read_color(0, 0, w, h, 4, 0, "UBYTE", data=target)
        finally:
            off.free()
    finally:
        if "shading" in old:
            space.shading.type = old["shading"]
        if "overlays" in old:
            space.overlay.show_overlays = old["overlays"]
        if "aa" in old:
            prefs.system.viewport_aa = old["aa"][0]
            prefs.is_dirty = old["aa"][1]
    t1 = time.perf_counter()
    rgb = np.ascontiguousarray(pixels[::-1, :, :3])
    return rgb, {"draw_ms": round((t1 - t0) * 1000, 1)}


def _m(mat):
    return [[round(v, 5) for v in row] for row in mat]


def _ground_name(vl):
    try:
        g = audit._ground(audit.bodies_of(rt._depsgraph(), vl))
        return g["name"] if g else None
    except Exception:
        return None


def cutaway_plan(vl, eye, targets, keep=()):
    """Objects between the eye and the targets (their bounds cross the line of sight to a target's centre): hidden
    for an automatic close-up, so a wall or the ceiling never fills it. The ground, lights and the targets stay."""
    dg = rt._depsgraph()
    names = set(targets) | set(keep)
    centres = []
    for t in targets:
        o = rt._obj(t)
        if o is None:
            continue
        a, b = rt.world_bbox(o, dg)
        centres.append([(a[i] + b[i]) / 2 for i in range(3)])
    out = []
    for o in vl.objects:
        if o.name in names or o.type not in GEOMETRY_TYPES or o.type in ISOLATE_KEEP or o.mode != "OBJECT" or not o.visible_get(view_layer=vl):
            continue
        lo, hi = rt.world_bbox(o, dg)
        if all(lo[i] <= eye[i] <= hi[i] for i in range(3)):
            continue
        if any(_segment_hits_box(eye, c, lo, hi) and not all(lo[i] - 1e-4 <= c[i] <= hi[i] + 1e-4 for i in range(3)) for c in centres):
            out.append(o)
    return out


def see(params):
    """Render `views` → images with metadata. Read-only: no scene change, no revision bump.

    Overlays (selection outlines, gizmos, the camera frame) are off unless asked for, except in the user's viewport
    view. An automatic close-up (an edit's "closeup") cuts away what stands between its eye and the targets (walls,
    the ceiling; never the ground) and, if it still shows one flat colour, is replaced by a front / top / right view
    of the targets drawn alone. The camera view of targets that are small in the frame is followed by "camera-roi":
    the same camera, its frustum narrowed onto them, drawn at full size — a zoom with real pixels."""
    views = params.get("views") or ["viewport"]
    if not isinstance(views, list):
        views = [views]
    if len(views) > 6:
        raise rt.OBBError("VALIDATION_FAILED", "at most 6 views per call")
    targets = params.get("targets") or None
    isolate = params.get("isolate", "auto")
    if isolate not in (True, False, "auto"):
        raise rt.OBBError("VALIDATION_FAILED", f"isolate is true, false or \"auto\", not {isolate!r}")
    vl = find_view3d()[0].view_layer
    plan, why = isolation_plan(vl, targets, isolate)
    max_size = params.get("max_size") or DEFAULT_SIZE
    resolved = [(spec, resolve_view(spec, targets, max_size, params.get("ortho"))) for spec in views]
    out = [None] * len(resolved)
    ground = None
    groups = {True: [], False: []}
    auto = []
    for i, (spec, v) in enumerate(resolved):
        if isinstance(spec, dict) and spec.get("auto") and isolate is not False:
            auto.append(i)
        else:
            groups[bool(plan) and (isolate is True or v["kind"] not in UNFRAMED)].append(i)
    for isolated, idx in groups.items():
        if not idx:
            continue
        with hidden(vl, plan if isolated else []):
            for i in idx:
                spec, v = resolved[i]
                out[i] = _capture(spec, v, params, vl, targets, (plan, why) if isolated else None)
    for i in auto:
        spec, v = resolved[i]
        focus = spec.get("targets") or targets or []
        if ground is None:
            ground = _ground_name(vl) or ""
        eye = v["vm"].inverted().translation
        cut = cutaway_plan(vl, eye, focus, keep=[ground] if ground else [])
        hide = list({o.name: o for o in [*plan, *cut]}.values())
        with hidden(vl, hide):
            out[i] = _capture(spec, v, params, vl, focus, (hide, why) if hide else None)
        if cut:
            out[i]["cutaway"] = [o.name for o in cut][:12]
    extras = []
    for i, (spec, v) in enumerate(resolved):
        im = out[i]
        if im is None:
            continue
        focus = (spec.get("targets") if isinstance(spec, dict) else None) or targets
        if isinstance(spec, dict) and spec.get("auto") and focus and im.get("flat", 0) > FLAT_USELESS:
            try:
                out[i] = _fallback(spec, v, params, vl, focus, im, max_size)
            except rt.OBBError:
                im["useless"] = True
        if v["kind"] == "camera" and focus and params.get("roi") is not False:
            try:
                roi = _roi(v, params, vl, focus)
            except rt.OBBError:
                roi = None
            if roi:
                extras.append(roi)
    return {"scene_revision": rt.REV.scene, "context_revision": rt.REV.context, "instance": rt.INSTANCE, "images": [*out, *extras]}


def _fallback(spec, v, params, vl, focus, im, max_size):
    """The close-up showed one flat colour: try other directions with the targets drawn alone; say what was tried."""
    tried = [v["kind"]]
    best = im
    plan, why = isolation_plan(vl, focus, True)
    with hidden(vl, plan):
        for kind in FALLBACK_VIEWS:
            if kind == v["kind"]:
                continue
            spec2 = {**spec, "kind": kind}
            v2 = resolve_view(spec2, focus, max_size, params.get("ortho"))
            im2 = _capture(spec2, v2, params, vl, focus, (plan, why))
            tried.append(kind)
            im2["fallback"] = {"from": tried[0], "why": f"the {tried[0]} close-up was one flat colour ({im['flat'] * 100:.0f}%)", "tried": list(tried)}
            if im2.get("flat", 0) <= FLAT_USELESS:
                return im2
            best = im2
    best["useless"] = True
    return best


ROI_SIZE = 640       # px, longest side of the zoomed camera view
ROI_MARGIN = 0.3     # of the targets' extent, on each side


def _roi(v, params, vl, focus):
    """The camera view zoomed onto `focus` (narrowed frustum, drawn at ROI_SIZE) when they are small in the frame."""
    dg = rt._depsgraph()
    vpm = v["pm"] @ v["vm"]
    xs, ys, names = [], [], []
    for name in focus:
        o = rt._obj(name)
        if o is None or o.type not in GEOMETRY_TYPES or not o.visible_get(view_layer=vl):
            continue
        names.append(o.name)
        lo, hi = rt.world_bbox(o, dg)
        for x in (lo[0], hi[0]):
            for y in (lo[1], hi[1]):
                for z in (lo[2], hi[2]):
                    c = vpm @ Vector((x, y, z, 1.0))
                    if c.w <= 1e-9:
                        continue
                    xs.append(c.x / c.w)
                    ys.append(c.y / c.w)
    if not xs:
        return None
    x0, x1 = max(-1.0, min(xs)), min(1.0, max(xs))
    y0, y1 = max(-1.0, min(ys)), min(1.0, max(ys))
    if x1 <= x0 or y1 <= y0 or ((x1 - x0) / 2) * ((y1 - y0) / 2) > ROI_SHARE:
        return None
    mx, my = max(0.04, (x1 - x0) * ROI_MARGIN), max(0.04, (y1 - y0) * ROI_MARGIN)
    x0, x1, y0, y1 = max(-1.0, x0 - mx), min(1.0, x1 + mx), max(-1.0, y0 - my), min(1.0, y1 + my)
    aspect = ((x1 - x0) * v["w"]) / ((y1 - y0) * v["h"])
    w, h = (ROI_SIZE, max(16, int(round(ROI_SIZE / aspect)))) if aspect >= 1 else (max(16, int(round(ROI_SIZE * aspect))), ROI_SIZE)
    sx, sy = 2.0 / (x1 - x0), 2.0 / (y1 - y0)
    zoom = Matrix(((sx, 0, 0, -(x1 + x0) / (x1 - x0)), (0, sy, 0, -(y1 + y0) / (y1 - y0)), (0, 0, 1, 0), (0, 0, 0, 1)))
    rv = {"kind": "camera", "w": w, "h": h, "vm": v["vm"], "pm": zoom @ v["pm"]}
    t0 = time.perf_counter()
    rgb, timing = draw(rv, params.get("shading"), params.get("overlays", False), params.get("aa") or CAPTURE_AA)
    png = _png(rgb, w, h)
    raw_hash = canonical_hash(rgb, hashlib.blake2b(rgb.tobytes(), digest_size=16).hexdigest())
    rect = [round((x0 + 1) / 2, 4), round((1 - y1) / 2, 4), round((x1 + 1) / 2, 4), round((1 - y0) / 2, 4)]
    inside = set(_in_frame(rv["vm"], rv["pm"]))
    return {"name": "camera-roi", "width": w, "height": h, "frame_hash": raw_hash, "png_sha256": hashlib.sha256(png).hexdigest(),
            "png_b64": base64.b64encode(png).decode("ascii"), "png_bytes": len(png),
            "view": {"kind": "roi", "of": "camera", "rect": rect, "zoom": round(min(sx, sy), 2), "targets": names[:12]},
            "view_matrix": _m(rv["vm"]), "projection": _m(rv["pm"]), "coverage": round(_coverage(rgb), 4),
            "in_frame": [n for n in names if n in inside][:16], "in_frame_count": len(inside), "empty": False,
            "flat": audit.frame_quality(rgb)["flat"],
            "shading": (str(params.get("shading")).upper() if params.get("shading") else find_view3d()[3].shading.type),
            "timing": {**timing, "total_ms": round((time.perf_counter() - t0) * 1000, 1)}}


def _capture(spec, v, params, vl, targets, isolation):
    t0 = time.perf_counter()
    overlays = params.get("overlays")
    if overlays is None and v["kind"] != "viewport":
        overlays = False   # selection outlines, gizmos and the camera frame are not part of the scene
    rgb, timing = draw(v, params.get("shading"), overlays, params.get("aa") or CAPTURE_AA)
    raw_hash = canonical_hash(rgb, hashlib.blake2b(rgb.tobytes(), digest_size=16).hexdigest())
    t1 = time.perf_counter()
    png = _png(rgb, v["w"], v["h"])
    t2 = time.perf_counter()
    cov = _coverage(rgb)
    in_frame = _in_frame(v["vm"], v["pm"])
    img = {
        "name": spec if isinstance(spec, str) else (spec.get("name") or v["kind"]),
        "width": v["w"], "height": v["h"], "frame_hash": raw_hash,
        "png_sha256": hashlib.sha256(png).hexdigest(), "png_b64": base64.b64encode(png).decode("ascii"),
        "png_bytes": len(png), "view": v["describe"], "view_matrix": _m(v["vm"]), "projection": _m(v["pm"]),
        "coverage": round(cov, 4), "in_frame": in_frame[:16], "in_frame_count": len(in_frame),
        "empty": cov < 0.004 and not in_frame,
        "flat": audit.frame_quality(rgb)["flat"],
        "shading": (str(params.get("shading")).upper() if params.get("shading") else find_view3d()[3].shading.type),
        "overlays": bool(overlays) if overlays is not None else None,
        "timing": {**timing, "png_ms": round((t2 - t1) * 1000, 1), "total_ms": round((time.perf_counter() - t0) * 1000, 1)},
    }
    if isolation:
        objs, why = isolation
        img["isolated"] = {"hidden": [o.name for o in objs][:12], "hidden_count": len(objs), "encloses": why}
    if targets and v["kind"] not in UNFRAMED:
        occ = _occluders(vl, v["vm"], targets)
        if occ:
            img["occluders"] = occ
    return img
