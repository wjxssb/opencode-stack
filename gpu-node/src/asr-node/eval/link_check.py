"""Check an installed daemon from a client's side, with public clips only.

    python3 -m eval.link_check --socket SOCK --token-file TOKEN --passage a.wav --passage b.wav --oneshot c.wav

Standard library only (it runs on the workstation, through the SSH link). The
report holds numbers and codes, never text or tokens.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import stat
import statistics
import sys
import time

from asrnode import protocol as P
from asrnode.client import AsrClient, AsrError, read_wav


def summary(values: list[float]) -> dict:
    if not values:
        return {}
    ordered = sorted(values)
    return {"n": len(ordered), "p50": round(statistics.median(ordered)),
            "p95": round(ordered[int(round(0.95 * (len(ordered) - 1)))]), "max": round(ordered[-1])}


async def refused(socket: str, token: str | None) -> str:
    """What the daemon answers to a wrong or missing token."""
    reader, writer = await asyncio.open_unix_connection(socket)
    hello = {"type": "hello", "protocol": [1], "client": {"name": "link-check", "version": "0"}}
    if token is not None:
        hello["token"] = token
    writer.write(P.encode_json(hello))
    await writer.drain()
    frame = await asyncio.wait_for(P.read_frame(reader), 10)
    closed = (await asyncio.wait_for(P.read_frame(reader), 10)) is None if frame else True
    writer.close()
    code = P.parse_json(frame[1]).get("code") if frame else "CLOSED"
    return f"{code}{' and closed' if closed else ' (connection left open!)'}"


async def session(client: AsrClient, pcm: bytes, vocabulary: list[str]) -> dict:
    marks: dict[str, float] = {}

    def on_message(message: dict) -> None:
        now = time.monotonic()
        if message["type"] == "partial":
            marks.setdefault(f"partial:{message['segment']}", now)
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
    partials = [m for m in messages if m["type"] == "partial"]
    return {"partial_tiers": sorted({p.get("tier") for p in partials}),
            "partials_with_stable": sum(1 for p in partials if p.get("stable")),
            "stable_is_prefix": all((p.get("text") or "").startswith(p.get("stable") or "") for p in partials),
            "failed_finals": [(f["segment"], f.get("reason")) for f in finals if "FAILED" in f["flags"]],
            "text_in_failed_finals": sum(len(f["text"]) for f in finals if "FAILED" in f["flags"]),
            "state_reasons": sorted({str(m.get("reason")) for m in messages if m["type"] == "state" and m.get("reason")}),
            "error_reasons": sorted({f"{m['code']}:{m.get('reason')}" for m in messages if m["type"] == "error"}),
            "audio_s": round(len(pcm) / 32000, 1), "segments": len(finals),
            "partials": sum(1 for m in messages if m["type"] == "partial"),
            "tiers": sorted({str(f["tier"]) for f in finals}), "models": sorted({str(f["model"]) for f in finals}),
            "fallbacks": [f["fallback_reason"] for f in finals if f["fallback"]],
            "empty_finals": sum(not f["text"] for f in finals),
            "first_partial_ms": [round(v) for v in first_partial],
            "final_after_segment_end_ms": [round(v) for v in final_latency],
            "decode_ms": [f["decode_ms"] for f in finals],
            "stop_to_end_ms": round((messages[-1]["_t"] - stop_sent) * 1000),
            "end": {k: end.get(k) for k in ("type", "reason", "error", "segments")},
            "errors": [m["code"] for m in messages if m["type"] == "error"],
            "final_tiers": [f["tier"] for f in finals]}


async def run(args: argparse.Namespace) -> dict:
    report: dict = {}
    mode = stat.S_IMODE(os.stat(args.socket).st_mode)
    report["socket_mode"] = oct(mode)
    report["token_file_mode"] = oct(stat.S_IMODE(os.stat(args.token_file).st_mode))
    token = P.read_token_file(args.token_file)
    report["wrong_token"] = await refused(args.socket, "x" * len(token))
    report["missing_token"] = await refused(args.socket, None)
    client = await AsrClient.connect(args.socket, token, name="link-check")
    try:
        report["protocol"] = client.welcome["protocol"]
        report["capabilities"] = client.welcome["capabilities"]
        deadline = time.monotonic() + args.wait_ready
        while True:
            status = await client.request({"type": "status"}, "status")
            states = {t["tier"]: t["state"] for t in status["tiers"]}
            if all(s == "READY" for s in states.values()) or time.monotonic() > deadline or args.no_wait:
                break
            if states.get("gpu") == "UNLOADED" and not args.no_kick:
                # an idle-unloaded model comes back on demand: a short strict request asks for it
                try:
                    await client.transcribe(b"\x00\x00" * 1600, tier="gpu", allow_fallback=False, timeout=120)
                except AsrError:
                    pass
            await asyncio.sleep(1)
        report["tiers"] = [{k: t.get(k) for k in ("tier", "state", "reason", "model", "vocabulary")} for t in status["tiers"]]
        report["guard"] = status.get("guard")
        report["lease"] = status.get("lease")
        report["last_load_ms"] = status.get("last_load_ms")
        sessions = []
        for path in args.passage:
            sessions.append(await session(client, read_wav(path), ["OpenCode", "MCP", "Blender", "tmux", "checkpoint", "V100"]))
        report["sessions"] = sessions
        report["first_partial_ms"] = summary([v for s in sessions for v in s["first_partial_ms"]])
        report["final_after_segment_end_ms"] = summary([v for s in sessions for v in s["final_after_segment_end_ms"]])
        report["decode_ms"] = summary([v for s in sessions for v in s["decode_ms"]])
        if args.oneshot:
            pcm = read_wav(args.oneshot)
            began = time.monotonic()
            try:
                result = await client.transcribe(pcm, language="auto", tier=args.oneshot_tier,
                                                 allow_fallback=args.allow_fallback)
                report["oneshot"] = {"audio_s": round(len(pcm) / 32000, 1), "wall_ms": round((time.monotonic() - began) * 1000),
                                     "status": result["status"], "segments": len(result["segments"]),
                                     "tiers": sorted({s["tier"] for s in result["segments"]}),
                                     "fallbacks": sorted({s["fallback_reason"] for s in result["segments"] if s["fallback"]}),
                                     "identity_ok": all(P.identity_digest(result["identities"][s["identity"]]) == s["identity"]
                                                        for s in result["segments"]),
                                     "timestamp_basis": result["timestamp_basis"]}
            except AsrError as exc:
                report["oneshot"] = {"error": exc.code, "retryable": exc.retryable}
        status = await client.request({"type": "status"}, "status")
        report["guard_after"] = status.get("guard")
        report["vram_peak_mib"] = (status.get("vram") or {}).get("peak_mib")
    finally:
        await client.close()
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--passage", action="append", default=[])
    ap.add_argument("--oneshot")
    ap.add_argument("--oneshot-tier", default="gpu")
    ap.add_argument("--allow-fallback", action="store_true")
    ap.add_argument("--wait-ready", type=float, default=120)
    ap.add_argument("--no-wait", action="store_true")
    ap.add_argument("--no-kick", action="store_true")
    ap.add_argument("--out")
    args = ap.parse_args()
    try:
        report = asyncio.run(run(args))
    except Exception as exc:  # noqa: BLE001
        report = {"failed": type(exc).__name__ + ": " + str(exc)[:200]}
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    print(text)
    return 1 if "failed" in report else 0


if __name__ == "__main__":
    sys.exit(main())
