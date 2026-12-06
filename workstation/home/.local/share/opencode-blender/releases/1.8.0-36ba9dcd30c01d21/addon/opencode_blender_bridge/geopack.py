"""Geometry Package v1: one Blender scene, its camera and its animation, exported once as control data that any image
or video model can reuse (2026-11-09, the user: "Blender 白模、相机运动和动画只需要制作一次，未来可以供不同图像及视频模型
重复使用").

  export(spec)     the package. Every per-frame file comes from ONE scene, ONE camera and ONE frame:
                     frames/clay/       Workbench clay picture, PNG 8-bit sRGB (view transform Standard, no tone curve)
                     frames/depth/      planar depth along the camera's forward axis, metres, EXR float32 (channel Z)
                     frames/normal/     world-space unit normals (Blender world: right-handed, Z up), EXR float32 XYZ
                     frames/object_id/  object ids from scene_graph.json's id_map, EXR float32 and PNG 16-bit (0: none)
                     frames/motion/     Cycles' Vector pass in pixels, EXR float32 XYZW; which pair points to which
                                        frame, and the axis signs, are measured on the scene (manifest motion.convention)
                     frames/rest/       where on its object the surface at the pixel is: the point's coordinates in the
                                        object's own space BEFORE armatures and other deformers move it, EXR float32
                                        XYZ. The same point of a sleeve has the same value in every frame and from
                                        every side, so what was painted on it once can be found again after the
                                        character turns or the camera goes round (2026-11-09, the user: "3D 外观记忆层
                                        ... 人物转身、摄像机绕物体运动时，已经生成过的衣服颜色、纹理和物体表面细节可能会丢失")
                   and scene.blend (the source file's own bytes), scene_graph.json (ids, instances, hierarchy, bones),
                   cameras.json (OpenCV K and world-to-camera per frame next to Blender's own matrices), animation.json
                   (object matrices and pose bones per frame), scene_snapshot.json (what the scene was: one hash per
                   object for each thing that can change on its own, see scene_identity.py), previews (clay MP4,
                   contact sheet), receipts and manifest.json with every file's sha256. A frame's files are written
                   atomically and recorded in receipts/frames.jsonl, so an interrupted export resumes (spec.resume)
                   from the last whole frame.
  validate(root)   the package against itself and, inside Blender with its scene loaded, against the scene: files and
                   hashes, frame counts, sizes and times, K against calc_matrix_camera, projections against
                   world_to_camera_view, depth / object id / normals against ray casts, id masks against projected
                   meshes, motion against surface points followed to the neighbouring frames (deforming meshes
                   included), pose bones against a fresh evaluation, the snapshot against a fresh reading of the
                   scene. A package of an older schema version is read as what it is: the report names what it lacks,
                   and the checks of what it never had are not run against it. Writes validation/report.json.
  snapshot(spec)   scene_snapshot.json alone for the loaded scene: every frame is evaluated, nothing is rendered.
  identify(spec)   writes an opencode_uid into every object that has none, so the object is the same one after a rename.
                   An export never does this: it reads the scene and leaves the user's file as it is. identify saves
                   the named file only when asked (save: true), after copying it to a backup beside it.

Schema versions (manifest.json schema_version; scene_identity.package_version reads the older ones): 1.0 without the
rest channel, 1.1 with it, 1.2 with uids in scene_graph.json and scene_snapshot.json, 1.3 (2026-11-12, the user's P3:
"根据场景自动选择需要导出的 Pass … 避免不必要的计算 … 禁止为了便于显示而覆盖原始高精度数据") with:
  frames/cryptomatte/   Cycles' Cryptomatte object pass as rendered (EXR float32, CryptoObject00.r/g/b/a: id, coverage,
                        second id, second coverage) beside the integer ids, and cryptomatte.json (the name of every
                        object with its hash: MurmurHash3_32 of the name, as the float32 the pass holds)
  frames/lineart/       line art from the raw channels: where the object id changes, the depth jumps or the surface
                        creases (PNG 8-bit, 0 or 255); derived, the raw channels are what they were
  skeleton2d.json       every pose bone's head and tail in pixels with depth, per frame (when the scene has an armature)
  cameras.json timeline whether and how much the camera moves, turns or changes its lens
  animation.json        per frame also the value of every animated or driven property that is not a transform or a
                        bone's pose (a light's energy, a shape key, hide_render …)
  channels[].required   chosen from the scene, each with its reason: a scene in which nothing moves and a single frame
                        need no motion (it is then not rendered and not written), an armature needs pose and skeleton,
                        a moving camera needs motion and the camera timeline, several objects need Cryptomatte. The
                        validator checks what a package's scene needs and does not fail one for what it does not need.
Previews (previews/: contact sheet, clay MP4) are 8-bit pictures of the data; nothing under frames/ is written by them.

Data passes come from one Cycles render per frame at 1 sample with a 0.01 px pixel filter: depth, normal, id and motion
are the surface's at each pixel's centre, not blends across an edge (a control signal, not a picture). Materials are
overridden by one clay material, so normals are the modelled mesh's (no bump or normal maps). The clay picture is a
Workbench render of the same frame. All of it runs on the CPU (Cycles device CPU; the job runs Blender with software GL
and CUDA hidden), never on the LLM's GPUs.

Standalone (no relative imports, no bridge state): a headless job (`blender -b copy.blend --python`) loads it by path,
like audit.py. scene_identity.py (no bpy: identity, snapshot hashing, diff, versions) is loaded from beside it.
"""
import hashlib
import json
import math
import os
import shutil
import subprocess
import time

import bpy
from mathutils import Matrix, Vector

VERSION = "geopack-1.3.0"
SCHEMA = "opencode.geometry-package/1"
RENDERABLE = {"MESH", "CURVE", "SURFACE", "META", "FONT", "CURVES", "POINTCLOUD", "VOLUME"}
NO_HIT = 1e9                        # Cycles writes about 1e10 into depth where a pixel hits nothing
# Blender camera axes (+X right, +Y up, looking down -Z) to OpenCV's (+X right, +Y down, looking down +Z).
CV = Matrix(((1, 0, 0, 0), (0, -1, 0, 0), (0, 0, -1, 0), (0, 0, 0, 1)))
CLAY_COLOR = (0.8, 0.8, 0.8)
REST_AOV = "geopack_rest"           # the clay material writes each surface point's generated coordinates into this AOV
CRYPTO_LAYER = "CryptoObject00"     # Cycles' Cryptomatte object pass, first level: r = id, g = coverage, b/a = the second
TRANSFORM_PATHS = ("location", "rotation_euler", "rotation_quaternion", "rotation_axis_angle", "scale", "delta_location",
                   "delta_rotation_euler", "delta_rotation_quaternion", "delta_scale")
LINE = {"depth_rel": 0.05, "normal_deg": 30.0}      # a line: depth differing by this share of the nearer one, a crease sharper than this
NAMED_PROPERTY = "opencode_uid_name"  # what the object was called when identify wrote its uid (tells it from its duplicates)



