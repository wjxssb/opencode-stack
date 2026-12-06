"""Scene identity, scene snapshot and scene diff: what stays the same about a scene between two exports, and what a
change makes stale (2026-11-09, the user: "若当前方案仅依赖对象名称，需要设计兼容的身份映射，避免重命名导致 Appearance Memory
全部失效 … 不应该因为用户只修改一盏灯，就重新生成所有几何和纹理缓存。也不能因为几何变化而错误复用旧的表面映射").

No bpy and no numpy: plain python3 imports this file, and so does geopack.py inside Blender (by path, like every
standalone module here). JSON is all that crosses to the appearance memory.

  identity   an object's uid is its `opencode_uid` custom property (32 lowercase hex, made once, kept through renames)
             or, without one, the first 32 hex of sha256("name:" + name): the same in every export while the name
             stays, gone with a rename, and reported as uid_source "name". The package's integer id stays an index
             inside one package.
  snapshot   opencode.scene-snapshot/1: per object one hash for each thing that can change on its own (geometry,
             deform, transform, animation, material, visibility), the camera's intrinsics and trajectory, lights, world,
             external files. build_snapshot() makes it from the three JSON records a package already has (scene graph,
             cameras, animation) plus what only Blender can read (`extra`). Without `extra` (a package written before
             schema 1.2) the result is marked partial: the hashes Blender would have to compute are null, not guessed.
  diff       opencode.scene-diff/1, a pure function of two snapshots: what changed, which package data that makes
             stale and what the appearance memory may do with each object (reuse | review | invalidate), every
             verdict with its reason.
  diff2      opencode.scene-diff/2 (2026-11-12): everything diff/1 says, and for snapshots that carry values
             (opencode.scene-snapshot/2, what a step of the live scene keeps, scene_state.py) how much changed: per uid
             the translation, the rotation as one angle, scale, parent, the modifier and constraint lists, keyframe
             channels and ranges; the camera's lens, clip and pose; the render settings; `touched`, every uid the
             change reached (what a repair's declared touch set is checked against); and `link`, the edit it belongs
             to (txn, operation id, trace and span ids).
  versions   Geometry Package schema 1.0 (no rest channel), 1.1 (rest coordinates), 1.2 (uid, scene_snapshot.json,
             a stated schema_version). package_version() reads an older package as what it is and names what it lacks.

CLI (ops/scene_diff.py): two snapshot files or package directories in, the diff as JSON out.
"""
import hashlib
import json
import os
import re

SNAPSHOT_SCHEMA = "opencode.scene-snapshot/1"
SNAPSHOT_SCHEMA_2 = "opencode.scene-snapshot/2"     # snapshot/1's fields plus values, the camera's values, render settings
SNAPSHOT_SCHEMAS = (SNAPSHOT_SCHEMA, SNAPSHOT_SCHEMA_2)
DIFF_SCHEMA = "opencode.scene-diff/1"
DIFF_SCHEMA_2 = "opencode.scene-diff/2"
PACKAGE_SCHEMA = "opencode.geometry-package/1"
SCHEMA_VERSION = "1.3"                      # what this code writes
SCHEMA_VERSIONS = ("1.0", "1.1", "1.2", "1.3")     # what it reads
# Bumped when the way a hash is made changes: hashes of different recipes say nothing about each other.
RECIPE = 1
UID_PROPERTY = "opencode_uid"
ORIGIN_PROPERTY = "opencode_uid_origin"     # on a duplicate: the uid it was copied with
RENDERABLE = {"MESH", "CURVE", "SURFACE", "META", "FONT", "CURVES", "POINTCLOUD", "VOLUME"}
HASHES = ("geometry", "deform", "transform", "animation", "material", "visibility")
CHANNELS = ("depth", "normal", "motion", "ids", "clay", "rest_coordinates")
# What only Blender can read: null in a snapshot derived from an older package's JSON.
BLENDER_ONLY = ("geometry_sha256", "deform_sha256", "material_sha256", "visibility_sha256", "lights_sha256",
                "world_sha256")
_UID = re.compile(r"^[0-9a-f]{32}$")


