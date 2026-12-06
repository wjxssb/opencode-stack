"""Pick the utterances for the term-recall measurement on public mixed speech.

An utterance qualifies when its reference is Mandarin with embedded English
content words. Its "terms" are those words. With the context feature on, the
model is given the user's glossary (about 60 terms, none of which occur in
this data: they act as distractors) plus the utterance's own terms, the way a
personal glossary contains what its owner says.

    python -m eval.build_terms --root ROOT ascend csdialogue
"""
from __future__ import annotations

import argparse
import json
import os
import random

from eval.normalize import is_cjk, normalize

SEED = 20261112
STOP = set("""
that this with have from they will would there their what about which when your said them then than been were
some into just like also very much more most only over such even back well here does done know yeah okay because
really actually maybe think going want need make made take come came good time yes right mean thing things
kind sort stuff people something anything everything could should those these being where after before other
still every always never again sure true false nice cool wait look feel felt sometimes anyway basically
""".split())


def glossary(path: str | None = None) -> list[str]:
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "glossary.txt")
    with open(path, encoding="utf-8") as handle:
        return [line.strip() for line in handle if line.strip() and not line.startswith("#")]


def terms_of(ref: str) -> list[str]:
    tokens = normalize(ref, numbers=False).split()
    cjk = sum(1 for t in tokens if is_cjk(t[0]))
    words = [t for t in tokens if not is_cjk(t[0])]
    if cjk < 4 or not words:
        return []
    out = []
    for word in words:
        if len(word) >= 4 and word.isalpha() and word not in STOP and word not in out:
            out.append(word)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--per-set", type=int, default=400)
    ap.add_argument("sets", nargs="+")
    args = ap.parse_args()
    plan = {"glossary": glossary(), "sets": {}}
    for name in args.sets:
        with open(os.path.join(args.root, "data", name, "manifest.jsonl"), encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle]
        found = {row["id"]: terms_of(row["ref"]) for row in rows}
        found = {key: value for key, value in found.items() if value}
        keys = sorted(found)
        if len(keys) > args.per_set:
            keys = sorted(random.Random(SEED).sample(keys, args.per_set))
        plan["sets"][name] = {key: found[key] for key in keys}
        print(name, len(keys), "utterances,", sum(len(found[k]) for k in keys), "terms")
    os.makedirs(os.path.join(args.root, "data", "terms"), exist_ok=True)
    with open(os.path.join(args.root, "data", "terms", "terms.json"), "w", encoding="utf-8") as handle:
        json.dump(plan, handle, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