def _beside(name):
    """A module next to this file, loaded by path as this one is."""
    import importlib.util
    import sys
    key = "opencode_blender_" + name
    if key not in sys.modules:
        s = importlib.util.spec_from_file_location(key, os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py"))
        sys.modules[key] = importlib.util.module_from_spec(s)
        s.loader.exec_module(sys.modules[key])
    return sys.modules[key]


si = _beside("scene_identity")


class PackageError(RuntimeError):
    """A refusal with a code the caller can act on: NO_CAMERA, OUT_NOT_EMPTY, RESUME_MISMATCH, FRAMES, and identify's
    NO_FILE, NEWER_FILE, BACKUP_FAILED, SAVE_NOT_VERIFIED."""


# ---- small helpers ---------------------------------------------------------------------------------------------------
def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fsync_path(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, value):
    """Deterministic JSON (key order as built), written atomically."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(value, f, indent=1, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path):
    with open(path) as f:
        return json.load(f)


def mat(m, digits=9):
    return [[round(float(v), digits) for v in row] for row in m]


def vec(v, digits=9):
    return [round(float(x), digits) for x in v]


def frame_name(f):
    return f"{f:04d}"


def tmp_name(path):
    """A sibling to write first and rename over `path`, with the same extension (OpenImageIO picks the format by it)."""
    d, base = os.path.split(path)
    return os.path.join(d, f".{os.getpid()}.{base}")


def render_size(scene):
    r = scene.render
    return int(r.resolution_x * r.resolution_percentage / 100), int(r.resolution_y * r.resolution_percentage / 100)


def rigid_transform(m):
    """A world matrix without its scale (a camera's scale changes nothing it sees, but would scale its inverse)."""
    loc, rot, _ = m.decompose()
    return Matrix.LocRotScale(loc, rot, None)


# ---- the camera --------------------------------------------------------------------------------------------------------
def camera_record(scene, cam, dg):
    """K (OpenCV: pixel centres at integer coordinates, origin at the top-left pixel's centre) and world-to-camera in
    OpenCV axes, from Blender's own projection, plus Blender's matrices and lens data as they are."""
    W, H = render_size(scene)
    r = scene.render
    P = cam.calc_matrix_camera(dg, x=W, y=H, scale_x=r.pixel_aspect_x, scale_y=r.pixel_aspect_y)
    fx, fy = P[0][0] * W / 2, P[1][1] * H / 2
    cx, cy = W / 2 * (1 - P[0][2]) - 0.5, H / 2 * (1 + P[1][2]) - 0.5
    c2w = rigid_transform(cam.matrix_world)
    data = cam.data
    return {
        "K": [[fx, 0.0, cx], [0.0, fy, cy], [0.0, 0.0, 1.0]],
        "fx": fx, "fy": fy, "cx": cx, "cy": cy,
        "fov_x_deg": math.degrees(2 * math.atan(W / (2 * fx))), "fov_y_deg": math.degrees(2 * math.atan(H / (2 * fy))),
        "world_to_camera_opencv": mat(CV @ c2w.inverted()),
        "camera_to_world_blender": mat(c2w),
        "lens_mm": data.lens, "sensor_width_mm": data.sensor_width, "sensor_height_mm": data.sensor_height,
        "sensor_fit": data.sensor_fit, "shift": [data.shift_x, data.shift_y], "type": data.type,
        "clip": [data.clip_start, data.clip_end],
    }


def project(rec, p):
    """A world point to OpenCV pixel coordinates (u right, v down) and depth along the forward axis."""
    q = Matrix(rec["world_to_camera_opencv"]) @ Vector((p[0], p[1], p[2], 1.0))
    if q[2] <= 1e-9:
        return None, None, q[2]
    return rec["fx"] * q[0] / q[2] + rec["cx"], rec["fy"] * q[1] / q[2] + rec["cy"], q[2]


# ---- the scene graph ---------------------------------------------------------------------------------------------------
def root_of(o):
    while o.parent:
        o = o.parent
    return o


def rest_bones(o):
    return [{"name": b.name, "parent": b.parent.name if b.parent else None, "head_local": vec(b.head_local),
             "tail_local": vec(b.tail_local), "length": b.length} for b in o.data.bones]


def identities(scene):
    """{object name: (uid, uid_source, uid_origin)}. An object's opencode_uid property is its uid. Objects that share
    one are an original and its duplicates (a duplicate copies custom properties): the one still called what it was
    called when the uid was written keeps it, else the first by name (Blender names a duplicate X.001); the others
    are known by their names until identify gives each its own, and say whose uid they carried (uid_origin)."""
    objects = sorted(scene.objects, key=lambda o: o.name)
    claims = {}
    for o in objects:
        if si.valid_uid(o.get(si.UID_PROPERTY)):
            claims.setdefault(o[si.UID_PROPERTY], []).append(o)
    keeper = {uid: next((o for o in group if o.get(NAMED_PROPERTY) == o.name), group[0]).name for uid, group in claims.items()}
    out = {}
    for o in objects:
        uid = o.get(si.UID_PROPERTY)
        origin = o.get(si.ORIGIN_PROPERTY) if si.valid_uid(o.get(si.ORIGIN_PROPERTY)) else None
        if not si.valid_uid(uid):
            out[o.name] = (si.name_uid(o.name), "name", None)
        elif keeper[uid] == o.name:
            out[o.name] = (uid, "property", origin)
        else:
            out[o.name] = (si.name_uid(o.name), "name", uid)
    return out


def scene_graph(scene):
    """Objects with their ids (renderable objects by name: 1..N) and instances (each top-level ancestor of a renderable
    object: a character's body, eyes and clothes all belong to its rig), hierarchy, bounds and armatures' rest bones.
    The ids are this package's; the scene's own pass_index values are kept under pass_index_scene. uid is the object's
    identity beyond this package (uid_source says whether it survives a rename)."""
    objects = sorted(scene.objects, key=lambda o: o.name)
    ident = identities(scene)
    ids, instances = {}, {}
    for o in objects:
        if o.type in RENDERABLE and not o.hide_render:
            ids[o.name] = len(ids) + 1
    for name in sorted({root_of(scene.objects[n]).name for n in ids}):
        instances[name] = len(instances) + 1
    entries = []
    for o in objects:
        uid, uid_source, uid_origin = ident[o.name]
        entry = {"name": o.name, "uid": uid, "uid_source": uid_source, **({"uid_origin": uid_origin} if uid_origin else {}),
                 "type": o.type, "data": o.data.name if o.data else None,
                 "parent": o.parent.name if o.parent else None, "parent_bone": o.parent_bone or None,
                 "collections": [c.name for c in o.users_collection], "id": ids.get(o.name, 0),
                 "instance": root_of(o).name if o.name in ids else None,
                 "instance_id": instances.get(root_of(o).name, 0) if o.name in ids else 0,
                 "pass_index_scene": o.pass_index, "hide_render": o.hide_render,
                 "hide_viewport": o.hide_viewport, "rotation_mode": o.rotation_mode,
                 "matrix_world_rest": mat(o.matrix_world)}
        if o.type in RENDERABLE:
            entry["bound_box_local"] = [vec(c) for c in o.bound_box]
            entry["dimensions"] = vec(o.dimensions)
            entry["materials"] = [s.material.name if s.material else None for s in o.material_slots]
            entry["modifiers"] = [{"name": m.name, "type": m.type} for m in o.modifiers]
            if o.type == "MESH":
                entry["vertices"], entry["polygons"] = len(o.data.vertices), len(o.data.polygons)
                entry["shape_keys"] = len(o.data.shape_keys.key_blocks) if o.data.shape_keys else 0
        if o.type == "ARMATURE":
            entry["bones"] = rest_bones(o)
        entries.append(entry)
    us = scene.unit_settings
    return ids, {
        "schema": SCHEMA + "#scene_graph",
        "units": {"system": us.system, "scale_length": us.scale_length, "length_unit": us.length_unit,
                  "metres_per_unit": us.scale_length if us.system != "NONE" else 1.0},
        "coordinates": "Blender world: right-handed, +Z up, metres x units.metres_per_unit",
        "id_map": {str(i): name for name, i in ids.items()},
        "instance_map": {str(i): name for name, i in instances.items()},
        "objects": entries,
    }


# ---- rendering ---------------------------------------------------------------------------------------------------------
def clay_material():
    m = bpy.data.materials.get("geopack_clay") or bpy.data.materials.new("geopack_clay")
    m.use_nodes = True
    bsdf = m.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = (*CLAY_COLOR, 1.0)
        bsdf.inputs["Roughness"].default_value = 0.6
    m.diffuse_color = (*CLAY_COLOR, 1.0)
    # Generated coordinates are the undeformed mesh's, scaled into its texture space: they stay with the surface when
    # an armature bends it. split_passes turns them back into the object's own coordinates.
    nodes = m.node_tree.nodes
    if not any(n.type == "OUTPUT_AOV" and n.aov_name == REST_AOV for n in nodes):
        coords = nodes.new("ShaderNodeTexCoord")
        aov = nodes.new("ShaderNodeOutputAOV")
        aov.aov_name = REST_AOV
        m.node_tree.links.new(coords.outputs["Generated"], aov.inputs["Color"])
    return m


def texture_spaces(scene, ids):
    """{id: (location, size)} of each renderable object's texture space, for objects whose data has one: generated
    coordinate g of a point is (rest - location) / (2 * size) + 0.5 (Cycles' mesh_texture_space)."""
    out = {}
    for o in scene.objects:
        data = o.data
        if o.name in ids and data is not None and hasattr(data, "texspace_location"):
            size = [float(v) for v in data.texspace_size]
            if all(v > 0 for v in size):
                out[ids[o.name]] = ([float(v) for v in data.texspace_location], size)
    return out


def plain_output(scene):
    """The render result as rendered: no stamps or dates in the files (a re-export writes the same bytes), no
    compositor or sequencer between the passes and the file, only the active view layer."""
    r = scene.render
    r.use_stamp = False
    for name in dir(r):
        if name.startswith("use_stamp_") and isinstance(getattr(r, name, None), bool):
            try:
                setattr(r, name, False)
            except (AttributeError, TypeError):
                pass
    r.use_compositing = False
    r.use_sequencer = False
    r.use_single_layer = True
    r.use_border = False


def setup_passes(scene, vl, threads, motion=True):
    scene.render.engine = "CYCLES"
    cy = scene.cycles
    cy.device = "CPU"
    cy.samples = 1
    cy.use_adaptive_sampling = False
    cy.use_denoising = False
    cy.filter_width = 0.01
    cy.max_bounces = 0
    cy.seed = 0
    cy.use_animated_seed = False
    scene.render.use_motion_blur = False             # Cycles writes the Vector pass only without motion blur
    scene.render.use_persistent_data = True
    scene.render.threads_mode = "FIXED"
    scene.render.threads = threads
    vl.use_pass_combined = True
    vl.use_pass_z = True
    vl.use_pass_normal = True
    vl.use_pass_vector = bool(motion)               # a scene in which nothing moves needs no Vector pass
    vl.use_pass_object_index = True
    vl.use_pass_cryptomatte_object = True
    vl.use_pass_cryptomatte_material = False
    vl.use_pass_cryptomatte_asset = False
    vl.pass_cryptomatte_depth = 2                    # one layer: the two foremost objects of a pixel
    if not any(a.name == REST_AOV for a in vl.aovs):
        aov = vl.aovs.add()
        aov.name, aov.type = REST_AOV, "COLOR"
    vl.material_override = clay_material()
    s = scene.render.image_settings
    s.file_format = "OPEN_EXR_MULTILAYER"
    s.color_depth = "32"
    s.exr_codec = "ZIP"


def setup_clay(scene, vl, threads):
    scene.render.engine = "BLENDER_WORKBENCH"
    d = scene.display
    sh = d.shading
    sh.light = "STUDIO"
    sh.color_type = "SINGLE"
    sh.single_color = CLAY_COLOR
    sh.show_shadows = False
    sh.show_cavity = False
    sh.show_object_outline = False
    d.render_aa = "8"
    if scene.world is None:
        scene.world = bpy.data.worlds.new("geopack_world")
    scene.world.color = (0.05, 0.05, 0.05)
    scene.render.film_transparent = False
    vl.material_override = None
    vs = scene.view_settings
    vs.view_transform = "Standard"
    vs.look = "None"
    vs.exposure = 0.0
    vs.gamma = 1.0
    vs.use_curve_mapping = False
    scene.display_settings.display_device = "sRGB"
    scene.render.threads_mode = "FIXED"
    scene.render.threads = threads
    s = scene.render.image_settings
    s.file_format = "PNG"
    s.color_mode = "RGB"
    s.color_depth = "8"
    s.compression = 15


def render_to(scene, path):
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)


# ---- image io (OpenImageIO, bundled with Blender) ---------------------------------------------------------------------
def read_image(path):
    import numpy as np
    import OpenImageIO as oiio
    inp = oiio.ImageInput.open(path)
    if inp is None:
        raise RuntimeError(f"cannot open {path}")
    spec = inp.spec()
    px = inp.read_image(0, 0, 0, spec.nchannels, oiio.FLOAT)
    inp.close()
    return list(spec.channelnames), np.asarray(px, dtype="float32").reshape(spec.height, spec.width, spec.nchannels)


def try_read(path):
    """read_image, or None when the file is missing or unreadable (the validator reports it; it never crashes on it)."""
    try:
        return read_image(path)
    except (OSError, RuntimeError, ValueError):
        return None


def image_size(path):
    import OpenImageIO as oiio
    inp = oiio.ImageInput.open(path)
    if inp is None:
        raise RuntimeError(f"cannot open {path}")
    spec = inp.spec()
    inp.close()
    return spec.width, spec.height, spec.nchannels


def write_image(path, array, names, kind="float"):
    """Write through a sibling, fsync, rename: a reader never sees half a file, and a crash leaves the old one."""
    import numpy as np
    import OpenImageIO as oiio
    a = np.ascontiguousarray(array)
    if a.ndim == 2:
        a = a[:, :, None]
    h, w, c = a.shape
    fmt = {"float": oiio.FLOAT, "uint16": oiio.UINT16, "uint8": oiio.UINT8}[kind]
    spec = oiio.ImageSpec(w, h, c, fmt)
    spec.channelnames = tuple(names)
    if path.endswith(".exr"):
        spec.attribute("compression", "zip")
    spec.attribute("DateTime", "")          # OpenImageIO stamps the write time otherwise: a re-export would differ
    tmp = tmp_name(path)
    out = oiio.ImageOutput.create(tmp)
    if out is None or not out.open(tmp, spec):
        raise RuntimeError(f"cannot write {path}")
    out.write_image(a.astype({"float": np.float32, "uint16": np.uint16, "uint8": np.uint8}[kind]))
    out.close()
    fsync_path(tmp)
    os.replace(tmp, path)


def channel(names, px, suffix):
    for i, n in enumerate(names):
        if n.endswith(suffix):
            return px[:, :, i]
    raise KeyError(suffix)


def mmh3_32(data, seed=0):
    """MurmurHash3 (x86, 32 bit) of bytes: the hash Cryptomatte names objects by."""
    import struct
    c1, c2, h, n = 0xcc9e2d51, 0x1b873593, seed, len(data)
    for i in range(0, n - n % 4, 4):
        k = struct.unpack_from("<I", data, i)[0]
        k = (k * c1) & 0xffffffff
        k = ((k << 15) | (k >> 17)) & 0xffffffff
        k = (k * c2) & 0xffffffff
        h ^= k
        h = ((h << 13) | (h >> 19)) & 0xffffffff
        h = (h * 5 + 0xe6546b64) & 0xffffffff
    tail, k = data[n - n % 4:], 0
    for i, b in enumerate(tail):
        k |= b << (8 * i)
    if tail:
        k = (k * c1) & 0xffffffff
        k = ((k << 15) | (k >> 17)) & 0xffffffff
        k = (k * c2) & 0xffffffff
        h ^= k
    h ^= n
    h ^= h >> 16
    h = (h * 0x85ebca6b) & 0xffffffff
    h ^= h >> 13
    h = (h * 0xc2b2ae35) & 0xffffffff
    return h ^ (h >> 16)


def crypto_bits(name):
    """The 32 bits Cryptomatte stores for a name (an exponent of all zeros or all ones is avoided, as its spec says)."""
    h = mmh3_32(name.encode("utf-8"))
    if (h >> 23) & 255 in (0, 255):
        h ^= 1 << 23
    return h


def crypto_float(name):
    import struct
    return struct.unpack("<f", struct.pack("<I", crypto_bits(name)))[0]


def line_art(z, n, ids):
    """Lines from the raw channels (uint8, 0 or 255): between two pixels where the object id changes, where both are
    surface and the depth differs by more than LINE.depth_rel of the nearer one, or where the normals stand more than
    LINE.normal_deg apart. The line is drawn on the left / upper pixel of the pair."""
    import numpy as np
    index = np.rint(ids).astype("int64")
    fg = index > 0
    out = np.zeros(index.shape, dtype=bool)
    cos = math.cos(math.radians(LINE["normal_deg"]))
    for axis in (0, 1):
        a = (slice(0, -1), slice(None)) if axis == 0 else (slice(None), slice(0, -1))
        b = (slice(1, None), slice(None)) if axis == 0 else (slice(None), slice(1, None))
        both = fg[a] & fg[b]
        jump = both & (np.abs(z[a] - z[b]) > LINE["depth_rel"] * np.minimum(z[a], z[b]))
        crease = both & ((n[a] * n[b]).sum(axis=-1) < cos)
        out[a] |= (index[a] != index[b]) | jump | crease
    return (out * 255).astype("uint8")


def frame_files(f, skip=()):
    """The files of one frame, by stage. skip: channels this package's scene does not need (motion)."""
    stem = frame_name(f)
    return {"passes": [f"frames/depth/{stem}.exr", f"frames/normal/{stem}.exr",
                       *([] if "motion" in skip else [f"frames/motion/{stem}.exr"]),
                       f"frames/object_id/{stem}.exr", f"frames/object_id/{stem}.png", f"frames/rest/{stem}.exr",
                       f"frames/cryptomatte/{stem}.exr", f"frames/lineart/{stem}.png"],
            "clay": [f"frames/clay/{stem}.png"]}


def split_passes(multilayer, root, f, spaces, skip=()):
    """The one multilayer EXR of a frame into its channel files (the same float values, nothing resampled). The rest
    channel is the AOV's generated coordinates taken back through each object's texture space (`spaces`, from
    texture_spaces): the object's own coordinates; 0,0,0 where no surface is or the object's data has no such space.
    Line art is derived here from the depth, normal and id values just written; no raw channel is touched by it."""
    import numpy as np
    names, px = read_image(multilayer)
    stem = frame_name(f)
    at = lambda sub, ext: os.path.join(root, "frames", sub, stem + ext)
    depth, normal, motion, ids, ids16, rest = (at("depth", ".exr"), at("normal", ".exr"), at("motion", ".exr"), at("object_id", ".exr"),
                                               at("object_id", ".png"), at("rest", ".exr"))
    z = channel(names, px, ".Depth.Z")
    nrm = np.stack([channel(names, px, f".Normal.{a}") for a in "XYZ"], axis=-1)
    write_image(depth, z, ["Z"])
    write_image(normal, nrm, ["X", "Y", "Z"])
    if "motion" not in skip:
        write_image(motion, np.stack([channel(names, px, f".Vector.{a}") for a in "XYZW"], axis=-1), ["X", "Y", "Z", "W"])
    index = channel(names, px, ".IndexOB.X")
    write_image(at("cryptomatte", ".exr"), np.stack([channel(names, px, f".{CRYPTO_LAYER}.{a}") for a in "rgba"], axis=-1),
                [f"{CRYPTO_LAYER}.{a}" for a in "rgba"])
    write_image(at("lineart", ".png"), line_art(z, nrm, index), ["Y"], "uint8")
    write_image(ids, index, ["Y"])
    write_image(ids16, np.rint(index).clip(0, 65535), ["Y"], "uint16")
    generated = np.stack([channel(names, px, f".{REST_AOV}.{a}") for a in "RGB"], axis=-1)
    which = np.rint(index).astype("int64")
    location = np.zeros((int(which.max()) + 1, 3), dtype="float32")
    size = np.zeros_like(location)
    for oid, (loc, sz) in spaces.items():
        if oid < len(location):
            location[oid], size[oid] = loc, sz
    write_image(rest, (generated - 0.5) * 2.0 * size[which] + location[which], ["X", "Y", "Z"])


# ---- progress: which frames are whole ----------------------------------------------------------------------------------
def done_frames(root):
    """(frame, stage) pairs whose files all exist with the hashes recorded when they were written."""
    path = os.path.join(root, "receipts", "frames.jsonl")
    done = {}
    if not os.path.isfile(path):
        return set()
    with open(path) as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue                                    # a torn last line from a crash
            done[(rec["frame"], rec["stage"])] = rec["files"]
    return {key for key, files in done.items()
            if all(os.path.isfile(os.path.join(root, p)) and sha256_file(os.path.join(root, p)) == h
                   for p, h in files.items())}


def mark_done(root, f, stage, skip=()):
    files = {p: sha256_file(os.path.join(root, p)) for p in frame_files(f, skip)[stage]}
    with open(os.path.join(root, "receipts", "frames.jsonl"), "a") as out:
        out.write(json.dumps({"frame": f, "stage": stage, "files": files}) + "\n")
        out.flush()
        os.fsync(out.fileno())


# ---- per-frame records -------------------------------------------------------------------------------------------------
def _fcurves(block):
    """The F-curves and drivers of a data-block (slotted actions of Blender 4.4+ and the older kind)."""
    ad = getattr(block, "animation_data", None)
    if ad is None:
        return []
    out = list(ad.drivers) if ad.drivers else []
    act = ad.action
    if act is not None:
        slot = getattr(ad, "action_slot", None)
        if slot is not None and getattr(act, "layers", None) is not None:
            for layer in act.layers:
                for strip in layer.strips:
                    bag = strip.channelbag(slot)
                    if bag is not None:
                        out += list(bag.fcurves)
        else:
            out += list(act.fcurves)
    return out


def animated_properties(scene):
    """{object name: [[where, data path]]}: what is keyed or driven on an object, its data or its shape keys besides
    its transform and its bones' poses (those are the matrices and pose_bones of every frame already)."""
    out = {}
    for o in scene.objects:
        rows = set()
        for where, block in (("object", o), ("data", o.data), ("shape_keys", getattr(o.data, "shape_keys", None) if o.data is not None else None)):
            if block is None:
                continue
            for fc in _fcurves(block):
                if where == "object" and (fc.data_path in TRANSFORM_PATHS or fc.data_path.startswith("pose.bones[")):
                    continue
                rows.add((where, fc.data_path))
        if rows:
            out[o.name] = [list(r) for r in sorted(rows)]
    return out


def property_values(o, dg, rows):
    """The values of an object's animated properties as the scene evaluates them at the frame it is at."""
    ev = o.evaluated_get(dg)
    out = {}
    for where, path in rows:
        block = ev if where == "object" else ev.data if where == "data" else (getattr(ev.data, "shape_keys", None) or getattr(o.data, "shape_keys", None))
        try:
            v = block.path_resolve(path)
        except (ValueError, AttributeError, TypeError):
            out[f"{where}:{path}"] = None
            continue
        if isinstance(v, bool) or isinstance(v, int):
            pass
        elif isinstance(v, float):
            v = round(v, 9) + 0.0
        elif hasattr(v, "__len__") and not isinstance(v, str):
            v = [round(float(x), 9) + 0.0 for x in v]
        else:
            v = str(v)
        out[f"{where}:{path}"] = v
    return out


def camera_timeline(frames):
    """Whether and how much the camera moves over cameras.json's frames."""
    import numpy as np
    steps, turns = [], []
    for a, b in zip(frames, frames[1:]):
        A, B = np.array(a["camera_to_world_blender"]), np.array(b["camera_to_world_blender"])
        steps.append(float(np.linalg.norm(A[:3, 3] - B[:3, 3])))
        R = A[:3, :3].T @ B[:3, :3]
        turns.append(math.degrees(math.acos(max(-1.0, min(1.0, (float(np.trace(R)) - 1.0) / 2.0)))))
    lens = {round(f["fx"], 6) for f in frames}
    return {"moving": any(x > 1e-6 for x in steps) or any(t > 1e-4 for t in turns), "path_length_m": round(sum(steps), 6),
            "max_step_m": round(max(steps, default=0.0), 6), "max_turn_deg": round(max(turns, default=0.0), 5), "lens_changes": len(lens) > 1}


def skeleton_doc(cameras, animation, W, H):
    """Every pose bone's head and tail in the picture, per frame, from the package's own cameras and bones."""
    frames = []
    for c, a in zip(cameras, animation):
        arms = {}
        for name, rec in a["objects"].items():
            bones = {}
            for b, pb in (rec.get("pose_bones") or {}).items():
                row = {}
                for end in ("head", "tail"):
                    u, v, z = project(c, pb[end])
                    row[end] = [round(u, 4) + 0.0, round(v, 4) + 0.0, round(z, 6) + 0.0] if u is not None else None
                row["in_frame"] = all(row[e] is not None and -0.5 <= row[e][0] <= W - 0.5 and -0.5 <= row[e][1] <= H - 0.5 for e in ("head", "tail"))
                bones[b] = row
            if bones:
                arms[name] = bones
        frames.append({"frame": c["frame"], "armatures": arms})
    return {"schema": SCHEMA + "#skeleton2d", "resolution": [W, H],
            "pixels": "OpenCV: u right, v down, pixel centres at integers; the third value is the depth along the camera's "
                      "forward axis in metres; null: behind the camera", "frames": frames}


def scene_needs(cameras, animation, graph, properties):
    """Which channels and records this scene needs, each with its reason, from what the frames recorded."""
    import numpy as np
    cam = camera_timeline(cameras)
    first = animation[0]["objects"]
    moving = []
    for name, rec in first.items():
        for a in animation[1:]:
            other = a["objects"].get(name) or {}
            if float(np.abs(np.array(rec["matrix_world"]) - np.array(other.get("matrix_world", rec["matrix_world"]))).max()) > 1e-7 or \
                    any(float(np.abs(np.array(pb["matrix_world"]) - np.array(other["pose_bones"][b]["matrix_world"])).max()) > 1e-7
                        for b, pb in (rec.get("pose_bones") or {}).items()):
                moving.append(name)
                break
    armatures = sorted(n for n, r in first.items() if r.get("pose_bones"))
    single = len(animation) < 2
    # an animated property moves a surface when it is a shape key, a modifier's value or the data of something with a
    # surface; a light's energy or a camera's depth of field moves nothing in the picture's geometry
    kinds = {o["name"]: o["type"] for o in graph.get("objects") or []}
    deforming = sorted(n for n, rows in properties.items() if any(
        w == "shape_keys" or (w == "object" and p.startswith("modifiers[")) or (w == "data" and kinds.get(n) not in ("LIGHT", "CAMERA", "EMPTY", "SPEAKER"))
        for w, p in rows))
    why_motion = ("a single frame has no motion" if single else
                  "; ".join(x for x in ("the camera moves" if cam["moving"] else "", "the lens changes" if cam["lens_changes"] else "",
                                        f"{len(moving)} object(s) move: {', '.join(moving[:4])}" if moving else "",
                                        f"animated shape or modifier values on {', '.join(deforming[:4])}" if deforming else "") if x)
                  or "nothing moves over the frames: the camera, every object and every bone stay where they are")
    need_motion = not single and bool(cam["moving"] or cam["lens_changes"] or moving or deforming)
    surfaces = len(graph.get("id_map") or {})
    return {"motion": {"required": need_motion, "why": why_motion},
            "pose": {"required": bool(armatures), "why": f"armature(s): {', '.join(armatures[:4])}" if armatures else "the scene has no armature"},
            "skeleton2d": {"required": bool(armatures), "why": f"armature(s): {', '.join(armatures[:4])}" if armatures else "the scene has no armature"},
            "camera_timeline": {"required": bool(cam["moving"] or cam["lens_changes"]),
                                "why": "the camera moves or changes its lens" if cam["moving"] or cam["lens_changes"] else "the camera stands still"},
            "cryptomatte": {"required": surfaces >= 2, "why": f"{surfaces} objects with a surface" + ("" if surfaces >= 2 else ": the integer ids say all there is")},
            "moving_objects": moving, "armatures": armatures}


def object_frame(scene, dg, properties=None):
    out = {}
    for o in sorted(scene.objects, key=lambda x: x.name):
        rec = {"matrix_world": mat(o.matrix_world), "hide_render": o.hide_render}
        if properties and o.name in properties:
            rec["properties"] = property_values(o, dg, properties[o.name])
        if o.type == "ARMATURE" and o.pose:
            ev = o.evaluated_get(dg)
            rec["pose_bones"] = {pb.name: {"matrix_world": mat(ev.matrix_world @ pb.matrix),
                                           "head": vec(ev.matrix_world @ pb.head), "tail": vec(ev.matrix_world @ pb.tail)}
                                 for pb in ev.pose.bones}
        out[o.name] = rec
    return out


# ---- measuring against the scene: ray casts and surface tracks ---------------------------------------------------------
def pixel_ray(rec, u, v):
    """The world ray through OpenCV pixel (u, v): origin, unit direction, and the forward axis (for planar depth)."""
    c2w = Matrix(rec["camera_to_world_blender"])
    d_bl = Vector(((u - rec["cx"]) / rec["fx"], -(v - rec["cy"]) / rec["fy"], -1.0))
    return c2w.translation, (c2w.to_3x3() @ d_bl).normalized(), (c2w.to_3x3() @ Vector((0, 0, -1))).normalized()


def sample_pixels(W, H, nx=24, ny=14):
    return [(int((i + 0.5) * W / nx), int((j + 0.5) * H / ny)) for j in range(ny) for i in range(nx)]


def ray_hits(scene, dg, rec, pixels, ids):
    """Ray casts through pixel centres: object, its id, hit point, planar depth and face normal."""
    hits = []
    for (u, v) in pixels:
        origin, direction, forward = pixel_ray(rec, u, v)
        ok, loc, normal, _index, obj, _m = scene.ray_cast(dg, origin, direction)
        if not ok or obj is None:
            hits.append({"px": (u, v), "hit": False})
            continue
        name = obj.original.name if getattr(obj, "original", None) else obj.name
        hits.append({"px": (u, v), "hit": True, "object": name, "id": ids.get(name, 0), "point": loc.copy(),
                     "depth": (loc - origin).dot(forward), "normal": normal.copy()})
    return hits


def world_triangles(ob_eval):
    """An evaluated object's surface as world-space vertices and triangles (modifiers, armatures and shape keys
    applied), or None when it has no mesh."""
    try:
        me = ob_eval.to_mesh()
    except RuntimeError:
        return None
    if me is None:
        return None
    me.calc_loop_triangles()
    mw = ob_eval.matrix_world
    verts = [mw @ v.co for v in me.vertices]
    tris = [tuple(t.vertices) for t in me.loop_triangles]
    ob_eval.to_mesh_clear()
    return verts, tris


def follow_surface(scene, rec_now, rec_other, f, other, pixels, ids):
    """Surface points seen through `pixels` at frame f, followed to frame `other` on the triangle they lie on (so a
    deforming character is followed too): [((u, v), (u_other, v_other), object)]. Leaves the scene at frame f."""
    from mathutils.bvhtree import BVHTree
    from mathutils.geometry import barycentric_transform
    scene.frame_set(f)
    dg = bpy.context.evaluated_depsgraph_get()
    hits = [h for h in ray_hits(scene, dg, rec_now, pixels, ids) if h["hit"]]
    names = sorted({h["object"] for h in hits})
    now = {n: world_triangles(scene.objects[n].evaluated_get(dg)) for n in names}
    scene.frame_set(other)
    dg = bpy.context.evaluated_depsgraph_get()
    then = {n: world_triangles(scene.objects[n].evaluated_get(dg)) for n in names}
    scene.frame_set(f)
    trees, tracks = {}, []
    for h in hits:
        n = h["object"]
        if not now[n] or not then[n] or len(now[n][0]) != len(then[n][0]) or now[n][1] != then[n][1]:
            continue                                         # no mesh, or its topology changed: cannot follow
        verts, tris = now[n]
        if n not in trees:
            trees[n] = BVHTree.FromPolygons(verts, tris, all_triangles=True)
        _loc, _normal, index, dist = trees[n].find_nearest(h["point"])
        if index is None or dist > 1e-3:
            continue
        a, b, c = (verts[i] for i in tris[index])
        a2, b2, c2 = (then[n][0][i] for i in tris[index])
        u2, v2, _z = project(rec_other, barycentric_transform(h["point"], a, b, c, a2, b2, c2))
        if u2 is not None:
            tracks.append((h["px"], (u2, v2), n))
    return tracks


PAIRS = [(pair, sx, sy) for pair in ("XY", "ZW") for sx in (1, -1) for sy in (1, -1)]


def reading_key(r):
    return f"{r['pair']}{r['sign_x']:+d}{r['sign_y']:+d}"


def track_error(track, motion, r):
    """Distance in OpenCV pixels between what the Vector pass says under reading r and where the surface went."""
    (u, v), (u2, v2), _n = track
    m = motion[v, u]
    i, j = "XYZW".index(r["pair"][0]), "XYZW".index(r["pair"][1])
    return math.hypot(r["sign_x"] * float(m[i]) - (u2 - u), r["sign_y"] * float(m[j]) - (v2 - v))


def motion_errors(tracks, motion):
    """For each reading of the Vector pass (pair XY or ZW, each axis possibly flipped), the median error."""
    import numpy as np
    errors = {}
    for pair, sx, sy in PAIRS:
        r = {"pair": pair, "sign_x": sx, "sign_y": sy}
        e = [track_error(t, motion, r) for t in tracks]
        errors[reading_key(r)] = float(np.median(e)) if e else None
    moving = sum(1 for (u, v), (u2, v2), _n in tracks if math.hypot(u2 - u, v2 - v) > 0.5)
    return errors, moving


def unique_reading(tracks, motion, best_max=0.05, rival_min=1.0, moving_min=8):
    """The one reading of the Vector pass that fits these tracks: the best within best_max px (median) while every other
    reading is off by more than rival_min px. None (with why) when the motion here cannot tell them apart: a camera
    moving at constant speed makes "to previous" the mirror of "to next", and no vertical motion leaves sign_y open."""
    errors, moving = motion_errors(tracks, motion)
    ranked = sorted((v, k) for k, v in errors.items() if v is not None)
    if moving < moving_min or len(ranked) < 2:
        return None, {"reason": f"{moving} moving surface samples"}
    (best, key), (second, rival) = ranked[0], ranked[1]
    detail = {"median_error_px": round(best, 4), "runner_up": {rival: round(second, 4)}, "samples": len(tracks),
              "moving_samples": moving}
    if best > best_max or second < rival_min:
        return None, {**detail, "reason": f"ambiguous: {key} {best:.3f} px vs {rival} {second:.3f} px"}
    return {"pair": key[:2], "sign_x": int(key[2:4]), "sign_y": int(key[4:6])}, detail


CALIBRATION = r"""
import importlib.util, json, sys
_a = sys.argv[sys.argv.index("--") + 1:]
_s = importlib.util.spec_from_file_location("geopack_calibration", _a[0])
_g = importlib.util.module_from_spec(_s)
_s.loader.exec_module(_g)
print("GEOPACK_CALIBRATION " + json.dumps(_g.calibration_measure(_a[1])), flush=True)
"""


def calibrate_motion(tmp_dir):
    """The Vector pass's reading for this Blender build, measured in a separate Blender (same binary, same CPU-only
    environment) on a scene built to tell the readings apart: a cube accelerating right and up past a still camera."""
    argv = [bpy.app.binary_path, "-b", "--factory-startup", "--python-expr", CALIBRATION, "--", __file__, tmp_dir]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"measured": False, "reason": f"calibration did not run: {error}"[:300]}
    for line in done.stdout.splitlines():
        if line.startswith("GEOPACK_CALIBRATION "):
            return json.loads(line.split(" ", 1)[1])
    return {"measured": False, "reason": f"calibration exit {done.returncode}: {done.stderr[-300:]}"}


