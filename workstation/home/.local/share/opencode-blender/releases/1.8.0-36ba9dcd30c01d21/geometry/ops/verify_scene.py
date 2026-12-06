"""The external verifier: every quality gate recomputed from a saved scene and its spec, from files only (2026-11-12,
the user: "不得仅凭 Agent 自己宣称成功，必须使用外部可复现的验证脚本检查结果"). No bridge, no GUI, no agent: Blender opens the
file, gates.py measures it, the report says what holds.

  blender -b final.blend --factory-startup --python ops/verify_scene.py -- --spec spec.json --out report.json
                                     [--gates object,geometry,camera,animation,output] [--package DIR] [--addon DIR]

The report is gates.run's result: per gate {gate, stage, scene_snapshot, pass, checks[{key, pass, measure, objects[uid],
evidence, say, repair?}], coverage} and the same as acceptance signals. Nothing is written but the report.
Exit 0: every gate passes. 1: a check fails. 3: nothing fails but something could not be measured. 2: could not run.
"""
import argparse
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def main(argv):
    ap = argparse.ArgumentParser(description="Recompute the quality gates of the opened .blend against a gate spec.")
    ap.add_argument("--spec", help="opencode.gate-spec/1 JSON; without it only what needs no spec is checked")
    ap.add_argument("--out", help="write the report here")
    ap.add_argument("--gates", help="comma-separated subset of: object, geometry, camera, animation, output")
    ap.add_argument("--package", help="a Geometry Package directory: its validation becomes the output gate's output.package check")
    ap.add_argument("--addon", default=os.path.join(HERE, "..", "source", "blender", "addon", "opencode_blender_bridge"))
    a = ap.parse_args(argv)
    path = os.path.join(os.path.abspath(a.addon), "gates.py")
    s = importlib.util.spec_from_file_location("opencode_blender_gates", path)
    gates = importlib.util.module_from_spec(s)
    sys.modules["opencode_blender_gates"] = gates
    s.loader.exec_module(gates)
    spec = {}
    if a.spec:
        with open(a.spec) as f:
            spec = json.load(f)
    if a.package:
        spec.setdefault("output", {})["package"] = os.path.abspath(a.package)
    result = gates.run(spec, [g.strip() for g in a.gates.split(",") if g.strip()] if a.gates else None)
    result["verifier"] = {"script": os.path.abspath(__file__), "spec": os.path.abspath(a.spec) if a.spec else None, "gates_py": path}
    if a.out:
        with open(a.out, "w") as f:
            json.dump(result, f, indent=1, default=str)
    print("VERIFY_SCENE " + json.dumps({"pass": result["pass"], "failed": result["failed"], "snapshot": result["scene_snapshot"][:12],
                                        "gates": {g["gate"]: g["pass"] for g in result["gates"]}}), flush=True)
    return 0 if result["pass"] is True else 1 if result["pass"] is False else 3


if __name__ == "__main__":
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    try:
        code = main(argv)
    except Exception as error:      # a verifier that cannot run did not verify
        import traceback
        traceback.print_exc()
        print(f"VERIFY_SCENE could not run: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        code = 2
    sys.stdout.flush()
    os._exit(code)      # Blender's own exit code is 0 whatever a script returns
