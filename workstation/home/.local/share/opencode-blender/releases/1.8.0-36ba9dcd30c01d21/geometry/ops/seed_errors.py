"""Seeded errors for the long self-correction test (2026-11-12, the user's Test C: "错误的对象位置。错误的旋转。Camera 裁切。
约束冲突。动画跳变。不正确的输出配置。外部资产缺失"). Opens a golden scene, injects the errors a seed picks, saves a copy and
writes down what it did and which gate must catch each: the manifest is the answer key the detection is scored against.

  blender -b golden.blend --factory-startup --python ops/seed_errors.py -- --seed N --spec golden_spec.json
                                     --out faulty.blend --manifest seeded.json [--kinds wrong_position,camera_crop,…]

Kinds (all seven unless --kinds): wrong_position, wrong_rotation, camera_crop, constraint_conflict, keyframe_jump,
wrong_output, missing_asset. More kinds, only when named (one failing case for each gate check the seven do not
reach): occluded_subject (camera.visible), wrong_occlusion (camera.occlusion_order), penetration
(animation.penetration), drift (animation.drift), camera_shake (animation.camera_shake), flipped_normals
(geometry.normals), open_mesh (geometry.non_manifold). The seed decides which object, by how much and which variant;
the same seed gives the same faulty scene, and the seven mean the same whatever else is asked for. A kind the scene has
nothing for (a scene a model built: no image, a walk of two keys) seeds nothing and is listed as `not_applicable`. Plain bpy: no add-on, so nothing here goes through the path under test. Save the copy in the
golden scene's own directory, so that its relative paths name the same files.
"""
import argparse
import json
import math
import os
import random
import sys

import bpy
from mathutils import Matrix

KINDS = ("wrong_position", "wrong_rotation", "camera_crop", "constraint_conflict", "keyframe_jump", "wrong_output", "missing_asset")
MORE = ("occluded_subject", "wrong_occlusion", "penetration", "drift", "camera_shake", "flipped_normals", "open_mesh")


def center_of(o):
    """The middle of an object and its children, in the world (bounding boxes)."""
    from mathutils import Vector
    pts = [x.matrix_world @ Vector(c) for x in [o, *o.children_recursive] if x.type in ("MESH", "CURVE", "FONT", "SURFACE", "META") for c in x.bound_box]
    if not pts:
        return o.matrix_world.translation.copy(), Vector((0.5, 0.5, 0.5))
    lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
    hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
    return (lo + hi) / 2, hi - lo
UID = "opencode_uid"