def calibration_measure(tmp_dir):
    """Run inside the calibration Blender (factory settings): build the scene, render frame 2, read the readings."""
    import bmesh
    import numpy as np
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage = 96, 64, 100
    scene.render.fps, scene.render.fps_base = 24, 1.0

    def box(name, size):
        me = bpy.data.meshes.new(name)
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.0, matrix=Matrix.Diagonal((*size, 1)))
        bm.to_mesh(me)
        bm.free()
        ob = bpy.data.objects.new(name, me)
        scene.collection.objects.link(ob)
        return ob

    cam = bpy.data.objects.new("CalCamera", bpy.data.cameras.new("CalCamera"))
    scene.collection.objects.link(cam)
    cam.location, cam.rotation_euler, cam.data.lens = (0, -6, 0), (math.radians(90), 0, 0), 50
    scene.camera = cam
    box("CalWall", (20, 0.1, 20)).location = (0, 4, 0)
    cube = box("CalCube", (1.2, 1.2, 1.2))
    for f in (1, 2, 3):
        cube.location = (0.3 * (f - 1) ** 2 - 0.4, 0, 0.2 * (f - 1) ** 2 - 0.3)
        cube.keyframe_insert("location", frame=f)
    vl = bpy.context.view_layer
    plain_output(scene)
    setup_passes(scene, vl, 2)
    scene.frame_set(2)
    os.makedirs(tmp_dir, exist_ok=True)
    path = os.path.join(tmp_dir, f"calibration-{os.getpid()}.exr")
    render_to(scene, path)
    names, px = read_image(path)
    os.remove(path)
    motion = np.stack([channel(names, px, f".Vector.{a}") for a in "XYZW"], axis=-1)
    cams = {}
    for f in (1, 2, 3):
        scene.frame_set(f)
        cams[f] = camera_record(scene, cam, bpy.context.evaluated_depsgraph_get())
    ids = {"CalCube": 1, "CalWall": 2}
    pixels = [(u, v) for v in range(64) for u in range(96)]
    out = {"measured": True, "blender": bpy.app.version_string,
           "scene": "a cube accelerating right and up past a still camera, measured at frame 2 against frames 1 and 3"}
    for direction, other in (("to_previous", 1), ("to_next", 3)):
        tracks = [t for t in follow_surface(scene, cams[2], cams[other], 2, other, pixels, ids) if t[2] == "CalCube"]
        reading, detail = unique_reading(tracks, motion, moving_min=20)
        out[direction] = {**(reading or {}), **detail}
        if reading is None:
            out["measured"] = False
            out["reason"] = f"{direction}: {detail.get('reason')}"
    return out