# ---- hashing -----------------------------------------------------------------------------------------------------------
def canonical(value):
    """The bytes a hash is taken of: JSON with sorted keys, no spaces, UTF-8."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def name_uid(name):
    return hashlib.sha256(("name:" + name).encode("utf-8")).hexdigest()[:32]


def valid_uid(value):
    return isinstance(value, str) and bool(_UID.match(value))


def snapshot_hash(snapshot):
    """snapshot_sha256: of the canonical JSON of everything else in the snapshot."""
    return digest({k: v for k, v in snapshot.items() if k != "snapshot_sha256"})


def seal(snapshot):
    snapshot.pop("snapshot_sha256", None)
    snapshot["snapshot_sha256"] = snapshot_hash(snapshot)
    return snapshot


def snapshot_problems(snapshot):
    """Why a snapshot cannot be trusted as it is ([] when it can)."""
    out = []
    if not isinstance(snapshot, dict) or snapshot.get("schema") not in SNAPSHOT_SCHEMAS:
        return [f"schema is {snapshot.get('schema') if isinstance(snapshot, dict) else type(snapshot).__name__!r}, "
                f"not {' or '.join(SNAPSHOT_SCHEMAS)}"]
    if snapshot.get("snapshot_sha256") != snapshot_hash(snapshot):
        out.append("snapshot_sha256 does not match the snapshot's content")
    for uid, o in (snapshot.get("objects") or {}).items():
        if not valid_uid(uid):
            out.append(f"object key {uid!r} is not a uid")
        elif o.get("uid_source") == "name" and uid != name_uid(o.get("name", "")):
            out.append(f"{o.get('name')!r}: uid_source is name, the uid is not derived from it")
        elif o.get("uid_source") not in ("property", "name"):
            out.append(f"{o.get('name')!r}: uid_source {o.get('uid_source')!r}")
        if o.get("parent") is not None and o["parent"] not in snapshot["objects"]:
            out.append(f"{o.get('name')!r}: parent {o['parent']} is not an object of this snapshot")
    names = [o.get("name") for o in (snapshot.get("objects") or {}).values()]
    if len(names) != len(set(names)):
        out.append("two objects share a name")
    return out


# ---- a package's version and identity -----------------------------------------------------------------------------------
def package_version(manifest):
    """How a manifest is read: the schema version it states, or for one written before versions were stated the one
    its content shows, with what that version lacks and what can be made up for without Blender."""
    stated = manifest.get("schema_version")
    channels = manifest.get("channels") or {}
    known = manifest.get("schema") == PACKAGE_SCHEMA
    note = None
    if stated is None:
        read_as = "1.1" if "rest" in channels else "1.0"
        note = "no schema_version stated (written before 1.2): read by its content"
    elif stated in SCHEMA_VERSIONS:
        read_as = stated
    elif isinstance(stated, str) and re.match(r"^1\.\d+$", stated):
        read_as = SCHEMA_VERSION
        note = f"schema_version {stated} is a later 1.x than this reader's {SCHEMA_VERSION}: what it adds is ignored"
    else:
        read_as, known = None, False
        note = f"schema_version {stated!r} is not one this reader knows ({', '.join(SCHEMA_VERSIONS)})"
    lacks, derived, reexport = [], [], []
    if read_as in ("1.0", "1.1"):
        lacks += ["scene_graph.json objects[].uid and uid_source (objects are known by name only)",
                  "scene_snapshot.json (no per-object geometry, deform, material or visibility hash; no lights or "
                  "world hash)", "manifest.json schema_version, identity, snapshot"]
        derived += ["uids derived from the names (uid_source name): equal to a later export's while a name stays",
                    "a partial scene snapshot: transform, animation of objects no modifier deforms, camera intrinsics "
                    "and trajectory, frames, resolution (snapshot_from_package)"]
        reexport += ["geometry, deform, material, visibility, lights and world hashes: a snapshot job on the package's "
                     "scene.blend computes them without rendering; a new export writes them into the package",
                     "uids that survive a rename: the scene needs opencode_uid properties (identify), then an export"]
    if read_as == "1.0":
        lacks.insert(0, "frames/rest (rest coordinates) and objects[].rest_coordinates")
        reexport.insert(0, "the rest coordinates channel: rendered, so only a new export has it")
    return {"stated": stated, "read_as": read_as, "current": SCHEMA_VERSION, "known": known,
            "generator": (manifest.get("generator") or {}).get("geopack"), "note": note, "lacks": lacks,
            "migration": {"without_blender": derived, "needs_blender": reexport} if lacks else None}


def graph_identity(graph):
    """{object name: (uid, uid_source, uid_origin)} of a scene graph; one written before uids gets them from the names."""
    out = {}
    for o in graph["objects"]:
        if "uid" in o:
            out[o["name"]] = (o["uid"], o.get("uid_source"), o.get("uid_origin"))
        else:
            out[o["name"]] = (name_uid(o["name"]), "name", None)
    return out


def identity_problems(graph):
    """A 1.2 scene graph's uids: present, well formed, unique, and honest about where they come from."""
    out, seen = [], {}
    for o in graph["objects"]:
        uid, source = o.get("uid"), o.get("uid_source")
        if not valid_uid(uid):
            out.append({"object": o["name"], "problem": "no well-formed uid", "uid": uid})
            continue
        if uid in seen:
            out.append({"object": o["name"], "problem": f"shares its uid with {seen[uid]}", "uid": uid})
        seen.setdefault(uid, o["name"])
        if source not in ("property", "name"):
            out.append({"object": o["name"], "problem": f"uid_source {source!r}"})
        elif source == "name" and uid != name_uid(o["name"]):
            out.append({"object": o["name"], "problem": "uid_source is name, the uid is not derived from it"})
    return out


