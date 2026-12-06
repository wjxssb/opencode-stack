"""The acceptance shot's scene (2026-11-09, the user: "一个白模角色在房间内走向门口，摄影机缓慢侧移"): a rigged white-model
character walks across a room to its open door while the camera trucks slowly sideways, and a pillar passes between
them (occlusion). 3 s at 24 fps by default: frames 1-72.

  blender -b --factory-startup --python ops/geopack_scene.py -- --out scene.blend [--frames 72] [--size 1280 720] [--shot walk|turn]

--shot turn is the second test shot (2026-11-09, the user: "人物转身，手臂经过身体前方，背景出现新的可见区域"): in the same room
the character turns on the spot from facing the left wall to facing the back right while taking a step aside, the right
arm rises across the chest and falls again, and the camera trucks a little the other way, so wall and floor that the
body covered come into view.

Everything is built from data (bmesh, edit bones, keyframes), no operators that need a window. The character is one
mesh skinned to an armature (each body part weighted fully to its bone), so its surface deforms with the pose.
"""
import argparse
import math
import sys

import bmesh
import bpy
from mathutils import Matrix, Vector

WALK_FROM, WALK_TO = Vector((-1.4, 0.0, 0.0)), Vector((1.3, 2.35, 0.0))
CAMERA_FROM, CAMERA_TO = Vector((-1.1, -5.2, 1.55)), Vector((0.9, -5.2, 1.55))
STRIDE_FRAMES = 25          # one full gait cycle (two steps) at 24 fps, about 1.2 m/s
TURN_FROM, TURN_TO = Vector((-0.9, 0.4, 0.0)), Vector((-0.35, 0.65, 0.0))
TURN_YAW = (math.radians(-80), math.radians(100))      # rest pose faces -Y (the camera): from the left wall round to the back right
TURN_CAMERA_FROM, TURN_CAMERA_TO = Vector((-0.3, -3.7, 1.55)), Vector((-0.9, -3.7, 1.55))


def parse():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    p.add_argument("--frames", type=int, default=72)
    p.add_argument("--size", type=int, nargs=2, default=[1280, 720])
    p.add_argument("--shot", default="walk", choices=["walk", "turn"])
    return p.parse_args(argv)


def link(ob):
    bpy.context.scene.collection.objects.link(ob)
    return ob


def box(name, center, size, material, origin=None):
    """A box of `size` centred at `center`; with `origin`, the object's origin sits there (a door's hinge)."""
    me = bpy.data.meshes.new(name)
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=1.0)
    offset = Vector(center) - Vector(origin) if origin else Vector((0, 0, 0))
    for v in bm.verts:
        v.co = Vector((v.co.x * size[0], v.co.y * size[1], v.co.z * size[2])) + offset
    bm.to_mesh(me)
    bm.free()
    me.materials.append(material)
    ob = link(bpy.data.objects.new(name, me))
    ob.location = Vector(origin) if origin else Vector(center)
    return ob


def room(white):
    box("Floor", (0, -1.5, -0.05), (8.4, 9.0, 0.1), white)
    box("Wall_Back_Left", (-1.7, 3.0, 1.5), (5.0, 0.2, 3.0), white)
    box("Wall_Back_Right", (3.0, 3.0, 1.5), (2.4, 0.2, 3.0), white)
    box("Wall_Back_Lintel", (1.3, 3.0, 2.55), (1.0, 0.2, 0.9), white)
    box("Wall_Left", (-4.1, 0.0, 1.5), (0.2, 6.2, 3.0), white)
    box("Wall_Right", (4.1, 0.0, 1.5), (0.2, 6.2, 3.0), white)
    box("Hall_Floor", (1.3, 4.6, -0.05), (3.0, 3.0, 0.1), white)
    box("Hall_Wall", (1.3, 6.1, 1.5), (3.0, 0.2, 3.0), white)
    door = box("Door", (1.3, 3.0, 1.025), (1.0, 0.05, 2.05), white, origin=(0.8, 3.0, 0.0))
    door.rotation_euler = (0.0, 0.0, math.radians(75))              # open outward, into the hall
    box("Pillar", (0.0, -1.2, 1.5), (0.45, 0.45, 3.0), white)
    box("Table", (-2.6, 0.9, 0.375), (1.4, 0.8, 0.75), white)
    box("Cabinet", (3.2, 1.2, 0.6), (0.9, 0.5, 1.2), white)


