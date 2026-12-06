#!/usr/bin/env python3
"""What changed between two scenes and what that makes stale: two scene snapshots (scene_snapshot.json files, or
Geometry Package directories; a package written before schema 1.2 is read as the partial snapshot its records give)
in, an opencode.scene-diff/1 JSON out. Plain python3: no Blender, no numpy.

  python3 ops/scene_diff.py FROM TO [--out diff.json] [--v2]

--v2 gives opencode.scene-diff/2: the same content plus, for snapshots that carry values (a history step's
<…>.state.json, opencode.scene-snapshot/2), how much each object moved, turned and scaled, modifier, constraint and
keyframe changes, the camera's values, the render settings and the uids the change touched.

Exit 0 with the diff, 2 when an input cannot be read or its hash does not match its content.
"""
import importlib.util
import os
import sys

_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "source", "blender", "addon",
                     "opencode_blender_bridge", "scene_identity.py")
_spec = importlib.util.spec_from_file_location("opencode_scene_identity", _path)
scene_identity = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scene_identity)

if __name__ == "__main__":
    raise SystemExit(scene_identity.main(sys.argv[1:]))