# ---- the snapshot --------------------------------------------------------------------------------------------------------
def camera_hashes(cameras):
    """(intrinsics, trajectory) from a cameras record. Intrinsics are the lens as the scene has it and the projection
    as a share of the picture, so another output size alone does not change them."""
    W, H = cameras["resolution"]
    lens = [{"type": c["type"], "lens_mm": c["lens_mm"], "sensor_fit": c["sensor_fit"], "shift": c["shift"],
             "sensor_mm": [c["sensor_width_mm"], c["sensor_height_mm"]], "clip": c["clip"],
             "projection": [round(c["fx"] / W, 9), round(c["fy"] / H, 9), round((c["cx"] + 0.5) / W, 9),
                            round((c["cy"] + 0.5) / H, 9)]} for c in cameras["frames"]]
    return (digest({"pixel_aspect": cameras.get("pixel_aspect"), "frames": lens}),
            digest([c["camera_to_world_blender"] for c in cameras["frames"]]))


def build_snapshot(blend_sha256, graph, cameras, animation, extra=None, assets=None):
    """A sealed snapshot from a package's records: `graph` (scene_graph.json), `cameras` (cameras.json), `animation`
    (animation.json), and `extra`, what Blender read from the scene:
      {"objects": {name: {"geometry", "deform", "material", "visibility": sha256, "vertices": sha256 of the sampled
                          vertex positions or None, "uv": bool}},
       "lights": {name: sha256 of the light's settings}, "world": sha256,
       "external": [{"path", "sha256", "missing"}]}
    extra None: a partial snapshot (see the module docstring); `assets` is then the manifest's list of copied files."""
    ident = graph_identity(graph)
    frames = animation["frames"]
    partial = extra is None
    objects, lights = {}, []
    for o in sorted(graph["objects"], key=lambda o: ident[o["name"]][0]):
        name = o["name"]
        uid, source, origin = ident[name]
        x = (extra or {}).get("objects", {}).get(name, {})
        records = [f["objects"][name] for f in frames]
        # a mesh a modifier deforms moves in ways its matrices do not show: without the sampled vertices, not known
        moved = None if partial and o["type"] in RENDERABLE and (o.get("modifiers") or o.get("shape_keys")) else \
            digest({"frames": records, "vertices": x.get("vertices")})
        rec = {"name": name, "type": o["type"], "uid_source": source,
               "parent": ident[o["parent"]][0] if o.get("parent") in ident else None,
               "geometry_sha256": x.get("geometry"), "deform_sha256": x.get("deform"),
               "transform_sha256": digest(records[0]["matrix_world"]), "animation_sha256": moved,
               "material_sha256": x.get("material"), "visibility_sha256": x.get("visibility"),
               "surface": "rest" if o.get("rest_coordinates") else "uv" if x.get("uv") else "none",
               "rendered": bool(o.get("id"))}
        if origin:
            rec["uid_origin"] = origin
        objects[uid] = rec
        if o["type"] == "LIGHT":                    # what it is and how it moves, not what it is called
            lights.append([(extra or {}).get("lights", {}).get(name), moved])
    intrinsics, trajectory = camera_hashes(cameras)
    snapshot = {
        "schema": SNAPSHOT_SCHEMA, "recipe": RECIPE,
        "scene": {"blend_sha256": blend_sha256,
                  "frames": {"start": animation["frame_start"], "end": animation["frame_end"], "fps": animation["fps"]},
                  "resolution": list(cameras["resolution"]), "unit_scale": graph["units"]["metres_per_unit"]},
        "objects": objects,
        "camera": {"uid": ident[cameras["camera"]][0] if cameras.get("camera") in ident else None,
                   "intrinsics_sha256": intrinsics, "trajectory_sha256": trajectory},
        "lights_sha256": None if partial else digest(sorted(lights, key=canonical)),
        "world_sha256": None if partial else extra.get("world"),
        "external": ([{"path": a["source"], "sha256": a["sha256"], "missing": False} for a in assets or []]
                     if partial else extra.get("external") or []),
    }
    if partial:
        snapshot["partial"] = {
            "unknown": list(BLENDER_ONLY) + ["animation_sha256 of objects a modifier deforms",
                                             "external files that were missing at export"],
            "why": "derived from scene_graph.json, cameras.json and animation.json of a package written before schema "
                   f"{SCHEMA_VERSION}; a null hash is not known, it does not mean nothing is there",
            "to_complete": "a snapshot job on the package's scene.blend (no rendering), or a new export"}
    return seal(snapshot)


