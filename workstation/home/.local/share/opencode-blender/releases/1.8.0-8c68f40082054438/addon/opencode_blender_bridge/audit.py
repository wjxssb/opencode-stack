"""Audit: what a model's eye cannot be trusted to find, measured by Blender.

  geometry_audit(targets)   the given objects (default: all) against the visible scene:
      below_ground   the lowest point under the ground (the largest thin horizontal body, a floor)      error ≥ 1 cm
                     (a structure — a slab ≥ 2 m long and ≤ 35 cm thick: a wall, a backdrop — only warns)
      penetration    one object inside another, different materials, ≥ 2 cm deep (depth, inside which, where)  error
      overlap        the same, 3 mm – 2 cm                                                                warn
      zfight         two faces in one plane, facing the same way, different materials (≥ 1 cm²): flicker in
                     the viewport, and in Cycles a shadow ray from one hits the other → black
                     error when the scene camera sees it, warn when hidden from it (or there is no camera)
      crossing       open surfaces (sheets) whose faces cross                                             warn
      floating       touches nothing and nothing within 5 mm (lowest point vs what is under it)           warn
      material       no material (default look) · an image texture without image data (magenta)       warn · error
    Not findings (listed as info, counted): joints (a small or elongated part whose END is inside a much bigger
    body: legs into a seat, a pole into a base, a sill into a wall), merges (overlaps of one material: the union
    looks like one body), same-material coplanar faces, contacts (< 3 mm).
  render_audit(image)       a rendered image of this scene: near-black clusters traced by ray to the object,
      material and cause under them (dark material · z-fighting with X · inside X · cavity/contact shadow under X ·
      unlit), native-resolution crops (error points first, then the black spots, then the objects of interest),
      a downscaled overview and the diff against a previous render.

2026-10-22, cozy-home session: the final render was judged by eye on a downscaled 1920×1080 frame and "both items
resolved" was reported while the cat's lowest point was 8.5 cm under the floor, pillows sat 12 cm inside the sofa
back, and the sofa's black spot was a coplanar face pair (BackCushion_F / Pillow_Rust tops at z = 0.95) the agent's
own scan had listed. All three are numbers; this module measures them.

Standalone (no relative imports, no bridge state): a headless job (`blender -b … --python`) loads it by path and
audits the exact copy it rendered. Inside the add-on, edit.py calls it after every edit.
"""
import base64
import hashlib
import math
import os
import struct
import time
import zlib
from collections import deque

import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree

AUDIT_VERSION = 2
MESHLIKE = {"MESH", "CURVE", "SURFACE", "META", "FONT"}   # evaluate to a mesh
PEN_ERROR = 0.02        # m
PEN_WARN = 0.003        # m; shallower is contact
GROUND_ERROR = 0.01     # m below the ground top
GROUND_WARN = 0.003
STRUCTURE = 2.0         # m: a slab at least this long and …
SLAB = 0.35             # … at most this thick is a structure (a wall, a floor, a sill, a backdrop)
ATTACH = 0.005          # m: a surface this close to another counts as attached (not floating)
COPLANAR = 0.0005       # m: plane distance of a z-fighting pair
PARALLEL = 0.9998       # cos of the angle between normals (≈ 1.1°)
ZF_AREA = 1e-4          # m²: 1 cm² of coplanar overlap
JOINT_VOL = 0.02        # a part whose bbox volume is ≤ 2 % of the other's …
ELONGATED = 3.0         # … or whose longest side is ≥ 3× its second …
JOINT_END = 0.45        # … with every inside point in the first or last 45 % of its extent (25 % of an elongated
ROD_END = 0.25          # part's length): a joint — unless a small part sinks in with its bottom end (a book into a shelf)
SAMPLES = 600           # vertices sampled per object for the parity (inside) test
POLY_SAMPLES = 3000     # triangles sampled per object (coplanar and inside tests)
SAMPLE_SPACING = 0.05   # m between sample points on a big triangle
MAX_PAIR_VERTS = 400_000
DARK_LUM = 0.06         # display-referred luminance of a "black" pixel
DARK_MIN_PX = 12
DARK_SHARE_SKIP = 0.25  # a quarter of the image black: a dark scene, not an artifact hunt
LIGHT_MATERIAL = 0.15   # base-colour luminance above which black cannot be the material
CROP_MAX = 640          # px, longest side of a crop sent to the model
OVERVIEW_MAX = 1600     # px, longest side of the overview of a render
RAY = Vector((0.3127, 0.5771, 0.7531)).normalized()   # parity ray, never axis-aligned with scene geometry
EPS = 1e-3


# ------------------------------------------------------------------------------------------------ bodies

def _dg():
    return bpy.context.evaluated_depsgraph_get()


def _visible(o, vl, render):
    if render:
        return not o.hide_render and not any(c.hide_render for c in o.users_collection)
    try:
        return o.visible_get(view_layer=vl)
    except Exception:
        return not o.hide_render