def confirm_motion(root, scene, cams, start, end, f, ids, W, H, calibration):
    """The calibrated reading against this scene at frame f (overall and per object), or, when the calibration did not
    settle it, the reading this scene alone settles. Leaves the scene at frame f."""
    _, motion = read_image(os.path.join(root, "frames", "motion", frame_name(f) + ".exr"))
    pixels = sample_pixels(W, H, 48, 27)
    out = {"measured": bool(calibration.get("measured")), "source": "calibration" if calibration.get("measured") else
           "scene", "calibration": calibration, "frame": f}
    for direction, other in (("to_previous", f - 1), ("to_next", f + 1)):
        if not start <= other <= end:
            continue
        tracks = follow_surface(scene, cams[f - start], cams[other - start], f, other, pixels, ids)
        if calibration.get("measured"):
            stated = {k: calibration[direction][k] for k in ("pair", "sign_x", "sign_y")}
            errors, moving = motion_errors(tracks, motion)
            fits = [k for k, v in errors.items() if v is not None and v <= 0.05]
            out[direction] = {**stated, "scene_median_error_px": errors.get(reading_key(stated)), "samples": len(tracks),
                              "moving_samples": moving, "readings_fitting_this_scene": fits}
        else:
            reading, detail = unique_reading(tracks, motion)
            out[direction] = {**(reading or {}), **detail}
    if not calibration.get("measured") and not all("pair" in out.get(d, {"pair": 1}) for d in ("to_previous", "to_next")):
        out["measured"] = False
        out["reason"] = "the calibration failed and this scene's motion does not tell the readings apart"
    return out


# ---- the scene snapshot: what only Blender can read --------------------------------------------------------------------
def feed(h, tag, items, attr, per, kind, digits=None):
    """One attribute of every item of a collection into a hash; floats rounded so the same shape hashes the same."""
    import numpy as np
    a = np.empty(len(items) * per, dtype=kind)
    items.foreach_get(attr, a)
    h.update(f"{tag}:{len(items)};".encode())
    h.update(a.tobytes() if digits is None else (np.round(a.astype(np.float64), digits) + 0.0).tobytes())


def mesh_hash(me):
    """A mesh as modelled: vertices, edges, faces, smoothing and UV layers (no transform, no modifier, no material)."""
    import numpy as np
    h = hashlib.sha256()
    feed(h, "v", me.vertices, "co", 3, np.float32, 6)
    feed(h, "e", me.edges, "vertices", 2, np.int32)
    feed(h, "p", me.polygons, "loop_total", 1, np.int32)
    feed(h, "l", me.loops, "vertex_index", 1, np.int32)
    feed(h, "s", me.polygons, "use_smooth", 1, bool)
    for layer in me.uv_layers:
        h.update(f"uv:{layer.name};".encode())
        feed(h, "uv", layer.uv, "vector", 2, np.float32, 6)
    return h.hexdigest()


class SceneReader:
    """Hashes of what the scene's objects are made of; reads the scene and changes nothing in it. Another object is
    named in a hash by what it is (its geometry), never by its name or uid, and collections and materials are not
    named at all: renaming leaves every hash as it was. Settings are read at the frame the scene is at; of what is
    animated, only transforms, poses and vertex positions are followed through the frames (animation_sha256)."""
    # runtime state, caches and whole simulations: not what a thing is, or too large to be a setting
    SKIP = {"rna_type", "animation_data", "preview", "node_warnings", "bakes", "panels", "point_cache", "particle_system",
            "execution_time", "is_active", "is_override_data"}

    def __init__(self, scene, view_layer, origin=None):
        self.scene, self.origin = scene, origin
        self.cache, self.base, self.files = {}, {}, {}
        self.layers = {}
        self.walk(view_layer.layer_collection, False, False, False)

    def walk(self, lc, hidden, holdout, indirect):
        hidden, holdout, indirect = hidden or lc.collection.hide_render, holdout or lc.holdout, indirect or lc.indirect_only
        self.layers[lc.collection.as_pointer()] = [int(lc.exclude), int(hidden), int(holdout), int(indirect)]
        for child in lc.children:
            self.walk(child, hidden, holdout, indirect)

    def skip(self, kind):
        """The properties every struct of this kind has (name, UI state, bookkeeping)."""
        if kind not in self.base:
            self.base[kind] = set(kind.bl_rna.properties.keys()) | self.SKIP
        return self.base[kind]

    def value(self, v, depth=0):
        if v is None or isinstance(v, (bool, int, str)):
            return v
        if isinstance(v, float):
            return round(v, 6) + 0.0
        if isinstance(v, (set, frozenset)):
            return sorted(v)
        if isinstance(v, bpy.types.Object):
            return {"object": v.type, "geometry": self.geometry(v)}
        if isinstance(v, bpy.types.NodeTree):
            return {"tree": self.tree(v)}
        if isinstance(v, bpy.types.Image):
            return {"image": self.image(v)}
        if isinstance(v, bpy.types.Material):
            return {"material": self.material(v)}
        if isinstance(v, (bpy.types.ID, bpy.types.Node, bpy.types.NodeSocket, bpy.types.Bone, bpy.types.PoseBone)):
            return {"ref": type(v).__name__, "name": v.name}
        if isinstance(v, bpy.types.bpy_struct):
            return self.props(v, self.SKIP, depth + 1) if depth < 3 else type(v).__name__
        try:
            items = list(v)
        except TypeError:
            return type(v).__name__
        return [self.value(x, depth + 1) for x in items] if len(items) <= 256 else {"items": len(items)}

    def props(self, struct, skip, depth=0):
        out = {}
        for p in struct.bl_rna.properties:
            if p.identifier not in skip:
                try:
                    out[p.identifier] = self.value(getattr(struct, p.identifier), depth)
                except Exception as error:      # a property that cannot be read here reads the same way every time
                    out[p.identifier] = f"unreadable ({type(error).__name__})"
        return out

    def once(self, kind, thing, make):
        key = (kind, thing.as_pointer())
        if key not in self.cache:
            self.cache[key] = None              # reached again while it is being read (a group that holds itself)
            self.cache[key] = make()
        return self.cache[key]

    def place(self, path):
        """(the path a snapshot names, the file to read or None). origin, for a package's copy of the scene, which
        sits in another directory than the scene did: (that directory, {a file's path then: the package's copy}).
        Paths relative to the scene are named where they were and only the package's copies are read, so a check
        reads what the export read whatever became of the files since."""
        path = os.path.normpath(path)
        if self.origin is None:
            return path, path if os.path.isfile(path) else None
        there, copies = self.origin
        here = os.path.dirname(os.path.abspath(bpy.data.filepath))
        if path.startswith(here + os.sep):
            path = os.path.join(there, os.path.relpath(path, here))
        return path, copies.get(path)

    def file(self, path):
        if path and path not in self.files:
            self.files[path] = sha256_file(path)
        return self.files.get(path)

    def image(self, img):
        packed = img.packed_file
        named, actual = self.place(bpy.path.abspath(img.filepath, library=img.library)) if img.filepath else (None, None)
        content = hashlib.sha256(packed.data).hexdigest() if packed else self.file(actual)
        return {"source": img.source, "colorspace": img.colorspace_settings.name, "alpha": img.alpha_mode,
                "content": content or (f"missing: {os.path.basename(named)}" if named
                                       else f"generated {img.generated_type} {list(img.size)}")}

    def tree(self, tree):
        def make():
            skip = self.skip(bpy.types.Node)
            nodes = [{"node": n.bl_idname, "name": n.name, "mute": n.mute, "props": self.props(n, skip),
                      "inputs": [[s.identifier, self.value(getattr(s, "default_value", None))] for s in n.inputs],
                      "outputs": [[s.identifier, self.value(getattr(s, "default_value", None))] for s in n.outputs]}
                     for n in sorted(tree.nodes, key=lambda n: n.name)]
            links = sorted([k.from_node.name, k.from_socket.identifier, k.to_node.name, k.to_socket.identifier, k.is_muted]
                           for k in tree.links)
            return si.digest({"nodes": nodes, "links": links})
        return self.once("tree", tree, make)

    def material(self, m):
        return self.once("material", m, lambda: si.digest(self.props(m, self.skip(bpy.types.ID))))

    def shape(self, o):
        """A curve, a text, a metaball: the mesh it evaluates to (its own modifiers included)."""
        ev = o.evaluated_get(bpy.context.evaluated_depsgraph_get())
        try:
            me = ev.to_mesh()
        except RuntimeError:
            me = None
        if me is None:
            return si.digest({"type": o.type, "bounds": [vec(c, 6) for c in o.bound_box]})
        try:
            return mesh_hash(me)
        finally:
            ev.to_mesh_clear()

    def geometry(self, o):
        def make():
            if o.type == "MESH":
                return mesh_hash(o.data)
            if o.type == "ARMATURE":
                return si.digest(rest_bones(o))
            return self.shape(o) if o.type in RENDERABLE else si.digest({"type": o.type})
        return self.once("geometry", o, make)

    def inputs(self, m):
        """A geometry nodes modifier's inputs (its custom properties); other modifiers have none."""
        try:
            return {k: self.value(m[k]) for k in sorted(m.keys())}
        except TypeError:
            return {}

    def deform(self, o):
        """What moves the rest geometry: modifiers and their settings, what binds it to bones, shape keys' shapes
        (their values are a pose: animation_sha256 has what they do to the vertices)."""
        skip = self.skip(bpy.types.Modifier)
        out = {"parent_type": o.parent_type if o.parent else None, "parent_bone": o.parent_bone or None,
               "modifiers": [{"name": m.name, "type": m.type, "show_render": m.show_render, "props": self.props(m, skip),
                              "inputs": self.inputs(m)} for m in o.modifiers]}
        if o.type == "MESH":
            if o.vertex_groups:
                h = hashlib.sha256()
                for v in o.data.vertices:
                    for g in v.groups:
                        h.update(b"%d:%d:%d;" % (v.index, g.group, round(g.weight * 1e5)))
                out["vertex_groups"], out["weights"] = [g.name for g in o.vertex_groups], h.hexdigest()
            keys = o.data.shape_keys
            if keys:
                blocks = []
                for b in keys.key_blocks:
                    h = hashlib.sha256()
                    feed(h, "k", b.data, "co", 3, "float32", 6)
                    blocks.append({"name": b.name, "relative_to": b.relative_key.name, "group": b.vertex_group,
                                   "mute": b.mute, "points": h.hexdigest()})
                out["shape_keys"] = {"relative": keys.use_relative, "blocks": blocks}
        return si.digest(out)

    def materials(self, o):
        """The object's slots and which face uses which; a material is its settings and node tree, not its name."""
        out = {"slots": [[s.link, self.material(s.material) if s.material else None] for s in o.material_slots]}
        if o.type == "MESH" and len(o.material_slots) > 1:
            h = hashlib.sha256()
            feed(h, "m", o.data.polygons, "material_index", 1, "int32")
            out["faces"] = h.hexdigest()
        return si.digest(out)

    def visibility(self, o):
        """Whether a render shows it, apart from hide_render over time (that is in animation.json's records)."""
        return si.digest({"hide_render": o.hide_render, "holdout": o.is_holdout, "camera": o.visible_camera,
                          "shadow_catcher": o.is_shadow_catcher,
                          "collections": sorted(self.layers.get(c.as_pointer(), [-1, int(c.hide_render), -1, -1])
                                                for c in o.users_collection)})

    def external(self):
        """Every file the scene refers to outside itself (images, libraries, caches), as bpy.utils.blend_paths has them."""
        out = {}
        for p in bpy.utils.blend_paths(absolute=True):
            named, actual = self.place(bpy.path.abspath(p))
            out[named] = {"path": named, "sha256": self.file(actual), "missing": actual is None}
        return [out[k] for k in sorted(out)]


