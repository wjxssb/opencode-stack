"""Is the difference between two candidates on a set more than chance?

    python -m eval.compare --root ROOT A-float16 B-float16 ascend csdialogue

Paired bootstrap over utterances (both candidates decoded the same clips):
resample the utterances 2,000 times, recompute the pooled error rate of each
candidate, and report the 95 % interval of the difference A - B and how often
A was lower.
"""
from __future__ import annotations

import argparse
import json
import os
import random

from eval.metrics import edit_counts
from eval.score import METRIC, fold, read_jsonl


def errors(root: str, folder: str, name: str, manifest: dict[str, dict]) -> dict[str, tuple[int, int]]:
    _metric, tokenizer = METRIC[name]
    out = {}
    for row in read_jsonl(os.path.join(root, "eval", "results", folder, f"hyp-{name}.jsonl")):
        ref, hyp = tokenizer(fold(manifest[row["id"]]["ref"])), tokenizer(fold(row["hyp"]))
        out[row["id"]] = (sum(edit_counts(ref, hyp)), len(ref))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("sets", nargs="+")
    ap.add_argument("--repeats", type=int, default=2000)
    args = ap.parse_args()
    pairs: list[tuple[int, int, int]] = []  # errors A, errors B, units
    report = {"a": args.a, "b": args.b, "sets": {}}

    def stats(rows: list[tuple[int, int, int]]) -> dict:
        rng = random.Random(20261112)
        units = sum(r[2] for r in rows)
        base_a, base_b = sum(r[0] for r in rows) / units, sum(r[1] for r in rows) / units
        diffs, wins = [], 0
        for _ in range(args.repeats):
            sample = [rows[rng.randrange(len(rows))] for _ in rows]
            total = sum(r[2] for r in sample) or 1
            diff = (sum(r[0] for r in sample) - sum(r[1] for r in sample)) / total
            diffs.append(diff)
            wins += diff < 0
        diffs.sort()
        return {"utterances": len(rows), "a_rate": round(100 * base_a, 2), "b_rate": round(100 * base_b, 2),
                "difference": round(100 * (base_a - base_b), 2),
                "ci95": [round(100 * diffs[int(0.025 * len(diffs))], 2), round(100 * diffs[int(0.975 * len(diffs)) - 1], 2)],
                "a_lower_in": round(wins / args.repeats, 3)}

    for name in args.sets:
        with open(os.path.join(args.root, "data", name, "manifest.jsonl"), encoding="utf-8") as handle:
            manifest = {json.loads(line)["id"]: json.loads(line) for line in handle}
        a, b = errors(args.root, args.a, name, manifest), errors(args.root, args.b, name, manifest)
        rows = [(a[key][0], b[key][0], a[key][1]) for key in sorted(set(a) & set(b))]
        if rows:
            report["sets"][name] = stats(rows)
            pairs += rows
    if len(report["sets"]) > 1:
        report["pooled"] = stats(pairs)
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
