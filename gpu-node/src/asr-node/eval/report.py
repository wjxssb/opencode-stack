"""Markdown tables from the scored results (eval/score.py --json).

    python -m eval.report RESULTS.json > tables.md
"""
from __future__ import annotations

import json
import sys

ORDER = ["qwen3-asr-1.7b", "firered2-aed", "qwen3-asr-0.6b", "funasr-nano-2512", "sensevoice-small",
         "whisper-large-v3-turbo", "whisper-large-v3", "x-asr-1920ms", "x-asr-480ms", "whispercpp-small"]
NAMES = {"qwen3-asr-1.7b": "Qwen3-ASR-1.7B", "firered2-aed": "FireRedASR2-AED", "qwen3-asr-0.6b": "Qwen3-ASR-0.6B",
         "funasr-nano-2512": "Fun-ASR-Nano-2512", "sensevoice-small": "SenseVoice-Small",
         "whisper-large-v3-turbo": "Whisper large-v3-turbo", "whisper-large-v3": "Whisper large-v3",
         "x-asr-1920ms": "X-ASR-zh-en 1920 ms (CPU, 2 threads)", "x-asr-480ms": "X-ASR-zh-en 480 ms (CPU, 2 threads)",
         "whispercpp-small": "whisper.cpp small (CPU, 2 threads; today's engine)"}


def rate(result: dict, name: str, variant: str = "plain", tag: str | None = None) -> str:
    entry = result["sets"].get(name, {}).get(variant)
    if entry and tag:
        entry = entry.get("by_language", {}).get(tag)
    return f"{entry['rate']:.2f} ({entry['utterances']})" if entry and entry["utterances"] else "–"


def get(mapping: dict | None, *keys: str, default: str = "–"):
    for key in keys:
        if not isinstance(mapping, dict) or key not in mapping:
            return default
        mapping = mapping[key]
    return mapping


def main() -> None:
    with open(sys.argv[1], encoding="utf-8") as handle:
        results = json.load(handle)
    by = {(r["model"], r["dtype"], r["summary"].get("tag", "")): r for r in results}
    rows = sorted((r for r in results), key=lambda r: (ORDER.index(r["model"]) if r["model"] in ORDER else 99, r["dtype"], r.get("tag", "")))
    for r in rows:
        if r.get("tag"):  # a separate run of the same model, e.g. under a memory cap
            NAMES[r["model"] + "/" + r["tag"]] = NAMES.get(r["model"], r["model"]) + f" [{r['tag']}]"
            r["model"] = r["model"] + "/" + r["tag"]
    main_rows = [r for r in rows if (r["dtype"] == "float16" or r["summary"]["device"] == "cpu") and not r.get("tag")]

    print("### Accuracy (error rate in %, utterances in brackets; lower is better)\n")
    print("| model | precision | CS-Dialogue MER | ASCEND MER, zh hint | ASCEND mixed-only | ASCEND MER, no hint | AISHELL-1 CER | FLEURS-cmn CER | LibriSpeech test-other WER |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r in main_rows:
        print("| " + " | ".join([NAMES.get(r["model"], r["model"]), {"float16": "FP16", "float32": "FP32"}[r["dtype"]],
                                rate(r, "csdialogue"), rate(r, "ascend"), rate(r, "ascend", tag="mixed"), rate(r, "ascend", "auto"),
                                rate(r, "aishell1"), rate(r, "fleurs-cmn"), rate(r, "librispeech-test-other")]) + " |")

    print("\n### Speed, memory and reliability on the V100 (batch 1)\n")
    print("| model | precision | runs correctly | failures / utterances | 3 s p50 / p95 ms | 10 s p50 / p95 ms | 30 s p50 / p95 ms | real-time factor | peak on card, MiB | allocator peak, MiB | load cold / warm, s | hottest °C / W (logged runs) |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        s = r["summary"]
        clips = get(s, "speed", "clips", default={})
        cell = lambda tag: f"{clips[tag]['p50_ms']:.0f} / {clips[tag]['p95_ms']:.0f}" if isinstance(clips, dict) and tag in clips else "–"
        rel = r["reliability"]
        smoke = get(s, "smoke", "ok")
        ok = "yes" if smoke is True and rel["failures"] == 0 else ("no" if smoke is False else ("yes*" if smoke is True else "–"))
        print("| " + " | ".join([NAMES.get(r["model"], r["model"]), {"float16": "FP16", "float32": "FP32"}[r["dtype"]], ok,
                                f"{rel['failures']} / {rel['utterances']}", cell("3s"), cell("10s"), cell("30s"), str(r["rtf"]),
                                str(get(s, "vram_peak_mib", "nvidia_smi_process", default=get(s, "rss_peak_mib"))),
                                str(get(s, "vram_peak_mib", "reserved")),
                                f"{get(s, 'load_cold_s')} / {get(s, 'load_warm_s')}",
                                (f"{get(s, 'thermal', 'max_temp_c')} / {get(s, 'thermal', 'max_power_w')}"
                                 + (" (stopped at the limit)" if get(s, "thermal", "hot_stops", default=0) else ""))
                                if isinstance(s.get("thermal"), dict) else "not logged"]) + " |")

    print("\n### English terms inside Mandarin speech, with and without the model's context feature\n")
    print("| model | feature | set | terms | recall without | recall with | glossary terms invented without / with | MER without / with |")
    print("|---|---|---|---|---|---|---|---|")
    for r in main_rows:
        terms = r.get("terms") or {}
        mode = r["summary"].get("vocabulary_mode", "–")
        if not terms:
            print(f"| {NAMES.get(r['model'], r['model'])} | {'none' if mode == 'none' else mode} | – | – | – | – | – | – |")
        for name, entry in terms.items():
            a, b = entry.get("without"), entry.get("with")
            if not a:
                continue
            print("| " + " | ".join([NAMES.get(r["model"], r["model"]), mode, name, str(a["expected"]), f"{a['recall']:.1f}",
                                    f"{b['recall']:.1f}" if b else "–",
                                    f"{a['glossary_terms_invented']} / " + (str(b["glossary_terms_invented"]) if b else "–"),
                                    f"{a['mer']:.2f} / " + (f"{b['mer']:.2f}" if b else "–")]) + " |")

    print("\n### 50 clips without speech: text written by the model alone (no VAD in front)\n")
    print("| model | precision | silence (8) | synthetic noise (6) | keyboard (20) | other sounds (16) | total |")
    print("|---|---|---|---|---|---|---|")
    for r in rows:
        ns = r.get("nonspeech")
        if not ns:
            continue
        kind = lambda k: str(get(ns, "by_kind", k, "invented_text"))
        print("| " + " | ".join([NAMES.get(r["model"], r["model"]), {"float16": "FP16", "float32": "FP32"}[r["dtype"]],
                                kind("silence"), kind("noise"), kind("keyboard"), kind("sound"), f"{ns['invented_text']} / {ns['clips']}"]) + " |")


if __name__ == "__main__":
    main()