def record_differences(snapshot, graph, cameras, animation, manifest):
    """Where a package's snapshot and its other records disagree ([] when they agree): the same objects under the same
    uids, and every hash those records give on their own."""
    derived = build_snapshot(manifest["source"]["sha256"], graph, cameras, animation)
    out = []
    if manifest.get("snapshot", {}).get("snapshot_sha256") != snapshot.get("snapshot_sha256"):
        out.append({"field": "manifest.snapshot.snapshot_sha256", "manifest": manifest.get("snapshot", {}).get("snapshot_sha256")})
    for k in ("blend_sha256", "frames", "resolution", "unit_scale"):
        if snapshot["scene"].get(k) != derived["scene"][k]:
            out.append({"field": f"scene.{k}", "snapshot": snapshot["scene"].get(k), "records": derived["scene"][k]})
    fr = manifest["frames"]
    if [fr["start"], fr["end"], fr["fps"]] != [snapshot["scene"]["frames"].get(k) for k in ("start", "end", "fps")] or \
            list(manifest["resolution"]) != snapshot["scene"].get("resolution"):
        out.append({"field": "scene.frames / scene.resolution", "problem": "not the manifest's"})
    for k in ("uid", "intrinsics_sha256", "trajectory_sha256"):
        if snapshot["camera"].get(k) != derived["camera"][k]:
            out.append({"field": f"camera.{k}"})
    A, B = snapshot["objects"], derived["objects"]
    for uid in sorted(set(A) ^ set(B)):
        out.append({"uid": uid, "problem": "only in the snapshot" if uid in A else "only in scene_graph.json",
                    "name": (A.get(uid) or B.get(uid))["name"]})
    for uid in sorted(set(A) & set(B)):
        a, b = A[uid], B[uid]
        wrong = [k for k in ("name", "type", "uid_source", "parent", "transform_sha256", "rendered") if a.get(k) != b[k]]
        wrong += ["animation_sha256"] * (b["animation_sha256"] is not None and a.get("animation_sha256") != b["animation_sha256"])
        wrong += ["surface"] * ((a.get("surface") == "rest") != (b["surface"] == "rest"))
        wrong += ["uid_origin"] * (a.get("uid_origin") != b.get("uid_origin"))
        wrong += [k for k in BLENDER_ONLY[:4] if not isinstance(a.get(k), str)]
        if wrong:
            out.append({"uid": uid, "name": b["name"], "fields": wrong})
    return out


def snapshot_differences(a, b):
    """Which fields of two snapshots of what should be one scene differ ([] when none does)."""
    out = [f"scene.{k}" for k in sorted(set(a["scene"]) | set(b["scene"])) if a["scene"].get(k) != b["scene"].get(k)]
    out += [f"camera.{k}" for k in sorted(set(a["camera"]) | set(b["camera"])) if a["camera"].get(k) != b["camera"].get(k)]
    out += [k for k in ("lights_sha256", "world_sha256", "external", "recipe") if a.get(k) != b.get(k)]
    for uid in sorted(set(a["objects"]) | set(b["objects"])):
        x, y = a["objects"].get(uid), b["objects"].get(uid)
        if x is None or y is None:
            out.append(f"{(x or y)['name']}: only in one")
        elif x != y:
            out.append(f"{y['name']}: " + ", ".join(k for k in sorted(set(x) | set(y)) if x.get(k) != y.get(k)))
    return out


def read_json(path):
    with open(path) as f:
        return json.load(f)


def snapshot_from_package(root):
    """A package's snapshot: its own scene_snapshot.json, or for an older package the partial one its records give."""
    own = os.path.join(root, "scene_snapshot.json")
    if os.path.isfile(own):
        return read_json(own)
    manifest = read_json(os.path.join(root, "manifest.json"))
    return build_snapshot(manifest["source"]["sha256"], read_json(os.path.join(root, "scene_graph.json")),
                          read_json(os.path.join(root, "cameras.json")), read_json(os.path.join(root, "animation.json")),
                          assets=manifest.get("assets"))


def load(path):
    """A snapshot from a snapshot file or a package directory; refuses one whose hash or shape is wrong."""
    snapshot = snapshot_from_package(path) if os.path.isdir(path) else read_json(path)
    problems = snapshot_problems(snapshot)
    if problems:
        raise ValueError(f"{path}: {'; '.join(problems[:5])}")
    return snapshot


# ---- the diff ------------------------------------------------------------------------------------------------------------
def _files(snapshot):
    return {e["path"]: e["sha256"] for e in snapshot.get("external") or [] if not e.get("missing")}


