"""Is what the step history recorded true of the files? For every step of a state directory that recorded a scene diff
(opencode.scene-diff/2), open the step's checkpoint and the checkpoint of the step it was diffed against, read both
again and recompute the diff: it must equal the recorded one, and each file must read back as the snapshot recorded
for it. From files only: no bridge, no GUI, nothing written but the report.

  blender -b --factory-startup --python ops/step_diff_check.py -- --state DIR [--step N ...] [--out report.json]
                                                                  [--addon .../opencode_blender_bridge]

Exit 0: every checked step is consistent. 1: at least one is not (the report names the fields). 2: nothing could be
checked (no such state, no step with a diff and both checkpoints).
"""
import argparse
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def load(addon, name):
    s = importlib.util.spec_from_file_location("opencode_blender_" + name, os.path.join(addon, name + ".py"))
    m = importlib.util.module_from_spec(s)
    sys.modules["opencode_blender_" + name] = m
    s.loader.exec_module(m)
    return m


def main(argv):
    ap = argparse.ArgumentParser(description="Recompute recorded step diffs from their checkpoint files.")
    ap.add_argument("--state", required=True, help="the add-on's state directory (steps.jsonl, steps/)")
    ap.add_argument("--step", type=int, action="append", help="only this step (repeatable); default: every step with a diff")
    ap.add_argument("--out")
    ap.add_argument("--addon", default=os.path.join(HERE, "..", "source", "blender", "addon", "opencode_blender_bridge"))
    a = ap.parse_args(argv)
    ss = load(os.path.abspath(a.addon), "scene_state")
    rows = {}
    try:
        with open(os.path.join(a.state, "steps.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and "step" in row:
                    rows[int(row["step"])] = {**rows.get(int(row["step"]), {}), **row}
    except OSError as error:
        print(f"step diff check: {error}", file=sys.stderr)
        return 2
    checked, skipped = [], []
    for n in sorted(rows):
        r = rows[n]
        if a.step and n not in a.step:
            continue
        base = rows.get(r.get("diff_base")) if r.get("diff_base") else None
        cp, bcp = r.get("checkpoint"), (base or {}).get("checkpoint")
        if not r.get("diff_from_prev") or base is None:
            if a.step:
                skipped.append({"step": n, "why": "it recorded no diff from an earlier step"})
            continue
        if not cp or not bcp or not os.path.isfile(cp["path"]) or not os.path.isfile(bcp["path"]):
            skipped.append({"step": n, "why": "a checkpoint file is gone (pruned)"})
            continue
        res = ss.check_steps({"from_blend": bcp["path"], "to_blend": cp["path"], "recorded": r["diff_from_prev"],
                              "snapshots": {"from": base.get("snapshot_sha256"), "to": r.get("snapshot_sha256")},
                              "origin_dir": os.path.dirname(r["file"]) if r.get("file") else None})
        checked.append({"step": n, "diff_base": base["step"], "txn": r.get("txn"), "consistent": res["consistent"],
                        "problems": res["problems"], "touched": len(res["recomputed"]["touched"]),
                        "snapshot_sha256": res["to"]["snapshot_sha256"]})
    report = {"schema": "opencode.scene-diff-check/1", "state": os.path.abspath(a.state), "checked": checked, "skipped": skipped,
              "consistent": bool(checked) and all(c["consistent"] for c in checked),
              "inconsistent": [c["step"] for c in checked if not c["consistent"]]}
    text = json.dumps(report, indent=1) + "\n"
    if a.out:
        with open(a.out, "w") as f:
            f.write(text)
    print("STEP_DIFF_CHECK " + json.dumps({k: report[k] for k in ("consistent", "inconsistent")} | {"checked": len(checked), "skipped": len(skipped)}), flush=True)
    return 2 if not checked else 0 if report["consistent"] else 1


if __name__ == "__main__":
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    code = main(argv)
    sys.stdout.flush()
    os._exit(code)      # Blender's own exit code is 0 whatever a script returns
