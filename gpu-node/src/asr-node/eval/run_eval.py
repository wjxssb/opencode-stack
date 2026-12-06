"""Measure one candidate in one precision, in its own process.

    python -m eval.run_eval --root ROOT --model NAME --dtype float16 \
        --phases smoke,speed,accuracy,terms,robust --sets aishell1,fleurs-cmn,…

Writes ROOT/eval/results/NAME-DTYPE/: `hyp-<set>[-<variant>].jsonl` (one line
per utterance, resumable) and `summary.json`. Exit code 75 means "the GPU is
needed by someone else": nothing was killed, run again later.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import traceback
from typing import Any

import numpy as np
import soundfile as sf

from asrnode.engines.base import cut_repetition
from eval import gpu
from eval.candidates import build, catalogue

LANGUAGE_HINT = {"aishell1": "zh", "fleurs-cmn": "zh", "librispeech-test-other": "en", "ascend": "zh",
                 "csdialogue": "zh", "nonspeech": "zh", "speed": "zh"}
SMOKE = [("fleurs-cmn", 0), ("librispeech-test-other", 0), ("ascend", 5)]


def manifest(root: str, name: str) -> list[dict[str, Any]]:
    with open(os.path.join(root, "data", name, "manifest.jsonl"), encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def read_audio(path: str) -> np.ndarray:
    audio, rate = sf.read(path, dtype="float32")
    assert rate == 16000 and audio.ndim == 1, path
    return audio


class Runner:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.root = args.root
        self.spec = catalogue(args.root)[args.model]
        self.cuda = self.spec["device"].startswith("cuda")
        self.out = os.path.join(args.root, "eval", "results", f"{args.model}-{args.dtype}{'-' + args.tag if args.tag else ''}")
        os.makedirs(self.out, exist_ok=True)
        self.summary_path = os.path.join(self.out, "summary.json")
        self.summary: dict[str, Any] = {}
        if os.path.exists(self.summary_path):
            with open(self.summary_path, encoding="utf-8") as handle:
                self.summary = json.load(handle)
        self.summary.update(model=args.model, dtype=args.dtype, device=self.spec["device"])
        self.engine = None
        self.torch = None
        self.decodes = 0
        self.guard: gpu.Guard | None = None
        self.started = time.monotonic()
        if self.cuda:
            os.makedirs(os.path.join(args.root, "logs", "thermal"), exist_ok=True)
            self.guard = gpu.Guard(os.path.join(args.root, "logs", "thermal", f"{args.model}-{args.dtype}.csv"),
                                   f"{args.model}-{args.dtype}", limit_c=args.temp_limit)

    def leave(self, code: int, why: str) -> None:
        """End the run early with what is safely on disk (hyp files are
        appended per utterance, so the next run continues after the last one)."""
        print(f"stopping: {why}", flush=True)
        self.summary.setdefault("stops", []).append({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                                     "code": code, "why": why})
        self.note_thermal()
        if code != gpu.EX_LOST:
            self.finish_memory()
        self.save()
        os._exit(code)  # no CUDA teardown on a card that may be gone

    def note_thermal(self) -> None:
        if not self.guard:
            return
        now = self.guard.summary()
        before = self.summary.get("thermal") or {}
        peak = lambda key: max([v for v in (now.get(key), before.get(key)) if v is not None], default=None)
        self.summary["thermal"] = {"limit_c": now["limit_c"], "max_temp_c": peak("max_temp_c"),
                                   "max_power_w": peak("max_power_w"),
                                   "samples": now["samples"] + before.get("samples", 0),
                                   "hot_stops": before.get("hot_stops", 0) + int(now["hot"]),
                                   "lost": now["lost"] or before.get("lost", False), "log": now["log"]}

    def check_card(self, probe: bool = False) -> None:
        """Before a decode: leave when the card is hot or gone."""
        if not self.guard:
            return
        if probe:
            self.guard.read_once("probe")
        if self.guard.lost:
            self.leave(gpu.EX_LOST, "the card does not answer (nvidia-smi failed twice)")
        if self.guard.hot:
            self.leave(gpu.EX_HOT, f"temperature limit {self.guard.limit_c} C reached (max {self.guard.max_temp_c} C)")
        if self.args.max_run_s and time.monotonic() - self.started > self.args.max_run_s:
            # the cause of the lost card is unknown: no long unbroken load, whatever the temperature says
            self.leave(gpu.EX_HOT, f"planned rest after {self.args.max_run_s:.0f} s of load (max {self.guard.max_temp_c} C)")

    def save(self) -> None:
        tmp = self.summary_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.summary, handle, ensure_ascii=False, indent=1)
        os.replace(tmp, self.summary_path)

    # -- GPU manners ---------------------------------------------------
    def gate(self) -> None:
        if not self.cuda:
            return
        first = self.guard.read_once("start")
        if first is None:
            self.leave(gpu.EX_LOST, "the card does not answer before the run")
        if first["temp_c"] is not None and first["temp_c"] >= self.args.temp_start:
            self.leave(gpu.EX_HOT, f"card at {first['temp_c']} C before the run (start limit {self.args.temp_start} C)")
        self.guard.start()
        try:
            reason = gpu.busy()
        except gpu.CardLost:
            self.leave(gpu.EX_LOST, "the card does not answer before the run")
        if reason:
            self.summary.setdefault("yielded", []).append({"at": time.strftime("%H:%M:%S"), "reason": reason})
            self.leave(gpu.EX_TEMPFAIL, f"GPU busy: {reason}; not starting")

    def sync(self) -> None:
        if self.cuda:
            self.torch.cuda.synchronize()

    # -- phases --------------------------------------------------------
    def load(self) -> None:
        if self.cuda:
            import torch

            self.torch = torch
            fraction = self.args.memory_fraction
            if self.args.memory_cap_mib:
                fraction = min(1.0, self.args.memory_cap_mib * (1 << 20) / torch.cuda.get_device_properties(0).total_memory)
                self.summary["memory_cap_mib"] = self.args.memory_cap_mib
            torch.cuda.set_per_process_memory_fraction(fraction, 0)
            self.summary["memory_fraction"] = round(fraction, 4)
            self.summary["gpu_used_before_mib"] = gpu.total_used_mib()
        model_dir = self.spec.get("model_dir")
        if self.args.cold and model_dir:
            evicted = 0
            for folder, _dirs, files in os.walk(model_dir):
                for name in files:
                    fd = os.open(os.path.join(folder, name), os.O_RDONLY)
                    try:
                        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                        evicted += 1
                    finally:
                        os.close(fd)
            self.summary["cold_evicted_files"] = evicted
        began = time.monotonic()
        self.engine = build(self.root, self.args.model, self.args.dtype)
        self.engine.load()
        self.sync()
        seconds = round(time.monotonic() - began, 2)
        self.summary["load_cold_s" if self.args.cold else "load_warm_s"] = seconds
        self.summary["decoding"] = self.engine.decoding()
        self.summary["vocabulary_mode"] = self.engine.vocabulary_mode
        if self.cuda:
            self.summary["vram_after_load_mib"] = {"allocated": self.torch.cuda.memory_allocated() >> 20,
                                                   "reserved": self.torch.cuda.memory_reserved() >> 20,
                                                   "nvidia_smi_process": gpu.own_used_mib()}
        print(f"loaded in {seconds} s", flush=True)
        self.save()

    def decode(self, audio: np.ndarray, language: str, vocabulary: list[str] | None = None) -> dict[str, Any]:
        self.decodes += 1
        if self.cuda:
            self.check_card(probe=self.decodes % self.args.probe_every == 0)
            if self.decodes % 100 == 0:
                try:
                    reason = gpu.busy()
                except gpu.CardLost:
                    self.leave(gpu.EX_LOST, "the card does not answer")
                if reason:
                    print(f"yielding the GPU: {reason}", flush=True)
                    self.summary.setdefault("yielded", []).append({"at": time.strftime("%H:%M:%S"), "reason": reason})
                    self.leave(gpu.EX_TEMPFAIL, "yielding the GPU: " + reason)
        began = time.monotonic()
        try:
            result = self.engine.decode(audio, language, vocabulary or [])
            self.sync()
            text, cut = cut_repetition(result.text.strip())
            flags = list(result.flags) + (["SUPPRESSED_REPETITION"] if cut else [])
            return {"hyp": text, "raw_len": len(result.text), "flags": flags,
                    "ms": round((time.monotonic() - began) * 1000, 1)}
        except Exception as exc:  # a failure is a result here, and it is counted
            if self.cuda:
                # ... unless the card itself is gone: then nothing after this point is a result
                self.check_card(probe=True)
            oom = "out of memory" in str(exc).lower() or type(exc).__name__ == "OutOfMemoryError"
            if oom and self.cuda:
                self.torch.cuda.empty_cache()
            if self.args.verbose:
                traceback.print_exc()
            return {"hyp": "", "raw_len": 0, "flags": ["EXCEPTION", "OOM" if oom else type(exc).__name__],
                    "ms": round((time.monotonic() - began) * 1000, 1)}

    def smoke(self) -> None:
        if "smoke" in self.summary and not self.args.redo:
            print("smoke: already done", flush=True)
            return
        from eval.metrics import edit_counts
        from eval.normalize import tokens_mixed

        rows = []
        ok = True
        for name, index in SMOKE:
            item = manifest(self.root, name)[index]
            got = self.decode(read_audio(item["wav"]), LANGUAGE_HINT[name])
            ref, hyp = tokens_mixed(item["ref"]), tokens_mixed(got["hyp"])
            s, d, i = edit_counts(ref, hyp)
            rate = (s + d + i) / max(1, len(ref))
            good = bool(got["hyp"]) and rate < 0.5 and "EXCEPTION" not in got["flags"] and "SUPPRESSED_REPETITION" not in got["flags"]
            ok = ok and good
            rows.append({"set": name, "ref": item["ref"], "hyp": got["hyp"], "error_rate": round(rate, 3),
                         "flags": got["flags"], "ms": got["ms"], "ok": good})
            print(f"smoke {name}: ok={good} rate={rate:.2f} flags={got['flags']} :: {got['hyp'][:80]}", flush=True)
        self.summary["smoke"] = {"ok": ok, "rows": rows}
        self.save()
        if not ok and not self.args.keep_going:
            print("smoke failed; stopping this candidate", flush=True)
            self.finish_memory()
            self.save()
            sys.exit(3)

    def speed(self) -> None:
        if "speed" in self.summary and not self.args.redo:
            print("speed: already done", flush=True)
            return
        items = manifest(self.root, "speed")
        for item in items[:3]:
            self.decode(read_audio(item["wav"]), "zh")
        times: dict[str, list[float]] = {}
        failures = 0
        for item in items:
            got = self.decode(read_audio(item["wav"]), "zh")
            failures += "EXCEPTION" in got["flags"] or not got["hyp"]
            times.setdefault(item["tags"][0], []).append(got["ms"])
        table = {}
        for tag, values in times.items():
            values.sort()
            seconds = float(tag[:-1])
            table[tag] = {"n": len(values), "p50_ms": round(statistics.median(values), 1),
                          "p95_ms": round(values[min(len(values) - 1, int(round(0.95 * (len(values) - 1))))], 1),
                          "max_ms": values[-1], "rtf_p50": round(statistics.median(values) / 1000 / seconds, 4)}
        self.summary["speed"] = {"clips": table, "failures": failures, "batch": 1}
        print("speed", json.dumps(table), flush=True)
        self.save()

    def run_set(self, name: str, variant: str, language: str, vocabulary_for: Any = None, only: set[str] | None = None,
                limit: int | None = None) -> None:
        items = manifest(self.root, name)
        if only is not None:
            items = [item for item in items if item["id"] in only]
        if limit:
            step = max(1, len(items) // limit)
            items = items[::step][:limit]
        path = os.path.join(self.out, f"hyp-{name}{'-' + variant if variant else ''}.jsonl")
        done: set[str] = set()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                done = {json.loads(line)["id"] for line in handle if line.strip()}
        todo = [item for item in items if item["id"] not in done]
        print(f"{name}/{variant or 'plain'}: {len(todo)} to do, {len(done)} done", flush=True)
        began = time.monotonic()
        with open(path, "a", encoding="utf-8") as handle:
            for index, item in enumerate(todo):
                vocabulary = vocabulary_for(item) if vocabulary_for else None
                got = self.decode(read_audio(item["wav"]), language, vocabulary)
                got.update(id=item["id"], dur=item["dur"])
                handle.write(json.dumps(got, ensure_ascii=False) + "\n")
                handle.flush()  # every utterance is on disk before the next one starts
                if index % 200 == 199:
                    print(f"  {index + 1}/{len(todo)} in {time.monotonic() - began:.0f} s", flush=True)

    def accuracy(self) -> None:
        for name in self.args.sets:
            limit = self.args.limits.get(name, self.args.limit)
            self.run_set(name, "", LANGUAGE_HINT[name], limit=limit)
            if name == "ascend" and self.args.auto_language:
                self.run_set(name, "auto", "auto", limit=self.args.limits.get("ascend-auto", limit))

    def terms(self) -> None:
        path = os.path.join(self.root, "data", "terms", "terms.json")
        with open(path, encoding="utf-8") as handle:
            plan = json.load(handle)
        for name, per_utt in plan["sets"].items():
            if name not in self.args.sets:
                continue
            # the same utterances without the list, where the accuracy pass (a subset) skipped them
            plain = os.path.join(self.out, f"hyp-{name}.jsonl")
            have: set[str] = set()
            if os.path.exists(plain):
                with open(plain, encoding="utf-8") as handle:
                    have = {json.loads(line)["id"] for line in handle if line.strip()}
            missing = set(per_utt) - have
            if missing:
                self.run_set(name, "plain-terms", LANGUAGE_HINT[name], only=missing)
            if self.engine.vocabulary_mode == "none":
                continue  # no context or hotword feature: only the "without" side exists
            self.run_set(name, "vocab", LANGUAGE_HINT[name], only=set(per_utt),
                         vocabulary_for=lambda item, per_utt=per_utt: plan["glossary"] + per_utt[item["id"]])

    def robust(self) -> None:
        self.run_set("nonspeech", "", "zh")
        path = os.path.join(self.root, "data", "terms", "terms.json")
        if self.engine.vocabulary_mode != "none" and os.path.exists(path):
            # does a vocabulary list leak into what the model writes for noise?
            with open(path, encoding="utf-8") as handle:
                glossary = json.load(handle)["glossary"]
            self.run_set("nonspeech", "vocab", "zh", vocabulary_for=lambda item: glossary)

    def finish_memory(self) -> None:
        if self.cuda and self.torch is not None:
            now = {"allocated": self.torch.cuda.max_memory_allocated() >> 20,
                   "reserved": self.torch.cuda.max_memory_reserved() >> 20,
                   "nvidia_smi_process": gpu.own_used_mib()}
            before = self.summary.get("vram_peak_mib") or {}
            # the peak over every run of this candidate, not just the last one
            self.summary["vram_peak_mib"] = {key: max(value, before.get(key, 0)) for key, value in now.items()}
            self.summary.setdefault("vram_peak_by_run", []).append(dict(now, sets=self.args.sets, phases=self.args.phases))
        else:
            import resource

            self.summary["rss_peak_mib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--dtype", default="float16")
    ap.add_argument("--phases", default="smoke,speed,accuracy,terms,robust")
    ap.add_argument("--sets", default="aishell1,fleurs-cmn,librispeech-test-other,ascend,csdialogue")
    ap.add_argument("--limit", type=int, default=None, help="utterances per set (evenly spaced over the manifest)")
    ap.add_argument("--limits", default="", help="per set: name=N,name=N (ascend-auto for the no-hint pass)")
    ap.add_argument("--memory-fraction", type=float, default=0.9)
    ap.add_argument("--memory-cap-mib", type=int, default=0, help="allocator cap for this process (overrides the fraction)")
    ap.add_argument("--tag", default="", help="suffix of the results directory, for a separate run of the same model")
    ap.add_argument("--cold", action="store_true", help="drop the model files from the page cache before loading")
    ap.add_argument("--auto-language", action="store_true", help="also run ASCEND without a language hint")
    ap.add_argument("--temp-limit", type=float, default=gpu.TEMP_LIMIT_C, help="stop (exit 76) at this GPU temperature")
    ap.add_argument("--temp-start", type=float, default=75.0, help="do not start (exit 76) above this temperature")
    ap.add_argument("--probe-every", type=int, default=20, help="probe the card every N utterances")
    ap.add_argument("--max-run-s", type=float, default=600, help="rest (exit 76, resumable) after this much unbroken load")
    ap.add_argument("--redo", action="store_true", help="repeat smoke and speed even if recorded")
    ap.add_argument("--keep-going", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    args.sets = [s for s in args.sets.split(",") if s]
    args.limits = {k: int(v) for k, v in (item.split("=") for item in args.limits.split(",") if item)}
    phases = [p for p in args.phases.split(",") if p]
    runner = Runner(args)
    runner.gate()
    began = time.monotonic()
    runner.load()
    for phase in phases:
        if phase != "load":
            getattr(runner, phase)()
    runner.finish_memory()
    if runner.guard:
        runner.guard.stop()
        runner.guard.read_once("end")
        runner.note_thermal()
        if runner.guard.lost:
            runner.leave(gpu.EX_LOST, "the card stopped answering at the end of the run")
    runner.summary.setdefault("wall_s", 0)
    runner.summary["wall_s"] = round(runner.summary["wall_s"] + time.monotonic() - began, 1)
    runner.summary["finished_phases"] = sorted(set(runner.summary.get("finished_phases", [])) | set(phases))
    runner.save()
    print("RUN_DONE", args.model, args.dtype, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
