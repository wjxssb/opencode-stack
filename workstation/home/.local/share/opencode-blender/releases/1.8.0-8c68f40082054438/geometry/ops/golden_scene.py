"""The golden scenes of the Blender engine's acceptance (2026-11-12, the user's Test B and C: "包含两个人物、指定动作与相机运动
的场景" and "设计一组故意包含错误的 Blender 场景"): two stand-in people, one walking towards the other who waves, a table
between and behind them, a camera on a path that looks at the middle of the stage, a texture file beside the scene, and
output settings for a geometry export. Built through the add-on's own edit path (typed ops, each with its checks; every
step recorded with its checkpoint, state and scene diff), so building it is itself a run of the engine.

  blender -b --factory-startup --python ops/golden_scene.py -- --out DIR [--scene stage|workshop|crossing]
                                                               [--addon-parent .../source/blender/addon]

Three scenes of different shape, so that what holds on one is not a property of that one:
  stage     (the first, unchanged) two stand-in people, a walk and a wave, a table, a camera on a path that tracks a
            focus point; EXR float output
  workshop  a bench with parts parented to it, a turntable that spins a part, a cart that rolls past, shelves with boxes,
            one person, a fixed camera that tracks a marker, a clamp that copies the turntable's rotation; PNG output
  crossing  a street: a car (joined from parts) that follows a curve, a person crossing, buildings, a pole with a lamp,
            a camera on keyframes that tracks the car; 16-bit TIFF at half resolution

Writes DIR/golden.blend, DIR/golden_spec.json (opencode.gate-spec/1: what the scene should be, by uid),
DIR/golden_scene_spec.json (opencode.scene-spec/1: the same said as a Scene Specification; its translation is checked
against the gate spec by the mission repository's tests), DIR/textures/*.png and DIR/state (the step history). The
scene must pass every quality gate against its own spec, or the build fails.
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--scene", default="stage", choices=["stage", "workshop", "crossing"])
ap.add_argument("--addon-parent", default=os.path.join(HERE, "..", "source", "blender", "addon"))
A = ap.parse_args(argv)
OUT = os.path.abspath(A.out)
os.makedirs(os.path.join(OUT, "textures"), exist_ok=True)
os.environ["OBB_STATE_DIR"] = os.path.join(OUT, "state")     # never the user's state directory
os.makedirs(os.environ["OBB_STATE_DIR"], exist_ok=True)
sys.path.insert(0, os.path.abspath(A.addon_parent))

import bpy  # noqa: E402
import opencode_blender_bridge.edit as ed  # noqa: E402
import opencode_blender_bridge.gates as gates  # noqa: E402
import opencode_blender_bridge.runtime as rt  # noqa: E402
import opencode_blender_bridge.scene_state as ss  # noqa: E402

n = [0]


def edit(intent, **kw):
    n[0] += 1
    r = ed.edit({"operation_id": f"op-golden-{n[0]:03d}", "session": "golden", "client": "golden_scene.py", "subgoal": "golden scene",
                 "intent": intent, "expected_scene_revision": rt.REV.scene, "observe": False, "allow_while_human": True,
                 "trace": {"call_id": f"golden-{n[0]}", "source": "call"}, **kw})
    if r.get("state") != "ACCEPTED":
        raise SystemExit(f"golden scene: '{intent}' was {r.get('state')}: {json.dumps(r.get('error') or r.get('kept') or (r.get('verification') or {}).get('results'), default=str)[:1500]}")
    return r


def texture(name, a, b):
    """A small image file beside the scene, named relative to it."""
    img = bpy.data.images.new(name, 16, 16)
    img.pixels = [c for i in range(256) for c in ((*a, 1.0) if (i // 4) % 2 else (*b, 1.0))]
    img.filepath_raw = os.path.join(OUT, "textures", f"{name}.png")
    img.file_format = "PNG"
    img.save()
    img.filepath = f"//textures/{name}.png"
    return img


def textured(obj, material, image):
    edit(f"{obj}'s {material} is a texture file beside the scene", targets=[obj], code=f"""
m = bpy.data.materials[{material!r}]
tex = m.node_tree.nodes.new('ShaderNodeTexImage')
tex.image = bpy.data.images[{image!r}]
m.node_tree.links.new(tex.outputs['Color'], m.node_tree.nodes['Principled BSDF'].inputs['Base Color'])
""", verify=[{"kind": "material", "object": obj, "name": material}])


def output(settings, passes=("use_pass_z", "use_pass_normal")):
    edit("output settings", ops=[*({"op": "set", "target": "render", "path": k, "value": v} for k, v in settings.items()),
                                 *({"op": "set", "datablock": "bpy.context.view_layer", "path": k, "value": True} for k in passes)])


bpy.ops.wm.read_factory_settings(use_empty=True)
rt.register_handlers()
scene = bpy.context.scene
blend = os.path.join(OUT, "golden.blend")
bpy.ops.wm.save_as_mainfile(filepath=blend)


def sem(name):
    return ss.semantic_type(scene.objects[name])


def U(name):
    return scene.objects[name]["opencode_uid"]


def entry(name, **more):
    """An object of a Scene Specification: bound to its uid, typed as the scene has it, the user's own word."""
    o = scene.objects[name]
    return {"id": name, "uid": U(name), "semantic_type": sem(name), "type": o.type, "source": "user", **more}