def diff(a, b):
    """What changed from snapshot `a` to snapshot `b`, and what follows (see the module docstring and the contract's
    rules, each applied below with its reason). A hash that one side does not know (a partial snapshot, another
    recipe) is `unknown`, never `unchanged` — unless both snapshots are of the same scene file with the same external
    files, where nothing can have changed."""
    same_recipe = a.get("recipe") == b.get("recipe")
    fa, fb = _files(a), _files(b)
    same_file = a["scene"].get("blend_sha256") is not None and a["scene"]["blend_sha256"] == b["scene"].get("blend_sha256") \
        and fa == fb

    def compare(x, y):
        if x is None or y is None or not same_recipe:
            return "same" if same_file else "unknown"
        return "same" if x == y else "changed"

    A, B = a["objects"], b["objects"]
    pairs = {u: u for u in A if u in B}                      # uid in a -> uid in b
    # The same object under another uid: a scene that got uid properties after it was known by names (or lost them),
    # matched by its name; and, among objects known by name only, a rename matched by a geometry no other object has.
    rekeyed = []
    gone = {u: A[u] for u in A if u not in B}
    new = {u: B[u] for u in B if u not in A}
    by_name = {o["name"]: u for u, o in new.items()}
    for u, o in sorted(gone.items()):
        v = by_name.get(o["name"])
        if v is not None and "name" in (o["uid_source"], new[v]["uid_source"]):
            pairs[u] = v
            rekeyed.append({"from": u, "to": v, "name": o["name"], "by": "name"})
    for u in [u for u in pairs if u in gone]:
        new.pop(pairs[u])
        gone.pop(u)

    def shape(o):
        return (o["type"], o["geometry_sha256"], o["deform_sha256"]) if o["geometry_sha256"] and same_recipe else None

    count_a = [shape(o) for o in gone.values()]
    count_b = [shape(o) for o in new.values()]
    for u, o in sorted(gone.items()):
        s = shape(o)
        match = [v for v, p in new.items() if shape(p) == s] if s and count_a.count(s) == 1 and count_b.count(s) == 1 else []
        if match and o["uid_source"] == "name" and new[match[0]]["uid_source"] == "name" and o["type"] in RENDERABLE:
            pairs[u] = match[0]
            rekeyed.append({"from": u, "to": match[0], "name": new[match[0]]["name"], "was": o["name"], "by": "geometry"})
    for u in [u for u in pairs if u in gone]:
        new.pop(pairs[u])
        gone.pop(u)
    guessed = {r["to"] for r in rekeyed if r["by"] == "geometry"}
    was = {r["to"]: r["from"] for r in rekeyed}

    objects, renamed, unknown = {}, [], {}
    for u, v in sorted(pairs.items(), key=lambda p: p[1]):
        oa, ob = A[u], B[v]
        changes, unsure = [], []
        for h in HASHES:
            r = compare(oa[h + "_sha256"], ob[h + "_sha256"])
            (changes if r == "changed" else unsure if r == "unknown" else []).append(h)
        if oa["name"] != ob["name"]:
            changes.append("renamed")
            renamed.append({"uid": v, "from": oa["name"], "to": ob["name"]})
        if pairs.get(oa["parent"], oa["parent"]) != ob["parent"]:
            changes.append("reparented")
        if changes:
            objects[v] = {"name": ob["name"], "changes": changes}
        if unsure:
            unknown[v] = unsure

    def rendered(*records):
        return any(o.get("rendered", o["type"] in RENDERABLE) for o in records)

    def surfaced(*records):
        return any(o["surface"] != "none" for o in records) or rendered(*records)

    # What makes the pictures of the scene stale: anything that moves a rendered surface, or the eye.
    causes = []
    for u, v in pairs.items():
        if not rendered(A[u], B[v]):
            continue
        moved = [c for c in objects.get(v, {}).get("changes", []) if c in ("geometry", "deform", "transform", "animation", "visibility")]
        if moved:
            causes.append(f"{B[v]['name']}: {', '.join(moved)} changed")
        dark = [c for c in unknown.get(v, []) if c != "material"]
        if dark:
            causes.append(f"{B[v]['name']}: {', '.join(dark)} not known in one snapshot (it cannot be shown unchanged)")
    causes += [f"{o['name']}: added" for o in new.values() if rendered(o)]
    causes += [f"{o['name']}: removed" for o in gone.values() if rendered(o)]
    ca, cb = a["camera"], b["camera"]
    if pairs.get(ca.get("uid"), ca.get("uid")) != cb.get("uid"):
        camera, camera_unknown = ["intrinsics", "trajectory"], []
        causes.append("another camera is the scene's camera")
    else:
        results = {k: compare(ca[k + "_sha256"], cb[k + "_sha256"]) for k in ("intrinsics", "trajectory")}
        camera = [k for k, r in results.items() if r == "changed"]
        camera_unknown = [k for k, r in results.items() if r == "unknown"]
        causes += [f"camera {k} changed" for k in camera] + [f"camera {k} not known in one snapshot" for k in camera_unknown]
    lights, world = (compare(a[k], b[k]) for k in ("lights_sha256", "world_sha256"))
    frames = a["scene"]["frames"] != b["scene"]["frames"]
    resolution = a["scene"]["resolution"] != b["scene"]["resolution"]
    scale = a["scene"].get("unit_scale") != b["scene"].get("unit_scale")
    causes += ["frame range or rate changed"] * frames + ["resolution changed"] * resolution + ["unit scale changed"] * scale

    stale = "; ".join(causes[:6]) + (f"; and {len(causes) - 6} more" if len(causes) > 6 else "")
    reason = {}
    if causes:
        for c in CHANNELS:
            reason[c] = f"{stale} — every pixel may show another surface point (occlusion is the whole scene's)"
    else:
        quiet = [w for w, on in (("lights", lights == "changed"), ("world", world == "changed"),
                                 ("materials", any("material" in o["changes"] for o in objects.values())),
                                 ("names", bool(renamed))) if on]
        reason["channels"] = (f"only {', '.join(quiet)} changed: " if quiet else "nothing changed: ") + \
            "no rendered surface and no camera moved, and the channels are rendered with one clay material and no scene light"
    moved_any = [o["name"] for o in objects.values() if {"transform", "animation"} & set(o["changes"])]
    graph_any = [o["name"] for o in objects.values()
                 if {"geometry", "deform", "transform", "visibility", "reparented"} & set(o["changes"])]
    cameras_stale = bool(camera or camera_unknown or frames or resolution)
    animation_stale = bool(moved_any or new or gone or frames)
    graph_stale = bool(graph_any or new or gone or scale)
    if cameras_stale:
        reason["cameras"] = "; ".join([f"camera {k}" for k in camera + camera_unknown] + ["frames"] * frames + ["resolution"] * resolution)
    if animation_stale:
        reason["animation"] = "the record of every object's matrices per frame: " + \
            ", ".join(moved_any[:6] + ["objects added"] * bool(new) + ["objects removed"] * bool(gone) + ["frames"] * frames) + \
            ("" if causes else " (not rendered: the record alone is stale, no channel reads it)")
    if graph_stale:
        reason["scene_graph"] = "the record of the scene's objects: " + \
            ", ".join(graph_any[:6] + ["objects added"] * bool(new) + ["objects removed"] * bool(gone) + ["unit scale"] * scale) + \
            ("" if causes else " (not rendered: the record alone is stale, no channel reads it)")
    if renamed:
        reason["renamed"] = "nothing is invalid: scene_graph.json and animation.json of the older package carry the " \
                            "old names, a uid finds the same object under either"

    appearance = {}
    for u, v in sorted(pairs.items(), key=lambda p: p[1]):
        oa, ob = A[u], B[v]
        if not surfaced(oa, ob):
            continue
        ch, dark = objects.get(v, {}).get("changes", []), unknown.get(v, [])
        broke = [c for c in ch if c in ("geometry", "deform")]
        if broke:
            verdict = ("invalidate", f"{' and '.join(broke)} changed: surface coordinates no longer address the same surface")
        elif v in guessed:
            verdict = ("review", f"matched to {oa['name']!r} by its geometry alone (both known by name only): "
                                 "confirm it is that object before its appearance is used")
        elif [c for c in dark if c in ("geometry", "deform")]:
            verdict = ("review", "geometry not known in one snapshot (partial): the surface cannot be shown to be the "
                                 "same; a full snapshot of the older scene settles it")
        elif "material" in ch:
            verdict = ("review", "material changed: what was observed may no longer be what it is")
        elif "material" in dark:
            verdict = ("review", "material not known in one snapshot (partial): what was observed may no longer be what it is")
        else:
            kept = [c for c in ch if c in ("transform", "animation", "visibility", "renamed", "reparented")]
            verdict = ("reuse", (f"only {', '.join(kept)} changed: " if kept else "unchanged: ") +
                       "its surface and its rest coordinates are the same")
        appearance[v] = {"action": verdict[0], "why": verdict[1]}
        if v in was:
            appearance[v]["was"] = was[v]
    for v, o in sorted(new.items()):
        if surfaced(o):
            appearance[v] = {"action": "invalidate", "why": "added: unknown surface, nothing to reuse" +
                             (f" (a duplicate of {o['uid_origin']})" if o.get("uid_origin") else "") +
                             ("; its uid comes from its name, so a renamed object looks like this too"
                              if o["uid_source"] == "name" else "")}
    for u, o in sorted(gone.items()):
        if surfaced(o):
            appearance[u] = {"action": "reuse", "archive": "allowed",
                             "why": "removed from the scene: what was observed of it stays true of it; archive is allowed"}

    paths = sorted(set(fa) | set(fb))
    lost = sorted(e["path"] for e in b.get("external") or [] if e.get("missing"))
    return {
        "schema": DIFF_SCHEMA, "from": a["snapshot_sha256"], "to": b["snapshot_sha256"],
        "objects": objects, "added": sorted(new), "removed": sorted(gone), "renamed": renamed,
        "camera": camera, "lights": lights == "changed", "world": world == "changed", "frames": frames,
        "resolution": resolution,
        "invalidates": {
            "package": {"channels": {c: "all" if causes else "none" for c in CHANNELS},
                        "cameras": cameras_stale, "animation": animation_stale, "scene_graph": graph_stale,
                        "reason": reason},
            "appearance": appearance},
        # beyond the contract's fields: what could not be compared, the same object under another uid, external files
        "unknown": {"objects": unknown, "camera": camera_unknown, "lights": lights == "unknown", "world": world == "unknown"},
        "rekeyed": rekeyed,
        "external": {"changed": [p for p in paths if p in fa and p in fb and fa[p] != fb[p]],
                     "added": [p for p in paths if p not in fa], "removed": [p for p in paths if p not in fb],
                     "missing": lost,
                     "note": "which objects a changed file reaches shows in their own hashes (a texture in "
                             "material_sha256, a linked mesh in geometry_sha256)"},
        "partial": {"from": "partial" in a, "to": "partial" in b, "same_scene_file": same_file},
    }


