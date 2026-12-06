"""Is every exact string in L0 found? Sampled from the records themselves, through the real lookup and its fences.

  engmem --config <bank config.json> exact-coverage --out <report.json> [--samples 300] [--seed 7]

For each sampled record eligible to be shown: identifiers its text holds, and arbitrary stretches of it. Each must come back
counted and the record reachable by paging. A miss says at which step. Read-only.
"""
from __future__ import annotations

from collections import Counter
import json
import random
import re
import time

from . import config as C
from .l1 import exact_terms, record_text
from .l1 import indexable
from .retrieval import Router, _CITABLE_EXACT, _dependency_eligible
from .scope import Scope
from .store import Store

_STRETCH = (12, 40)


def _strings(text, rng):
    named = [term for term in exact_terms(text[:20000]) if " " not in term]
    picks = [("named", term) for term in rng.sample(named, min(2, len(named)))]
    # A stretch of its own text: whatever it holds, wherever it is, up to the first and past the last excerpt limit.
    if len(text) >= 40:
        for _ in range(2):
            size = rng.randint(*_STRETCH)
            at = rng.randrange(0, len(text) - size)
            stretch = text[at:at + size].strip()
            if len(stretch) >= 12 and "\"" not in stretch:
                picks.append(("stretch", stretch))
    return picks


def run(cfg, *, samples=300, seed=7, engine=None):
    from .tokens import TokenCounter
    rng = random.Random(seed)
    store = Store(C.state_path(cfg, "store.db"), readonly=True)
    router = Router(cfg, store, engine, TokenCounter(cfg["opencode"]["tokenizer_config"]))
    at = time.time()
    current = {row[0]: json.loads(row[1]) for row in store.q("SELECT session_id,scope_json FROM admission WHERE state='CURRENT'")}
    rows = store.q("SELECT evidence_id,session_id FROM evidence ORDER BY rowid")
    rng.shuffle(rows := [tuple(row) for row in rows])
    report = {"schema": "engmem.exact-coverage/1", "samples_wanted": samples, "strings": 0, "found": 0, "misses": [], "by_kind": Counter(), "ms": []}
    tested = 0
    for evidence_id, session in rows:
        if tested >= samples:
            break
        if session not in current:
            continue
        scope_dict = current[session]
        scope = Scope(**scope_dict, project_label=scope_dict.get("project_id", ""))
        record = store.get(evidence_id)
        if not record or not indexable(record) or not _dependency_eligible(record, scope, at) or not (record.get("independent") or record["evidence_class"] in _CITABLE_EXACT):
            continue
        if store.tombstoned([evidence_id, "session:" + session]) or not store.live_at(evidence_id, at):
            continue
        text = record_text(record)
        strings = _strings(text, rng)
        if not strings:
            continue
        tested += 1
        for kind, string in strings:
            report["strings"] += 1
            began = time.monotonic()
            asked = f'"{string}"' if kind == "named" and "\"" not in string else string
            summary, step, page, reached = None, "extract" if kind == "named" and not {string.lower(), asked.lower()} & {t.lower() for t in exact_terms(string) + exact_terms(asked)} else "index", 0, False
            while step != "extract":
                summaries, items = router.exact_lookup(scope, "", at, session="ses_exact_coverage_probe", mode="manual", cap=10000, page=page, named=[string])
                summary = summaries[0] if summaries else None
                if summary is None or not summary.get("total"):
                    break
                step = "page"
                if any(item["source_ids"] == [evidence_id] for item, _ in items):
                    reached = True
                    break
                following = summary["_end"]
                if following >= summary["_total"]:
                    break
                page = following
            report["ms"].append(round((time.monotonic() - began) * 1000, 1))
            if reached:
                report["found"] += 1
                report["by_kind"][kind] += 1
            else:
                report["misses"].append({"evidence": evidence_id[:15], "class": record["evidence_class"], "kind": kind, "step": step, "total": (summary or {}).get("total"), "length": len(string)})
    report["records"] = tested
    report["coverage"] = round(report["found"] / report["strings"], 5) if report["strings"] else None
    ms = sorted(report.pop("ms"))
    report["ms_p50"], report["ms_p95"] = (ms[len(ms) // 2], ms[int(len(ms) * .95)]) if ms else (None, None)
    report["by_kind"] = dict(report["by_kind"])
    store.close()
    router.pool.shutdown(wait=False)
    return report


def main(cfg, args):
    report = run(cfg, samples=args.samples, seed=args.seed)
    with open(args.out, "w") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in report.items() if k != "misses"}, ensure_ascii=False), "misses", len(report["misses"]))