def build_stage():
    FRAMES = (1, 49)
    WALK = [(f, -2.0 + 1.2 * (f - 1) / 48.0) for f in range(1, 50, 6)]       # Ann's x at a key every 6 frames: 1.2 m in two seconds
    texture("wood", (0.55, 0.36, 0.2), (0.47, 0.3, 0.16))
    edit("the stage: ground, a table, a focus point", ops=[
        {"op": "create", "kind": "plane", "name": "Ground", "size": 14, "semantic": "ground"},
        {"op": "create", "kind": "cube", "name": "Table", "size": 1, "scale": [1.2, 0.7, 0.75], "location": [0, 1.6, 0.375], "semantic": "prop"},
        {"op": "create", "kind": "empty", "name": "Focus", "location": [0, 0.3, 1.0], "semantic": "aim"},
        {"op": "material", "target": "Ground", "name": "Floor", "base_color": [0.5, 0.5, 0.5]},
        {"op": "material", "target": "Table", "name": "Wood", "base_color": [0.5, 0.33, 0.18]},
    ])
    textured("Table", "Wood", "wood")
    edit("two people facing each other", ops=[
        {"op": "proxy_character", "name": "Ann", "height": 1.68, "location": [-2.0, 0, 0], "toward": [2.0, 0, 0], "color": [0.75, 0.45, 0.4]},
        {"op": "proxy_character", "name": "Ben", "height": 1.82, "location": [2.0, 0, 0], "toward": "Ann", "color": [0.4, 0.5, 0.75]},
    ])
    edit("Ann walks towards Ben; Ben waves", ops=[
        {"op": "keyframe", "target": "Ann", "path": "location", "interpolation": "LINEAR", "keys": [{"frame": f, "value": [round(x, 6), 0, 0]} for f, x in WALK]},
        {"op": "keyframe", "target": "Ben", "path": 'pose.bones["upper_arm.R"].rotation_quaternion', "interpolation": "BEZIER",
         "keys": [{"frame": 1, "value": [1, 0, 0, 0]}, {"frame": 25, "value": [0.9239, 0, 0.3827, 0]}, {"frame": 49, "value": [1, 0, 0, 0]}]},
        {"op": "set", "target": "scene", "path": "frame_start", "value": FRAMES[0]},
        {"op": "set", "target": "scene", "path": "frame_end", "value": FRAMES[1]},
    ])
    edit("a camera that frames the stage", ops=[
        {"op": "camera", "name": "Cam", "frame_objects": ["Ann", "Ben", "Table"], "view": "front", "lens": 35, "margin": 0.2},
    ])
    cam = bpy.data.objects["Cam"]
    x, y, z = cam.matrix_world.translation
    edit("the camera moves along a shallow arc and keeps looking at the focus point", ops=[
        {"op": "path_follow", "target": "Cam", "points": [[x - 1.2, y, z + 0.5], [x, y - 0.4, z + 0.6], [x + 1.2, y, z + 0.5]], "frames": list(FRAMES),
         "look_at": "Focus", "path_name": "CamPath"},
    ])
    edit("output: a geometry export at 640x360, 24 fps, EXR float", ops=[
        {"op": "set", "target": "render", "path": "resolution_x", "value": 640},
        {"op": "set", "target": "render", "path": "resolution_y", "value": 360},
        {"op": "set", "target": "render", "path": "resolution_percentage", "value": 100},
        {"op": "set", "target": "render", "path": "fps", "value": 24},
        {"op": "set", "target": "render", "path": "engine", "value": "CYCLES"},
        {"op": "set", "target": "render", "path": "image_settings.file_format", "value": "OPEN_EXR"},
        {"op": "set", "target": "render", "path": "image_settings.color_depth", "value": "32"},
        {"op": "set", "target": "render", "path": "image_settings.color_mode", "value": "RGB"},
        {"op": "set", "datablock": "bpy.context.view_layer", "path": "use_pass_z", "value": True},
        {"op": "set", "datablock": "bpy.context.view_layer", "path": "use_pass_normal", "value": True},
    ])

    uid = {o.name: o["opencode_uid"] for o in scene.objects}
    spec = {
        "schema": gates.SPEC_SCHEMA, "scene": "golden", "stage": "final",
        "objects": [
            {"uid": uid["Ann"], "name": "Ann", "type": "ARMATURE", "semantic_type": "character", "parent": None, "position": [-2.0, 0, 0],
             "size_m": [None, None, 1.68], "on_ground": 0.0, "facing": {"toward": uid["Ben"]}},
            {"uid": uid["Ben"], "name": "Ben", "type": "ARMATURE", "semantic_type": "character", "parent": None, "position": [2.0, 0, 0],
             "size_m": [None, None, 1.82], "on_ground": 0.0, "facing": {"toward": uid["Ann"]}, "static": True},
            {"uid": uid["Table"], "name": "Table", "type": "MESH", "semantic_type": "prop", "position": [0, 1.6, 0.375], "size_m": [1.2, 0.7, 0.75],
             "on_ground": 0.0, "static": True},
            {"uid": uid["Ground"], "name": "Ground", "type": "MESH", "static": True},
            {"uid": uid["Focus"], "name": "Focus", "type": "EMPTY", "position": [0, 0.3, 1.0], "static": True},
            {"uid": uid["Cam"], "name": "Cam", "type": "CAMERA"},
            {"uid": uid["Ann.head"], "name": "Ann.head", "type": "MESH", "parent": uid["Ann"]},
        ],
        "count": {"by_type": {"ARMATURE": 2, "CAMERA": 1}, "by_semantic": {"character": 2, "character_part": 34}},
        "geometry": {"closed": [uid["Table"]]},
        "constraints": [{"object": uid["Cam"], "type": "FOLLOW_PATH", "target": uid["CamPath"]},
                        {"object": uid["Cam"], "type": "TRACK_TO", "target": uid["Focus"]}],
        "camera": {"object": uid["Cam"], "subjects": [uid["Ann"], uid["Ben"], uid["Table"]], "min_in_frame": 1.0, "min_visible": 0.5,
                   "lens_mm": [24, 50], "aims_at": uid["Focus"], "occlusion": [{"front": uid["Ann"], "behind": uid["Table"]}]},
        "animation": {"frames": list(FRAMES), "moving": [{"object": uid["Ann"], "min_travel_m": 1.0}],
                      "no_penetration": [[uid["Ann"], uid["Ben"]], [uid["Ann"], uid["Table"]]],
                      "keyframes": [{"object": uid["Ann"], "path": "location", "frame": 1, "value": [-2.0, 0, 0]},
                                    {"object": uid["Ann"], "path": "location", "frame": 49, "value": [-0.8, 0, 0]}]},
        "output": {"resolution": [640, 360], "resolution_percentage": 100, "fps": 24, "frames": list(FRAMES), "engine": "CYCLES",
                   "file_format": "OPEN_EXR", "color_depth": "32", "color_mode": "RGB", "passes": {"z": True, "normal": True},
                   "assets": ["//textures/wood.png"]},
    }
    scene_spec = {
        "schema": "opencode.scene-spec/1", "scene": "golden", "units": "m",
        "goal": "two people on a stage: Ann walks towards Ben, who waves; a table behind them; a camera on a shallow arc that keeps looking at the middle",
        "objects": [
            entry("Ann", recipe="proxy_character", parent=None, position=[-2.0, 0, 0], size_m=[None, None, 1.68], on_ground=True, facing={"toward": "Ben"}),
            entry("Ben", recipe="proxy_character", parent=None, position=[2.0, 0, 0], size_m=[None, None, 1.82], on_ground=True, facing={"toward": "Ann"}, static=True),
            entry("Table", primitive="cube", position=[0, 1.6, 0.375], size_m=[1.2, 0.7, 0.75], on_ground=True, static=True, closed=True),
            entry("Ground", primitive="plane", static=True),
            entry("Focus", position=[0, 0.3, 1.0], static=True),
            entry("Cam"),
            entry("Ann.head", parent="Ann"),
            entry("CamPath"),
        ],
        "counts": {"by_type": {"ARMATURE": 2, "CAMERA": 1}, "by_semantic": {"character": 2, "character_part": 34}},
        "camera": {"id": "Cam", "lens_mm": [24, 50], "framing": {"subjects": ["Ann", "Ben", "Table"], "min_in_frame": 1.0, "min_visible": 0.5}, "aims_at": "Focus"},
        "timeline": {"fps": 24, "frames": list(FRAMES), "actions": [
            {"actor": "Ann", "verb": "move", "from": 1, "to": 49, "from_value": [-2.0, 0, 0], "to_value": [-0.8, 0, 0], "min_travel_m": 1.0},
            {"actor": "Ben", "verb": "wave", "from": 1, "to": 49}]},
        "occlusion": [{"front": "Ann", "behind": "Table"}],
        "constraints": [{"kind": "constraint", "object": "Cam", "type": "FOLLOW_PATH", "target": "CamPath"},
                        {"kind": "constraint", "object": "Cam", "type": "TRACK_TO", "target": "Focus"},
                        {"kind": "no_penetration", "a": "Ann", "b": "Ben"}, {"kind": "no_penetration", "a": "Ann", "b": "Table"}],
        "output": {"resolution": [640, 360], "resolution_percentage": 100, "engine": "CYCLES", "file_format": "OPEN_EXR", "color_depth": "32",
                   "color_mode": "RGB", "passes": {"z": True, "normal": True}, "assets": ["//textures/wood.png"]},
        "assumptions": [{"text": "Ben's wave is his right upper arm turning about its own Y axis and back", "to_verify_by": "person", "about": ["Ben"]}],
    }
    return spec, scene_spec, ("Ann", "Ben", "Table", "Ground", "Focus", "Cam", "CamPath")