def fcurves(block):
    ad = block.animation_data
    if ad is None or ad.action is None:
        return []
    slot = getattr(ad, "action_slot", None)
    if slot is not None and getattr(ad.action, "layers", None) is not None:
        out = []
        for layer in ad.action.layers:
            for strip in layer.strips:
                bag = strip.channelbag(slot)
                if bag is not None:
                    out += list(bag.fcurves)
        return out
    return list(ad.action.fcurves)


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--spec", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--kinds")
    a = ap.parse_args(argv)
    kinds = [k.strip() for k in a.kinds.split(",")] if a.kinds else list(KINDS)
    unknown = [k for k in kinds if k not in KINDS + MORE]
    if unknown:
        raise SystemExit(f"unknown kind(s) {unknown}: {list(KINDS + MORE)}")
    with open(a.spec) as f:
        spec = json.load(f)
    rng = random.Random(a.seed)
    scene = bpy.context.scene
    by_uid = {o.get(UID): o for o in scene.objects if o.get(UID)}
    find = lambda ref: (by_uid.get(ref) or scene.objects.get(ref)) if ref else None      # a spec names its objects by uid, or by name alone
    cam = find(spec["camera"]["object"]) or scene.camera
    seeded = []

    def note(kind, obj, expect_key, detail, uids=None, also=()):
        seeded.append({"kind": kind, "object": obj.name if obj is not None else None, "uid": obj.get(UID) if obj is not None else None, "detail": detail,
                       "expect": {"gate": expect_key.split(".")[0], "key": expect_key, "uids": uids if uids is not None else ([obj.get(UID)] if obj is not None else [])},
                       "may_also_fail": list(also)})

    def pick(kind, choices):
        """One of the choices by the seed; None when the scene offers none (the kind is then listed as not applicable)."""
        return rng.choice(choices) if choices else None

    for kind in KINDS:          # a fixed order, so a seed means the same whatever subset is asked for
        if kind == "wrong_position":
            # an object the spec places and nothing animates: moved along the ground
            choices = [o for o in (find(w.get("uid") or w.get("name")) for w in spec["objects"] if w.get("position") is not None and w.get("static") and w.get("type") != "EMPTY")
                       if o is not None and not fcurves(o)]
            o = pick(kind, sorted(choices, key=lambda x: x.name))
            angle, dist = rng.uniform(0, 2 * math.pi), rng.uniform(0.45, 0.9)
            delta = [round(math.cos(angle) * dist, 4), round(abs(math.sin(angle)) * dist, 4), 0.0]      # away from the camera's side
            if kind in kinds and o is not None:
                o.location.x += delta[0]
                o.location.y += delta[1]
                note(kind, o, "object.position", {"moved_by": delta, "distance": round(dist, 4)},
                     also=("camera.in_frame", "camera.visible", "camera.occlusion_order", "animation.penetration", "geometry.penetration", "geometry.overlap"))
        elif kind == "wrong_rotation":
            choices = [o for o in (find(w.get("uid") or w.get("name")) for w in spec["objects"] if w.get("facing")) if o is not None]
            o = pick(kind, sorted(choices, key=lambda x: x.name))
            turn = rng.choice([-1, 1]) * rng.uniform(60.0, 150.0)
            if kind in kinds and o is not None:
                o.rotation_euler.z += math.radians(turn)
                note(kind, o, "object.facing", {"turned_deg": round(turn, 2)}, also=("camera.in_frame", "animation.penetration"))
        elif kind == "camera_crop":
            factor = rng.uniform(2.6, 3.6)
            if kind in kinds:
                cam.data.lens *= factor
                note(kind, cam, "camera.in_frame", {"lens_factor": round(factor, 3), "lens_mm": round(cam.data.lens, 2)},
                     uids=[cam.get(UID)], also=("camera.lens",))
        elif kind == "constraint_conflict":
            variant = rng.choice(["second_track", "no_target"])
            others = sorted((x for x in (find(s) for s in spec["camera"]["subjects"]) if x is not None), key=lambda x: x.name)
            target = rng.choice(others) if others else None
            if kind in kinds and target is not None:
                c = cam.constraints.new("TRACK_TO")
                c.name = "Seeded"
                c.track_axis, c.up_axis = "TRACK_NEGATIVE_Z", "UP_Y"
                if variant == "second_track":
                    c.target = target       # a second aim with another target: fights the one the scene has
                note(kind, cam, "geometry.constraint_conflict", {"variant": variant, "constraint": "Seeded", "target": target.name if variant == "second_track" else None},
                     also=("camera.aim", "camera.in_frame", "camera.visible", "animation.camera_shake", "animation.drift"))
        elif kind == "keyframe_jump":
            movers = sorted((x for x in (find(m["object"]) for m in spec["animation"].get("moving") or []) if x is not None and x is not cam and
                             len({kp.co[0] for fc in fcurves(x) if fc.data_path == "location" for kp in fc.keyframe_points}) >= 5), key=lambda x: x.name)
            o = pick(kind, movers)
            curves = {fc.array_index: fc for fc in fcurves(o) if fc.data_path == "location"} if o is not None else {}
            frames = sorted(kp.co[0] for kp in curves[0].keyframe_points) if o is not None else [0, 0, 0, 0, 0]
            frame = rng.choice(frames[2:-2])
            jump = rng.choice([-1, 1]) * rng.uniform(1.6, 2.6)
            if kind in kinds and o is not None:
                for kp in curves[1].keyframe_points:        # sideways (y): out of line, not into the other character
                    if abs(kp.co[0] - frame) < 1e-3:
                        kp.co[1] += jump
                        kp.handle_left[1] += jump
                        kp.handle_right[1] += jump
                curves[1].update()
                note(kind, o, "animation.discontinuity", {"path": "location", "index": 1, "frame": frame, "jump_m": round(jump, 3)},
                     also=("camera.in_frame", "camera.visible", "animation.penetration", "camera.occlusion_order"))
        elif kind == "wrong_output":
            variant = rng.choice(["fps", "resolution", "file_format", "frames"])
            r = scene.render
            want = spec.get("output") or {}
            if kind in kinds:
                if variant == "fps":
                    r.fps = rng.choice([v for v in (25, 30, 60) if v != want.get("fps")])
                    detail, key = {"fps": r.fps}, "output.fps"
                elif variant == "resolution":
                    r.resolution_x, r.resolution_y = rng.choice([v for v in ((1280, 720), (320, 180), (640, 480)) if list(v) != list(want.get("resolution") or [])])
                    detail, key = {"resolution": [r.resolution_x, r.resolution_y]}, "output.resolution"
                elif variant == "file_format":
                    r.image_settings.file_format = "PNG" if want.get("file_format") != "PNG" else "JPEG"
                    detail, key = {"file_format": r.image_settings.file_format, "color_depth": r.image_settings.color_depth}, "output.format"
                else:
                    scene.frame_end = scene.frame_end - rng.choice([8, 12, 20])
                    detail, key = {"frame_end": scene.frame_end}, "output.frames"
                note(kind, None, key, {"variant": variant, **detail}, uids=[])
        elif kind == "missing_asset":
            images = sorted((i for i in bpy.data.images if i.source == "FILE" and i.filepath and i.packed_file is None), key=lambda i: i.name)
            img = pick(kind, images)
            users = sorted({o for o in scene.objects for s in o.material_slots if s.material is not None and s.material.node_tree is not None and
                            any(getattr(nd, "image", None) is img for nd in s.material.node_tree.nodes)}, key=lambda x: x.name) if img is not None else []
            gone = f"//textures/missing_{rng.randrange(10 ** 6):06d}.png"
            if kind in kinds and img is not None:
                was = img.filepath
                img.filepath = gone
                note(kind, users[0] if users else None, "output.external_assets", {"image": img.name, "was": was, "now": gone},
                     uids=[o.get(UID) for o in users])
    from mathutils import Vector
    import bmesh
    anim = spec.get("animation") or {}
    first = int((anim.get("frames") or [scene.frame_start])[0])
    scene.frame_set(first)
    bpy.context.view_layer.update()
    cam_pos = cam.matrix_world.translation.copy()
    still = sorted((o for o in (find(w.get("uid") or w.get("name")) for w in spec["objects"] if w.get("position") is not None and w.get("static") and w.get("type") != "EMPTY")
                    if o is not None and not fcurves(o)), key=lambda x: x.name)
    closed = sorted((o for o in (find(r) for r in (spec.get("geometry") or {}).get("closed") or []) if o is not None), key=lambda x: x.name)
    for kind in MORE:           # each draws from the seed whether asked for or not, like the seven
        if kind == "occluded_subject":
            subjects = sorted((x for x in (find(s) for s in spec["camera"]["subjects"]) if x is not None), key=lambda x: x.name)
            subject = rng.choice(subjects) if subjects else None
            near = rng.uniform(0.8, 1.2)
            if kind in kinds and subject is not None:
                c, size = center_of(subject)
                reach = (c - cam_pos).length
                half = 0.75 * max(size) * near / max(reach, 1e-6) + 0.05
                me = bpy.data.meshes.new("Blocker")
                me.from_pydata([(-half, -half, 0), (half, -half, 0), (half, half, 0), (-half, half, 0)], [], [(0, 1, 2, 3)])
                blocker = bpy.data.objects.new("Blocker", me)
                scene.collection.objects.link(blocker)
                blocker.location = cam_pos + (c - cam_pos).normalized() * near
                blocker.rotation_euler = (c - cam_pos).to_track_quat("Z", "Y").to_euler()
                note(kind, subject, "camera.visible", {"blocker": "Blocker", "distance_from_camera": round(near, 3), "frame": first},
                     also=("object.count", "geometry.non_manifold", "camera.in_frame", "camera.occlusion_order"))
        elif kind == "wrong_occlusion":
            pairs = [q for q in ((find(p["front"]), find(p["behind"])) for p in spec["camera"].get("occlusion") or []) if q[0] is not None and q[1] is not None]
            pair = rng.choice(sorted(pairs, key=lambda p: p[0].name + p[1].name)) if pairs else None
            ahead = rng.uniform(0.8, 1.4)
            if kind in kinds and pair:
                front, behind = pair
                fc_, _ = center_of(front)
                bc_, _ = center_of(behind)
                goal = fc_ + (cam_pos - fc_).normalized() * ahead
                shift = Vector((goal.x - bc_.x, goal.y - bc_.y, 0.0))
                behind.matrix_world.translation = behind.matrix_world.translation + shift
                note(kind, front, "camera.occlusion_order", {"moved": behind.name, "by": [round(v, 4) for v in shift]}, uids=[front.get(UID), behind.get(UID)],
                     also=("object.position", "camera.visible", "camera.in_frame", "animation.penetration", "geometry.penetration", "geometry.overlap", "animation.drift"))
        elif kind == "penetration":
            pairs = []
            for p in anim.get("no_penetration") or []:
                x, y = find(p[0]), find(p[1])
                for mover, other in ((x, y), (y, x)):
                    if mover is not None and other is not None and any(fc.data_path == "location" for fc in fcurves(mover)):
                        pairs.append((mover, other))
                        break
            pair = rng.choice(sorted(pairs, key=lambda p: p[0].name + p[1].name)) if pairs else None
            if kind in kinds and pair:
                mover, other = pair
                last = max(kp.co[0] for fc in fcurves(mover) if fc.data_path == "location" for kp in fc.keyframe_points)
                scene.frame_set(int(last))          # where the other one is when the mover arrives
                bpy.context.view_layer.update()
                oc, _ = center_of(other)
                scene.frame_set(first)
                for fc in fcurves(mover):
                    if fc.data_path == "location" and fc.array_index in (0, 1):
                        for kp in fc.keyframe_points:
                            if abs(kp.co[0] - last) < 1e-3:
                                delta = oc[fc.array_index] - kp.co[1]
                                kp.co[1] += delta
                                kp.handle_left[1] += delta
                                kp.handle_right[1] += delta
                        fc.update()
                note(kind, mover, "animation.penetration", {"into": other.name, "key_frame": last}, uids=[mover.get(UID), other.get(UID)],
                     also=("animation.keyframes", "animation.discontinuity", "camera.in_frame", "camera.visible", "camera.occlusion_order", "geometry.penetration"))
        elif kind == "drift":
            o = pick(kind, still)
            by = rng.uniform(0.25, 0.6)
            if kind in kinds and o is not None:
                last = int((anim.get("frames") or [scene.frame_start, scene.frame_end])[1])
                o.keyframe_insert("location", frame=first)
                o.location.x += by
                o.keyframe_insert("location", frame=last)
                scene.frame_set(first)
                note(kind, o, "animation.drift", {"by_m": round(by, 3), "frames": [first, last]},
                     also=("camera.in_frame", "camera.visible", "animation.penetration", "camera.occlusion_order"))
        elif kind == "camera_shake":
            target = find(spec["camera"].get("aims_at")) if spec["camera"].get("aims_at") else None
            amp = rng.uniform(0.45, 0.8)
            if kind in kinds and target is not None:
                z = target.location.z
                for i, f in enumerate(range(first + 8, first + 22)):
                    target.location.z = z + (amp if i % 2 else -amp)
                    target.keyframe_insert("location", index=2, frame=f)
                target.location.z = z
                target.keyframe_insert("location", index=2, frame=first)
                target.keyframe_insert("location", index=2, frame=first + 30)
                scene.frame_set(first)
                note(kind, cam, "animation.camera_shake", {"through": target.name, "amplitude_m": round(amp, 3), "frames": [first + 8, first + 21]},
                     uids=[cam.get(UID)], also=("animation.drift", "animation.discontinuity", "camera.aim", "camera.in_frame", "camera.path_jerk"))
        elif kind == "flipped_normals":
            o = rng.choice(closed) if closed else None
            if kind in kinds and o is not None:
                bm = bmesh.new()
                bm.from_mesh(o.data)
                bmesh.ops.reverse_faces(bm, faces=bm.faces[:])
                bm.to_mesh(o.data)
                bm.free()
                o.data.update()
                note(kind, o, "geometry.normals", {"faces": len(o.data.polygons)})
        elif kind == "open_mesh":
            o = rng.choice(closed[::-1]) if closed else None
            if kind in kinds and o is not None:
                bm = bmesh.new()
                bm.from_mesh(o.data)
                bm.faces.ensure_lookup_table()
                face = bm.faces[rng.randrange(len(bm.faces))]
                bmesh.ops.delete(bm, geom=[face], context="FACES_ONLY")
                bm.to_mesh(o.data)
                bm.free()
                o.data.update()
                note(kind, o, "geometry.non_manifold", {"faces_left": len(o.data.polygons)}, also=("geometry.normals",))
    bpy.context.view_layer.update()
    out = os.path.abspath(a.out)
    bpy.ops.wm.save_as_mainfile(filepath=out, copy=True, check_existing=False, relative_remap=False)
    manifest = {"schema": "opencode.seeded-errors/1", "seed": a.seed, "golden": bpy.data.filepath, "faulty": out, "kinds": kinds, "seeded": seeded,
                "not_applicable": [k for k in kinds if k not in {s["kind"] for s in seeded}]}
    with open(a.manifest, "w") as f:
        json.dump(manifest, f, indent=1)
    print("SEEDED " + json.dumps({"seed": a.seed, "faulty": out, "kinds": [s["kind"] for s in seeded]}), flush=True)
    return 0


if __name__ == "__main__":
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    try:
        code = main(argv)
    except SystemExit as e:
        print(e, file=sys.stderr)
        code = 2
    except Exception:
        import traceback
        traceback.print_exc()
        code = 2
    sys.stdout.flush()
    os._exit(code)
