"""Score everything under ROOT/eval/results into one table.

    python -m eval.score --root ROOT [--md OUT.md] [--json OUT.json]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
from typing import Any

from eval.metrics import ErrorRate, TermRecall
from eval.normalize import tokens_char, tokens_mixed, tokens_word

METRIC = {"aishell1": ("CER", tokens_char), "fleurs-cmn": ("CER", tokens_char),
          "librispeech-test-other": ("WER", tokens_word), "ascend": ("MER", tokens_mixed),
          "csdialogue": ("MER", tokens_mixed)}

try:  # Whisper likes traditional characters; fold both sides to simplified
    from opencc import OpenCC

    _T2S = OpenCC("t2s").convert
except Exception:  # noqa: BLE001
    _T2S = None


def fold(text: str) -> str:
    return _T2S(text) if _T2S else text


def read_jsonl(path: str) -> list[dict[str, Any]]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def score_dir(root: str, folder: str, manifests: dict[str, dict[str, dict]], plan: dict[str, Any] | None) -> dict[str, Any]:
    with open(os.path.join(folder, "summary.json"), encoding="utf-8") as handle:
        summary = json.load(handle)
    tag = os.path.basename(folder)[len(f"{summary['model']}-{summary['dtype']}"):].lstrip("-")
    out: dict[str, Any] = {"model": summary["model"], "dtype": summary["dtype"], "tag": tag, "summary": summary, "sets": {}}
    total_utts = failures = loops = empties = empties_long = 0
    audio_s = decode_s = 0.0
    for path in sorted(glob.glob(os.path.join(folder, "hyp-*.jsonl"))):
        label = os.path.basename(path)[4:-6]
        name = next((n for n in sorted(METRIC, key=len, reverse=True) if label.startswith(n)), None)
        if name is None:
            continue
        variant = label[len(name) + 1:] or "plain"
        metric, tokenizer = METRIC[name]
        refs = manifests[name]
        rate = ErrorRate()
        by_tag: dict[str, ErrorRate] = {}
        rows = read_jsonl(path)
        for row in rows:
            item = refs[row["id"]]
            ref, hyp = tokenizer(fold(item["ref"])), tokenizer(fold(row["hyp"]))
            rate.add(ref, hyp)
            if name == "ascend":
                by_tag.setdefault(item["tags"][0], ErrorRate()).add(ref, hyp)
            if variant == "plain":
                total_utts += 1
                failures += "EXCEPTION" in row["flags"]
                loops += "SUPPRESSED_REPETITION" in row["flags"]
                empties += bool(ref) and not hyp
                empties_long += len(ref) >= 5 and not hyp
                audio_s += row["dur"]
                decode_s += row["ms"] / 1000
        entry: dict[str, Any] = {"metric": metric, **rate.as_dict()}
        if by_tag:
            entry["by_language"] = {tag: r.as_dict() for tag, r in sorted(by_tag.items())}
        out["sets"].setdefault(name, {})[variant] = entry
    # A failure is a decode that broke: an exception, a looping output, or nothing
    # at all for an utterance of five or more units. An empty answer to a one-word
    # clip ("嗯") is a recognition error and is already in the error rate.
    out["reliability"] = {"utterances": total_utts, "exceptions": failures, "looping_outputs_cut": loops,
                          "empty_on_speech": empties, "empty_on_speech_5_units_or_more": empties_long,
                          "failures": failures + loops + empties_long}
    out["rtf"] = round(decode_s / audio_s, 4) if audio_s else None
    out["audio_hours"] = round(audio_s / 3600, 2)
    # terms: the same utterances with and without the vocabulary list
    if plan:
        terms: dict[str, Any] = {}
        for name, per_utt in plan["sets"].items():
            plain = {r["id"]: r for r in read_jsonl(os.path.join(folder, f"hyp-{name}.jsonl"))}
            plain.update({r["id"]: r for r in read_jsonl(os.path.join(folder, f"hyp-{name}-plain-terms.jsonl"))})
            vocab = {r["id"]: r for r in read_jsonl(os.path.join(folder, f"hyp-{name}-vocab.jsonl"))}
            # paired: when a list pass exists, both sides are scored on the utterances it covers
            common = set(per_utt) & set(plain) & (set(vocab) if vocab else set(plain))
            for label, hyps in (("without", plain), ("with", vocab)):
                recall, mixed = TermRecall(), ErrorRate()
                inserted = 0
                for key, own in per_utt.items():
                    if key not in hyps or key not in common:
                        continue
                    ref, hyp = fold(manifests[name][key]["ref"]), fold(hyps[key]["hyp"])
                    recall.add(ref, hyp, own)
                    probe = TermRecall()
                    probe.add(ref, hyp, plan["glossary"])
                    inserted += probe.false_insertions
                    mixed.add(tokens_mixed(ref), tokens_mixed(hyp))
                if recall.utterances:
                    terms.setdefault(name, {})[label] = {**recall.as_dict(), "glossary_terms_invented": inserted,
                                                         "mer": round(mixed.rate * 100, 2)}
        out["terms"] = terms
    # non-speech clips: anything but empty output is invented text
    rows = read_jsonl(os.path.join(folder, "hyp-nonspeech.jsonl"))
    if rows:
        by_kind: dict[str, list[int]] = {}
        for row in rows:
            kind = manifests["nonspeech"][row["id"]]["tags"][0]
            stats = by_kind.setdefault(kind, [0, 0])
            stats[0] += 1
            stats[1] += bool(row["hyp"].strip())
        out["nonspeech"] = {"clips": len(rows), "invented_text": sum(v[1] for v in by_kind.values()),
                            "by_kind": {k: {"clips": v[0], "invented_text": v[1]} for k, v in sorted(by_kind.items())}}
    rows = read_jsonl(os.path.join(folder, "hyp-nonspeech-vocab.jsonl"))
    if rows and plan:
        from eval.metrics import contains_term

        leaked = sum(1 for row in rows if any(contains_term(row["hyp"], term) for term in plan["glossary"]))
        out["nonspeech_with_vocabulary"] = {"clips": len(rows), "invented_text": sum(bool(r["hyp"].strip()) for r in rows),
                                            "clips_with_a_glossary_term": leaked}
    return out


def table(results: list[dict[str, Any]]) -> str:
    def cell(result: dict, name: str, variant: str = "plain") -> str:
        entry = result["sets"].get(name, {}).get(variant)
        return f"{entry['rate']:.2f} ({entry['utterances']})" if entry else "–"

    lines = ["| model | dtype | AISHELL-1 CER | FLEURS-cmn CER | LibriSpeech-other WER | ASCEND MER (zh hint) | ASCEND MER (auto) | CS-Dialogue MER | failures / utts | RTF | p95 10 s (ms) | VRAM peak (MiB) | load warm (s) |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        s = r["summary"]
        speed = (s.get("speed") or {}).get("clips", {}).get("10s", {})
        vram = (s.get("vram_peak_mib") or {}).get("nvidia_smi_process") or s.get("rss_peak_mib")
        rel = r["reliability"]
        lines.append("| " + " | ".join([
            r["model"], r["dtype"], cell(r, "aishell1"), cell(r, "fleurs-cmn"), cell(r, "librispeech-test-other"),
            cell(r, "ascend"), cell(r, "ascend", "auto"), cell(r, "csdialogue"),
            f"{rel['failures']} / {rel['utterances']}", str(r["rtf"]), str(speed.get("p95_ms", "–")),
            str(vram or "–"), str(s.get("load_warm_s", "–"))]) + " |")
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--md")
    ap.add_argument("--json")
    args = ap.parse_args()
    manifests: dict[str, dict[str, dict]] = {}
    for path in glob.glob(os.path.join(args.root, "data", "*", "manifest.jsonl")):
        manifests[os.path.basename(os.path.dirname(path))] = {row["id"]: row for row in read_jsonl(path)}
    plan_path = os.path.join(args.root, "data", "terms", "terms.json")
    plan = json.load(open(plan_path, encoding="utf-8")) if os.path.exists(plan_path) else None
    results = []
    for folder in sorted(glob.glob(os.path.join(args.root, "eval", "results", "*"))):
        if os.path.exists(os.path.join(folder, "summary.json")):
            results.append(score_dir(args.root, folder, manifests, plan))
    text = table(results)
    print(text)
    print("traditional-to-simplified folding:", "on" if _T2S else "OFF (opencc missing)")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(results, handle, ensure_ascii=False, indent=1)
    if args.md:
        with open(args.md, "w", encoding="utf-8") as handle:
            handle.write(text)


if __name__ == "__main__":
    main()
