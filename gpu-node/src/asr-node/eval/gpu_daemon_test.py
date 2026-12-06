"""One real run of the daemon on the GPU, on a private socket, in the foreground.

    ASRNODE_GPU_TEST=1 python -m eval.gpu_daemon_test --root ROOT --config CONFIG.json

It refuses to run without ASRNODE_GPU_TEST=1 and when the GPU is busy. It
starts `asrnode.server` as a child with CONFIG (socket and tokens under
ROOT/run/), streams a few public clips in real time, measures first-partial
and final latencies, runs one one-shot request, evicts the model with a lease
and brings it back, then stops the daemon and checks that its GPU memory is
gone. The report has numbers only.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import statistics
import subprocess
import sys
import time

import numpy as np
import soundfile as sf

from asrnode import protocol as P
from asrnode.client import AsrClient, AsrError
from eval import gpu


def clip(root: str, plan: list[tuple[str, int]], gap_s: float = 1.0) -> tuple[bytes, int]:
    """Join public utterances with pauses: a stand-in for a dictated passage."""
    parts = [np.zeros(int(16000 * 0.5), dtype=np.float32)]
    count = 0
    for name, index in plan:
        with open(os.path.join(root, "data", name, "manifest.jsonl"), encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle]
        audio, _ = sf.read(rows[index]["wav"], dtype="float32")
        parts += [audio, np.zeros(int(16000 * gap_s), dtype=np.float32)]
        count += 1
    joined = np.concatenate(parts)
    return (np.clip(joined, -1, 1) * 32767).astype("<i2").tobytes(), count


async def wait_tier(client: AsrClient, tier: str, state: str, timeout: float) -> float:
    began = time.monotonic()
    while time.monotonic() - began < timeout:
        status = await client.request({"type": "status"}, "status")
        if any(t["tier"] == tier and t["state"] == state for t in status["tiers"]):
            return time.monotonic() - began
        await asyncio.sleep(0.2)
    raise TimeoutError(f"{tier} did not reach {state}")


async def session(client: AsrClient, pcm: bytes, vocabulary: list[str]) -> dict:
    began = None
    marks: dict[str, float] = {}

    def on_message(message: dict) -> None:
        now = time.monotonic()
        if message["type"] == "partial":
            marks.setdefault(f"partial:{message['segment']}", now)
            marks.setdefault(f"start:{message['segment']}", message["start_ms"])
        elif message["type"] == "final":
            marks[f"final:{message['segment']}"] = now

    began = time.monotonic()
    messages = await client.stream(pcm, realtime=True, on_message=on_message, language="zh", vocabulary=vocabulary)
    stop_sent = began + len(pcm) / 32000
    finals = [m for m in messages if m["type"] == "final"]
    first_partial, final_latency = [], []
    for final in finals:
        index = final["segment"]
        if f"partial:{index}" in marks:
            first_partial.append((marks[f"partial:{index}"] - began) * 1000 - final["start_ms"])
        final_latency.append((marks[f"final:{index}"] - began) * 1000 - final["end_ms"])
    end = messages[-1]
    return {"segments": len(finals), "tiers": sorted({f["tier"] for f in finals}),
            "fallbacks": sum(f["fallback"] for f in finals),
            "empty_finals": sum(not f["text"] for f in finals),
            "first_partial_ms": [round(v) for v in first_partial],
            "final_after_segment_end_ms": [round(v) for v in final_latency],
            "decode_ms": [f["decode_ms"] for f in finals],
            "segment_ms": [f["end_ms"] - f["start_ms"] for f in finals],
            "stop_to_end_ms": round((messages[-1]["_t"] - stop_sent) * 1000),
            "end": {k: end.get(k) for k in ("reason", "error", "segments", "audio_ms")},
            "errors": [m["code"] for m in messages if m["type"] == "error"]}


def summary(values: list[float]) -> dict:
    if not values:
        return {}
    ordered = sorted(values)
    return {"n": len(ordered), "p50": round(statistics.median(ordered)),
            "p95": round(ordered[int(round(0.95 * (len(ordered) - 1)))]), "max": round(ordered[-1])}


async def run(args: argparse.Namespace, config: dict, report: dict) -> None:
    token = P.read_token_file(config["token_file"])
    scheduler_token = P.read_token_file(config["scheduler_token_file"])
    for _ in range(100):
        if os.path.exists(config["socket"]):
            break
        await asyncio.sleep(0.2)
    client = await AsrClient.connect(config["socket"], token, name="gpu-test")
    report["welcome_tiers_at_connect"] = client.welcome["tiers"]
    report["capabilities"] = client.welcome["capabilities"]
    report["gpu_ready_after_connect_s"] = round(await wait_tier(client, "gpu", "READY", 300), 1)
    status = await client.request({"type": "status"}, "status")
    report["load_ms"] = status["last_load_ms"]
    report["guard_at_start"] = status.get("guard")
    report["tiers"] = status["tiers"]
    report["gpu_mib_loaded"] = gpu.total_used_mib()

    glossary = ["OpenCode", "MCP", "Blender", "tmux", "checkpoint", "V100"]
    passages = [[("fleurs-cmn", 3), ("ascend", 40), ("fleurs-cmn", 17), ("ascend", 77)],
                [("ascend", 120), ("fleurs-cmn", 41), ("librispeech-test-other", 5), ("ascend", 300)],
                [("fleurs-cmn", 60), ("ascend", 500), ("ascend", 640), ("fleurs-cmn", 88)]]
    sessions = []
    for plan in passages:
        pcm, utterances = clip(args.root, plan)
        result = await session(client, pcm, glossary)
        result["utterances"] = utterances
        result["audio_s"] = round(len(pcm) / 32000, 1)
        sessions.append(result)
        print("session", json.dumps(result), flush=True)
    report["sessions"] = sessions
    report["first_partial_ms"] = summary([v for s in sessions for v in s["first_partial_ms"]])
    report["final_after_segment_end_ms"] = summary([v for s in sessions for v in s["final_after_segment_end_ms"]])
    report["decode_ms"] = summary([v for s in sessions for v in s["decode_ms"]])
    report["stop_to_end_ms"] = summary([s["stop_to_end_ms"] for s in sessions])

    pcm, _ = clip(args.root, [("fleurs-cmn", 9), ("ascend", 210)])
    began = time.monotonic()
    result = await client.transcribe(pcm, language="auto")
    report["oneshot"] = {"audio_s": round(len(pcm) / 32000, 1), "wall_ms": round((time.monotonic() - began) * 1000),
                         "decode_ms": result["decode_ms"], "segments": len(result["segments"]),
                         "status": result["status"], "tiers": sorted({s["tier"] for s in result["segments"]}),
                         "identity_ok": all(P.identity_digest(result["identities"][s["identity"]]) == s["identity"]
                                            for s in result["segments"])}
    identity = next(iter(result["identities"].values()))
    report["identity"] = {k: identity[k] for k in ("engine", "model", "model_revision", "dtype", "device", "timestamp_basis",
                                                    "model_manifest_sha256", "code_sha256", "lock_sha256", "digest")}

    # eviction and return, with a live session across it
    scheduler = await AsrClient.connect(config["socket"], scheduler_token, role="scheduler", name="gpu-test-scheduler")
    pcm, _ = clip(args.root, [("fleurs-cmn", 3), ("ascend", 40), ("fleurs-cmn", 17), ("ascend", 77), ("fleurs-cmn", 41)])
    task = asyncio.ensure_future(session(client, pcm, glossary))
    await asyncio.sleep(6)
    began = time.monotonic()
    lease = await scheduler.request({"type": "lease_acquire", "gpu_uuid": config["gpu_uuid"], "holder": "gpu-test",
                                     "ttl_ms": 120_000}, "lease", timeout=60)
    granted = time.monotonic() - began
    await asyncio.sleep(1.0)
    report["eviction"] = {"lease_state": lease["state"], "release_ms": lease["release_ms"], "grant_wall_ms": round(granted * 1000),
                          "gpu_mib_while_evicted": gpu.total_used_mib(), "own_gpu_processes_while_evicted":
                          sum(1 for pid, _mib, name in gpu.compute_apps() if "opencode-asr/venv" in name)}
    try:
        await client2_oneshot_must_fail(config, token, report)
    except Exception as exc:  # noqa: BLE001
        report["eviction"]["strict_oneshot"] = "unexpected " + type(exc).__name__
    await asyncio.sleep(6)
    began = time.monotonic()
    await scheduler.request({"type": "lease_release", "lease": lease["lease"]}, "lease")
    report["eviction"]["reload_s"] = round(await wait_tier(scheduler, "gpu", "READY", 300), 1)
    evicted_session = await task
    report["eviction"]["session"] = evicted_session
    report["eviction"]["gpu_mib_after_return"] = gpu.total_used_mib()
    report["guard_at_end"] = (await scheduler.request({"type": "status"}, "status")).get("guard")
    await scheduler.close()
    await client.close()


async def client2_oneshot_must_fail(config: dict, token: str, report: dict) -> None:
    other = await AsrClient.connect(config["socket"], token, name="gpu-test-2")
    try:
        await other.transcribe(b"\x00\x00" * 16000, tier="gpu", allow_fallback=False)
        report["eviction"]["strict_oneshot"] = "answered (unexpected)"
    except AsrError as exc:
        report["eviction"]["strict_oneshot"] = exc.code
    finally:
        await other.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--out")
    args = ap.parse_args()
    if os.environ.get("ASRNODE_GPU_TEST") != "1":
        print("set ASRNODE_GPU_TEST=1 to run the GPU test")
        return 2
    first = gpu.sample()
    if first is None:
        print("the card does not answer")
        return gpu.EX_LOST
    if first["temp_c"] is not None and first["temp_c"] > 50:
        print(f"card at {first['temp_c']} C: cool down first")
        return gpu.EX_HOT
    try:
        reason = gpu.busy()
    except gpu.CardLost:
        return gpu.EX_LOST
    if reason:
        print("GPU busy:", reason)
        return gpu.EX_TEMPFAIL
    with open(args.config, encoding="utf-8") as handle:
        config = json.load(handle)
    os.makedirs(os.path.join(args.root, "logs", "thermal"), exist_ok=True)
    watch = gpu.Guard(os.path.join(args.root, "logs", "thermal", "daemon-test.csv"), "daemon-test")
    watch.start()
    report: dict = {"gpu_mib_before": gpu.total_used_mib(), "config": os.path.basename(args.config),
                    "card_before": first}
    log_path = os.path.join(args.root, "logs", "gpu-daemon-test.daemon.log")
    with open(log_path, "w") as log:
        daemon = subprocess.Popen([sys.executable, "-B", "-m", "asrnode.server", "--config", args.config], stderr=log,
                                  stdout=subprocess.DEVNULL, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        asyncio.run(run(args, config, report))
        report["ok"] = True
    except Exception as exc:  # noqa: BLE001
        report["ok"] = False
        report["failure"] = type(exc).__name__ + ": " + str(exc)[:200]
    finally:
        daemon.send_signal(signal.SIGTERM)
        try:
            daemon.wait(30)
        except subprocess.TimeoutExpired:
            daemon.kill()
            daemon.wait()
        time.sleep(1.5)
        watch.stop()
        watch.read_once("end")
        report["thermal"] = watch.summary()
        report["daemon_exit_code"] = daemon.returncode
        report["gpu_mib_after_stop"] = gpu.total_used_mib()
        report["socket_removed"] = not os.path.exists(config["socket"])
        with open(log_path, encoding="utf-8") as handle:
            lines = [json.loads(line) for line in handle if line.startswith("{")]
        report["daemon_log"] = {"lines": len(lines), "events": sorted({line["event"] for line in lines}),
                                "keys_outside_allow_list": sorted({k for line in lines for k in line} - P.LOG_KEYS)}
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    print(text)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