def build_workshop():
    FRAMES = (1, 61)
    ROLL = [(f, -2.6 + 1.5 * (f - 1) / 60.0) for f in range(1, 62, 6)]        # the cart's x at a key every 6 frames
    texture("oak", (0.6, 0.42, 0.24), (0.5, 0.34, 0.18))
    texture("steel", (0.55, 0.57, 0.6), (0.45, 0.47, 0.5))
    edit("the room: floor, a bench, shelves, a stool, a marker to look at", ops=[
        {"op": "create", "kind": "plane", "name": "Floor", "size": 12, "semantic": "ground"},
        {"op": "create", "kind": "cube", "name": "Bench", "size": 1, "scale": [2.0, 0.8, 0.9], "location": [0, 0, 0.45], "semantic": "furniture"},
        {"op": "create", "kind": "cube", "name": "Shelf", "size": 1, "scale": [1.6, 0.3, 1.8], "location": [0, 1.5, 0.9], "semantic": "furniture"},
        {"op": "create", "kind": "cylinder", "name": "Stool", "radius": 0.2, "depth": 0.5, "location": [-1.7, -0.5, 0.25], "semantic": "furniture"},
        {"op": "create", "kind": "empty", "name": "Aim", "location": [0, 0.2, 1.0], "semantic": "aim"},
        {"op": "material", "target": "Floor", "name": "Concrete", "base_color": [0.45, 0.45, 0.45]},
        {"op": "material", "target": "Bench", "name": "Oak", "base_color": [0.55, 0.38, 0.2]},
        {"op": "material", "target": "Shelf", "name": "Steel", "base_color": [0.5, 0.52, 0.55]},
        {"op": "material", "target": "Stool", "name": "Oak"},
    ])
    textured("Bench", "Oak", "oak")
    textured("Shelf", "Steel", "steel")
    edit("what stands on the bench, as its children: a vise, a turntable with a part on it, a clamp", ops=[
        {"op": "create", "kind": "cube", "name": "Vise", "size": 1, "scale": [0.3, 0.3, 0.25], "location": [-0.65, 0.0, 1.025], "semantic": "tool"},
        {"op": "create", "kind": "cylinder", "name": "Turntable", "radius": 0.3, "depth": 0.06, "location": [0.35, -0.05, 0.93], "semantic": "tool"},
        {"op": "create", "kind": "cone", "name": "Part", "radius": 0.08, "depth": 0.24, "location": [0.5, -0.05, 1.08], "semantic": "workpiece"},
        {"op": "create", "kind": "cube", "name": "Clamp", "size": 1, "scale": [0.12, 0.12, 0.3], "location": [0.85, 0.25, 1.05], "semantic": "tool"},
        {"op": "parent", "child": "Vise", "parent": "Bench"},
        {"op": "parent", "child": "Turntable", "parent": "Bench"},
        {"op": "parent", "child": "Part", "parent": "Turntable"},
        {"op": "parent", "child": "Clamp", "parent": "Bench"},
        {"op": "material", "target": "Vise", "name": "Steel"},
        {"op": "material", "target": "Turntable", "name": "Steel"},
        {"op": "material", "target": "Part", "name": "Brass", "base_color": [0.8, 0.6, 0.2]},
        {"op": "material", "target": "Clamp", "name": "Steel"},
    ])
    edit("boxes on the shelves, as the shelf's children; a cart on the floor", ops=[
        {"op": "create", "kind": "cube", "name": "Box.A", "size": 1, "scale": [0.3, 0.2, 0.2], "location": [-0.5, 1.2, 0.5], "semantic": "box"},
        {"op": "create", "kind": "cube", "name": "Box.B", "size": 1, "scale": [0.3, 0.2, 0.2], "location": [0.0, 1.2, 1.1], "semantic": "box"},
        {"op": "create", "kind": "cube", "name": "Box.C", "size": 1, "scale": [0.3, 0.2, 0.2], "location": [0.5, 1.2, 1.7], "semantic": "box"},
        {"op": "create", "kind": "cube", "name": "Cart", "size": 1, "scale": [0.5, 0.35, 0.3], "location": [-2.6, -1.5, 0.15], "semantic": "vehicle"},
        {"op": "parent", "child": "Box.A", "parent": "Shelf"},
        {"op": "parent", "child": "Box.B", "parent": "Shelf"},
        {"op": "parent", "child": "Box.C", "parent": "Shelf"},
        {"op": "material", "target": "Box.A", "name": "Card", "base_color": [0.7, 0.55, 0.35]},
        {"op": "material", "target": "Box.B", "name": "Card"},
        {"op": "material", "target": "Box.C", "name": "Card"},
        {"op": "material", "target": "Cart", "name": "Paint", "base_color": [0.2, 0.4, 0.7]},
    ])
    edit("a person at the bench", ops=[
        {"op": "proxy_character", "name": "Kim", "height": 1.75, "location": [1.9, -0.9, 0], "toward": "Bench", "color": [0.5, 0.65, 0.5]},
    ])
    edit("the turntable spins once, the clamp turns with it, the cart rolls past", ops=[
        {"op": "keyframe", "target": "Turntable", "path": "rotation_deg", "interpolation": "LINEAR",
         "keys": [{"frame": 1, "value": [0, 0, 0]}, {"frame": 21, "value": [0, 0, 120]}, {"frame": 41, "value": [0, 0, 240]}, {"frame": 61, "value": [0, 0, 360]}]},
        {"op": "constraint", "action": "add", "target": "Clamp", "type": "COPY_ROTATION", "to": "Turntable", "name": "Follow"},
        {"op": "keyframe", "target": "Cart", "path": "location", "interpolation": "LINEAR", "keys": [{"frame": f, "value": [round(x, 6), -1.5, 0.15]} for f, x in ROLL]},
        {"op": "set", "target": "scene", "path": "frame_start", "value": FRAMES[0]},
        {"op": "set", "target": "scene", "path": "frame_end", "value": FRAMES[1]},
    ])
    edit("a fixed camera that frames the room and keeps looking at the marker", ops=[
        {"op": "camera", "name": "Cam", "frame_objects": ["Bench", "Shelf", "Kim", "Cart", "Stool"], "view": "front", "lens": 30, "margin": 0.25},
    ])
    edit("the camera keeps looking at the marker", ops=[
        {"op": "constraint", "action": "add", "target": "Cam", "type": "TRACK_TO", "to": "Aim", "name": "LookAt"},
    ])
    output({"resolution_x": 1280, "resolution_y": 720, "resolution_percentage": 100, "fps": 30, "engine": "BLENDER_WORKBENCH",
            "image_settings.file_format": "PNG", "image_settings.color_depth": "8", "image_settings.color_mode": "RGBA"}, passes=("use_pass_z",))
    spec = {
        "schema": gates.SPEC_SCHEMA, "scene": "golden-workshop", "stage": "final",
        "objects": [
            {"uid": U("Bench"), "name": "Bench", "type": "MESH", "semantic_type": "furniture", "parent": None, "position": [0, 0, 0.45], "on_ground": 0.0, "static": True},
            {"uid": U("Shelf"), "name": "Shelf", "type": "MESH", "semantic_type": "furniture", "parent": None, "position": [0, 1.5, 0.9], "on_ground": 0.0, "static": True},
            {"uid": U("Stool"), "name": "Stool", "type": "MESH", "semantic_type": "furniture", "position": [-1.7, -0.5, 0.25], "on_ground": 0.0, "static": True},
            {"uid": U("Vise"), "name": "Vise", "type": "MESH", "parent": U("Bench"), "position": [-0.65, 0.0, 1.025], "static": True},
            {"uid": U("Turntable"), "name": "Turntable", "type": "MESH", "parent": U("Bench"), "position": [0.35, -0.05, 0.93]},
            {"uid": U("Part"), "name": "Part", "type": "MESH", "semantic_type": "workpiece", "parent": U("Turntable")},
            {"uid": U("Clamp"), "name": "Clamp", "type": "MESH", "parent": U("Bench"), "position": [0.85, 0.25, 1.05]},
            {"uid": U("Box.A"), "name": "Box.A", "type": "MESH", "parent": U("Shelf"), "position": [-0.5, 1.2, 0.5], "static": True},
            {"uid": U("Box.B"), "name": "Box.B", "type": "MESH", "parent": U("Shelf"), "position": [0.0, 1.2, 1.1], "static": True},
            {"uid": U("Box.C"), "name": "Box.C", "type": "MESH", "parent": U("Shelf"), "position": [0.5, 1.2, 1.7], "static": True},
            {"uid": U("Cart"), "name": "Cart", "type": "MESH", "semantic_type": "vehicle", "size_m": [0.5, 0.35, 0.3], "on_ground": 0.0},
            {"uid": U("Kim"), "name": "Kim", "type": "ARMATURE", "semantic_type": "character", "parent": None, "position": [1.9, -0.9, 0], "size_m": [None, None, 1.75],
             "on_ground": 0.0, "facing": {"toward": U("Bench")}, "static": True},
            {"uid": U("Floor"), "name": "Floor", "type": "MESH", "static": True},
            {"uid": U("Aim"), "name": "Aim", "type": "EMPTY", "position": [0, 0.2, 1.0], "static": True},
            {"uid": U("Cam"), "name": "Cam", "type": "CAMERA", "static": True},
        ],
        "count": {"by_type": {"ARMATURE": 1, "CAMERA": 1, "EMPTY": 1}, "by_semantic": {"character": 1, "box": 3, "furniture": 3}},
        "geometry": {"closed": [U("Bench"), U("Shelf"), U("Cart")]},
        "constraints": [{"object": U("Cam"), "type": "TRACK_TO", "target": U("Aim")}, {"object": U("Clamp"), "type": "COPY_ROTATION", "target": U("Turntable")}],
        "camera": {"object": U("Cam"), "subjects": [U("Bench"), U("Shelf"), U("Kim"), U("Cart")], "min_in_frame": 1.0, "min_visible": 0.3,
                   "lens_mm": [22, 40], "aims_at": U("Aim"), "occlusion": [{"front": U("Bench"), "behind": U("Shelf")}]},
        "animation": {"frames": list(FRAMES), "moving": [{"object": U("Cart"), "min_travel_m": 1.2}, {"object": U("Part"), "min_travel_m": 0.5}],
                      "no_penetration": [[U("Cart"), U("Stool")], [U("Kim"), U("Bench")], [U("Cart"), U("Bench")]],
                      "keyframes": [{"object": U("Cart"), "path": "location", "frame": 1, "value": [-2.6, -1.5, 0.15]},
                                    {"object": U("Cart"), "path": "location", "frame": 61, "value": [-1.1, -1.5, 0.15]}]},
        "output": {"resolution": [1280, 720], "resolution_percentage": 100, "fps": 30, "frames": list(FRAMES), "engine": "BLENDER_WORKBENCH",
                   "file_format": "PNG", "color_depth": "8", "color_mode": "RGBA", "passes": {"z": True},
                   "assets": ["//textures/oak.png", "//textures/steel.png"]},
    }
    scene_spec = {
        "schema": "opencode.scene-spec/1", "scene": "golden-workshop", "units": "m",
        "goal": "a workshop: a bench with a vise, a turntable that spins a part and a clamp that turns with it; shelves with boxes; a cart rolls past; one person at the bench",
        "objects": [
            entry("Bench", primitive="cube", parent=None, position=[0, 0, 0.45], on_ground=True, static=True, closed=True),
            entry("Shelf", primitive="cube", parent=None, position=[0, 1.5, 0.9], on_ground=True, static=True, closed=True),
            entry("Stool", primitive="cylinder", position=[-1.7, -0.5, 0.25], on_ground=True, static=True),
            entry("Vise", parent="Bench", position=[-0.65, 0.0, 1.025], static=True),
            entry("Turntable", parent="Bench", position=[0.35, -0.05, 0.93]),
            entry("Part", parent="Turntable"),
            entry("Clamp", parent="Bench", position=[0.85, 0.25, 1.05]),
            entry("Box.A", parent="Shelf", position=[-0.5, 1.2, 0.5], static=True),
            entry("Box.B", parent="Shelf", position=[0.0, 1.2, 1.1], static=True),
            entry("Box.C", parent="Shelf", position=[0.5, 1.2, 1.7], static=True),
            entry("Cart", primitive="cube", size_m=[0.5, 0.35, 0.3], on_ground=True, closed=True),
            entry("Kim", recipe="proxy_character", parent=None, position=[1.9, -0.9, 0], size_m=[None, None, 1.75], on_ground=True, facing={"toward": "Bench"}, static=True),
            entry("Floor", primitive="plane", static=True),
            entry("Aim", position=[0, 0.2, 1.0], static=True),
            entry("Cam", static=True),
        ],
        "counts": {"by_type": {"ARMATURE": 1, "CAMERA": 1, "EMPTY": 1}, "by_semantic": {"character": 1, "box": 3, "furniture": 3}},
        "camera": {"id": "Cam", "lens_mm": [22, 40], "framing": {"subjects": ["Bench", "Shelf", "Kim", "Cart"], "min_in_frame": 1.0, "min_visible": 0.3}, "aims_at": "Aim"},
        "timeline": {"fps": 30, "frames": list(FRAMES), "actions": [
            {"actor": "Cart", "verb": "move", "from": 1, "to": 61, "from_value": [-2.6, -1.5, 0.15], "to_value": [-1.1, -1.5, 0.15], "min_travel_m": 1.2},
            {"actor": "Part", "verb": "follow_path", "from": 1, "to": 61, "min_travel_m": 0.5},
            {"actor": "Turntable", "verb": "turn", "from": 1, "to": 61}]},
        "occlusion": [{"front": "Bench", "behind": "Shelf"}],
        "constraints": [{"kind": "constraint", "object": "Cam", "type": "TRACK_TO", "target": "Aim"},
                        {"kind": "constraint", "object": "Clamp", "type": "COPY_ROTATION", "target": "Turntable"},
                        {"kind": "no_penetration", "a": "Cart", "b": "Stool"}, {"kind": "no_penetration", "a": "Kim", "b": "Bench"},
                        {"kind": "no_penetration", "a": "Cart", "b": "Bench"}],
        "output": {"resolution": [1280, 720], "resolution_percentage": 100, "engine": "BLENDER_WORKBENCH", "file_format": "PNG", "color_depth": "8",
                   "color_mode": "RGBA", "passes": {"z": True}, "assets": ["//textures/oak.png", "//textures/steel.png"]},
        "assumptions": [{"text": "the turntable makes exactly one turn over the shot", "to_verify_by": "person", "about": ["Turntable"]}],
    }
    return spec, scene_spec, ("Bench", "Shelf", "Stool", "Turntable", "Part", "Clamp", "Cart", "Kim", "Aim", "Cam")