# ---- the character -----------------------------------------------------------------------------------------------------
BONES = [  # name, head, tail, parent, connected
    ("hips", (0, 0, 0.95), (0, 0, 1.10), None, False),
    ("spine", (0, 0, 1.10), (0, 0, 1.40), "hips", True),
    ("neck", (0, 0, 1.40), (0, 0, 1.52), "spine", True),
    ("head", (0, 0, 1.52), (0, 0, 1.76), "neck", True),
    ("thigh.L", (0.10, 0, 0.95), (0.10, 0, 0.52), "hips", False),
    ("shin.L", (0.10, 0, 0.52), (0.10, 0, 0.08), "thigh.L", True),
    ("foot.L", (0.10, 0, 0.08), (0.10, -0.16, 0.03), "shin.L", True),
    ("thigh.R", (-0.10, 0, 0.95), (-0.10, 0, 0.52), "hips", False),
    ("shin.R", (-0.10, 0, 0.52), (-0.10, 0, 0.08), "thigh.R", True),
    ("foot.R", (-0.10, 0, 0.08), (-0.10, -0.16, 0.03), "shin.R", True),
    ("upper_arm.L", (0.21, 0, 1.40), (0.24, 0, 1.12), "spine", False),
    ("forearm.L", (0.24, 0, 1.12), (0.25, 0, 0.86), "upper_arm.L", True),
    ("upper_arm.R", (-0.21, 0, 1.40), (-0.24, 0, 1.12), "spine", False),
    ("forearm.R", (-0.24, 0, 1.12), (-0.25, 0, 0.86), "upper_arm.R", True),
]


def limb_matrix(a, b):
    """Place a Z-aligned primitive of unit length between points a and b."""
    a, b = Vector(a), Vector(b)
    d = b - a
    rot = Vector((0, 0, 1)).rotation_difference(d.normalized()).to_matrix().to_4x4()
    return Matrix.Translation((a + b) / 2) @ rot, d.length


def character(white):
    arm = bpy.data.armatures.new("Character_Rig")
    rig = link(bpy.data.objects.new("Character_Rig", arm))
    bpy.context.view_layer.objects.active = rig
    bpy.ops.object.mode_set(mode="EDIT")
    for name, head, tail, parent, connected in BONES:
        b = arm.edit_bones.new(name)
        b.head, b.tail, b.roll = head, tail, 0.0
        if parent:
            b.parent = arm.edit_bones[parent]
            b.use_connect = connected
    bpy.ops.object.mode_set(mode="OBJECT")

    me = bpy.data.meshes.new("Character_Body")
    body = link(bpy.data.objects.new("Character_Body", me))
    groups = {name: body.vertex_groups.new(name=name).index for name, *_ in BONES}
    bm = bmesh.new()
    deform = bm.verts.layers.deform.verify()

    def part(result, bone):
        for v in result["verts"]:
            v[deform][groups[bone]] = 1.0

    def cylinder(a, b, r, bone, segments=14):
        m, length = limb_matrix(a, b)
        part(bmesh.ops.create_cone(bm, cap_ends=True, segments=segments, radius1=r, radius2=r * 0.92, depth=length,
                                   matrix=m), bone)

    def ball(center, r, bone, scale=(1, 1, 1)):
        m = Matrix.Translation(center) @ Matrix.Diagonal((*scale, 1))
        part(bmesh.ops.create_uvsphere(bm, u_segments=18, v_segments=12, radius=r, matrix=m), bone)

    def block(center, size, bone):
        m = Matrix.Translation(center) @ Matrix.Diagonal((*size, 1))
        part(bmesh.ops.create_cube(bm, size=1.0, matrix=m), bone)

    block((0, 0, 1.0), (0.32, 0.20, 0.20), "hips")
    block((0, 0, 1.27), (0.36, 0.22, 0.30), "spine")
    cylinder((0, 0, 1.40), (0, 0, 1.53), 0.055, "neck")
    ball((0, 0, 1.64), 0.11, "head", (0.92, 1.0, 1.12))
    for side, x in (("L", 1), ("R", -1)):
        cylinder((0.10 * x, 0, 0.93), (0.10 * x, 0, 0.53), 0.075, f"thigh.{side}")
        cylinder((0.10 * x, 0, 0.52), (0.10 * x, 0, 0.10), 0.06, f"shin.{side}")
        block((0.10 * x, -0.05, 0.035), (0.09, 0.24, 0.07), f"foot.{side}")
        cylinder((0.21 * x, 0, 1.38), (0.24 * x, 0, 1.13), 0.05, f"upper_arm.{side}")
        cylinder((0.24 * x, 0, 1.12), (0.25 * x, 0, 0.89), 0.045, f"forearm.{side}")
        ball((0.25 * x, 0, 0.84), 0.05, f"forearm.{side}")
    bm.to_mesh(me)
    bm.free()
    for poly in me.polygons:
        poly.use_smooth = True
    me.materials.append(white)
    body.parent = rig
    mod = body.modifiers.new("Armature", "ARMATURE")
    mod.object = rig
    return rig