class Body:
    """One object's evaluated world-space mesh; AABB at once, vertices / polygons / BVH / polygon geometry on demand."""
    __slots__ = ("name", "obj", "lo", "hi", "verts", "polys", "mats", "tree", "closed", "built", "matset", "_geo", "tris")

    def __init__(self, o, dg):
        self.name = o.name
        self.obj = o
        e = o.evaluated_get(dg)
        mw = e.matrix_world
        pts = [mw @ Vector(c) for c in e.bound_box] if e.bound_box else [mw.translation]
        self.lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
        self.hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
        self.verts = self.polys = self.mats = self.tree = self._geo = self.tris = None
        self.closed = None
        self.built = False
        self.matset = frozenset(s.material.name for s in o.material_slots if s.material)

    def build(self, dg):
        if self.built:
            return self
        self.built = True
        self.verts, self.polys, self.mats, self.tris = [], [], [], []
        e = self.obj.evaluated_get(dg)
        try:
            me = e.to_mesh()
        except Exception:
            return self
        try:
            me.transform(e.matrix_world)
            self.verts = [v.co.copy() for v in me.vertices]
            self.polys = [tuple(p.vertices) for p in me.polygons]
            self.mats = [p.material_index for p in me.polygons]
            me.calc_loop_triangles()
            self.tris = [tuple(t.vertices) for t in me.loop_triangles]
        finally:
            e.to_mesh_clear()
        if self.polys:
            self.tree = BVHTree.FromPolygons(self.verts, self.polys, all_triangles=False)
            edges = {}
            for p in self.polys:
                n = len(p)
                for i in range(n):
                    a, b = p[i], p[(i + 1) % n]
                    k = (a, b) if a < b else (b, a)
                    edges[k] = edges.get(k, 0) + 1
            self.closed = all(c == 2 for c in edges.values())
        else:
            self.closed = False
        return self

    @property
    def dims(self):
        return self.hi - self.lo

    @property
    def volume(self):
        d = self.dims
        return max(1e-9, d.x) * max(1e-9, d.y) * max(1e-9, d.z)

    def geo(self):
        """Surface samples from the triangulation (always on the face, also for a concave n-gon or one wrapped around
        a hole, whose centroid can lie in the hole), at most POLY_SAMPLES triangles, evenly strided:
        (normal, area × stride, interior points, edge midpoints). A big triangle gets a barycentric grid of about one
        point per SAMPLE_SPACING, so a coplanar or penetrating part of a large face is found and measured."""
        if self._geo is None:
            out = []
            V = self.verts
            stride = max(1, len(self.tris) // POLY_SAMPLES)
            for a_, b_, c_ in self.tris[::stride]:
                a, b, c = V[a_], V[b_], V[c_]
                n = (b - a).cross(c - a)
                area = n.length / 2.0
                if area < 1e-12:
                    out.append((None, 0.0, (), ()))
                    continue
                k = max(1, min(12, int(math.ceil(math.sqrt(2.0 * area) / SAMPLE_SPACING))))
                ab, ac = b - a, c - a
                inner = tuple(a + ab * ((i + 1.0 / 3.0) / k) + ac * ((j + 1.0 / 3.0) / k) for i in range(k) for j in range(k - i))
                out.append((n.normalized(), area * stride, inner, ((a + b) / 2.0, (b + c) / 2.0, (c + a) / 2.0)))
            self._geo = out
        return self._geo

    def material_at(self, poly_index):
        try:
            mi = self.mats[poly_index]
            slots = self.obj.material_slots
            if slots and mi < len(slots) and slots[mi].material:
                return slots[mi].material.name
        except Exception:
            pass
        return None


def bodies_of(dg=None, vl=None, render=False):
    dg = dg or _dg()
    vl = vl or bpy.context.view_layer
    out = {}
    for o in vl.objects:
        if o.type not in MESHLIKE or not _visible(o, vl, render):
            continue
        try:
            out[o.name] = Body(o, dg)
        except Exception:
            continue
    return out


def _near_aabb(a, b, eps=EPS):
    return not (a.lo.x > b.hi.x + eps or b.lo.x > a.hi.x + eps or a.lo.y > b.hi.y + eps or b.lo.y > a.hi.y + eps
                or a.lo.z > b.hi.z + eps or b.lo.z > a.hi.z + eps)


def _in_box(v, b, eps=EPS):
    return b.lo.x - eps <= v.x <= b.hi.x + eps and b.lo.y - eps <= v.y <= b.hi.y + eps and b.lo.z - eps <= v.z <= b.hi.z + eps


def _inside(tree, p):
    """Parity test along RAY: True inside, False outside, None undecidable (ray trapped)."""
    o = p
    n = 0
    for _ in range(64):
        loc, nor, idx, dist = tree.ray_cast(o, RAY, 1e4)
        if loc is None:
            return n % 2 == 1
        n += 1
        o = loc + RAY * 1e-5
    return None


def _penetration(A, B):
    """A's sampled vertices and points on its faces inside B's closed volume → (count, max depth, deepest point,
    inside points). Face points matter: a pole through a box has no vertex inside it."""
    if not B.closed or not A.verts or B.tree is None:
        return 0, 0.0, None, []
    cands = list(A.verts[::max(1, len(A.verts) // SAMPLES)])
    if A.polys and _near_aabb(A, B):
        for n, a, inner, edges in A.geo():
            if n is not None:
                cands.extend(inner)
                cands.extend(edges)
    count, depth, where = 0, 0.0, None
    lo, hi = [math.inf] * 3, [-math.inf] * 3   # the bounds of every inside point (the joint test reads these)
    for v in cands:
        if not _in_box(v, B):
            continue
        if _inside(B.tree, v):
            count += 1
            for k in range(3):
                lo[k] = min(lo[k], v[k])
                hi[k] = max(hi[k], v[k])
            loc, nor, idx, dist = B.tree.find_nearest(v)
            if dist is not None and dist > depth:
                depth, where = dist, v
    return count, depth, where, ((lo, hi) if count else None)


def _coplanar(A, B):
    """Area of A's faces lying in one of B's faces and facing the same way (z-fighting), a point of it, and up to
    24 (point, normal) samples of it (for the visibility test)."""
    if not A.polys or B.tree is None:
        return 0.0, None, []
    area, where, pts = 0.0, None, []
    for n, a, interior, _edges in A.geo():
        if n is None or not any(_in_box(s, B, 0.01) for s in (interior[0], interior[-1], *_edges)):
            continue
        hit = 0
        # interior points only: an edge shared with a flush neighbour is not an overlap
        for s in interior:
            loc, nor, idx, dist = B.tree.find_nearest(s, COPLANAR * 2)
            if loc is not None and dist <= COPLANAR and nor.dot(n) >= PARALLEL:
                hit += 1
                if len(pts) < 20000:
                    pts.append((s, n))
        if hit:
            area += a * hit / len(interior)
            if where is None:
                where = interior[0]
    if len(pts) > 48:   # spread over the whole coplanar region: part of it may be covered, another part in plain view
        step = len(pts) / 48.0
        pts = [pts[int(i * step)] for i in range(48)]
    return area, where, pts


class CameraView:
    """Can the scene camera see a point? One BVH over all bodies, built on first use."""

    def __init__(self, scene, bodies, dg):
        self.scene, self.bodies, self.dg = scene, bodies, dg
        self.cam = scene.camera if scene is not None else None
        self.tree = None

    def _build(self):
        V, P = [], []
        for b in self.bodies.values():
            b.build(self.dg)
            off = len(V)
            V.extend(b.verts)
            P.extend(tuple(i + off for i in p) for p in b.polys)
        self.tree = BVHTree.FromPolygons(V, P, all_triangles=False) if P else None

    def sees(self, p, n=None, tol=0.005):
        if self.cam is None:
            return None
        from bpy_extras.object_utils import world_to_camera_view
        c = world_to_camera_view(self.scene, self.cam, p)
        if c.z <= 0 or not (0.0 <= c.x <= 1.0 and 0.0 <= c.y <= 1.0):
            return False
        if self.cam.data.type == "ORTHO":
            d = (self.cam.matrix_world.to_3x3() @ Vector((0, 0, -1))).normalized()
            o = p - d * 1000.0
        else:
            o = self.cam.matrix_world.translation
            d = (p - o).normalized()
        if n is not None and n.dot(-d) <= 0.0:
            return False
        if self.tree is None:
            self._build()
        if self.tree is None:
            return True
        loc, nor, idx, dist = self.tree.ray_cast(o, d, 1e5)
        return loc is None or (loc - p).length <= tol

    def any(self, samples):
        """None without a camera; else whether any (point, normal) sample is visible."""
        if self.cam is None:
            return None
        return any(self.sees(p, n) for p, n in samples)


def _span(P, box, axis):
    """Where the inside points lie along P's extent on `axis`, as (t_min, t_max) in 0..1, or None."""
    lo, hi = P.lo[axis], P.hi[axis]
    ext = hi - lo
    if ext < 1e-6 or not box:
        return None
    return (box[0][axis] - lo) / ext, (box[1][axis] - lo) / ext


def _at_end(P, box, axis, share=JOINT_END):
    t = _span(P, box, axis)
    return t is not None and (t[1] <= share or t[0] >= 1.0 - share)


def _sinks(P, box):
    """P's inside part is its bottom end: it sinks into what is under it (not a leg pushed up into a seat)."""
    t = _span(P, box, 2)
    return t is not None and t[1] <= JOINT_END


def _shallow_end(P, box, axis, share=0.10):
    """Every inside point within the first or last `share` of P's extent along `axis` (an edge tucked in)."""
    t = _span(P, box, axis)
    return t is not None and (t[1] <= share or t[0] >= 1.0 - share)


def _structure(b):
    d = sorted(b.dims)
    return d[2] >= STRUCTURE and d[0] <= SLAB


def _joint(P, H, box, hbox):
    """A construction joint, not a defect: an END of an elongated part or of a part much smaller than H is inside H
    (legs, poles, a sill), the overlap is a thin edge strip (≤ 10 %) of BOTH parts (a back panel under the top board;
    a pillow pushed into a cushion is not), or both are structures (walls meeting at a corner).
    box / hbox: bounds of P's points inside H / of H's points inside P (None: none)."""
    d = P.dims
    order = sorted(range(3), key=lambda k: d[k])
    elongated = d[order[2]] >= ELONGATED * max(1e-6, d[order[1]])
    tiny = P.volume <= JOINT_VOL * H.volume
    if elongated and _at_end(P, box, order[2], ROD_END):
        return "elongated"
    if tiny and not _sinks(P, box) and any(_at_end(P, box, k) for k in range(3)):
        return "small part"
    if any(_shallow_end(P, box, k) for k in range(3)) and (hbox is None or any(_shallow_end(H, hbox, k) for k in range(3))):
        return "edge tucked in"
    if _structure(P) and _structure(H):
        return "structures"
    return None


def _ground(bodies):
    """The ground: the lowest top among the largest thin horizontal bodies (a floor slab or plane)."""
    cands = []
    for b in bodies.values():
        d = b.dims
        fp = d.x * d.y
        if d.z <= 0.3 and fp >= 2.0:
            cands.append((fp, b))
    if not cands:
        return None
    top = max(fp for fp, _ in cands)
    g = min((b for fp, b in cands if fp >= 0.5 * top), key=lambda b: b.hi.z)
    return {"name": g.name, "z": round(g.hi.z, 4), "lo": [round(g.lo.x, 3), round(g.lo.y, 3)], "hi": [round(g.hi.x, 3), round(g.hi.y, 3)]}


def _gap_below(T, bodies, dg):
    """Air between T's lowest vertices and the nearest body straight under them (None: nothing below)."""
    lowest = sorted(T.verts, key=lambda v: v.z)[:16]
    gap = None
    down = Vector((0, 0, -1))
    for O in bodies.values():
        if O.name == T.name or O.lo.z > T.lo.z + EPS:
            continue
        if O.hi.x < T.lo.x - EPS or O.lo.x > T.hi.x + EPS or O.hi.y < T.lo.y - EPS or O.lo.y > T.hi.y + EPS:
            continue
        O.build(dg)
        if O.tree is None:
            continue
        for v in lowest:
            loc, nor, idx, dist = O.tree.ray_cast(v, down, 50.0)
            if loc is not None and (gap is None or dist < gap):
                gap = dist
    return None if gap is None else round(gap, 4)


def _nearest_surface(T, bodies, dg, reach=0.05):
    """Smallest distance from T's sampled vertices to any other body within `reach` of its bounds."""
    best, who = None, None
    step = max(1, len(T.verts) // 200)
    for O in bodies.values():
        if O.name == T.name or not _near_aabb(T, O, reach):
            continue
        O.build(dg)
        if O.tree is None:
            continue
        for v in T.verts[::step]:
            loc, nor, idx, dist = O.tree.find_nearest(v, reach)
            if loc is not None and (best is None or dist < best):
                best, who = dist, O.name
    return best, who


def touching(T, O, dg):
    """Whether two bodies touch: surfaces intersect, one lies within ATTACH of the other, or one sits wholly inside the other
    (a part jammed in is not a part come off)."""
    T.build(dg)
    O.build(dg)
    if T.tree is None or O.tree is None:
        return None
    if T.tree.overlap(O.tree):
        return True
    for A, B in ((T, O), (O, T)):
        step = max(1, len(A.verts) // 200)
        for v in A.verts[::step]:
            loc, nor, idx, dist = B.tree.find_nearest(v, ATTACH)
            if loc is not None:
                return True
    small, big = (T, O) if T.volume <= O.volume else (O, T)
    return bool(small.verts) and _inside(big.tree, small.verts[0]) is True


def gap_between(T, O, dg, reach=5.0):
    """The smallest distance between two bodies' sampled surfaces, up to `reach` m (None beyond it)."""
    best = None
    for A, B in ((T, O), (O, T)):
        A.build(dg)
        B.build(dg)
        if B.tree is None:
            continue
        step = max(1, len(A.verts) // 400)
        for v in A.verts[::step]:
            loc, nor, idx, dist = B.tree.find_nearest(v, reach)
            if loc is not None and (best is None or dist < best):
                best = dist
    return None if best is None else round(best, 4)


def contact_graph(names=None, budget_s=3.0, dg=None, vl=None):
    """Which visible mesh objects touch which (pairs sorted by name), among `names` and their neighbours (default every one).
    `complete` is False when the budget ran out: a pair not listed is then unknown, not apart. 2026-11-08: an edit that lifted a
    fuselage 1.6 m left wings, engine bells and the body flap floating, and the audit called the lost penetrations fixed."""
    t0 = time.perf_counter()
    dg = dg or _dg()
    vl = vl or bpy.context.view_layer
    bodies = bodies_of(dg, vl)
    subject = [n for n in (names or list(bodies)) if n in bodies]
    pairs, seen, complete = set(), set(), True
    for tn in subject:
        T = bodies[tn]
        for on, O in bodies.items():
            if on == tn or not _near_aabb(T, O, ATTACH):
                continue
            key = (tn, on) if tn < on else (on, tn)
            if key in seen:
                continue
            if time.perf_counter() - t0 > budget_s:
                complete = False
                break
            seen.add(key)
            if len(T.build(dg).verts) + len(O.build(dg).verts) > MAX_PAIR_VERTS:
                complete = False
                continue
            if touching(T, O, dg):
                pairs.add(key)
        if not complete:
            break
    return {"pairs": sorted([list(k) for k in pairs]), "complete": complete, "objects": len(bodies), "ms": round((time.perf_counter() - t0) * 1000)}


def _v3(v):
    return None if v is None else [round(v.x, 4), round(v.y, 4), round(v.z, 4)]


def finding_key(f):
    return f"{f['kind']}:{'|'.join(sorted(f.get('objects') or []))}"


def _finding(kind, severity, objects, say, **extra):
    f = {"kind": kind, "severity": severity, "objects": objects, "say": say, **extra}
    f["key"] = finding_key(f)
    return f


def _material_findings(T):
    o = T.obj
    out = []
    if o.type == "MESH" and not T.matset:
        out.append(_finding("material", "warn", [T.name], f"{T.name} has no material: it renders with the default look"))
    for m in {s.material for s in o.material_slots if s.material}:
        if not (m.use_nodes and m.node_tree):
            continue
        for n in m.node_tree.nodes:
            if n.type != "TEX_IMAGE":
                continue
            img = n.image
            if img is None:
                out.append(_finding("material", "warn", [T.name], f"{T.name}: material {m.name} has an Image Texture node without an image"))
            elif not img.has_data and img.source == "FILE" and not (img.packed_file or os.path.isfile(bpy.path.abspath(img.filepath))):
                out.append(_finding("material", "error", [T.name], f"{T.name}: material {m.name} uses image {img.name} whose file is missing ({img.filepath}) — renders magenta",
                                    image=img.filepath))
    return out


def geometry_audit(targets=None, budget_s=1.5, dg=None, vl=None, render=False, materials=True, scene=None):
    """Audit `targets` (object names; default every visible mesh-like object) against the visible scene."""
    t0 = time.perf_counter()
    dg = dg or _dg()
    vl = vl or bpy.context.view_layer
    bodies = bodies_of(dg, vl, render)
    ground = _ground(bodies)
    camview = CameraView(scene or bpy.context.scene, bodies, dg)
    wanted = list(dict.fromkeys(targets)) if targets else list(bodies)
    names = [t for t in wanted if t in bodies]
    missing = [t for t in wanted if t not in bodies]
    findings, info, pairs = [], [], []
    checked, complete, unchecked = [], [], []
    pair_done = {}
    truncated = False

    def over():
        return time.perf_counter() - t0 > budget_s

    for tn in names:
        if over():
            truncated = True
            break
        T = bodies[tn].build(dg)
        checked.append(tn)
        touching = False
        if materials:
            findings.extend(_material_findings(T))
        if ground is not None and ground["name"] != tn and T.verts:
            cx, cy = (T.lo.x + T.hi.x) / 2, (T.lo.y + T.hi.y) / 2
            if ground["lo"][0] <= cx <= ground["hi"][0] and ground["lo"][1] <= cy <= ground["hi"][1]:
                # measured on the geometry, not on the bounding box: a path curve's box is padded by its points' radius
                # (2026-11-12: a street curve 0.65 m above the ground was reported 0.35 m below it)
                low = min(T.verts, key=lambda v: v.z)
                below = ground["z"] - low.z
                if below > GROUND_WARN:
                    structure = _structure(T)
                    findings.append(_finding("below_ground", "error" if below >= GROUND_ERROR and not structure else "warn", [tn, ground["name"]],
                                             f"{tn} goes {below:.3f} m below the ground ({ground['name']}, top z={ground['z']:.3f}); lowest point "
                                             f"{_v3(low)}{' (a structure: only a warning)' if structure else ''}", depth=round(below, 4), where=_v3(low)))
        done_all = True
        for on, O in bodies.items():
            if on == tn or not _near_aabb(T, O, ATTACH):
                continue
            key = (tn, on) if tn < on else (on, tn)
            if key in pair_done:
                touching = touching or pair_done[key]
                continue
            if over():
                truncated = True
                done_all = False
                unchecked.append([tn, on])
                continue
            O.build(dg)
            if T.tree is None or O.tree is None:
                continue
            if len(T.verts) + len(O.verts) > MAX_PAIR_VERTS:
                unchecked.append([tn, on])
                done_all = False
                continue
            ov = T.tree.overlap(O.tree)
            ca, da, pa, ia = _penetration(T, O)
            cb, db, pb, ib = _penetration(O, T)
            # the inserted part: the deeper one; at (nearly) equal depths the smaller one (a pillow in a cushion,
            # not the cushion's edge in the pillow)
            a_first = da > db * 1.2 or (db <= da * 1.2 and T.volume <= O.volume)
            if a_first:
                P, H, depth, where, box, hbox, n_in = T, O, max(da, db), pa if da >= db else pb, ia, ib, ca
            else:
                P, H, depth, where, box, hbox, n_in = O, T, max(da, db), pb if db >= da else pa, ib, ia, cb
            same = bool(T.matset) and T.matset == O.matset
            zf_area, zf_where, zf_pts = _coplanar(T, O)
            zb, zbw, zbp = _coplanar(O, T)
            zf_pts = zf_pts + zbp   # either side's points may be the visible ones
            if zf_area > 0 and zb > 0:   # each side over-counts its own big faces: the smaller estimate is the overlap
                if zb < zf_area:
                    zf_area, zf_where = zb, zbw
            elif zb > zf_area:
                zf_area, zf_where = zb, zbw
            row = {"a": tn, "b": on, "overlap_faces": len(ov), "depth": round(depth, 4), "where": _v3(where),
                   "inside": P.name if depth > 0 else None, "host": H.name if depth > 0 else None, "same_material": same}
            if zf_area >= ZF_AREA:
                row["zfight_area_cm2"] = round(zf_area * 1e4, 1)
                if same:
                    info.append({"kind": "zfight_same_material", "objects": [tn, on], "area_cm2": row["zfight_area_cm2"]})
                else:
                    seen = camview.any(zf_pts)
                    sev = "error" if seen else "warn"
                    how = ("seen by the camera" if seen else "hidden from the camera" if seen is False else "no camera to check")
                    findings.append(_finding("zfight", sev, [tn, on],
                                             f"{tn} and {on} have faces in one plane facing the same way ({zf_area * 1e4:.1f} cm² near {_v3(zf_where)}, {how}): "
                                             f"z-fighting in the viewport, black or speckled in Cycles — move one by ≥ 1 mm or remove the hidden face",
                                             area_cm2=round(zf_area * 1e4, 1), where=_v3(zf_where), visible=seen))
            near = bool(ov) or depth > 0 or zf_area >= ZF_AREA
            if not near:
                d, _ = _nearest_surface(T, {on: O}, dg, ATTACH)
                near = d is not None and d <= ATTACH
            pair_done[key] = near
            touching = touching or near
            if depth >= PEN_WARN and ground is not None and ground["name"] in (P.name, H.name):
                row["kind"] = "into_ground"   # the below_ground check measures it from the ground's top
            elif depth >= PEN_WARN:
                joint = _joint(P, H, box, hbox)
                if joint:
                    row["kind"] = "joint"
                    info.append({"kind": "joint", "objects": [P.name, H.name], "depth": round(depth, 4), "why": joint})
                elif same:
                    row["kind"] = "merge"
                    info.append({"kind": "merge", "objects": [P.name, H.name], "depth": round(depth, 4)})
                elif depth >= PEN_ERROR:
                    row["kind"] = "penetration"
                    findings.append(_finding("penetration", "error", [P.name, H.name],
                                             f"{P.name} is {depth:.3f} m inside {H.name} (deepest at {_v3(where)}; {n_in} sampled surface points inside)",
                                             depth=round(depth, 4), where=_v3(where), inside=P.name, host=H.name))
                else:
                    row["kind"] = "overlap"
                    findings.append(_finding("overlap", "warn", [P.name, H.name], f"{P.name} reaches {depth * 1000:.0f} mm into {H.name} at {_v3(where)}",
                                             depth=round(depth, 4), where=_v3(where), inside=P.name, host=H.name))
            elif ov and not T.closed and not O.closed:
                row["kind"] = "crossing"
                findings.append(_finding("crossing", "warn", [tn, on], f"{tn} and {on} are open surfaces whose faces cross ({len(ov)} face pairs)",
                                         overlap_faces=len(ov)))
            else:
                row["kind"] = "contact" if near else "near"
            pairs.append(row)
        if done_all:
            complete.append(tn)
        if (ground is not None and ground["name"] != tn and not touching and T.verts and T.lo.z - ground["z"] > ATTACH and not over()):
            d, who = _nearest_surface(T, bodies, dg)
            if d is None or d > ATTACH:
                gap = _gap_below(T, bodies, dg)
                findings.append(_finding("floating", "warn", [tn],
                                         f"{tn} touches nothing ({'nothing within 5 cm' if d is None else f'nearest surface {d * 1000:.0f} mm away ({who})'}); "
                                         f"{'nothing under it' if gap is None else f'{gap:.3f} m of air under it'}", gap=gap, nearest=who))
    order = {"error": 0, "warn": 1}
    findings.sort(key=lambda f: (order.get(f["severity"], 2), -(f.get("depth") or f.get("area_cm2", 0) / 100 or f.get("gap") or 0)))
    return {"version": AUDIT_VERSION, "kind": "geometry", "ground": ground, "checked": checked, "complete": complete,
            "missing": missing, "objects": len(bodies), "findings": findings, "info": info[:80], "pairs": pairs[:400],
            "joints": sum(1 for i in info if i["kind"] == "joint"), "merges": sum(1 for i in info if i["kind"] == "merge"),
            "contacts": sum(1 for p in pairs if p.get("kind") == "contact"), "truncated": truncated, "unchecked": unchecked[:20],
            "errors": sum(1 for f in findings if f["severity"] == "error"), "warnings": sum(1 for f in findings if f["severity"] == "warn"),
            "ms": round((time.perf_counter() - t0) * 1000, 1)}


# ------------------------------------------------------------------------------------------------ images

def png_bytes(rgb8):
    """uint8 (h, w, 3), rows top first → PNG bytes (Up filter, zlib level 1)."""
    import numpy as np
    h, w = rgb8.shape[:2]
    rows = rgb8.reshape(h, w * 3)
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


def load_rgb(path):
    """Image file → float32 (h, w, 3) rows top-down (Blender stores them bottom-up), display-referred values."""
    import numpy as np
    img = bpy.data.images.load(path, check_existing=False)
    try:
        w, h = int(img.size[0]), int(img.size[1])
        if w == 0 or h == 0:
            raise ValueError(f"{path}: empty image")
        c = img.channels
        buf = np.empty(w * h * c, dtype=np.float32)
        img.pixels.foreach_get(buf)
        px = buf.reshape(h, w, c)[::-1]
        rgb = px[..., :3] if c >= 3 else np.repeat(px[..., :1], 3, axis=2)
        return np.ascontiguousarray(rgb, dtype=np.float32)
    finally:
        try:
            bpy.data.images.remove(img)
        except Exception:
            pass


def to8(rgb):
    import numpy as np
    return np.clip(rgb * 255.0 + 0.5, 0, 255).astype(np.uint8) if rgb.dtype != np.uint8 else rgb


def resize(rgb, w2, h2):
    """Bilinear resize (float or uint8 in, float out)."""
    import numpy as np
    H, W = rgb.shape[:2]
    src = rgb.astype(np.float32)
    ys = np.clip((np.arange(h2) + 0.5) * H / h2 - 0.5, 0, H - 1)
    xs = np.clip((np.arange(w2) + 0.5) * W / w2 - 0.5, 0, W - 1)
    y0 = np.floor(ys).astype(int)
    x0 = np.floor(xs).astype(int)
    y1 = np.minimum(y0 + 1, H - 1)
    x1 = np.minimum(x0 + 1, W - 1)
    wy = (ys - y0)[:, None, None]
    wx = (xs - x0)[None, :, None]
    top = src[y0][:, x0] * (1 - wx) + src[y0][:, x1] * wx
    bot = src[y1][:, x0] * (1 - wx) + src[y1][:, x1] * wx
    return top * (1 - wy) + bot * wy


def frame_quality(rgb8):
    """Share of a frame that is one flat colour (a wall filling the view, an empty grey): useless above ~0.92."""
    import numpy as np
    s = rgb8[::4, ::4].astype(np.int16)
    med = np.median(s.reshape(-1, 3), axis=0)
    flat = float((np.abs(s - med).max(axis=2) <= 6).mean())
    return {"flat": round(flat, 3), "useless": flat > 0.92}


def _components(mask, min_px, limit=4000):
    """4-connected components of a boolean mask → [(n, y0, y1, x0, x1, cy, cx)], largest first."""
    import numpy as np
    h, w = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    ys, xs = np.nonzero(mask)
    out = []
    for y0, x0 in zip(ys.tolist(), xs.tolist()):
        if seen[y0, x0]:
            continue
        seen[y0, x0] = True
        q = deque([(y0, x0)])
        n = sy = sx = 0
        ymin, ymax, xmin, xmax = y0, y0, x0, x0
        while q:
            y, x = q.popleft()
            n += 1
            sy += y
            sx += x
            ymin, ymax, xmin, xmax = min(ymin, y), max(ymax, y), min(xmin, x), max(xmax, x)
            for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    q.append((ny, nx))
        if n >= min_px:
            out.append((n, ymin, ymax, xmin, xmax, sy // n, sx // n))
            if len(out) >= limit:
                break
    out.sort(key=lambda c: -c[0])
    return out


def dark_clusters(rgb, lum_max=DARK_LUM, min_px=DARK_MIN_PX):
    lum = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
    mask = lum < lum_max
    n = int(mask.sum())
    share = n / mask.size
    if share > DARK_SHARE_SKIP:
        return {"pixels": n, "share": round(share, 4), "clusters": [],
                "note": f"{share * 100:.0f}% of the image is near black: a dark scene, not scanned for spots"}
    step = 1
    while n // (step * step) > 60_000:
        step *= 2
    comps = _components(mask[::step, ::step], max(1, min_px // (step * step)))
    clusters = []
    for cn, y0, y1, x0, x1, cy, cx in comps[:24]:
        # the representative pixel: the cluster pixel nearest its centroid (a thin L-shaped cluster's centroid is outside it)
        sub = mask[y0 * step:(y1 + 1) * step, x0 * step:(x1 + 1) * step]
        yy, xx = sub.nonzero()
        k = int(((yy + y0 * step - cy * step) ** 2 + (xx + x0 * step - cx * step) ** 2).argmin()) if len(yy) else 0
        px, py = (int(xx[k]) + x0 * step, int(yy[k]) + y0 * step) if len(yy) else (cx * step, cy * step)
        clusters.append({"pixels": cn * step * step, "x": [x0 * step, x1 * step + step - 1], "y": [y0 * step, y1 * step + step - 1],
                         "cx": px, "cy": py})
    return {"pixels": n, "share": round(share, 4), "clusters": clusters, "subsampled": step}


class SceneRays:
    """One BVH over the whole rendered scene (world space) and the camera's pixel rays; polygon → object."""

    def __init__(self, bodies, dg, scene, cam, W, H):
        self.bodies = bodies
        self.owner, self.offset = [], {}
        V, P = [], []
        for b in bodies.values():
            b.build(dg)
            if not b.polys:
                continue
            off = len(V)
            self.offset[b.name] = len(P)
            V.extend(b.verts)
            P.extend(tuple(i + off for i in p) for p in b.polys)
            self.owner.extend([b.name] * len(b.polys))
        self.tree = BVHTree.FromPolygons(V, P, all_triangles=False) if P else None
        self.cam, self.scene, self.W, self.H = cam, scene, W, H
        self.ortho = cam.data.type == "ORTHO"
        corners = [Vector(c) for c in cam.data.view_frame(scene=scene)]
        self.TL = min(corners, key=lambda c: (c.x - c.y))
        self.TR = max(corners, key=lambda c: (c.x + c.y))
        self.BL = min(corners, key=lambda c: (c.x + c.y))
        self.mw = cam.matrix_world
        self.origin = self.mw.translation
        self.forward = (self.mw.to_3x3() @ Vector((0, 0, -1))).normalized()

    def ray(self, x, y):
        u, v = (x + 0.5) / self.W, (y + 0.5) / self.H
        p = self.TL + (self.TR - self.TL) * u + (self.BL - self.TL) * v
        if self.ortho:
            return self.mw @ Vector((p.x, p.y, 0.0)), self.forward
        wp = self.mw @ p
        return self.origin, (wp - self.origin).normalized()

    def hit(self, x, y):
        if self.tree is None:
            return None
        o, d = self.ray(x, y)
        loc, nor, idx, dist = self.tree.ray_cast(o, d, 1e4)
        if loc is None:
            return None
        name = self.owner[idx]
        local = idx - self.offset[name]
        body = self.bodies[name]
        return {"object": name, "material": body.material_at(local), "location": _v3(loc), "distance": round(dist, 3),
                "backface": bool(nor.dot(d) > 0), "polygon": local, "_loc": loc, "_nor": nor, "_dir": d}

    def pixel(self, p):
        """World point → (x, y) pixel (top-down) or None when behind the camera."""
        from bpy_extras.object_utils import world_to_camera_view
        c = world_to_camera_view(self.scene, self.cam, Vector(p))
        if c.z <= 0:
            return None
        return c.x * self.W, (1.0 - c.y) * self.H


def material_colour(name):
    m = bpy.data.materials.get(name) if name else None
    if m is None:
        return None
    if m.use_nodes and m.node_tree:
        for n in m.node_tree.nodes:
            if n.type == "BSDF_PRINCIPLED":
                bc = n.inputs.get("Base Color")
                return [round(c, 3) for c in bc.default_value[:3]] if bc is not None and not bc.is_linked else None
            if n.type == "EMISSION":
                return [round(c, 3) for c in n.inputs[0].default_value[:3]]
        return None
    return [round(c, 3) for c in m.diffuse_color[:3]]


def _lum(c):
    return None if c is None else 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def spot_cause(rays, hit, dg):
    """Why a pixel on a surface rendered black: dark material, z-fighting with X, inside X, a cavity under X, or unlit."""
    col = material_colour(hit["material"])
    lum = _lum(col)
    hit["material_colour"] = col
    if lum is not None and lum <= LIGHT_MATERIAL:
        return "dark material", None, f"its material {hit['material']} is dark (base colour {col})"
    p, n, d = hit["_loc"], hit["_nor"], hit["_dir"]
    if n.dot(d) > 0:
        n = -n
    owner = hit["object"]
    for O in rays.bodies.values():
        if O.name == owner or not _in_box(p, O, 0.002) or O.tree is None:
            continue
        loc, nor, idx, dist = O.tree.find_nearest(p, COPLANAR * 4)
        if loc is not None and dist <= COPLANAR * 2 and abs(nor.dot(n)) >= PARALLEL and nor.dot(n) > 0:
            return "zfight", O.name, f"the surface lies in one plane with a face of {O.name} facing the same way (coplanar faces: black in Cycles)"
    for O in rays.bodies.values():
        if O.name == owner or not O.closed or not _in_box(p, O) or O.tree is None:
            continue
        if _inside(O.tree, p + n * 1e-4):
            return "inside", O.name, f"the visible surface is inside {O.name} (interpenetration: light cannot reach it)"
    if rays.tree is not None:
        loc, nor, idx, dist = rays.tree.ray_cast(p + n * 1e-4, n, 0.3)
        if loc is not None:
            other = rays.owner[idx]
            return "cavity", other, f"{other} is {dist * 100:.0f} cm in front of it (a narrow cavity or contact shadow)"
    if hit["backface"]:
        return "backface", None, "the camera sees the back of this face (inverted normal or open mesh)"
    return "unlit", None, "nothing covers it: the light does not reach this surface"


def shrink(sub, max_side):
    """Downscale a crop so its longest side is ≤ max_side: box average by an integer factor, then nearest."""
    import numpy as np
    h, w = sub.shape[:2]
    k = int(max(h, w) // max_side)
    if k >= 2:
        sub = sub[:h // k * k, :w // k * k].reshape(h // k, k, w // k, k, 3).mean(axis=(1, 3))
        h, w = sub.shape[:2]
    if max(h, w) > max_side:
        f = max_side / max(h, w)
        ys = (np.arange(max(1, int(h * f))) / f).astype(int).clip(0, h - 1)
        xs = (np.arange(max(1, int(w * f))) / f).astype(int).clip(0, w - 1)
        sub = sub[ys][:, xs]
    return sub


def crop(rgb, x0, y0, x1, y1, name, label=None, margin=0.15, max_side=CROP_MAX, scale_max=4):
    """A native-resolution crop as an image dict: integer upscale when small, area stride when large."""
    import numpy as np
    H, W = rgb.shape[:2]
    mw, mh = int((x1 - x0) * margin) + 8, int((y1 - y0) * margin) + 8
    x0, y0, x1, y1 = max(0, int(x0) - mw), max(0, int(y0) - mh), min(W, int(math.ceil(x1)) + mw), min(H, int(math.ceil(y1)) + mh)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    sub = rgb[y0:y1, x0:x1]
    long_side = max(x1 - x0, y1 - y0)
    scale = 1
    if long_side < max_side:
        scale = max(1, min(scale_max, int(max_side / long_side + 0.25)))
        sub = np.repeat(np.repeat(sub, scale, axis=0), scale, axis=1)
    elif long_side > max_side:
        sub = shrink(sub, max_side)
        scale = round(max(sub.shape[:2]) / long_side, 3)
    rgb8 = np.ascontiguousarray(to8(sub))
    h, w = rgb8.shape[:2]
    png = png_bytes(rgb8)
    return {"name": name, "width": w, "height": h, "rect": [x0, y0, x1, y1], "scale": scale, "mime": "image/png",
            "frame_hash": hashlib.blake2b(rgb8.tobytes(), digest_size=16).hexdigest(),
            "png_sha256": hashlib.sha256(png).hexdigest(), "png_b64": base64.b64encode(png).decode("ascii"), "png_bytes": len(png),
            "view": {"kind": "roi", "rect": [x0, y0, x1, y1], "scale": scale, "label": label or name},
            "coverage": 1.0, "in_frame": [label] if label else [], "empty": False}


OUTLINE = {"error": (1.0, 0.1, 0.1), "spot": (1.0, 0.85, 0.0), "focus": (0.1, 0.8, 1.0)}


def overview(image_path, out_dir, boxes=(), max_side=OVERVIEW_MAX, quality=88):
    """The whole render, downscaled by Blender's own scaler and saved as JPEG, with each crop's rectangle outlined
    (red: error point, yellow: black spot, cyan: objects of interest), so a crop can be found in the frame."""
    import numpy as np
    img = bpy.data.images.load(image_path, check_existing=False)
    try:
        W, H = int(img.size[0]), int(img.size[1])
        f = min(1.0, max_side / max(W, H))
        w, h = max(1, int(W * f)), max(1, int(H * f))
        if f < 1.0:
            img.scale(w, h)
        if boxes:
            c = img.channels
            px = np.empty(w * h * c, np.float32)
            img.pixels.foreach_get(px)
            px = px.reshape(h, w, c)
            for kind, (x0, y0, x1, y1) in boxes:
                col = OUTLINE.get(kind, (1, 1, 1))
                a0, a1 = int(x0 * f), min(w - 1, int(x1 * f))
                b0, b1 = h - 1 - min(h - 1, int(y1 * f)), h - 1 - int(y0 * f)   # rows are bottom-up
                for t in range(2):
                    for y in (b0 + t, b1 - t):
                        if 0 <= y < h:
                            px[y, max(0, a0):a1 + 1, :3] = col
                    for x in (a0 + t, a1 - t):
                        if 0 <= x < w:
                            px[max(0, b0):b1 + 1, x, :3] = col
            img.pixels.foreach_set(px.ravel())
        path = os.path.join(out_dir, "overview.jpg")
        img.filepath_raw = path
        img.file_format = "JPEG"
        img.save(quality=quality)
    finally:
        bpy.data.images.remove(img)
    data = open(path, "rb").read()
    return {"name": "render", "path": path, "width": w, "height": h, "mime": "image/jpeg", "scale": round(f, 3),
            "png_sha256": hashlib.sha256(data).hexdigest(), "frame_hash": hashlib.blake2b(data, digest_size=16).hexdigest(),
            "bytes": len(data), "view": {"kind": "render", "size": [W, H], "scale": round(f, 3)}}


def image_diff(rgb, previous_path, threshold=0.08):
    """What changed against a previous render of the same size: share of pixels and the biggest changed regions."""
    import numpy as np
    try:
        prev = load_rgb(previous_path)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"[:200]}
    if prev.shape != rgb.shape:
        return {"error": f"size differs ({prev.shape[1]}×{prev.shape[0]} vs {rgb.shape[1]}×{rgb.shape[0]})"}
    d = np.abs(prev - rgb).max(axis=2) > threshold
    n = int(d.sum())
    step = 4
    comps = _components(d[::step, ::step], 4)
    regions = [{"pixels": c[0] * step * step, "x": [c[3] * step, c[4] * step + step - 1], "y": [c[1] * step, c[2] * step + step - 1]}
               for c in comps[:8]]
    return {"previous": previous_path, "changed_pixels": n, "changed_share": round(n / d.size, 4), "regions": regions}


def _merge_rects(rects, W, H, gap=0.04):
    """Merge pixel rects that overlap or lie within `gap` of the image size of each other."""
    g = gap * max(W, H)
    groups = [[r, [n]] for n, r in rects]
    merged = True
    while merged:
        merged = False
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                a, b = groups[i][0], groups[j][0]
                if a[0] - g <= b[2] and b[0] - g <= a[2] and a[1] - g <= b[3] and b[1] - g <= a[3]:
                    groups[i][0] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    groups[i][1] += groups[j][1]
                    del groups[j]
                    merged = True
                    break
            if merged:
                break
    return groups


def render_audit(image, focus=None, max_crops=8, out_dir=None, previous=None, scene=None, camera=None, dg=None, vl=None, geometry=True):
    """Audit a render of the current scene: black spots traced to their cause, crops (error points, spots, focus), overview, diff."""
    t0 = time.perf_counter()
    scene = scene or bpy.context.scene
    cam = camera or scene.camera
    dg = dg or _dg()
    vl = vl or bpy.context.view_layer
    rgb = load_rgb(image)
    H, W = rgb.shape[:2]
    out = {"version": AUDIT_VERSION, "kind": "render", "image": image, "size": [W, H], "camera": cam.name if cam else None,
           "findings": [], "crops": [], "focus": {}, "notes": []}
    r = scene.render
    want = (r.resolution_x * r.pixel_aspect_x) / max(1e-6, r.resolution_y * r.pixel_aspect_y)
    if abs(W / H - want) > 0.02:
        out["notes"].append(f"the image aspect {W}×{H} differs from the scene's render aspect: positions are approximate")
    bodies = bodies_of(dg, vl, render=True)
    rays = SceneRays(bodies, dg, scene, cam, W, H) if cam is not None else None
    dark = dark_clusters(rgb)
    out["dark"] = {k: v for k, v in dark.items() if k != "clusters"}
    clusters = []
    for c in dark.get("clusters", []):
        row = dict(c)
        hit = rays.hit(c["cx"], c["cy"]) if rays else None
        if hit:
            cause, other, why = spot_cause(rays, hit, dg)
            row.update({"object": hit["object"], "material": hit["material"], "material_colour": hit.get("material_colour"),
                        "location": hit["location"], "cause": cause, "other": other,
                        "say": f"black spot ({c['pixels']} px at {c['cx']},{c['cy']}) on {hit['object']} ({hit['material']}): {why}"})
        else:
            row.update({"cause": "background", "say": f"black spot ({c['pixels']} px at {c['cx']},{c['cy']}): no object, background"})
        clusters.append(row)
    out["dark"]["clusters"] = clusters
    sev = {"zfight": "error", "inside": "error", "backface": "warn", "unlit": "warn"}
    for row in clusters[:16]:
        if row.get("cause") in sev:
            out["findings"].append(_finding(f"black_{row['cause']}", sev[row["cause"]], [o for o in (row["object"], row.get("other")) if o],
                                            row["say"], pixels=row["pixels"], at=[row["cx"], row["cy"]], material=row.get("material"),
                                            where=row.get("location")))
    focus = [f for f in (focus or []) if f in bodies]
    if focus and geometry:
        try:
            geo = geometry_audit(targets=focus, budget_s=20.0, dg=dg, vl=vl, render=True, scene=scene)
            out["geometry"] = {k: v for k, v in geo.items() if k not in ("pairs",)}
            out["findings"] = geo["findings"] + out["findings"]
        except Exception as e:
            out["geometry"] = {"error": f"{type(e).__name__}: {e}"[:200]}
    # crops, in order of what a viewer would notice: black spots the render shows (one per object), errors on the
    # objects of interest (one per kind first), other errors, then the objects of interest grouped by place
    crops, boxes = [], []
    rects = {}
    def obj_rect(names):
        pts = []
        for n in names:
            b = bodies.get(n)
            if b is None:
                continue
            pts += [rays.pixel((x, y, z)) for x in (b.lo.x, b.hi.x) for y in (b.lo.y, b.hi.y) for z in (b.lo.z, b.hi.z)]
        pts = [p for p in pts if p is not None]
        if not pts:
            return None
        r = [max(0, min(p[0] for p in pts)), max(0, min(p[1] for p in pts)), min(W, max(p[0] for p in pts)), min(H, max(p[1] for p in pts))]
        return r if r[2] - r[0] >= 2 and r[3] - r[1] >= 2 else None

    def covered(px):
        return any(r[0] <= px[0] <= r[2] and r[1] <= px[1] <= r[3] for _, r in boxes)

    if rays is not None:
        fs = set(focus)
        errs = [f for f in out["findings"] if f["severity"] == "error" and (f.get("where") or f.get("at"))]
        spots = [f for f in errs if f["kind"].startswith("black_")]
        geo_errs = [f for f in errs if not f["kind"].startswith("black_")]
        geo_errs.sort(key=lambda f: (0 if fs & set(f["objects"]) else 1, -(f.get("depth") or (f.get("area_cm2") or 0) / 100)))
        picked, used_objs, kinds = [], set(), set()
        for f in spots:                                      # what the viewer sees, one per object
            if len([x for x in picked if x["kind"].startswith("black_")]) >= 2 or used_objs & set(f["objects"]):
                continue
            picked.append(f)
            used_objs |= set(f["objects"])
        for f in geo_errs:                                   # one per kind, objects of interest first
            if f["kind"] not in kinds:
                picked.append(f)
                kinds.add(f["kind"])
        picked += [f for f in geo_errs if f not in picked]
        for f in picked:
            if len([b for b in boxes if b[0] == "error"]) >= 4:
                break
            single = f["kind"] in ("below_ground", "floating", "material")
            r = obj_rect(f["objects"][:1] if single else f["objects"][:2])
            if f.get("at"):
                px = f["at"]
            elif single and r:
                px = ((r[0] + r[2]) / 2, (r[1] + r[3]) / 2)
            else:
                px = rays.pixel(f["where"])
            if px is None or not (0 <= px[0] < W and 0 <= px[1] < H) or covered(px):
                continue
            if r and (r[2] - r[0]) * (r[3] - r[1]) <= 0.12 * W * H and (single or not f.get("at")):
                im = crop(rgb, *r, name=f"error-{len(crops) + 1}", label=" / ".join(f["objects"][:2]), margin=0.25, max_side=560)
            else:
                half = max(48, int(0.06 * max(W, H)))
                im = crop(rgb, px[0] - half, px[1] - half, px[0] + half, px[1] + half, name=f"error-{len(crops) + 1}",
                          label=" / ".join(f["objects"][:2]), margin=0.0, max_side=512)
            if im:
                im.update({"finding": f["key"], "say": f["say"], "marker": [int(px[0]), int(px[1])]})
                crops.append(im)
                boxes.append(("error", im["rect"]))
    order = {"zfight": 0, "inside": 1, "backface": 2, "unlit": 3}
    spot_rows = sorted([c for c in clusters if c.get("cause") in order], key=lambda c: (order[c["cause"]], -c["pixels"]))
    spot_objs = set()
    for row in spot_rows:
        if len(crops) >= max_crops or len([b for b in boxes if b[0] == "spot"]) >= 2:
            break
        if covered((row["cx"], row["cy"])) or row["object"] in spot_objs:
            continue
        spot_objs.add(row["object"])
        x0, x1 = row["x"]
        y0, y1 = row["y"]
        pad = max(32, x1 - x0, y1 - y0)
        im = crop(rgb, x0 - pad, y0 - pad, x1 + pad, y1 + pad, name=f"spot-{len(crops) + 1}-{row['object']}", label=row["object"], margin=0.0, max_side=420)
        if im:
            im["say"] = row["say"]
            crops.append(im)
            boxes.append(("spot", im["rect"]))
    if rays is not None and focus:
        frects = []
        for n in focus:
            r = obj_rect([n])
            if r:
                out["focus"][n] = [int(v) for v in r]
                frects.append((n, r))
        for rect, names in sorted(_merge_rects(frects, W, H), key=lambda g: -(g[0][2] - g[0][0]) * (g[0][3] - g[0][1])):
            if len(crops) >= max_crops:
                break
            if (rect[2] - rect[0]) * (rect[3] - rect[1]) > 0.5 * W * H or covered(((rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2)):
                continue   # most of the frame (the overview shows it), or already in a crop
            im = crop(rgb, *rect, name=f"focus-{len(crops) + 1}-{names[0]}", label=", ".join(names[:5]) + (f" +{len(names) - 5}" if len(names) > 5 else ""))
            if im:
                im["objects"] = names[:20]
                crops.append(im)
                boxes.append(("focus", im["rect"]))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        for im in crops:
            p = os.path.join(out_dir, f"{im['name']}.png")
            with open(p, "wb") as fh:
                fh.write(base64.b64decode(im["png_b64"]))
            im["path"] = p
        try:
            out["overview"] = overview(image, out_dir, boxes)
        except Exception as e:
            out["notes"].append(f"no overview: {type(e).__name__}: {e}"[:200])
    out["crops"] = crops
    if previous and os.path.isfile(previous):
        out["diff"] = image_diff(rgb, previous)
    out["errors"] = sum(1 for f in out["findings"] if f["severity"] == "error")
    out["warnings"] = sum(1 for f in out["findings"] if f["severity"] == "warn")
    out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return out


def strip_pngs(report):
    """The report without inline image data (for audit.json next to the crop files)."""
    import copy
    r = copy.deepcopy(report)
    for im in r.get("crops", []):
        im.pop("png_b64", None)
    return r
