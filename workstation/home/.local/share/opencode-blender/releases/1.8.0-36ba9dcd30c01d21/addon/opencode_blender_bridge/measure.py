"""Measurements of a scene that the typed ops, their predicates and the quality gates share: where an object faces,
what a camera frames, where things are over the frames (2026-11-12; the last session's ledger shows a camera that needed
a recomputed Euler angle to stop framing nothing, and hair that lost its scale to a matrix assignment: numbers a model
should not have to compute by hand, and should not be believed about without a measurement).

Everything here reads. A function that steps through frames puts the frame back; the caller keeps the scene's own
handlers quiet around it (runtime.quiet in the add-on; a headless job has none).

Standalone (no relative imports, no bridge state): the add-on imports it, a headless job loads it by path.
"""
import math

import bpy
from mathutils import Matrix, Vector

AXES = {"X": (1.0, 0.0, 0.0), "-X": (-1.0, 0.0, 0.0), "Y": (0.0, 1.0, 0.0), "-Y": (0.0, -1.0, 0.0),
        "Z": (0.0, 0.0, 1.0), "-Z": (0.0, 0.0, -1.0)}
FORWARD_PROPERTY = "opencode_forward_axis"      # which local axis of an object is its front ("-Y" for a character)
MESHLIKE = {"MESH", "CURVE", "SURFACE", "META", "FONT"}
# where a camera stands for a named view of a subject: the direction it looks along
VIEW_DIRECTIONS = {"front": (0.0, 1.0, 0.0), "back": (0.0, -1.0, 0.0), "right": (-1.0, 0.0, 0.0), "left": (1.0, 0.0, 0.0),
                   "top": (0.0, 0.0, -1.0), "bottom": (0.0, 0.0, 1.0), "iso": (-0.6, 0.7, -0.4), "three_quarter": (-0.5, 0.8, -0.25)}


def r6(v):
    return round(float(v), 6) + 0.0


def vec(v, digits=6):
    return [round(float(x), digits) + 0.0 for x in v]


# ---- facing ---------------------------------------------------------------------------------------------------------------
def forward_axis(o):
    """The local axis that is the object's front: what an op recorded on it, else -Z for what looks down its -Z
    (cameras, lights) and -Y for everything else (Blender's front view looks along +Y, so a front faces -Y)."""
    given = o.get(FORWARD_PROPERTY)
    if isinstance(given, str) and given.upper() in AXES:
        return given.upper()
    return "-Z" if o.type in ("CAMERA", "LIGHT") else "-Y"


def world_forward(o, axis=None):
    q = o.matrix_world.to_quaternion()
    return (q @ Vector(AXES[(axis or forward_axis(o)).upper()])).normalized()


def angle_between(a, b, flat=False):
    """Degrees between two directions; flat: between their projections on the ground plane. None when one has no length."""
    a, b = Vector(a), Vector(b)
    if flat:
        a.z = b.z = 0.0
    if a.length < 1e-9 or b.length < 1e-9:
        return None
    return math.degrees(a.angle(b))


def facing_error(o, point=None, direction=None, axis=None, yaw_only=False):
    """Degrees between the object's front and the way to `point` (or `direction`)."""
    want = Vector(direction) if direction is not None else Vector(point) - o.matrix_world.translation
    return angle_between(world_forward(o, axis), want, flat=yaw_only)


# ---- what stands for an object ----------------------------------------------------------------------------------------------
def family(o):
    """The object and everything parented under it (a character: its rig and all its parts)."""
    out, stack = [], [o]
    while stack:
        x = stack.pop()
        out.append(x)
        stack.extend(x.children)
    return out