def scene_extra(scene, view_layer, origin=None):
    """What a snapshot needs beyond the package's records (scene_identity.build_snapshot's `extra`), minus the sampled
    vertices, which VertexSamples adds frame by frame."""
    r = SceneReader(scene, view_layer, origin)
    id_base = r.skip(bpy.types.ID)
    return {"objects": {o.name: {"geometry": r.geometry(o), "deform": r.deform(o), "material": r.materials(o),
                                 "visibility": r.visibility(o), "uv": o.type == "MESH" and bool(o.data.uv_layers)}
                        for o in scene.objects},
            "lights": {o.name: si.digest({"data": r.props(o.data, id_base), "hide_render": o.hide_render})
                       for o in scene.objects if o.type == "LIGHT"},
            "world": si.digest(r.props(scene.world, id_base) if scene.world else None),
            "external": r.external()}


class VertexSamples:
    """Where the vertices of every rendered mesh that modifiers or shape keys move are, frame by frame, as one hash
    per object: an armature's pose shows in its bones' matrices, what it does to a body only here."""

    def __init__(self, scene, ids):
        self.objects = [o for o in sorted(scene.objects, key=lambda o: o.name)
                        if o.type == "MESH" and o.name in ids and (len(o.modifiers) or o.data.shape_keys)]
        self.hashes = {o.name: hashlib.sha256() for o in self.objects}

    def frame(self, f, dg):
        for o in self.objects:
            self.hashes[o.name].update(f"f{f};".encode())
            feed(self.hashes[o.name], "v", o.evaluated_get(dg).data.vertices, "co", 3, "float32", 4)

    def into(self, extra):
        for name, h in self.hashes.items():
            extra["objects"][name]["vertices"] = h.hexdigest()
        return extra


def cameras_doc(scene, cam, W, H, frames):
    return {"schema": SCHEMA + "#cameras", "camera": cam.name, "resolution": [W, H],
            "pixel_aspect": [scene.render.pixel_aspect_x, scene.render.pixel_aspect_y],
            "conventions": {"K": "OpenCV pinhole; pixel centres at integer coordinates, (0,0) the top-left pixel's centre",
                            "world_to_camera_opencv": "4x4 row-major; camera +X right, +Y down, +Z forward",
                            "camera_to_world_blender": "4x4 row-major, scale removed; camera +X right, +Y up, looks down -Z"},
            "frames": frames}


def animation_doc(scene, start, end, fps, frames):
    return {"schema": SCHEMA + "#animation", "frame_start": start, "frame_end": end, "fps": fps,
            "fps_ratio": [scene.render.fps, scene.render.fps_base],
            "time_base": "time_s = (frame - frame_start) / fps",
            "matrices": "4x4 row-major world matrices (Blender world); pose bones: armature world @ pose matrix",
            "frames": frames}


def package_graph(scene):
    """(ids, texture spaces, scene graph) as a package records them."""
    ids, graph = scene_graph(scene)
    spaces = texture_spaces(scene, ids)
    for entry in graph["objects"]:
        if entry["id"]:
            entry["rest_coordinates"] = entry["id"] in spaces
    return ids, spaces, graph


def scene_snapshot(scene, source_sha, start, end, origin=None):
    """(snapshot, scene graph) of the loaded scene without rendering: the same records and hashes an export of these
    frames at this size writes, from one evaluation of every frame. origin: SceneReader.place."""
    cam = scene.camera
    W, H = render_size(scene)
    fps = scene.render.fps / scene.render.fps_base
    ids, _spaces, graph = package_graph(scene)
    scene.frame_set(start)
    extra = scene_extra(scene, bpy.context.view_layer, origin)
    samples = VertexSamples(scene, ids)
    properties = animated_properties(scene)
    cameras, animation = [], []
    for f in range(start, end + 1):
        scene.frame_set(f)
        dg = bpy.context.evaluated_depsgraph_get()
        cameras.append({"frame": f, "time_s": (f - start) / fps, **camera_record(scene, cam, dg)})
        animation.append({"frame": f, "time_s": (f - start) / fps, "objects": object_frame(scene, dg, properties)})
        samples.frame(f, dg)
    return si.build_snapshot(source_sha, graph, cameras_doc(scene, cam, W, H, cameras),
                             animation_doc(scene, start, end, fps, animation), samples.into(extra)), graph


def identity_summary(graph):
    by = {"property": 0, "name": 0}
    for o in graph["objects"]:
        by[o["uid_source"]] += 1
    out = {"objects": len(graph["objects"]), "by_source": by,
           "duplicates": [{"object": o["name"], "uid_origin": o["uid_origin"]} for o in graph["objects"]
                          if o.get("uid_origin") and o["uid_source"] == "name"],
           "persisted": False,
           "note": "read, never written: an export and a snapshot leave the source file as it is"}
    if by["name"]:
        out["note"] += f"; {by['name']} object(s) have no {si.UID_PROPERTY} of their own and are known by a uid " \
                       "derived from the name, which a rename changes (identify writes the property into a .blend)"
    return out


def source_of(spec):
    source = spec.get("source_blend") or bpy.data.filepath
    return source, sha256_file(source) if source and os.path.isfile(source) else None


def snapshot(spec):
    """scene_snapshot.json for the scene loaded in this Blender. spec: out (the file), frames, resolution."""
    started = time.time()
    scene = bpy.context.scene
    if scene.camera is None:
        raise PackageError("NO_CAMERA: the scene has no camera; set one (scene.camera) before taking a snapshot")
    if spec.get("resolution"):
        scene.render.resolution_x, scene.render.resolution_y = (int(v) for v in spec["resolution"][:2])
        scene.render.resolution_percentage = 100
    start, end = (int(v) for v in (spec.get("frames") or (scene.frame_start, scene.frame_end)))
    if end < start:
        raise PackageError("FRAMES: end before start")
    source, source_sha = source_of(spec)
    snap, graph = scene_snapshot(scene, source_sha, start, end)
    out = os.path.abspath(spec["out"])
    os.makedirs(os.path.dirname(out), exist_ok=True)
    write_json(out, snap)
    return {"schema": SCHEMA + "#snapshot-receipt", "snapshot": out, "snapshot_sha256": snap["snapshot_sha256"],
            "source": {"path": source, "sha256": source_sha}, "frames": [start, end], "resolution": snap["scene"]["resolution"],
            "objects": len(snap["objects"]), "identity": identity_summary(graph), "rendered": False,
            "seconds": round(time.time() - started, 2), "blender": bpy.app.version_string, "geopack": VERSION}


# ---- identity written into a file ---------------------------------------------------------------------------------------
def identify(spec):
    """Give every object of the loaded scene that has no opencode_uid of its own one (a duplicate that carries its
    original's gets a new one and keeps the original's as opencode_uid_origin). Without save: true nothing is written
    and the result says what would be. With it the file this Blender opened is copied to a backup beside it, saved,
    read again and checked; a save that cannot be confirmed is undone from the backup."""
    import uuid
    scene = bpy.context.scene
    path = bpy.data.filepath
    if not path or not os.path.isfile(path):
        raise PackageError("NO_FILE: identify works on a saved .blend; this scene has no file")
    save = bool(spec.get("save"))
    before = sha256_file(path)
    ident = identities(scene)
    kept, assigned, skipped = [], [], []
    for o in sorted(scene.objects, key=lambda o: o.name):
        uid, uid_source, origin = ident[o.name]
        if uid_source == "property":
            kept.append(o.name)
        elif o.library is not None:
            skipped.append({"object": o.name, "why": f"linked from {o.library.filepath}: its properties are that file's"})
        else:
            assigned.append({"object": o.name, "uid": uuid.uuid4().hex if save else None,
                             **({"duplicate_of": origin} if origin else {})})
    # File versions, not release versions: (major, minor, file subversion) of the file and of what this Blender writes
    # (4.5.14 writes file version 4.5.92; comparing a file with the release number would call its own files newer).
    theirs, ours = tuple(bpy.data.version), tuple(bpy.app.version_file)
    result = {"schema": SCHEMA + "#identify", "blend": path, "dry_run": not save, "saved": False, "kept": len(kept),
              "assigned": assigned, "skipped": skipped, "backup": None, "sha256": {"before": before, "after": before},
              "blender": bpy.app.version_string, "file_version": list(theirs),
              "converts": (f"last saved as file version {'.'.join(map(str, theirs))}: a save here writes it as "
                           f"{'.'.join(map(str, ours))} (Blender {bpy.app.version_string})") if theirs < ours else None,
              "note": "nothing written: save: true writes the uids into the file" if not save else None}
    if not save or not assigned:
        if save:
            result["note"] = "nothing to write: every object already has its own uid"
        return result
    if theirs > ours:
        raise PackageError(f"NEWER_FILE: {path} has file version {'.'.join(map(str, theirs))}; Blender "
                           f"{bpy.app.version_string} writes {'.'.join(map(str, ours))} and saving it could lose data. "
                           "Nothing written")
    backup = f"{path[:-6] if path.endswith('.blend') else path}.before-uid-{before[:12]}.blend"
    if not os.path.isfile(backup):
        shutil.copyfile(path, tmp_name(backup))
        fsync_path(tmp_name(backup))
        os.replace(tmp_name(backup), backup)
    if sha256_file(backup) != before:
        raise PackageError(f"BACKUP_FAILED: {backup} is not a copy of {path}. Nothing written")
    for a in assigned:
        o = scene.objects[a["object"]]
        o[si.UID_PROPERTY], o[NAMED_PROPERTY] = a["uid"], o.name
        if a.get("duplicate_of"):
            o[si.ORIGIN_PROPERTY] = a["duplicate_of"]
    for name in kept:                                      # what the keeper is called now, for the next duplicate
        scene.objects[name][NAMED_PROPERTY] = name
    with open(path, "rb") as f:
        compressed = f.read(4) in (b"\x28\xb5\x2f\xfd", b"\x1f\x8b\x08\x00")
    bpy.context.preferences.filepaths.save_version = 0       # this process only: the named backup is the one copy
    try:
        bpy.ops.wm.save_mainfile(filepath=path, check_existing=False, compress=compressed)
        bpy.ops.wm.open_mainfile(filepath=path)
        found = {o.name: o.get(si.UID_PROPERTY) for o in bpy.context.scene.objects}
        wrong = [a["object"] for a in assigned if found.get(a["object"]) != a["uid"]]
    except Exception as error:
        wrong = [f"{type(error).__name__}: {error}"[:200]]
    if wrong:
        shutil.copyfile(backup, path)
        raise PackageError(f"SAVE_NOT_VERIFIED: {wrong[:5]}; {path} was put back from {backup}")
    result.update(saved=True, backup=backup, sha256={"before": before, "after": sha256_file(path)},
                  note="written and read back. A Blender that has this file open still holds the scene without the "
                       "uids: reload it there before saving, or its save writes them away")
    return result


# ---- export ------------------------------------------------------------------------------------------------------------
def fingerprint(source_sha, start, end, W, H):
    """What a resumed export must share with the one it continues."""
    return {"geopack": VERSION, "source_sha256": source_sha, "frames": [start, end], "resolution": [W, H]}


