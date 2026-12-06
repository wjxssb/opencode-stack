"""Does Qwen3-ForcedAligner-0.6B improve what the user sees? Measured offline on a
recorded GPU-partials run (eval/onset_eval.py), on the GPU, with the card guarded.

    python -m eval.aligner_eval --root ROOT --dir DATA/onset --label after-gpu-partials [--fp32-check 40]

The aligner gives a start and end time to every unit of a given transcript; it
does not produce or change text. So the recognised text (finals, partials) is the
same with and without it; what it can change is (1) which part of a partial is
shown as committed, by a time rule: a unit is committed once its aligned end lies
more than X ms before the newest audio, and (2) what we learn about the start of
segments (is the first word at the very edge of the segment, i.e. possibly cut?).

For each commit rule (the daemon's two-decode rule from the recorded `stable`
field; time rules X = 240/400/640/960 ms; and both together) it reports:
- committed units per partial, their error against the reference prefix;
- flicker: committed units that the final then has differently (a committed word
  that changes later), as a share of committed units;
- time to commit: from the moment a unit's speech ends (its aligned end in the
  final) to the first partial that commits it (or the final, if none does).
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time

import numpy as np
import soundfile as sf

from eval import gpu
from eval.normalize import tokens_mixed
from eval.onset_eval import prefix_errors

RULES_MS = (240, 400, 640, 960)


class Aligner:
    def __init__(self, model_dir: str, dtype: str):
        import torch
        from transformers import AutoModelForTokenClassification, AutoProcessor
        from transformers.utils import logging as hf_logging

        hf_logging.set_verbosity_error()
        self.torch = torch
        self.dtype = {"float16": torch.float16, "float32": torch.float32}[dtype]
        self.processor = AutoProcessor.from_pretrained(model_dir, local_files_only=True)
        self.model = AutoModelForTokenClassification.from_pretrained(model_dir, dtype=self.dtype, local_files_only=True)
        self.model.to("cuda").eval()

    def align(self, audio: np.ndarray, text: str) -> list[dict]:
        torch = self.torch
        if not text.strip():
            return []
        inputs, word_lists = self.processor.prepare_forced_aligner_inputs(audio=[audio], transcript=[text], language=["Chinese"])
        inputs = inputs.to("cuda", self.dtype)
        with torch.inference_mode():
            logits = self.model(**inputs).logits
        if not torch.isfinite(logits.float()).all():
            raise FloatingPointError("non-finite logits")
        out = self.processor.decode_forced_alignment(logits=logits, input_ids=inputs["input_ids"], word_lists=word_lists,
                                                     timestamp_token_id=self.model.config.timestamp_token_id)[0]
        return [{"text": w["text"], "start": float(w["start_time"]) * 1000, "end": float(w["end_time"]) * 1000} for w in out]


def char_ends(text: str, words: list[dict]) -> list[int]:
    """For each aligned word, the character offset in `text` just after it."""
    ends, cursor = [], 0
    low = text.lower()
    for w in words:
        at = low.find(w["text"].lower(), cursor)
        if at < 0:
            ends.append(cursor)
            continue
        cursor = at + len(w["text"])
        ends.append(cursor)
    return ends


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--dtype", default="float16")
    ap.add_argument("--fp32-check", type=int, default=40)
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-partials", action="store_true")
    args = ap.parse_args()
    os.makedirs(os.path.join(args.root, "logs", "thermal"), exist_ok=True)
    guard = gpu.Guard(os.path.join(args.root, "logs", "thermal", "aligner.csv"), "aligner")
    first = guard.read_once("start")
    if first is None or (first["temp_c"] or 0) > 60:
        print("card not ready", first)
        return gpu.EX_HOT
    guard.start()
    import torch

    torch.cuda.set_per_process_memory_fraction(0.5, 0)
    plan = {p["passage"]: p for p in json.load(open(os.path.join(args.dir, "plan.json"), encoding="utf-8"))}
    run = json.load(open(os.path.join(args.dir, f"run-{args.label}.json"), encoding="utf-8"))
    report: dict = {"label": args.label, "dtype": args.dtype}
    before = torch.cuda.memory_allocated()
    t0 = time.monotonic()
    aligner = Aligner(os.path.join(args.root, "models", "qwen3-forced-aligner-0.6b"), args.dtype)
    torch.cuda.synchronize()
    report["load_s"] = round(time.monotonic() - t0, 2)
    report["weights_mib"] = (torch.cuda.memory_allocated() - before) >> 20
    latencies: dict[str, list[float]] = {"partial": [], "final": []}
    segs = []   # per segment: final + partials with alignments
    for record in run["passages"]:
        if guard.hot or guard.lost:
            break
        spec = plan[record["passage"]]
        audio, _ = sf.read(os.path.join(args.dir, record["passage"] + ".wav"), dtype="float32")
        finals = {e["segment"]: e for e in record["events"] if e["type"] == "final"}
        for index, final in finals.items():
            owner, best = None, 0
            for k, u in enumerate(spec["utterances"]):
                overlap = min(final["end_ms"], u["end_ms"]) - max(final["start_ms"], u["start_ms"])
                if overlap > best:
                    best, owner = overlap, k
            if owner is None or not final["text"]:
                continue
            start = final["start_ms"]
            seg_audio = audio[start * 16:final["end_ms"] * 16]
            t = time.monotonic()
            fw = aligner.align(seg_audio, final["text"])
            torch.cuda.synchronize()
            latencies["final"].append((time.monotonic() - t) * 1000)
            item = {"passage": record["passage"], "segment": index, "start_ms": start, "end_ms": final["end_ms"],
                    "final": final["text"], "final_words": fw, "final_t_ms": final["t_ms"],
                    "ref": spec["utterances"][owner]["ref"], "utt_start_ms": spec["utterances"][owner]["start_ms"],
                    "partials": []}
            for e in record["events"]:
                if args.no_partials or e["type"] != "partial" or e["segment"] != index or not e["text"]:
                    continue
                t = time.monotonic()
                pw = aligner.align(audio[start * 16:e["audio_ms"] * 16], e["text"])
                torch.cuda.synchronize()
                latencies["partial"].append((time.monotonic() - t) * 1000)
                item["partials"].append({"text": e["text"], "stable": e.get("stable") or "", "audio_ms": e["audio_ms"],
                                         "words": pw})
            segs.append(item)
    report["thermal"] = guard.summary()
    report["vram_peak_mib"] = {"allocated": torch.cuda.max_memory_allocated() >> 20,
                               "reserved": torch.cuda.max_memory_reserved() >> 20, "nvidia_smi_process": gpu.own_used_mib()}
    report["align_ms"] = {k: {"n": len(v), "p50": round(statistics.median(v)), "p95": round(sorted(v)[int(.95 * (len(v) - 1))])}
                          for k, v in latencies.items() if v}
    # FP32 check of the FP16 timestamps on a few segments
    if args.dtype == "float16" and args.fp32_check and not guard.hot:
        del aligner
        torch.cuda.empty_cache()
        ref32 = Aligner(os.path.join(args.root, "models", "qwen3-forced-aligner-0.6b"), "float32")
        diffs = []
        for item in segs[:args.fp32_check]:
            audio, _ = sf.read(os.path.join(args.dir, item["passage"] + ".wav"), dtype="float32")
            w32 = ref32.align(audio[item["start_ms"] * 16:item["end_ms"] * 16], item["final"])
            for a, b in zip(item["final_words"], w32):
                diffs += [abs(a["start"] - b["start"]), abs(a["end"] - b["end"])]
        report["fp16_vs_fp32_ms"] = {"n": len(diffs), "mean": round(statistics.mean(diffs), 1),
                                     "p95": round(sorted(diffs)[int(.95 * (len(diffs) - 1))]), "max": round(max(diffs)),
                                     "exactly_equal": round(sum(d == 0 for d in diffs) / len(diffs), 3)}
        report["vram_peak_fp32_mib"] = torch.cuda.max_memory_reserved() >> 20
    guard.stop()
    guard.read_once("end")
    report["thermal"] = guard.summary()

    # (c) where the first word lies inside its segment
    onsets = [it["final_words"][0]["start"] for it in segs if it["final_words"]]
    report["first_word_start_in_segment_ms"] = {
        "n": len(onsets), "p5": round(sorted(onsets)[len(onsets) // 20]), "p25": round(sorted(onsets)[len(onsets) // 4]),
        "median": round(statistics.median(onsets)), "at_most_40": sum(o <= 40 for o in onsets),
        "at_most_80": sum(o <= 80 for o in onsets)}

    report["segments_starting_with_speech"] = [
        {"passage": it["passage"], "segment": it["segment"], "segment_start_ms": it["start_ms"],
         "first_word_ms": round(it["final_words"][0]["start"]), "first_word": it["final_words"][0]["text"],
         "previous_audio_ms": it["start_ms"] - max([0] + [o["end_ms"] for o in segs if o["passage"] == it["passage"] and o["end_ms"] <= it["start_ms"]])}
        for it in segs if it["final_words"] and it["final_words"][0]["start"] <= 80]

    # (b) commit rules
    def committed(p: dict, rule: str) -> str:
        if rule == "two-decode":
            return p["stable"]
        x = int(rule.split("+")[0][5:])
        now = p["audio_ms"] - it_start[0]
        ends = char_ends(p["text"], p["words"])
        cut = 0
        for w, e in zip(p["words"], ends):
            if w["end"] <= now - x:
                cut = e
            else:
                break
        text = p["text"][:cut]
        if rule.endswith("+two-decode"):   # both rules must agree: the common prefix
            common = os.path.commonprefix([text, p["stable"]])
            text = common
        return text

    rules = ["two-decode"] + [f"time-{x}" for x in RULES_MS] + [f"time-{x}+two-decode" for x in RULES_MS]
    results = {}
    it_start = [0]
    for rule in rules:
        c_units = c_err = flicker = 0
        waits = []
        per_partial = []
        for it in segs:
            it_start[0] = it["start_ms"]
            ref = tokens_mixed(it["ref"])
            final_tokens = tokens_mixed(it["final"])
            commit_time: dict[int, float] = {}
            for p in it["partials"]:
                ctoks = tokens_mixed(committed(p, rule))
                per_partial.append(len(ctoks))
                if not ctoks:
                    continue
                c_units += len(ctoks)
                c_err += prefix_errors(ctoks, ref)
                bad = prefix_errors(ctoks, final_tokens)
                flicker += bad
                if bad == 0:
                    for i in range(len(ctoks)):
                        commit_time.setdefault(i, p["audio_ms"])
            # time to commit, per unit of the final, from the end of its speech
            fw = it["final_words"]
            for i in range(min(len(final_tokens), len(fw))):
                speech_end = it["start_ms"] + fw[i]["end"]
                at = commit_time.get(i, it["final_t_ms"])
                waits.append(max(0.0, at - speech_end))
        results[rule] = {"committed_units": c_units, "committed_prefix_error": round(100 * c_err / c_units, 2) if c_units else None,
                         "flicker_of_committed": round(100 * flicker / c_units, 2) if c_units else None,
                         "units_per_partial": round(statistics.mean(per_partial), 2) if per_partial else None,
                         "time_to_commit_ms": {"median": round(statistics.median(waits)), "p90": round(sorted(waits)[int(.9 * (len(waits) - 1))])}
                         if waits else None}
    report["rules"] = results
    # the shown text itself (identical with or without the aligner)
    shown = shown_bad = 0
    for it in segs:
        ft = tokens_mixed(it["final"])
        for p in it["partials"]:
            t = tokens_mixed(p["text"])
            shown += len(t)
            shown_bad += prefix_errors(t, ft)
    report["shown_text_differs_from_final"] = round(100 * shown_bad / shown, 2) if shown else None
    report["segments"] = len(segs)
    report["partials"] = sum(len(it["partials"]) for it in segs)
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=1)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