# ---- the diff with values (opencode.scene-diff/2) ---------------------------------------------------------------------------
EPS_M = 1e-6            # a translation or scale smaller than this is no change
EPS_DEG = 1e-4


def _dist(a, b):
    return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


def quat_angle_deg(a, b):
    """The angle of the rotation that takes orientation a to orientation b (quaternions w, x, y, z), in degrees."""
    import math
    na = sum(x * x for x in a) ** 0.5 or 1.0
    nb = sum(x * x for x in b) ** 0.5 or 1.0
    dot = abs(sum(x * y for x, y in zip(a, b)) / (na * nb))
    return math.degrees(2.0 * math.acos(min(1.0, dot)))


def _named_list_delta(a, b, key=0):
    """Two lists of rows, each row a list whose first entry is its name: added, removed, changed (same name, another
    row), and reordered when the names both have are in another order."""
    na, nb = [r[key] for r in a], [r[key] for r in b]
    ia, ib = {r[key]: r for r in a}, {r[key]: r for r in b}
    out = {"added": [n for n in nb if n not in ia], "removed": [n for n in na if n not in ib],
           "changed": [n for n in nb if n in ia and ia[n] != ib[n]]}
    if [n for n in na if n in ib] != [n for n in nb if n in ia]:
        out["reordered"] = True
    return out if any(out.values()) else None