def walk(rig, frames):
    """Root motion along a straight line to the door, a gait cycle in the legs and arms, a small bob."""
    d = WALK_TO - WALK_FROM
    yaw = math.atan2(d.x, -d.y)                  # rest pose faces -Y
    for b in rig.pose.bones:
        b.rotation_mode = "XYZ"
    for f in range(1, frames + 1):
        t = (f - 1) / max(1, frames - 1)
        phase = 2 * math.pi * (f - 1) / STRIDE_FRAMES
        rig.location = WALK_FROM + d * t + Vector((0, 0, 0.015 * math.cos(2 * phase)))
        rig.rotation_euler = (0.0, 0.0, yaw)
        rig.keyframe_insert("location", frame=f)
        rig.keyframe_insert("rotation_euler", frame=f)
        for side, s in (("L", 1), ("R", -1)):
            swing = s * math.sin(phase)
            pose = {f"thigh.{side}": -math.radians(26) * swing,                     # + swings the leg back
                    f"shin.{side}": math.radians(8 + 30 * max(0.0, swing)),        # knee bends on the forward swing
                    f"upper_arm.{side}": math.radians(20) * swing,                  # arms against the legs
                    f"forearm.{side}": -math.radians(12 + 8 * max(0.0, -swing))}
            for name, angle in pose.items():
                pb = rig.pose.bones[name]
                pb.rotation_euler = (angle, 0.0, 0.0)
                pb.keyframe_insert("rotation_euler", frame=f)
    for fc in rig.animation_data.action.fcurves:
        for k in fc.keyframe_points:
            k.interpolation = "LINEAR"


def turn(rig, frames):
    """A turn on the spot with a step aside; the right arm crosses the chest in the middle of it and comes down again."""
    for b in rig.pose.bones:
        b.rotation_mode = "XYZ"
    for f in range(1, frames + 1):
        t = (f - 1) / max(1, frames - 1)
        ease = 0.5 - 0.5 * math.cos(math.pi * t)                    # slow in, slow out
        lift = math.sin(math.pi * t) ** 2                           # the arm: down, across, down
        rig.location = TURN_FROM + (TURN_TO - TURN_FROM) * ease + Vector((0, 0, 0.01 * math.sin(2 * math.pi * t)))
        rig.rotation_euler = (0.0, 0.0, TURN_YAW[0] + (TURN_YAW[1] - TURN_YAW[0]) * ease)
        rig.keyframe_insert("location", frame=f)
        rig.keyframe_insert("rotation_euler", frame=f)
        step = math.sin(2 * math.pi * t)                            # one step: a leg out, then the other follows
        pose = {"upper_arm.R": (-math.radians(38) * lift, 0.0, -math.radians(22) * lift),     # forward and in
                "forearm.R": (-math.radians(12 + 96 * lift), 0.0, 0.0),                       # the elbow folds: the hand to the chest
                "upper_arm.L": (math.radians(10) * lift, 0.0, 0.0),
                "forearm.L": (-math.radians(12), 0.0, 0.0),
                "thigh.L": (-math.radians(14) * max(0.0, step), 0.0, 0.0),
                "shin.L": (math.radians(8 + 18 * max(0.0, step)), 0.0, 0.0),
                "thigh.R": (-math.radians(14) * max(0.0, -step), 0.0, 0.0),
                "shin.R": (math.radians(8 + 18 * max(0.0, -step)), 0.0, 0.0),
                "spine": (0.0, math.radians(8) * lift, 0.0),                                  # the shoulders lead the turn a little
                "head": (0.0, math.radians(14) * math.sin(math.pi * t), 0.0)}
        for name, angles in pose.items():
            pb = rig.pose.bones[name]
            pb.rotation_euler = angles
            pb.keyframe_insert("rotation_euler", frame=f)
    for fc in rig.animation_data.action.fcurves:
        for k in fc.keyframe_points:
            k.interpolation = "LINEAR"


def camera(frames, start=CAMERA_FROM, end=CAMERA_TO):
    cam = link(bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera")))
    cam.data.lens, cam.data.sensor_width, cam.data.sensor_fit = 32.0, 36.0, "HORIZONTAL"
    cam.data.clip_start, cam.data.clip_end = 0.1, 100.0
    cam.rotation_euler = (math.radians(85), 0.0, 0.0)              # looking along +Y, 5 degrees down
    for f, at in ((1, start), (frames, end)):                       # a slow truck sideways
        cam.location = at
        cam.keyframe_insert("location", frame=f)
    for fc in cam.animation_data.action.fcurves:
        for k in fc.keyframe_points:
            k.interpolation = "LINEAR"
    bpy.context.scene.camera = cam
    return cam


def main():
    a = parse()
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.unit_settings.system, scene.unit_settings.scale_length = "METRIC", 1.0
    scene.render.fps, scene.render.fps_base = 24, 1.0
    scene.frame_start, scene.frame_end = 1, a.frames
    scene.render.resolution_x, scene.render.resolution_y = a.size
    scene.render.resolution_percentage = 100
    if scene.world is None:
        scene.world = bpy.data.worlds.new("World")
    white = bpy.data.materials.new("White_Model")
    white.diffuse_color = (0.8, 0.8, 0.8, 1.0)
    room(white)
    if a.shot == "turn":
        turn(character(white), a.frames)
        camera(a.frames, TURN_CAMERA_FROM, TURN_CAMERA_TO)
    else:
        walk(character(white), a.frames)
        camera(a.frames)
    scene.frame_set(1)
    bpy.ops.wm.save_as_mainfile(filepath=a.out, compress=False)
    print("GEOPACK_SCENE " + a.out, flush=True)


main()