def export(spec):
    """Write a Geometry Package for the scene loaded in this Blender (see the module docstring). Returns the receipt."""
    started = time.time()
    stages = {}
    scene = bpy.context.scene
    vl = bpy.context.view_layer
    cam = scene.camera
    if cam is None:
        raise PackageError("NO_CAMERA: the scene has no camera; set one (scene.camera) before exporting")
    root = os.path.abspath(spec["out"])
    resume = bool(spec.get("resume"))
    if spec.get("resolution"):
        scene.render.resolution_x, scene.render.resolution_y = (int(v) for v in spec["resolution"][:2])
        scene.render.resolution_percentage = 100
    start, end = (int(v) for v in (spec.get("frames") or (scene.frame_start, scene.frame_end)))
    if end < start:
        raise PackageError("FRAMES: end before start")
    threads = int(spec.get("threads") or max(1, min(8, (os.cpu_count() or 2) // 2)))
    W, H = render_size(scene)
    fps = scene.render.fps / scene.render.fps_base
    source, source_sha = source_of(spec)
    want = fingerprint(source_sha, start, end, W, H)
    fp_path = os.path.join(root, "receipts", "spec.json")
    if os.path.isdir(root) and os.listdir(root):
        if not resume:
            raise PackageError(f"OUT_NOT_EMPTY: {root} exists and is not empty; a package is written once "
                               "(resume: true continues an interrupted export of the same scene)")
        if not os.path.isfile(fp_path) or read_json(fp_path) != want:
            raise PackageError(f"RESUME_MISMATCH: {root} was started from another scene, frame range or size")
    for sub in ("frames/clay", "frames/depth", "frames/normal", "frames/object_id", "frames/rest", "frames/cryptomatte", "frames/lineart",
                "previews", "references", "validation", "receipts", "assets", "tmp"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    # One exporter per package: a resumed export must not write beside one still running (its caller died, the job
    # did not). The lock goes with the process; the file name starts with a dot, so no manifest lists it.
    import fcntl
    lock = open(os.path.join(root, ".export.lock"), "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        raise PackageError(f"EXPORT_RUNNING: another export is writing {root}; wait for it, then resume")
    spec["_lock"] = lock
    write_json(fp_path, want)
    done = done_frames(root) if resume else set()

    # The source scene as it is on disk, before anything here changes it in memory.
    kept = os.path.join(root, "scene.blend")
    if source_sha and not (os.path.isfile(kept) and sha256_file(kept) == source_sha):
        shutil.copyfile(source, kept)
    assets = []
    for p in sorted({bpy.path.abspath(x) for x in bpy.utils.blend_paths(absolute=True)}):
        if os.path.isfile(p):
            dest = os.path.join(root, "assets", hashlib.sha256(p.encode()).hexdigest()[:12] + "-" + os.path.basename(p))
            shutil.copyfile(p, dest)
            assets.append({"source": p, "path": os.path.relpath(dest, root), "sha256": sha256_file(dest)})

    ids, spaces, graph = package_graph(scene)
    # What the scene is, read before anything below changes it in memory (ids, the clay material, the clay world).
    scene.frame_set(start)
    extra = scene_extra(scene, vl)
    samples = VertexSamples(scene, ids)
    for o in scene.objects:
        if o.name in ids:
            o.pass_index = ids[o.name]
    write_json(os.path.join(root, "scene_graph.json"), graph)
    plain_output(scene)

    # Pass 0: what the scene does over the frames (the camera, every object's matrices, bones and animated properties).
    # Nothing is rendered: this is what decides which channels the scene needs.
    t = time.time()
    properties = animated_properties(scene)
    cameras, animation, rendered = [], [], {"passes": 0, "clay": 0}
    for f in range(start, end + 1):
        scene.frame_set(f)
        dg = bpy.context.evaluated_depsgraph_get()
        cameras.append({"frame": f, "time_s": (f - start) / fps, **camera_record(scene, cam, dg)})
        animation.append({"frame": f, "time_s": (f - start) / fps, "objects": object_frame(scene, dg, properties)})
        samples.frame(f, dg)
    needs = scene_needs(cameras, animation, graph, properties)
    skip = () if needs["motion"]["required"] else ("motion",)
    if not skip:
        os.makedirs(os.path.join(root, "frames", "motion"), exist_ok=True)
    stages["frames_read_s"] = round(time.time() - t, 2)

    # Pass 1: Cycles data passes, frame by frame.
    t = time.time()
    setup_passes(scene, vl, threads, motion=not skip)
    for f in range(start, end + 1):
        if (f, "passes") in done:
            continue
        scene.frame_set(f)
        multilayer = os.path.join(root, "tmp", frame_name(f) + ".exr")
        render_to(scene, multilayer)
        split_passes(multilayer, root, f, spaces, skip)
        os.remove(multilayer)
        mark_done(root, f, "passes", skip)
        rendered["passes"] += 1
        print(f"GEOPACK frame {f} passes", flush=True)
    stages["passes_s"] = round(time.time() - t, 2)

    # The Vector pass's reading: calibrated in a separate Blender, then confirmed on this scene's own motion.
    t = time.time()
    motion = (confirm_motion(root, scene, cameras, start, end, (start + end) // 2, ids, W, H,
                             calibrate_motion(os.path.join(root, "tmp"))) if not skip
              else {"measured": False, "reason": needs["motion"]["why"]})
    stages["motion_measure_s"] = round(time.time() - t, 2)

    skeleton = skeleton_doc(cameras, animation, W, H) if needs["skeleton2d"]["required"] else None
    cameras, animation = cameras_doc(scene, cam, W, H, cameras), animation_doc(scene, start, end, fps, animation)
    cameras["timeline"] = camera_timeline(cameras["frames"])
    animation["properties"] = properties
    write_json(os.path.join(root, "cameras.json"), cameras)
    write_json(os.path.join(root, "animation.json"), animation)
    if skeleton is not None:
        write_json(os.path.join(root, "skeleton2d.json"), skeleton)
    write_json(os.path.join(root, "cryptomatte.json"), {
        "schema": SCHEMA + "#cryptomatte", "name": "CryptoObject", "layer": CRYPTO_LAYER, "hash": "MurmurHash3_32", "conversion": "uint32_to_float32",
        "channels": "r: the foremost object's hash as float32, g: its coverage (0..1), b and a: the second object's",
        "manifest": {name: f"{crypto_bits(name):08x}" for name in sorted(ids)}})
    snap = si.build_snapshot(source_sha, graph, cameras, animation, samples.into(extra))
    write_json(os.path.join(root, "scene_snapshot.json"), snap)
    identity = identity_summary(graph)

    # Pass 2: the clay pictures, a Workbench render of the same frames.
    t = time.time()
    world = scene.world, tuple(scene.world.color) if scene.world else None
    setup_clay(scene, vl, threads)
    for f in range(start, end + 1):
        if (f, "clay") in done:
            continue
        scene.frame_set(f)
        dest = os.path.join(root, frame_files(f, skip)["clay"][0])
        render_to(scene, tmp_name(dest))
        fsync_path(tmp_name(dest))
        os.replace(tmp_name(dest), dest)
        mark_done(root, f, "clay", skip)
        rendered["clay"] += 1
        print(f"GEOPACK frame {f} clay", flush=True)
    stages["clay_s"] = round(time.time() - t, 2)
    if world[0]:                                           # the clay pass's backdrop is not the scene's world
        world[0].color = world[1]
    scene.world = world[0]
    shutil.rmtree(os.path.join(root, "tmp"), ignore_errors=True)

    t = time.time()
    previews = previews_write(root, start, end, fps, spec.get("preview", True), motion if not skip else None)
    stages["previews_s"] = round(time.time() - t, 2)

    manifest = {
        "schema": SCHEMA, "schema_version": si.SCHEMA_VERSION,
        "generator": {"geopack": VERSION, "blender": bpy.app.version_string,
                                        "plugin": spec.get("plugin_version")},
        "label": spec.get("label"),
        "source": {"blend": "scene.blend" if source_sha else None, "sha256": source_sha,
                   "path": source, "history": spec.get("history")},
        "frames": {"start": start, "end": end, "count": end - start + 1, "fps": fps, "naming": "NNNN = frame number",
                   "time_base": "time_s = (frame - start) / fps"},
        "resolution": [W, H],
        "coordinates": {"world": "Blender: right-handed, +Z up, metres x scene_graph units.metres_per_unit",
                        "camera": "cameras.json conventions", "pixels": "OpenCV: +u right, +v down, centres at integers"},
        "channels": {
            "clay": {"path": "frames/clay/NNNN.png", "format": "PNG 8-bit RGB", "color_space": "sRGB",
                     "render": "Workbench, studio light, single colour, view transform Standard, 8x AA"},
            "depth": {"path": "frames/depth/NNNN.exr", "format": "EXR float32", "channel": "Z", "unit": "metre",
                      "definition": "planar depth: distance along the camera's forward axis to the surface at the "
                                    "pixel's centre", "no_surface": f">= {NO_HIT:g}"},
            "normal": {"path": "frames/normal/NNNN.exr", "format": "EXR float32", "channels": "XYZ",
                       "space": "world (Blender, +Z up)", "definition": "unit shading normal of the modelled mesh at "
                       "the pixel's centre (materials overridden: no bump or normal maps); 0,0,0 where no surface"},
            "object_id": {"paths": ["frames/object_id/NNNN.exr", "frames/object_id/NNNN.png"], "channel": "Y",
                          "format": "EXR float32 and PNG 16-bit (the same integers)",
                          "values": "scene_graph.json id_map; 0 = no surface",
                          "instances": "scene_graph.json objects[].instance_id / instance_map (an object's top-level "
                                       "ancestor: a character's parts share one)"},
            "motion": {"required": needs["motion"]["required"], "written": not skip, "why": needs["motion"]["why"],
                       "path": "frames/motion/NNNN.exr", "format": "EXR float32", "channels": "XYZW",
                       "unit": "pixel", "source": "Cycles Vector pass at the pixel's centre",
                       "definition": "displacement in OpenCV pixels (u right, v down) of the surface at this pixel's "
                                     "centre to where it is in the other frame = (sign_x * pass[pair[0]], "
                                     "sign_y * pass[pair[1]])",
                       "boundaries": "on the first frame 'to_previous' points to frame start-1 and on the last frame "
                                     "'to_next' to end+1, as the scene evaluates them (outside this package)",
                       "convention": motion},
            "rest": {"path": "frames/rest/NNNN.exr", "format": "EXR float32", "channels": "XYZ",
                     "space": "the object's own coordinates before deformation (its mesh as modelled: no armature, "
                              "no other deformer, no object transform)",
                     "definition": "which point of its object the surface at the pixel's centre is; the same surface "
                                   "point has the same value in every frame and from every direction",
                     "source": "Cycles AOV of generated coordinates, mapped back through each object's texture space",
                     "no_surface": "0,0,0 with object_id 0",
                     "objects": "scene_graph.json objects[].rest_coordinates says which objects have it"},
            "cryptomatte": {"required": needs["cryptomatte"]["required"], "written": True, "why": needs["cryptomatte"]["why"],
                            "path": "frames/cryptomatte/NNNN.exr", "format": "EXR float32", "channels": f"{CRYPTO_LAYER}.r/g/b/a",
                            "definition": "Cycles' Cryptomatte object pass at the pixel's centre: r the foremost object's name hash "
                                          "as float32, g its coverage, b and a the second object's",
                            "names": "cryptomatte.json manifest (MurmurHash3_32 of the object's name)",
                            "note": "the EXR header carries no Cryptomatte metadata: cryptomatte.json is its manifest"},
            "lineart": {"required": True, "written": True, "why": "derived from depth, normal and object id: costs no render",
                        "path": "frames/lineart/NNNN.png", "format": "PNG 8-bit, one channel, 0 or 255",
                        "definition": f"a line on the left / upper pixel of two neighbours whose object id differs, whose depth differs by more "
                                      f"than {LINE['depth_rel']:g} of the nearer one, or whose normals stand more than {LINE['normal_deg']:g}° apart",
                        "derived_from": ["depth", "normal", "object_id"], "raw": False},
        },
        "adaptive": {"needs": {k: v for k, v in needs.items() if isinstance(v, dict)}, "moving_objects": needs["moving_objects"][:40],
                     "armatures": needs["armatures"],
                     "records": {"skeleton2d": "skeleton2d.json" if skeleton is not None else None, "camera_timeline": "cameras.json timeline",
                                 "animated_properties": "animation.json properties and frames[].objects[].properties"},
                     "rule": "a channel a scene does not need is neither rendered nor written, and its checks are not run"},
        "precision": {"raw": ["depth", "normal", "motion", "rest", "object_id (EXR)", "cryptomatte"],
                      "derived_8bit": ["clay", "lineart", "object_id (PNG 16-bit copy of the same integers)", "previews/"],
                      "rule": "raw channels are float32 EXR as rendered; previews are written under previews/ only and never over a raw file"},
        "render": {"passes": "Cycles CPU, 1 sample, pixel filter 0.01 px, no motion blur, no denoise, seed 0, "
                             "clay material override, compositor and sequencer off",
                   "clay": "Workbench (software GL in the job)",
                   "resolution_override": [W, H] if spec.get("resolution") else None},
        "previews": previews,
        "identity": identity,
        "snapshot": {"path": "scene_snapshot.json", "schema": si.SNAPSHOT_SCHEMA, "snapshot_sha256": snap["snapshot_sha256"],
                     "definition": "sha256 of the snapshot's canonical JSON (sorted keys, no spaces, UTF-8) without this field"},
        "assets": assets,
        "references": "references/: images made from this package (keyframes, styles) are registered here later",
    }
    receipt = {"schema": SCHEMA + "#receipt", "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
               "seconds": round(time.time() - started, 2), "stages": stages, "rendered": rendered,
               "resumed": bool(done), "reused": sorted([f, s] for f, s in done),
               "spec": {k: v for k, v in spec.items() if not k.startswith("_")}, "threads": threads, "cpu_only": cpu_only_proof(),
               "blender": bpy.app.version_string, "geopack": VERSION, "schema_version": si.SCHEMA_VERSION,
               "identity": identity, "snapshot_sha256": snap["snapshot_sha256"]}
    write_json(os.path.join(root, "receipts", "export.json"), receipt)
    manifest["files"] = file_list(root)
    write_json(os.path.join(root, "manifest.json"), manifest)
    os.remove(os.path.join(root, ".export.lock"))         # still held: a whole package keeps no lock file behind
    spec.pop("_lock").close()
    return receipt


def file_list(root):
    out = []
    for dirpath, _dirs, files in os.walk(root):
        for name in sorted(files):
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, root)
            if rel == "manifest.json" or rel.startswith("validation" + os.sep) or name.startswith("."):
                continue
            out.append({"path": rel, "sha256": sha256_file(p), "bytes": os.path.getsize(p)})
    return sorted(out, key=lambda e: e["path"])


def cpu_only_proof():
    """What this process could reach: CUDA hidden, no NVIDIA library mapped or device open, the GL renderer it got."""
    mapped = set()
    try:
        with open("/proc/self/maps") as f:
            for line in f:
                parts = line.split()
                p = parts[5] if len(parts) >= 6 else ""
                if "nvidia" in p.lower() or "libcuda" in p.lower():
                    mapped.add(p)
    except OSError:
        pass
    devices = set()
    try:
        for fd in os.listdir("/proc/self/fd"):
            try:
                target = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                continue
            if target.startswith("/dev/nvidia"):
                devices.add(target)
    except OSError:
        pass
    renderer = None
    try:
        import gpu
        renderer = gpu.platform.renderer_get()
    except Exception:  # noqa: BLE001 - no GPU module in this build or mode
        pass
    return {"CUDA_VISIBLE_DEVICES": os.environ.get("CUDA_VISIBLE_DEVICES"), "nvidia_libraries_mapped": sorted(mapped),
            "nvidia_devices_open": sorted(devices), "gl_renderer": renderer, "cycles_device": "CPU"}


# ---- previews ----------------------------------------------------------------------------------------------------------
def previews_write(root, start, end, fps, video=True, motion=None):
    out = {"contact_sheet": None, "clay_preview": None}
    try:
        out["contact_sheet"] = contact_sheet(root, start, end, motion or {})
    except Exception as error:  # noqa: BLE001 - a preview never fails the package
        out["contact_sheet_error"] = f"{type(error).__name__}: {error}"[:200]
    ffmpeg = shutil.which("ffmpeg")
    if video and ffmpeg:
        dest = os.path.join(root, "previews", "clay_preview.mp4")
        env = {**os.environ, "CUDA_VISIBLE_DEVICES": ""}
        argv = [ffmpeg, "-nostdin", "-v", "error", "-y", "-framerate", f"{fps:g}", "-start_number", str(start),
                "-i", os.path.join(root, "frames", "clay", "%04d.png"), "-frames:v", str(end - start + 1),
                "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-threads", "4",
                "-map_metadata", "-1", "-fflags", "+bitexact", "-flags:v", "+bitexact", tmp_name(dest)]
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=600)
        if done.returncode == 0:
            os.replace(tmp_name(dest), dest)
            out["clay_preview"] = os.path.relpath(dest, root)
            out["clay_preview_encoder"] = "ffmpeg libx264 (CPU), crf 18, yuv420p"
        else:
            out["clay_preview_error"] = done.stderr[-300:]
    elif video:
        out["clay_preview_error"] = "ffmpeg not on PATH"
    return out


def contact_sheet(root, start, end, motion, width=320):
    """First, middle and last frame: clay, depth, normal, object id and motion side by side (a view to check by eye;
    the data stays in the EXRs). Motion is drawn as the displacement to the next frame (to the previous one on the
    last frame), read with the measured convention."""
    import numpy as np
    rows = []
    for f in sorted({start, (start + end) // 2, end}):
        stem = frame_name(f)
        _, clay = read_image(os.path.join(root, "frames", "clay", stem + ".png"))
        _, depth = read_image(os.path.join(root, "frames", "depth", stem + ".exr"))
        _, normal = read_image(os.path.join(root, "frames", "normal", stem + ".exr"))
        _, ids = read_image(os.path.join(root, "frames", "object_id", stem + ".exr"))
        vectors = try_read(os.path.join(root, "frames", "motion", stem + ".exr")) if motion else None
        step = max(1, clay.shape[1] // width)
        z = depth[:, :, 0]
        fg = z < NO_HIT
        inv = np.zeros_like(z)
        if fg.any():
            near, far = float(z[fg].min()), float(z[fg].max())
            inv[fg] = 1.0 - (z[fg] - near) / max(far - near, 1e-6) * 0.85
        tiles = [clay[:, :, :3], np.repeat(inv[:, :, None], 3, axis=2),
                 np.where(fg[:, :, None], normal[:, :, :3] * 0.5 + 0.5, 0.0), id_colors(ids[:, :, 0])]
        if vectors is not None:                                 # a package without motion has no motion tile
            r = motion_reading(motion, "to_next" if f < end else "to_previous")
            i, j = "XYZW".index(r["pair"][0]), "XYZW".index(r["pair"][1])
            tiles.append(flow_colors(r["sign_x"] * vectors[1][:, :, i], r["sign_y"] * vectors[1][:, :, j]))
        rows.append(np.concatenate([t[::step, ::step] for t in tiles], axis=1))
    sheet = (np.clip(np.concatenate(rows, axis=0), 0, 1) * 255).round()
    dest = os.path.join(root, "previews", "contact_sheet.png")
    write_image(dest, sheet, ["R", "G", "B"], "uint8")
    return os.path.relpath(dest, root)


def motion_reading(convention, direction):
    """The measured reading for a direction, or Blender 4.5's (calibrated 2026-11-09) when none was measured."""
    r = convention.get(direction) or {}
    if "pair" in r:
        return r
    return {"pair": "XY", "sign_x": 1, "sign_y": -1} if direction == "to_previous" else {"pair": "ZW", "sign_x": -1, "sign_y": 1}


def id_colors(ids):
    import numpy as np
    i = np.rint(ids).astype("int64")
    rgb = np.stack([((i * 97) % 255) / 255.0, ((i * 57 + 80) % 255) / 255.0, ((i * 31 + 160) % 255) / 255.0], axis=-1)
    return np.where((i > 0)[:, :, None], rgb, 0.0)


def flow_colors(x, y):
    import numpy as np
    mag = np.hypot(x, y)
    scale = max(float(np.percentile(mag, 99)), 1e-6)
    ang = (np.arctan2(y, x) + math.pi) / (2 * math.pi)
    v = np.clip(mag / scale, 0, 1)
    return np.stack([v * (0.5 + 0.5 * np.cos(2 * math.pi * (ang - k / 3))) for k in range(3)], axis=-1)


# ---- validate ----------------------------------------------------------------------------------------------------------
def validate(root, scene_checks=True, sample_frames=None, write=True):
    """Check a package; inside Blender with the package's scene loaded, also against the scene. Returns the report and
    writes validation/report.json (write=False: an outside verifier writes nothing into the package). `pass` is True
    only when every check ran and passed (coverage.complete). sample_frames: the frames whose channel values are read
    (default: first, middle, last); every frame's files are counted and hashed whatever is sampled."""
    import numpy as np
    root = os.path.abspath(root)
    checks, notes = [], []

    def check(name, ok, **detail):
        checks.append({"check": name, "pass": bool(ok), **detail})
        return ok

    manifest = read_json(os.path.join(root, "manifest.json"))
    check("schema", manifest.get("schema") == SCHEMA, found=manifest.get("schema"))
    # An older package is read as what it is: checked for what its version has, told what it lacks.
    version = si.package_version(manifest)
    check("schema_version", version["known"], stated=version["stated"], read_as=version["read_as"],
          reader=version["current"], note=version["note"])
    bad = []
    for e in manifest.get("files", []):
        p = os.path.join(root, e["path"])
        if os.path.isabs(e["path"]) or ".." in e["path"].split(os.sep):
            bad.append({"path": e["path"], "problem": "not relative"})
        elif not os.path.isfile(p):
            bad.append({"path": e["path"], "problem": "missing"})
        elif os.path.getsize(p) != e["bytes"] or sha256_file(p) != e["sha256"]:
            bad.append({"path": e["path"], "problem": "changed"})
    check("files_and_hashes", not bad, files=len(manifest.get("files", [])), problems=bad[:20])
    listed = {e["path"] for e in manifest.get("files", [])}
    extra = [e["path"] for e in file_list(root) if e["path"] not in listed]
    check("no_unlisted_files", not extra, extra=extra[:20])

    fr = manifest["frames"]
    start, end = fr["start"], fr["end"]
    W, H = manifest["resolution"]
    nchannels = {"clay": 3, "depth": 1, "normal": 3, "object_id": 1, "motion": 4, "rest": 3, "cryptomatte": 4, "lineart": 1}
    declared = manifest.get("channels", {})
    has_rest = "rest" in declared                               # packages written before geopack-1.1.0 have none
    has_motion = declared.get("motion", {}).get("written", True)    # 1.3: a scene that needs no motion has none, and says why
    has_crypto, has_lines = "cryptomatte" in declared, "lineart" in declared
    if not has_motion:
        stray = os.path.isdir(os.path.join(root, "frames", "motion")) and bool(os.listdir(os.path.join(root, "frames", "motion")))
        check("motion_not_written_as_declared", not stray, why=declared["motion"].get("why"))
        notes.append(f"motion is not part of this package ({declared['motion'].get('why')}): its checks do not apply and were not run")
    for sub, ext in (("clay", ".png"), ("depth", ".exr"), ("normal", ".exr"), ("object_id", ".exr"), ("object_id", ".png")) + \
            ((("motion", ".exr"),) if has_motion else ()) + ((("rest", ".exr"),) if has_rest else ()) + \
            ((("cryptomatte", ".exr"),) if has_crypto else ()) + ((("lineart", ".png"),) if has_lines else ()):
        d = os.path.join(root, "frames", sub)
        names = sorted(x for x in os.listdir(d) if x.endswith(ext) and not x.startswith("."))
        want = [frame_name(f) + ext for f in range(start, end + 1)]
        wrong = []
        for x in names:
            try:
                w, h, c = image_size(os.path.join(d, x))
            except RuntimeError as error:
                wrong.append({"file": x, "unreadable": str(error)[:120]})
                continue
            if (w, h, c) != (W, H, nchannels[sub]):
                wrong.append({"file": x, "size": [w, h], "channels": c})
        check(f"frames_{sub}{ext}", names == want and not wrong, count=len(names), expected=len(want),
              missing=sorted(set(want) - set(names))[:10], wrong=wrong[:5])

    cams = read_json(os.path.join(root, "cameras.json"))
    anim = read_json(os.path.join(root, "animation.json"))
    graph = read_json(os.path.join(root, "scene_graph.json"))
    fps = fr["fps"]
    frames_ok = [c["frame"] for c in cams["frames"]] == list(range(start, end + 1)) and \
        [a["frame"] for a in anim["frames"]] == list(range(start, end + 1))
    times_ok = all(abs(c["time_s"] - (c["frame"] - start) / fps) < 1e-9 for c in cams["frames"] + anim["frames"])
    check("frame_times", frames_ok and times_ok and anim["fps"] == fps, frames=len(cams["frames"]), fps=fps)
    worst = 0.0
    for c in cams["frames"]:
        R = np.array(c["world_to_camera_opencv"])[:3, :3]
        K = np.array(c["K"])
        worst = max(worst, float(np.abs(R @ R.T - np.eye(3)).max()), abs(float(np.linalg.det(R)) - 1.0),
                    abs(K[0, 0] - c["fx"]) + abs(K[1, 1] - c["fy"]) + abs(K[0, 2] - c["cx"]) + abs(K[1, 2] - c["cy"]))
    check("extrinsics_orthonormal_and_K", worst < 1e-6, worst=worst)
    check("id_map_matches_objects", {int(k): v for k, v in graph["id_map"].items()} ==
          {o["id"]: o["name"] for o in graph["objects"] if o["id"]}, ids=len(graph["id_map"]))

    snap = None
    if version["read_as"] in ("1.2", "1.3"):
        problems = si.identity_problems(graph)
        check("uids_unique_and_wellformed", not problems, objects=len(graph["objects"]), problems=problems[:20])
        try:
            snap = read_json(os.path.join(root, "scene_snapshot.json"))
            problems = si.snapshot_problems(snap)
        except (OSError, ValueError) as error:
            problems = [f"scene_snapshot.json unreadable: {error}"[:200]]
        check("snapshot_hash", not problems, snapshot_sha256=snap.get("snapshot_sha256") if isinstance(snap, dict) else None,
              problems=problems[:10])
        if problems:
            snap = None
        else:
            try:
                problems = si.record_differences(snap, graph, cams, anim, manifest)
            except (KeyError, TypeError, AttributeError) as error:
                problems, snap = [{"problem": f"malformed snapshot: {type(error).__name__}: {error}"[:200]}], None
            check("snapshot_matches_records", not problems, problems=problems[:20])
    elif version["lacks"]:
        notes.append(f"a schema {version['read_as']} package ({version['generator']}): it has no "
                     + "; no ".join(version["lacks"]) + ". The uid and snapshot checks do not apply to it and were not run; "
                     "report.schema_version.migration says what can be derived without Blender and what needs it")

    # Channel values that need no scene: unit normals, integer ids from the map, finite depth exactly where a surface is.
    frames = sample_frames or sorted({start, (start + end) // 2, end})
    id_values = {int(k) for k in graph["id_map"]} | {0}
    for f in frames:
        stem = frame_name(f)
        read = {k: try_read(os.path.join(root, "frames", sub, stem + ext)) for k, sub, ext in
                (("z", "depth", ".exr"), ("n", "normal", ".exr"), ("i", "object_id", ".exr"), ("i16", "object_id", ".png"))}
        if any(v is None for v in read.values()):
            check(f"frame_readable_f{f}", False, unreadable=[k for k, v in read.items() if v is None])
            continue
        z, n, i, i16 = (read[k][1] for k in ("z", "n", "i", "i16"))
        fg = i[:, :, 0] > 0
        L = np.linalg.norm(n, axis=2)
        unit = float(np.abs(L[fg] - 1).max()) if fg.any() else None
        check(f"normals_unit_f{f}", unit is not None and unit < 1e-3, worst=unit)
        found = {int(v) for v in np.unique(np.rint(i[:, :, 0]))}
        same = bool(np.array_equal(np.rint(i[:, :, 0]), np.rint(i16[:, :, 0] * 65535)))
        integral = float(np.abs(i[:, :, 0] - np.rint(i[:, :, 0])).max())
        check(f"ids_known_f{f}", found <= id_values and same and integral < 1e-6, found=sorted(found),
              png_equals_exr=same)
        zf = z[:, :, 0]
        check(f"depth_where_surface_f{f}", bool(fg.any()) and bool((zf[fg] < NO_HIT).all()) and bool((zf[fg] > 0).all())
              and bool((zf[~fg] >= NO_HIT).all()), surface_pixels=int(fg.sum()))
        index = np.rint(i[:, :, 0]).astype("int64")
        if has_crypto:
            # Cryptomatte against the integer ids: the foremost object's hash is the hash of the name the id map gives
            # that pixel, with full coverage (one sample at the pixel's centre); nothing where no surface is
            crypto = try_read(os.path.join(root, "frames", "cryptomatte", stem + ".exr"))
            if crypto is None:
                check(f"cryptomatte_vs_ids_f{f}", False, unreadable=True)
            else:
                c = crypto[1]
                want = np.zeros(int(index.max()) + 1, dtype="float32")
                for k, name in graph["id_map"].items():
                    if int(k) < len(want):
                        want[int(k)] = crypto_float(name)
                same_id = c[:, :, 0].view("uint32") == want[index].view("uint32")
                covered = np.where(fg, c[:, :, 1] > 0.99, c[:, :, 1] == 0)
                book = read_json(os.path.join(root, "cryptomatte.json")) if os.path.isfile(os.path.join(root, "cryptomatte.json")) else {}
                named = all(book.get("manifest", {}).get(name) == f"{crypto_bits(name):08x}" for name in graph["id_map"].values())
                check(f"cryptomatte_vs_ids_f{f}", bool(same_id.all()) and bool(covered.all()) and named,
                      pixels_off=int((~same_id).sum()), coverage_off=int((~covered).sum()), names_in_manifest=named)
        if has_lines:
            lines = try_read(os.path.join(root, "frames", "lineart", stem + ".png"))
            fresh = line_art(zf, n, i[:, :, 0])
            same_lines = lines is not None and bool(np.array_equal(np.rint(lines[1][:, :, 0] * 255).astype("uint8"), fresh))
            check(f"lineart_from_raw_f{f}", same_lines, line_pixels=int((fresh > 0).sum()))
        # the raw channels are what was rendered: float32, never an 8-bit picture in their place
        import OpenImageIO as oiio
        kinds = {}
        for sub in ("depth", "normal", "object_id") + (("motion",) if has_motion else ()) + (("rest",) if has_rest else ()) + (("cryptomatte",) if has_crypto else ()):
            inp = oiio.ImageInput.open(os.path.join(root, "frames", sub, stem + ".exr"))
            kinds[sub] = str(inp.spec().format) if inp is not None else None
            if inp is not None:
                inp.close()
        check(f"raw_channels_float_f{f}", all(k == "float" for k in kinds.values()), formats=kinds)

    # what the package says its scene needs is what its own records show (the records are held against the scene below)
    if "adaptive" in manifest:
        fresh_needs = scene_needs(cams["frames"], anim["frames"], graph, anim.get("properties") or {})
        stated = manifest["adaptive"]["needs"]
        differ = sorted(k for k in stated if stated[k].get("required") != fresh_needs[k]["required"])
        check("needs_match_records", not differ, differ=differ, needs={k: v["required"] for k, v in fresh_needs.items() if isinstance(v, dict)})
        check("camera_timeline_matches_frames", cams.get("timeline") == camera_timeline(cams["frames"]), timeline=cams.get("timeline"))
        sk_path = os.path.join(root, "skeleton2d.json")
        if fresh_needs["skeleton2d"]["required"]:
            ok = os.path.isfile(sk_path) and read_json(sk_path) == json.loads(json.dumps(skeleton_doc(cams["frames"], anim["frames"], W, H)))
            check("skeleton2d_matches_bones_and_cameras", ok, frames=len(cams["frames"]))
        else:
            check("skeleton2d_absent_as_declared", not os.path.isfile(sk_path))

    if scene_checks:
        scene_validation(root, manifest, cams, anim, graph, frames, check, notes)
        if snap is not None:
            snapshot_check(root, manifest, snap, check)
    else:
        notes.append("scene checks not run (no scene loaded)")
    coverage = {"complete": bool(scene_checks), "scene_checks": bool(scene_checks), "frames": frames}
    report = {"schema": SCHEMA + "#validation", "validator": VERSION, "schema_version": version,
              "pass": all(c["pass"] for c in checks) and coverage["complete"],
              "failed": [c["check"] for c in checks if not c["pass"]],
              "coverage": coverage, "checks": checks, "notes": notes}
    if write:
        os.makedirs(os.path.join(root, "validation"), exist_ok=True)
        write_json(os.path.join(root, "validation", "report.json"), report)
    return report


def snapshot_check(root, manifest, snap, check):
    """The package's snapshot against one taken now of the loaded scene: every frame evaluated, nothing rendered."""
    here, there = bpy.data.filepath, manifest["source"].get("path")
    origin = None
    if here and there and os.path.dirname(os.path.abspath(here)) != os.path.dirname(there):
        origin = (os.path.dirname(there), {os.path.normpath(a["source"]): os.path.join(root, a["path"])
                                           for a in manifest.get("assets") or []})
    fresh, _graph = scene_snapshot(bpy.context.scene, sha256_file(here) if here and os.path.isfile(here) else None,
                                   manifest["frames"]["start"], manifest["frames"]["end"], origin)
    differ = si.snapshot_differences(snap, fresh)
    check("snapshot_vs_scene", not differ, snapshot_sha256=snap["snapshot_sha256"], scene_sha256=fresh["snapshot_sha256"],
          differ=differ[:20])


def scene_validation(root, manifest, cams, anim, graph, frames, check, notes):
    import numpy as np
    from bpy_extras.object_utils import world_to_camera_view
    scene = bpy.context.scene
    cam = scene.camera
    W, H = manifest["resolution"]
    scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage = W, H, 100
    start, end = manifest["frames"]["start"], manifest["frames"]["end"]
    ids = {name: int(i) for i, name in graph["id_map"].items()}
    differ = [o.name for o in scene.objects if o.name in ids and o.hide_viewport != o.hide_render]
    if differ:
        notes.append(f"viewport and render visibility differ for {differ[:5]}: ray casts see the viewport's")
    pixels = sample_pixels(W, H)
    for f in frames:
        rec = cams["frames"][f - start]
        scene.frame_set(f)
        dg = bpy.context.evaluated_depsgraph_get()
        fresh = camera_record(scene, cam, dg)
        dk = max(abs(fresh[k] - rec[k]) for k in ("fx", "fy", "cx", "cy"))
        de = float(np.abs(np.array(fresh["world_to_camera_opencv"]) - np.array(rec["world_to_camera_opencv"])).max())
        check(f"camera_vs_scene_f{f}", dk < 1e-4 and de < 1e-6, k_err=dk, extrinsic_err=de)
        # Projections against Blender's own world_to_camera_view, at every renderable object's bound box corners.
        worst = 0.0
        for o in scene.objects:
            if o.name not in ids:
                continue
            for corner in o.bound_box:
                p = o.matrix_world @ Vector(corner)
                u, v, z = project(rec, p)
                if u is None or z <= cam.data.clip_start:
                    continue
                ndc = world_to_camera_view(scene, cam, p)
                # A corner beside the camera projects many image widths away, where Blender's single-precision
                # answer is that many times coarser: the error is counted per image width of distance.
                far = max(1.0, abs(u) / W, abs(v) / H)
                if far > 8.0:
                    # a corner almost in the camera's own plane (a ground that reaches past the camera) projects tens of
                    # image widths away, where a division by a depth of centimetres leaves single precision nothing to
                    # compare: it is not in the picture, and not what this check is about (2026-11-12: a 20 m ground
                    # under a camera failed a package whose every pixel was right)
                    continue
                worst = max(worst, abs(u - (ndc.x * W - 0.5)) / far, abs(v - ((1 - ndc.y) * H - 0.5)) / far)
        # Blender answers in single precision, a few 1e-7 of the image's side: the limit grows with the resolution.
        limit = max(1e-3, 2e-6 * max(W, H))
        check(f"projection_vs_blender_f{f}", worst < limit, worst_px=worst, limit_px=limit)
        # Depth, id and normal at pixel centres against ray casts.
        read = [try_read(os.path.join(root, "frames", sub, frame_name(f) + ".exr")) for sub in ("depth", "normal", "object_id")]
        if any(r is None for r in read):
            continue                                     # reported as frame_readable_f{f} already
        z, n, i = (r[1] for r in read)
        hits = ray_hits(scene, dg, rec, pixels, ids)
        depth_err, id_bad, normal_dot, misses = [], 0, [], 0
        for h in hits:
            u, v = h["px"]
            if not h["hit"]:
                misses += int(z[v, u, 0] < NO_HIT)
                continue
            depth_err.append(abs(float(z[v, u, 0]) - h["depth"]) / max(h["depth"], 1e-6))
            id_bad += int(round(float(i[v, u, 0])) != h["id"])
            normal_dot.append(float(np.dot(n[v, u, :3], np.array(h["normal"]))))
        check(f"depth_vs_raycast_f{f}", bool(depth_err) and float(np.median(depth_err)) < 1e-3 and
              float(np.percentile(depth_err, 95)) < 1e-2 and misses <= max(1, len(hits) // 100),
              median_rel=float(np.median(depth_err)) if depth_err else None,
              p95_rel=float(np.percentile(depth_err, 95)) if depth_err else None, samples=len(depth_err),
              surface_where_ray_missed=misses)
        check(f"id_vs_raycast_f{f}", bool(depth_err) and id_bad <= max(1, len(depth_err) // 100),
              mismatches=id_bad, samples=len(depth_err))
        check(f"normal_vs_face_f{f}", bool(normal_dot) and float(np.median(normal_dot)) > 0.9,
              median_dot=float(np.median(normal_dot)) if normal_dot else None)
        # Each id's pixels lie inside its mesh's projection (occlusion may hide part of it, never move it).
        outside = []
        index = np.rint(i[:, :, 0]).astype("int64")
        for name, oid in ids.items():
            ys, xs = np.nonzero(index == oid)
            if not len(xs):
                continue
            tri = world_triangles(scene.objects[name].evaluated_get(dg))
            if not tri:
                continue
            pts = [project(rec, p) for p in tri[0]]
            if any(u is None for u, _v, _z in pts):
                continue                                     # part of it behind the camera: no bounded projection
            us, vs = [u for u, _v, _z in pts], [v for _u, v, _z in pts]
            if xs.min() < min(us) - 2 or xs.max() > max(us) + 2 or ys.min() < min(vs) - 2 or ys.max() > max(vs) + 2:
                outside.append({"object": name, "mask": [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())],
                                "projected": [round(min(us), 1), round(min(vs), 1), round(max(us), 1),
                                              round(max(vs), 1)]})
        check(f"id_masks_inside_projection_f{f}", not outside, outside=outside[:5])
        if "rest" in manifest.get("channels", {}):
            rest_check(root, scene, dg, graph, hits, f, check, notes)
        # Pose bones against a fresh evaluation.
        recorded = anim["frames"][f - start]["objects"]
        bone_err = 0.0
        for o in scene.objects:
            if o.type != "ARMATURE" or not o.pose:
                continue
            ev = o.evaluated_get(dg)
            for pb in ev.pose.bones:
                m = np.array(mat(ev.matrix_world @ pb.matrix))
                bone_err = max(bone_err, float(np.abs(m - np.array(
                    recorded[o.name]["pose_bones"][pb.name]["matrix_world"])).max()))
        check(f"pose_bones_f{f}", bone_err < 1e-6, worst=bone_err)
        # Animated properties that are not transforms (a light's energy, a shape key, hide_render) against a fresh evaluation.
        props = anim.get("properties")
        if props is not None:
            off = []
            for name, rows in props.items():
                o = scene.objects.get(name)
                have = (recorded.get(name) or {}).get("properties")
                if o is None or have is None or json.loads(json.dumps(property_values(o, dg, [tuple(r) for r in rows]))) != have:
                    off.append(name)
            check(f"animated_properties_f{f}", not off and props == json.loads(json.dumps(animated_properties(scene))), objects=len(props), off=off[:8])
    # Motion against surface points followed to the neighbouring frames, read with the convention the manifest states,
    # at a frame other than the one it was confirmed on, and for every object on its own: a deforming character read the
    # wrong way hides under a median of walls that only the camera moves (2026-11-09: 5 px off, overall 0.00002 px).
    if not manifest["channels"]["motion"].get("written", True):
        return                                               # the scene needs no motion (checked: needs_match_records)
    conv = manifest["channels"]["motion"]["convention"]
    if not conv.get("measured"):
        check("motion_convention_measured", False, reason=conv.get("reason"))
        return
    f = start + (end - start) // 4 if end - start >= 4 else conv["frame"]
    read = try_read(os.path.join(root, "frames", "motion", frame_name(f) + ".exr"))
    if read is None:
        check(f"motion_readable_f{f}", False)
        return
    m = read[1]
    for direction, other in (("to_previous", f - 1), ("to_next", f + 1)):
        stated = conv.get(direction)
        if not stated or "pair" not in stated or not start <= other <= end:
            notes.append(f"motion {direction} not checked at frame {f}")
            continue
        tracks = follow_surface(scene, cams["frames"][f - start], cams["frames"][other - start], f, other,
                                sample_pixels(W, H, 48, 27), ids)
        errors, moving = motion_errors(tracks, m)
        err = errors.get(reading_key(stated))
        per_object = {}
        for t in tracks:
            per_object.setdefault(t[2], []).append(track_error(t, m, stated))
        medians = {k: round(float(np.median(v)), 4) for k, v in sorted(per_object.items())}
        off = {k: v for k, v in medians.items() if v >= 0.5 and len(per_object[k]) >= 5}
        # Nothing moving at this frame leaves nothing to tell the readings apart: the calibrated reading stands, and
        # the pass must then say "no motion" (err is its size where the surface stayed).
        still = moving < 8 and conv.get("source") == "calibration"
        check(f"motion_{direction}_vs_surface_f{f}", err is not None and err < 0.5 and (moving >= 8 or still) and not off,
              median_px=err, samples=len(tracks), moving_samples=moving, still=still, reading=reading_key(stated),
              objects_off=off, per_object_median_px=medians)


def rest_check(root, scene, dg, graph, hits, f, check, notes):
    """The rest channel against the scene: each ray hit is taken from the triangle it lies on (as evaluated: posed,
    deformed) to the same place on that triangle of the mesh as modelled, in the object's own coordinates."""
    import numpy as np
    from mathutils.bvhtree import BVHTree
    from mathutils.geometry import barycentric_transform
    read = try_read(os.path.join(root, "frames", "rest", frame_name(f) + ".exr"))
    if read is None:
        check(f"rest_readable_f{f}", False)
        return
    rest = read[1]
    has = {o["name"] for o in graph["objects"] if o.get("rest_coordinates")}
    cache, errors, skipped = {}, {}, set()
    for h in hits:
        n = h.get("object")
        if not h["hit"] or n not in has:
            continue
        o = scene.objects[n]
        if n not in cache:
            tri = world_triangles(o.evaluated_get(dg)) if o.type == "MESH" else None
            same = tri and len(tri[0]) == len(o.data.vertices)        # a deform-only stack keeps the vertices
            cache[n] = (tri, BVHTree.FromPolygons(tri[0], tri[1], all_triangles=True)) if same else None
        if cache[n] is None:
            skipped.add(n)
            continue
        (verts, tris), tree = cache[n]
        _loc, _normal, index, dist = tree.find_nearest(h["point"])
        if index is None or dist > 1e-3:
            continue
        a, b, c = (verts[i] for i in tris[index])
        a0, b0, c0 = (o.data.vertices[i].co for i in tris[index])
        want = barycentric_transform(h["point"], a, b, c, a0, b0, c0)
        u, v = h["px"]
        span = max(1e-6, max((Vector(p) - Vector(q)).length for p in o.bound_box for q in o.bound_box))
        errors.setdefault(n, []).append((Vector([float(x) for x in rest[v, u, :3]]) - want).length / span)
    if skipped:
        notes.append(f"rest not checked at frame {f} for {sorted(skipped)[:5]}: their modifiers change the mesh's vertices")
    every = [e for v in errors.values() for e in v]
    medians = {k: round(float(np.median(v)), 6) for k, v in sorted(errors.items())}
    off = {k: m for k, m in medians.items() if m >= 2e-3 and len(errors[k]) >= 5}
    check(f"rest_vs_scene_f{f}", bool(every) and float(np.median(every)) < 1e-3 and
          float(np.percentile(every, 95)) < 1e-2 and not off,
          median_of_object_span=float(np.median(every)) if every else None,
          p95_of_object_span=float(np.percentile(every, 95)) if every else None, samples=len(every),
          objects_off=off, per_object_median=medians)


# ---- entry for a headless job ------------------------------------------------------------------------------------------
def run(spec):
    """{"op": "export", ...}, {"op": "validate", "root": ...}, {"op": "snapshot", "out": ...} or {"op": "identify"}:
    what a job calls."""
    if spec.get("op") == "validate":
        return validate(spec["root"], scene_checks=spec.get("scene_checks", True), sample_frames=spec.get("frames"))
    if spec.get("op") == "snapshot":
        return snapshot(spec)
    if spec.get("op") == "identify":
        return identify(spec)
    receipt = export(spec)
    if spec.get("validate", True):
        report = validate(spec["out"])
        receipt["validation"] = {"pass": report["pass"], "failed": report["failed"],
                                 "report": "validation/report.json"}
    return receipt