def value_delta(va, vb, parent_a, parent_b):
    """What moved between two `values` records of one object, as numbers; {} when nothing did."""
    d = {}
    dist = _dist(va["translation"], vb["translation"])
    if dist > EPS_M:
        d["translation"] = {"from": va["translation"], "to": vb["translation"],
                            "delta": [round(y - x, 6) for x, y in zip(va["translation"], vb["translation"])], "distance": round(dist, 6)}
    angle = quat_angle_deg(va["rotation_quat"], vb["rotation_quat"])
    if angle > EPS_DEG:
        d["rotation"] = {"from_quat": va["rotation_quat"], "to_quat": vb["rotation_quat"], "angle_deg": round(angle, 4)}
    if _dist(va["scale"], vb["scale"]) > EPS_M:
        d["scale"] = {"from": va["scale"], "to": vb["scale"]}
    if parent_a != parent_b or va.get("parent_bone") != vb.get("parent_bone"):
        d["parent"] = {"from": parent_a, "to": parent_b,
                       **({"bone": {"from": va.get("parent_bone"), "to": vb.get("parent_bone")}}
                          if va.get("parent_bone") != vb.get("parent_bone") else {})}
    for key in ("modifiers", "constraints"):
        delta = _named_list_delta(va.get(key) or [], vb.get(key) or [])
        if delta:
            d[key] = delta
    ka, kb = va.get("keyframes"), vb.get("keyframes")
    if ka != kb:
        channels = _named_list_delta((ka or {}).get("channels") or [], (kb or {}).get("channels") or [])
        d["keyframes"] = {"from": {"count": ka["count"], "frame_range": ka["frame_range"]} if ka else None,
                          "to": {"count": kb["count"], "frame_range": kb["frame_range"]} if kb else None,
                          "channels": channels}
    if va.get("collections") != vb.get("collections"):
        d["collections"] = {"from": va.get("collections"), "to": vb.get("collections")}
    if va.get("hide") != vb.get("hide"):
        d["hidden"] = {"from": va.get("hide"), "to": vb.get("hide")}
    return d


def _flat(value, prefix=""):
    out = {}
    for k, v in (value or {}).items():
        if isinstance(v, dict):
            out.update(_flat(v, f"{prefix}{k}."))
        else:
            out[f"{prefix}{k}"] = v
    return out


def settings_delta(a, b):
    """{key: {from, to}} of two settings records (nested keys joined with a dot)."""
    fa, fb = _flat(a), _flat(b)
    return {k: {"from": fa.get(k), "to": fb.get(k)} for k in sorted(set(fa) | set(fb)) if fa.get(k) != fb.get(k)}


