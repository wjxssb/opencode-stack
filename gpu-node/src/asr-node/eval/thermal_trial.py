"""A short, watched load on the card before anything long is queued.

    python -m eval.thermal_trial --root ROOT --model qwen3-asr-1.7b --dtype float16 --seconds 150

Decodes the speed clips back to back for `--seconds`, sampling temperature,
power and utilisation every 5 s; stops at once at `--limit` or when the card
stops answering; then watches the cool-down. Prints the curve and the slope.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from eval import gpu
from eval.candidates import build
from eval.run_eval import manifest, read_audio


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--model", default="qwen3-asr-1.7b")
    ap.add_argument("--dtype", default="float16")
    ap.add_argument("--seconds", type=float, default=150)
    ap.add_argument("--limit", type=float, default=75)
    ap.add_argument("--cool-seconds", type=float, default=150)
    args = ap.parse_args()
    os.makedirs(os.path.join(args.root, "logs", "thermal"), exist_ok=True)
    log = os.path.join(args.root, "logs", "thermal", "trial.csv")
    guard = gpu.Guard(log, f"trial-{args.model}-{args.dtype}", limit_c=args.limit, interval=5)
    first = guard.read_once("idle")
    if first is None:
        print("the card does not answer")
        return gpu.EX_LOST
    try:
        reason = gpu.busy()
    except gpu.CardLost:
        return gpu.EX_LOST
    if reason:
        print("GPU busy:", reason)
        return gpu.EX_TEMPFAIL
    import torch

    torch.cuda.set_per_process_memory_fraction(0.9, 0)
    curve = [(0.0, first["temp_c"], first["power_w"], first["util_pct"], "idle")]
    began = time.monotonic()
    engine = build(args.root, args.model, args.dtype)
    engine.load()
    reading = guard.read_once("loaded")
    curve.append((round(time.monotonic() - began, 1), reading["temp_c"], reading["power_w"], reading["util_pct"], "loaded"))
    guard.start()
    clips = [read_audio(item["wav"]) for item in manifest(args.root, "speed") if item["tags"][0] in ("10s", "30s")]
    load_began = time.monotonic()
    decoded = audio_s = 0.0
    stopped = "time"
    last_mark = 0.0
    while time.monotonic() - load_began < args.seconds:
        if guard.lost:
            stopped = "CARD LOST"
            break
        if guard.hot:
            stopped = f"limit {args.limit} C"
            break
        clip = clips[int(decoded) % len(clips)]
        engine.decode(clip, "zh", [])
        torch.cuda.synchronize()
        decoded += 1
        audio_s += len(clip) / 16000
        now = time.monotonic() - load_began
        if now - last_mark >= 10 and guard.last:
            last_mark = now
            curve.append((round(time.monotonic() - began, 1), guard.last["temp_c"], guard.last["power_w"], guard.last["util_pct"], "load"))
    load_s = time.monotonic() - load_began
    guard.stop()
    peak_at_stop = guard.read_once("load-end")
    if peak_at_stop:
        curve.append((round(time.monotonic() - began, 1), peak_at_stop["temp_c"], peak_at_stop["power_w"], peak_at_stop["util_pct"], "load-end"))
    del engine
    torch.cuda.empty_cache()
    cool_began = time.monotonic()
    while not guard.lost and time.monotonic() - cool_began < args.cool_seconds:
        time.sleep(15)
        reading = guard.read_once("cooling")
        if reading:
            curve.append((round(time.monotonic() - began, 1), reading["temp_c"], reading["power_w"], reading["util_pct"], "cooling"))
    load_points = [(t, temp) for t, temp, _p, _u, note in curve if note in ("load", "load-end")]
    slope = None
    if len(load_points) >= 2:
        slope = round((load_points[-1][1] - curve[1][1]) / max(1e-6, (load_points[-1][0] - curve[1][0]) / 60), 2)
    report = {"model": args.model, "dtype": args.dtype, "stopped_by": stopped, "load_s": round(load_s, 1),
              "decodes": int(decoded), "audio_s": round(audio_s), "idle_c": first["temp_c"],
              "max_temp_c": guard.max_temp_c, "max_power_w": guard.max_power_w,
              "rise_c_per_min_over_load": slope, "lost": guard.lost, "curve": curve}
    print(json.dumps(report))
    with open(os.path.join(args.root, "logs", "thermal", f"trial-{args.model}-{args.dtype}-{time.strftime('%H%M%S', time.gmtime())}.json"), "w") as handle:
        json.dump(report, handle, indent=1)
    return gpu.EX_LOST if guard.lost else 0


if __name__ == "__main__":
    sys.exit(main())