def object_points(o, dg, limit=128):
    """World points that stand for one object's extent: its evaluated vertices (evenly thinned), an armature's bone
    ends, else the corners of its bounds, else its origin."""
    mw = o.matrix_world
    if o.type in MESHLIKE:
        e = o.evaluated_get(dg)
        try:
            me = e.to_mesh()
        except RuntimeError:
            me = None
        if me is not None and len(me.vertices):
            n = len(me.vertices)
            step = max(1, n // limit)
            pts = [e.matrix_world @ me.vertices[i].co for i in range(0, n, step)]
            e.to_mesh_clear()
            return pts
        if me is not None:
            e.to_mesh_clear()
    if o.type == "ARMATURE" and o.data is not None and len(o.data.bones):
        pts = []
        for b in o.data.bones:
            pts += [mw @ b.head_local, mw @ b.tail_local]
        return pts
    if o.bound_box and o.type not in ("EMPTY", "LIGHT", "CAMERA", "SPEAKER", "LIGHT_PROBE"):
        return [mw @ Vector(c) for c in o.bound_box]
    return [mw.translation.copy()]


def points_of(objects, dg, limit=128):
    """Points of several objects, each with its family."""
    seen, pts = set(), []
    for o in objects:
        for x in family(o):
            if x.name in seen or x.type == "CAMERA":
                continue
            seen.add(x.name)
            pts += object_points(x, dg, limit)
    return pts


def bounds(points):
    lo = [min(p[i] for p in points) for i in range(3)]
    hi = [max(p[i] for p in points) for i in range(3)]
    return lo, hi


def center(points):
    lo, hi = bounds(points)
    return Vector([(a + b) / 2 for a, b in zip(lo, hi)])


# ---- what a camera frames ---------------------------------------------------------------------------------------------------
def frame_tangents(scene, cam):
    """(tan of half the horizontal angle, tan of half the vertical angle) of the picture as rendered (sensor fit and
    aspect included); for an orthographic camera (half width, half height) in metres. And whether it is orthographic."""
    frame = cam.data.view_frame(scene=scene)
    hx = max(abs(c.x) for c in frame)
    hy = max(abs(c.y) for c in frame)
    if cam.data.type == "ORTHO":
        return hx, hy, True
    depth = abs(frame[0].z) or 1.0
    return hx / depth, hy / depth, False


def camera_axes(cam):
    """(position, right, up, forward) of a camera in the world."""
    q = cam.matrix_world.to_quaternion()
    return cam.matrix_world.translation.copy(), q @ Vector((1, 0, 0)), q @ Vector((0, 1, 0)), q @ Vector((0, 0, -1))


def view_coords(scene, cam, points):
    """Each world point as (x, y, depth): x and y from 0 to 1 across the picture (0, 0 bottom left), depth in metres
    along the view."""
    from bpy_extras.object_utils import world_to_camera_view    # Blender's own projection: sensor fit, shift, ortho
    ortho = cam.data.type == "ORTHO"
    out = []
    for p in points:
        co = world_to_camera_view(scene, cam, Vector(p))
        if not ortho and co.z <= 1e-9:          # behind the lens: in no picture, whatever the division gives
            out.append((math.inf, math.inf, co.z))
        else:
            out.append((co.x, co.y, co.z))
    return out


def framing(scene, cam, points, margin=0.0):
    """How much of a set of points the camera frames: {fraction, points, outside{left,right,bottom,top,near,far},
    box[xmin,ymin,xmax,ymax] in picture coordinates, depth[min,max]}."""
    clip0, clip1 = cam.data.clip_start, cam.data.clip_end
    coords = view_coords(scene, cam, points)
    inside = 0
    outside = {"left": 0, "right": 0, "bottom": 0, "top": 0, "near": 0, "far": 0}
    for x, y, z in coords:
        bad = False
        for name, off in (("near", z < clip0), ("far", z > clip1), ("left", x < margin), ("right", x > 1 - margin),
                          ("bottom", y < margin), ("top", y > 1 - margin)):
            if off:
                outside[name] += 1
                bad = True
        inside += not bad
    finite = [(x, y) for x, y, z in coords if math.isfinite(x) and math.isfinite(y)]
    box = [r6(min(x for x, _ in finite)), r6(min(y for _, y in finite)), r6(max(x for x, _ in finite)), r6(max(y for _, y in finite))] if finite else None
    return {"fraction": r6(inside / len(coords)) if coords else 0.0, "points": len(coords),
            "outside": {k: v for k, v in outside.items() if v}, "box": box,
            "depth": [r6(min(z for _, _, z in coords)), r6(max(z for _, _, z in coords))] if coords else None}


def fit_distance(scene, cam, points, aim, forward, margin=0.08):
    """How far behind `aim` along -`forward` a camera with this lens must stand for every point to be in the picture
    with `margin` (a share of the picture) to spare on each side. For an orthographic camera: (distance, ortho scale)."""
    forward = Vector(forward).normalized()
    up_hint = Vector((0, 0, 1)) if abs(forward.z) < 0.999 else Vector((0, 1, 0))
    right = forward.cross(up_hint).normalized()
    up = right.cross(forward).normalized()
    tx, ty, ortho = frame_tangents(scene, cam)
    keep = max(1e-3, 1.0 - 2.0 * margin)
    need, xs, ys, zs = cam.data.clip_start, [], [], []
    for p in points:
        rel = Vector(p) - Vector(aim)
        x, y, z = abs(rel.dot(right)), abs(rel.dot(up)), rel.dot(forward)
        xs.append(x)
        ys.append(y)
        zs.append(z)
        if not ortho:
            need = max(need, x / (tx * keep) - z, y / (ty * keep) - z, cam.data.clip_start * 1.05 - z)
    if ortho:
        scale = cam.data.ortho_scale or 1.0
        grow = max(max(xs) / (tx * keep) if tx else 1.0, max(ys) / (ty * keep) if ty else 1.0)
        return max(-min(zs), 0.0) + cam.data.clip_start + 1.0, scale * grow
    return need, None


def look_rotation(position, target, roll_deg=0.0):
    """The world rotation (quaternion) of a camera at `position` that looks at `target`, its top towards +Z."""
    d = Vector(target) - Vector(position)
    if d.length < 1e-9:
        return None
    q = d.to_track_quat("-Z", "Y")
    if roll_deg:
        q = q @ Matrix.Rotation(math.radians(roll_deg), 4, "Z").to_quaternion()
    return q


def visible_fraction(scene, cam, objects, dg, limit=64):
    """Of the points of `objects` that are in the picture, the share the camera sees without another object in the
    way (a ray from the lens to each). {fraction, points, blockers{name: rays}} or None when none is in the picture."""
    own = {x.name for o in objects for x in family(o)}
    pos = cam.matrix_world.translation
    pts = points_of(objects, dg, limit)
    seen, total, blockers = 0, 0, {}
    for p, (x, y, z) in zip(pts, view_coords(scene, cam, pts)):
        if not (0 <= x <= 1 and 0 <= y <= 1 and z > cam.data.clip_start):
            continue
        total += 1
        d = Vector(p) - pos
        dist = d.length
        hit, loc, _n, _i, ob, _m = scene.ray_cast(dg, pos, d.normalized(), distance=dist + 1e-3)
        if not hit or ob is None or ob.name in own or (loc - pos).length >= dist - 2e-3:
            seen += 1
        else:
            blockers[ob.name] = blockers.get(ob.name, 0) + 1
    if not total:
        return None
    return {"fraction": r6(seen / total), "points": total, "blockers": dict(sorted(blockers.items(), key=lambda kv: -kv[1])[:8])}


# ---- over the frames --------------------------------------------------------------------------------------------------------
def frames_between(start, end, limit=240):
    """The frames start..end, thinned evenly to at most `limit` (the first and the last always among them)."""
    start, end = int(start), int(end)
    n = end - start + 1
    if n <= limit:
        return list(range(start, end + 1))
    step = (n - 1) / (limit - 1)
    return sorted({start + round(i * step) for i in range(limit)})


def track(scene, objects, frames):
    """{object name: [world matrix per frame]} with the scene put back at the frame it was at."""
    here = scene.frame_current
    out = {o.name: [] for o in objects}
    try:
        for f in frames:
            scene.frame_set(f)
            bpy.context.view_layer.update()
            for o in objects:
                out[o.name].append(o.matrix_world.copy())
    finally:
        scene.frame_set(here)
        bpy.context.view_layer.update()
    return out


def steps(matrices):
    """Per frame-to-frame step of one object's track: (metres moved, degrees turned)."""
    out = []
    for a, b in zip(matrices, matrices[1:]):
        qa, qb = a.to_quaternion(), b.to_quaternion()
        dot = min(1.0, abs(qa.dot(qb)))
        out.append(((b.translation - a.translation).length, math.degrees(2.0 * math.acos(dot))))
    return out


def median(values):
    s = sorted(values)
    n = len(s)
    return 0.0 if not n else s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def jumps(sizes, ratio=6.0, floor=0.0):
    """Steps that stand out of their own motion: larger than `ratio` times the median of the steps that move at all,
    and larger than `floor`. [(index of the step, size, median)]."""
    moving = [s for s in sizes if s > 1e-9]
    if len(moving) < 3:
        return []
    m = median(moving)
    return [(i, s, m) for i, s in enumerate(sizes) if s > max(floor, ratio * m)]


def curve_polyline(curve_obj, dg):
    """World points along a curve object as Blender evaluates it."""
    e = curve_obj.evaluated_get(dg)
    try:
        me = e.to_mesh()
    except RuntimeError:
        me = None
    if me is None or not len(me.vertices):
        pts = [curve_obj.matrix_world @ p.co.to_3d() for s in curve_obj.data.splines for p in (s.bezier_points if s.type == "BEZIER" else s.points)]
    else:
        pts = [e.matrix_world @ v.co for v in me.vertices]
        e.to_mesh_clear()
    return pts


def distance_to_polyline(p, pts):
    """Metres from a point to the nearest place on a polyline."""
    p = Vector(p)
    best = min((p - q).length for q in pts) if pts else math.inf
    for a, b in zip(pts, pts[1:]):
        ab = b - a
        l2 = ab.length_squared
        if l2 < 1e-18:
            continue
        t = max(0.0, min(1.0, (p - a).dot(ab) / l2))
        best = min(best, (p - (a + ab * t)).length)
    return best