def diff2(a, b, link=None):
    """opencode.scene-diff/2 of two snapshots: diff()'s result under the new schema name, plus `values`,
    `camera_values`, `render`, `touched` and `link` (see the module docstring). Snapshots without values (schema /1)
    give the /1 content and say so in `values_known`."""
    out = diff(a, b)
    out["schema"] = DIFF_SCHEMA_2
    A, B = a["objects"], b["objects"]
    pairs = {u: u for u in A if u in B}
    pairs.update({r["from"]: r["to"] for r in out["rekeyed"]})
    known = all("values" in o for o in A.values()) and all("values" in o for o in B.values())
    values = {}
    if known:
        for u, v in sorted(pairs.items(), key=lambda p: p[1]):
            d = value_delta(A[u]["values"], B[v]["values"], pairs.get(A[u]["parent"], A[u]["parent"]), B[v]["parent"])
            if d:
                values[v] = {"name": B[v]["name"], **d}
                entry = out["objects"].setdefault(v, {"name": B[v]["name"], "changes": []})
                entry["changes"] += [k for k in ("modifiers", "constraints", "keyframes") if k in d and k not in entry["changes"]]
    ca, cb = (a.get("camera") or {}).get("values"), (b.get("camera") or {}).get("values")
    camera_values = None
    if ca or cb:
        camera_values = {"from_uid": (ca or {}).get("uid"), "to_uid": (cb or {}).get("uid"), "changed": {}, "pose": None}
        if ca and cb:
            lens = {k: v for k, v in ca.items() if k not in ("translation", "rotation_quat", "forward", "up", "uid", "name")}
            lens_b = {k: v for k, v in cb.items() if k not in ("translation", "rotation_quat", "forward", "up", "uid", "name")}
            camera_values["changed"] = settings_delta(lens, lens_b)
            dist, angle = _dist(ca["translation"], cb["translation"]), quat_angle_deg(ca["rotation_quat"], cb["rotation_quat"])
            if dist > EPS_M or angle > EPS_DEG:
                camera_values["pose"] = {"translation": {"from": ca["translation"], "to": cb["translation"], "distance": round(dist, 6)},
                                         "rotation": {"angle_deg": round(angle, 4)}}
        if not camera_values["changed"] and not camera_values["pose"] and camera_values["from_uid"] == camera_values["to_uid"]:
            camera_values = None
    render = settings_delta(a.get("render"), b.get("render")) if "render" in a and "render" in b else None
    frame = {"from": a["scene"].get("frame"), "to": b["scene"].get("frame")} if a["scene"].get("frame") != b["scene"].get("frame") else None
    touched = set(out["objects"]) | set(out["added"]) | set(out["removed"]) | set(values)
    if camera_values and camera_values["changed"] and camera_values["to_uid"] in B:
        touched.add(camera_values["to_uid"])        # its lens is the camera's, though no hash of the object holds it
    touched = sorted(touched)
    out.update({"values": values, "values_known": known, "camera_values": camera_values,
                "render": {"changed": render} if render is not None else None, "frame": frame,
                "touched": touched, "names": {u: (B.get(u) or A.get(u))["name"] for u in touched}, "link": link})
    return out


COMPACT = ("schema", "from", "to", "objects", "added", "removed", "renamed", "camera", "lights", "world", "frames", "resolution",
           "values", "values_known", "camera_values", "render", "frame", "touched", "names", "link")


def compact_diff(d):
    """What a step row keeps of a diff/2: what changed and by how much, without what that makes stale for a
    Geometry Package and the appearance memory (diff2 of the two snapshots gives those again). External files and
    what could not be compared stay when there is something to say."""
    out = {k: d.get(k) for k in COMPACT}
    ext = d.get("external") or {}
    if any(ext.get(k) for k in ("changed", "added", "removed", "missing")):
        out["external"] = {k: ext.get(k) for k in ("changed", "added", "removed", "missing")}
    unknown = d.get("unknown") or {}
    if unknown.get("objects") or unknown.get("camera") or unknown.get("lights") or unknown.get("world"):
        out["unknown"] = unknown
    if d.get("rekeyed"):
        out["rekeyed"] = d["rekeyed"]
    return out


def diff_differences(recorded, fresh):
    """Which fields of two compact diffs of what should be one change differ ([] when none): the link is not compared
    (it names the edit, not the scene)."""
    # compared as values, not as text: a record that passed through another JSON writer has 5 where this one writes 5.0
    keys = sorted((set(recorded) | set(fresh)) - {"link"})
    return [k for k in keys if recorded.get(k) != fresh.get(k)]


def snapshot_differences_v2(a, b):
    """snapshot_differences for snapshots that may carry values and render settings."""
    out = snapshot_differences(a, b)
    out += ["render"] * (a.get("render") != b.get("render"))
    return out


def outside_touch(d, touch):
    """The uids a diff/2 reached that a declared touch set does not allow ([] when the change stayed inside it)."""
    allowed = set(touch or [])
    return [u for u in d.get("touched") or [] if u not in allowed]


def main(argv):
    import argparse
    import sys
    ap = argparse.ArgumentParser(description="Scene diff of two scene snapshots: opencode.scene-diff/1, or /2 with --v2.")
    ap.add_argument("old", help="a scene_snapshot.json or a Geometry Package directory")
    ap.add_argument("new", help="a scene_snapshot.json or a Geometry Package directory")
    ap.add_argument("--out", help="write the diff here instead of stdout")
    ap.add_argument("--v2", action="store_true", help="opencode.scene-diff/2: with value deltas when the snapshots carry values")
    a = ap.parse_args(argv)
    try:
        result = (diff2 if a.v2 else diff)(load(a.old), load(a.new))
    except (OSError, ValueError, KeyError) as error:
        print(f"scene diff refused: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    text = json.dumps(result, indent=1, ensure_ascii=False) + "\n"
    if a.out:
        with open(a.out, "w") as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    import sys
    raise SystemExit(main(sys.argv[1:]))