def build_crossing():
    FRAMES = (1, 73)
    WALK = [(f, -1.6 + 3.2 * (f - 1) / 72.0) for f in range(1, 74, 6)]        # Lee's y at a key every 6 frames: across the street
    texture("brick", (0.6, 0.3, 0.25), (0.5, 0.25, 0.2))
    edit("the street: ground, a road, two buildings, a pole with a lamp", ops=[
        {"op": "create", "kind": "plane", "name": "Ground", "size": 40, "semantic": "ground"},
        {"op": "create", "kind": "cube", "name": "Building.A", "size": 1, "scale": [5.0, 3.0, 6.0], "location": [-1.0, 7.0, 3.0], "semantic": "building"},
        {"op": "create", "kind": "cube", "name": "Building.B", "size": 1, "scale": [4.0, 3.0, 4.0], "location": [5.5, 7.0, 2.0], "semantic": "building"},
        {"op": "create", "kind": "cylinder", "name": "Pole", "radius": 0.08, "depth": 3.0, "location": [-4.0, 4.0, 1.5], "semantic": "street_furniture"},
        {"op": "create", "kind": "uv_sphere", "name": "Lamp", "radius": 0.18, "location": [-4.0, 4.0, 3.15], "semantic": "street_furniture"},
        {"op": "parent", "child": "Lamp", "parent": "Pole"},
        {"op": "material", "target": "Ground", "name": "Asphalt", "base_color": [0.2, 0.2, 0.22]},
        {"op": "material", "target": "Building.A", "name": "Brick", "base_color": [0.55, 0.28, 0.22]},
        {"op": "material", "target": "Building.B", "name": "Plaster", "base_color": [0.75, 0.72, 0.65]},
        {"op": "material", "target": "Pole", "name": "Metal", "base_color": [0.3, 0.3, 0.32]},
        {"op": "material", "target": "Lamp", "name": "Glass", "base_color": [0.9, 0.9, 0.7]},
    ])
    textured("Building.A", "Brick", "brick")
    edit("a car's parts: a body, a cabin and four wheels", ops=[
        {"op": "create", "kind": "cube", "name": "Car", "size": 1, "scale": [1.8, 0.8, 0.5], "location": [0, 0, 0.65], "semantic": "vehicle"},
        {"op": "create", "kind": "cube", "name": "Cabin", "size": 1, "scale": [0.9, 0.7, 0.4], "location": [-0.1, 0, 1.1]},
        *({"op": "create", "kind": "cylinder", "name": f"Wheel.{i}", "radius": 0.2, "depth": 0.15, "rotation_deg": [90, 0, 0],
           "location": [x, y, 0.2]} for i, (x, y) in enumerate(((-0.6, -0.48), (0.6, -0.48), (-0.6, 0.48), (0.6, 0.48)))),
        {"op": "material", "target": "Car", "name": "CarPaint", "base_color": [0.7, 0.12, 0.1]},
    ])
    edit("the car's parts become one object", ops=[
        {"op": "join", "targets": ["Car", "Cabin", "Wheel.0", "Wheel.1", "Wheel.2", "Wheel.3"], "into": "Car"},
    ])
    edit("a person who will cross the street, and a marker where the street bends", ops=[
        {"op": "proxy_character", "name": "Lee", "height": 1.7, "location": [3.0, -1.6, 0], "toward": [3.0, 5.0, 0], "color": [0.3, 0.45, 0.7]},
        {"op": "create", "kind": "empty", "name": "Bend", "location": [0, 2.0, 0.5], "semantic": "aim"},
    ])
    edit("the car follows the street's curve; Lee crosses", ops=[
        {"op": "path_follow", "target": "Car", "points": [[-6.0, 2.6, 0.65], [-3.0, 2.2, 0.65], [0.0, 2.0, 0.65], [1.0, 2.2, 0.65]], "frames": list(FRAMES),
         "follow": True, "path_name": "Street"},
        {"op": "keyframe", "target": "Lee", "path": "location", "interpolation": "LINEAR", "keys": [{"frame": f, "value": [3.0, round(y, 6), 0]} for f, y in WALK]},
        {"op": "set", "target": "scene", "path": "frame_start", "value": FRAMES[0]},
        {"op": "set", "target": "scene", "path": "frame_end", "value": FRAMES[1]},
    ])
    edit("a camera on keyframes (a slow dolly) that tracks the bend", ops=[
        {"op": "camera", "name": "Cam", "frame_objects": ["Car", "Lee", "Pole", "Street"], "view": "front", "lens": 28, "margin": 0.35},
    ])
    cam = bpy.data.objects["Cam"]
    x, y, z = cam.matrix_world.translation
    edit("the dolly and the aim", ops=[
        {"op": "keyframe", "target": "Cam", "path": "location", "interpolation": "LINEAR",
         "keys": [{"frame": f, "value": [round(x - 0.9 + 1.8 * (f - 1) / 72.0, 6), round(y, 6), round(z + 1.2, 6)]} for f in range(1, 74, 12)]},
        {"op": "constraint", "action": "add", "target": "Cam", "type": "TRACK_TO", "to": "Bend", "name": "LookAt"},
    ])
    output({"resolution_x": 1920, "resolution_y": 1080, "resolution_percentage": 50, "fps": 25, "engine": "CYCLES",
            "image_settings.file_format": "TIFF", "image_settings.color_depth": "16", "image_settings.color_mode": "RGB"})
    keys = sorted(kp.co[0] for kp in next(fc for fc in ss.fcurves_of(cam) if fc.data_path == "location" and fc.array_index == 0).keyframe_points)
    spec = {
        "schema": gates.SPEC_SCHEMA, "scene": "golden-crossing", "stage": "final",
        "objects": [
            {"uid": U("Building.A"), "name": "Building.A", "type": "MESH", "semantic_type": "building", "position": [-1.0, 7.0, 3.0], "size_m": [5.0, 3.0, 6.0], "on_ground": 0.0, "static": True},
            {"uid": U("Building.B"), "name": "Building.B", "type": "MESH", "semantic_type": "building", "position": [5.5, 7.0, 2.0], "size_m": [4.0, 3.0, 4.0], "on_ground": 0.0, "static": True},
            {"uid": U("Pole"), "name": "Pole", "type": "MESH", "position": [-4.0, 4.0, 1.5], "on_ground": 0.0, "static": True},
            {"uid": U("Lamp"), "name": "Lamp", "type": "MESH", "parent": U("Pole"), "position": [-4.0, 4.0, 3.15], "static": True},
            {"uid": U("Car"), "name": "Car", "type": "MESH", "semantic_type": "vehicle"},
            {"uid": U("Lee"), "name": "Lee", "type": "ARMATURE", "semantic_type": "character", "parent": None, "size_m": [None, None, 1.7], "on_ground": 0.0,
             "facing": {"direction": [0, 1, 0]}},
            {"uid": U("Bend"), "name": "Bend", "type": "EMPTY", "position": [0, 2.0, 0.5], "static": True},
            {"uid": U("Ground"), "name": "Ground", "type": "MESH", "static": True},
            {"uid": U("Street"), "name": "Street", "type": "CURVE", "static": True},
            {"uid": U("Cam"), "name": "Cam", "type": "CAMERA"},
        ],
        "count": {"by_type": {"ARMATURE": 1, "CAMERA": 1, "CURVE": 1}, "by_semantic": {"character": 1, "building": 2, "vehicle": 1}},
        "geometry": {"closed": [U("Building.A"), U("Building.B")]},
        "constraints": [{"object": U("Car"), "type": "FOLLOW_PATH", "target": U("Street")}, {"object": U("Cam"), "type": "TRACK_TO", "target": U("Bend")}],
        "camera": {"object": U("Cam"), "subjects": [U("Car"), U("Lee")], "min_in_frame": 1.0, "min_visible": 0.5, "lens_mm": [20, 40], "aims_at": U("Bend"),
                   "occlusion": [{"front": U("Lee"), "behind": U("Building.B")}, {"front": U("Car"), "behind": U("Building.A")}]},
        "animation": {"frames": list(FRAMES), "moving": [{"object": U("Car"), "min_travel_m": 5.0}, {"object": U("Lee"), "min_travel_m": 2.5}, {"object": U("Cam"), "min_travel_m": 1.0}],
                      "no_penetration": [[U("Car"), U("Lee")], [U("Car"), U("Pole")], [U("Lee"), U("Building.B")]],
                      "keyframes": [{"object": U("Lee"), "path": "location", "frame": 1, "value": [3.0, -1.6, 0]},
                                    {"object": U("Lee"), "path": "location", "frame": 73, "value": [3.0, 1.6, 0]},
                                    {"object": U("Cam"), "path": "location", "frame": keys[0]}, {"object": U("Cam"), "path": "location", "frame": keys[-1]}]},
        "output": {"resolution": [1920, 1080], "resolution_percentage": 50, "fps": 25, "frames": list(FRAMES), "engine": "CYCLES",
                   "file_format": "TIFF", "color_depth": "16", "color_mode": "RGB", "passes": {"z": True, "normal": True}, "assets": ["//textures/brick.png"]},
    }
    scene_spec = {
        "schema": "opencode.scene-spec/1", "scene": "golden-crossing", "units": "m",
        "goal": "a street crossing: a car follows the bend of the street while a person crosses in front of the buildings; the camera dollies slowly and keeps the bend in view",
        "objects": [
            entry("Building.A", primitive="cube", position=[-1.0, 7.0, 3.0], size_m=[5.0, 3.0, 6.0], on_ground=True, static=True, closed=True),
            entry("Building.B", primitive="cube", position=[5.5, 7.0, 2.0], size_m=[4.0, 3.0, 4.0], on_ground=True, static=True, closed=True),
            entry("Pole", primitive="cylinder", position=[-4.0, 4.0, 1.5], on_ground=True, static=True),
            entry("Lamp", parent="Pole", position=[-4.0, 4.0, 3.15], static=True),
            entry("Car"),
            entry("Lee", recipe="proxy_character", parent=None, size_m=[None, None, 1.7], on_ground=True, facing={"direction": [0, 1, 0]}),
            entry("Bend", position=[0, 2.0, 0.5], static=True),
            entry("Ground", primitive="plane", static=True),
            entry("Street", static=True),
            entry("Cam"),
        ],
        "counts": {"by_type": {"ARMATURE": 1, "CAMERA": 1, "CURVE": 1}, "by_semantic": {"character": 1, "building": 2, "vehicle": 1}},
        "camera": {"id": "Cam", "lens_mm": [20, 40], "framing": {"subjects": ["Car", "Lee"], "min_in_frame": 1.0, "min_visible": 0.5}, "aims_at": "Bend"},
        "timeline": {"fps": 25, "frames": list(FRAMES), "actions": [
            {"actor": "Car", "verb": "follow_path", "target": "Street", "from": 1, "to": 73, "min_travel_m": 5.0},
            {"actor": "Lee", "verb": "move", "from": 1, "to": 73, "from_value": [3.0, -1.6, 0], "to_value": [3.0, 1.6, 0], "min_travel_m": 2.5},
            {"actor": "Cam", "verb": "follow_path", "from": 1, "to": 73, "min_travel_m": 1.0},
            {"actor": "Cam", "verb": "custom", "path": "location", "from": int(keys[0]), "to": int(keys[-1])}]},
        "occlusion": [{"front": "Lee", "behind": "Building.B"}, {"front": "Car", "behind": "Building.A"}],
        "constraints": [{"kind": "constraint", "object": "Car", "type": "FOLLOW_PATH", "target": "Street"},
                        {"kind": "constraint", "object": "Cam", "type": "TRACK_TO", "target": "Bend"},
                        {"kind": "no_penetration", "a": "Car", "b": "Lee"}, {"kind": "no_penetration", "a": "Car", "b": "Pole"},
                        {"kind": "no_penetration", "a": "Lee", "b": "Building.B"}],
        "output": {"resolution": [1920, 1080], "resolution_percentage": 50, "engine": "CYCLES", "file_format": "TIFF", "color_depth": "16",
                   "color_mode": "RGB", "passes": {"z": True, "normal": True}, "assets": ["//textures/brick.png"]},
    }
    return spec, scene_spec, ("Building.A", "Building.B", "Pole", "Lamp", "Car", "Lee", "Bend", "Street", "Cam")


spec, scene_spec, show = {"stage": build_stage, "workshop": build_workshop, "crossing": build_crossing}[A.scene]()
result = gates.run(spec)
if result["pass"] is not True:
    failing = [{"key": c["key"], "say": c["say"], "measure": c["measure"]} for g in result["gates"] for c in g["checks"] if c["pass"] is not True]
    raise SystemExit("golden scene does not pass its own gates: " + json.dumps(failing, default=str)[:3000])
with open(os.path.join(OUT, "golden_spec.json"), "w") as f:
    json.dump(spec, f, indent=1)
with open(os.path.join(OUT, "golden_scene_spec.json"), "w") as f:
    json.dump(scene_spec, f, indent=1)
bpy.ops.wm.save_mainfile()      # this script's own file: saved by it, not by the add-on
print("GOLDEN " + json.dumps({"scene": A.scene, "blend": blend, "spec": os.path.join(OUT, "golden_spec.json"), "scene_spec": os.path.join(OUT, "golden_scene_spec.json"),
                              "objects": len(scene.objects), "steps": n[0], "snapshot": result["scene_snapshot"], "uid": {k: U(k) for k in show},
                              "gates": {g["gate"]: len(g["checks"]) for g in result["gates"]}}), flush=True)
