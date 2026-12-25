"""Where an asset's timeline stands: every second of it is in exactly one state, so all of it is accounted for.

States (strongest evidence first):
- described: an analysis covers it and its entries say something about it (an entry's span, or the stretch up to the
  next entry of the same analysis, at most GAP_S long).
- truncated: an analysis covers it, but its description stopped at the output limit before this point.
- static: covered, no entry speaks of it, and measurement says nothing happens there (the picture is frozen and the
  sound silent, by ffmpeg freezedetect/silencedetect); "nothing described" is then the right answer.
- undescribed: covered, no entry speaks of it, and something does happen there (or it was not measured).
- failed: a job tried the span and its segment failed, and nothing else covers it.
- unprocessed: no analysis has looked at it.

`fill_plan` turns what is not described into spans to analyse again (truncated, undescribed, failed, unprocessed);
static spans are left alone because there is nothing there to see.
"""
from __future__ import annotations

import json
import re
import subprocess

GAP_S = 20.0  # an entry speaks for at most this long after it when the next entry comes later
QUIET_KINDS = ("measure", "check", "note", "coverage")  # entries that are not a description of what happens
ORDER = ["described", "truncated", "static", "undescribed", "failed", "unprocessed"]


def _parsed(a):
    p = a.get("parsed")
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except ValueError:
            p = {}
    return p or {}


def _paint(bins, t0, t1, state, s0, res, rank):
    i0, i1 = max(0, int((t0 - s0) // res)), min(len(bins), int(-(-(t1 - s0) // res)))
    for i in range(i0, i1):
        if bins[i] is None or rank[state] < rank[bins[i]]:
            bins[i] = state


def measure_static(path, t0, t1, has_video, has_audio, timeout=600):
    """Shares of [t0, t1) that are frozen picture and silent sound (None when the stream is absent)."""
    dur = t1 - t0
    if dur <= 0:
        return None, None
    args = ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{t0:.3f}", "-t", f"{dur:.3f}", "-i", path]
    if has_video:
        args += ["-map", "0:v:0", "-vf", "fps=4,scale=320:-2,freezedetect=n=0.003:d=1"]
    if has_audio:
        args += ["-map", "0:a:0", "-af", "silencedetect=n=-45dB:d=1"]
    args += ["-f", "null", "-"]
    err = subprocess.run(args, capture_output=True, text=True, timeout=timeout).stderr

    def share(start_key, end_key):
        starts = [float(x) for x in re.findall(start_key + r":\s*([\d.]+)", err)]
        ends = [float(x) for x in re.findall(end_key + r":\s*([\d.]+)", err)]
        total = 0.0
        for k, s in enumerate(starts):
            e = ends[k] if k < len(ends) else dur
            total += max(0.0, min(e, dur) - s)
        return round(min(1.0, total / dur), 3)

    frozen = share(r"freeze_start", r"freeze_end") if has_video else None
    silent = share(r"silence_start", r"silence_end") if has_audio else None
    return frozen, silent


def audit(store, asset, start=None, end=None, res=1.0, probe=True, max_probe_s=1800.0):
    dur = float(asset.get("duration") or 0)
    s0 = max(0.0, float(start or 0.0))
    s1 = min(dur, float(end)) if end is not None else dur
    n = max(1, int(-(-(s1 - s0) // res)))
    rank = {k: i for i, k in enumerate(ORDER)}
    bins = [None] * n
    analyses = store.analyses(asset["asset_id"], s0, s1)
    by_an = {}
    for e in store.timeline(asset["asset_id"], s0, s1, None, 200000):
        if e["kind"] not in QUIET_KINDS and e.get("analysis_id"):
            by_an.setdefault(e["analysis_id"], []).append(e)
    sources = {}
    for a in analyses:
        p = _parsed(a)
        a_end = a["end"]
        cut = p.get("truncated_at")
        if cut is not None and a_end - cut > 2:
            _paint(bins, cut, a_end, "truncated", s0, res, rank)
            a_end = cut
        _paint(bins, a["start"], a_end, "undescribed", s0, res, rank)  # covered; descriptions below upgrade it
        ev = sorted(by_an.get(a["analysis_id"], []), key=lambda e: e["t0"])
        for k, e in enumerate(ev):
            nxt = ev[k + 1]["t0"] if k + 1 < len(ev) else a_end
            t1 = max(e.get("t1") or e["t0"], min(nxt, e["t0"] + GAP_S))
            _paint(bins, max(e["t0"], a["start"]), min(t1, a_end), "described", s0, res, rank)
        sources[a["analysis_id"]] = (a["start"], a["end"], a.get("mode"))
    for j in store.jobs(asset["asset_id"], limit=500):
        for seg in ((j.get("progress") or {}).get("segments") or []):
            if seg.get("state") == "FAILED" and seg.get("start") is not None:
                _paint(bins, seg["start"], seg["end"], "failed", s0, res, rank)
    bins = [b or "unprocessed" for b in bins]
    # measure the undescribed stretches: frozen and silent means static
    probe_info = []
    if probe:
        budget = max_probe_s
        has_v = asset.get("kind") == "video"
        has_a = bool((asset.get("probe") or {}).get("audio_streams", True))
        for (st, t0, t1) in _runs(bins, s0, res):
            if st != "undescribed" or budget <= 0:
                continue
            length = min(t1 - t0, budget)
            budget -= length
            try:
                frozen, silent = measure_static(asset["path"], t0, t0 + length, has_v, has_a)
            except Exception as ex:  # noqa: BLE001 - unmeasured stays "undescribed"
                probe_info.append({"start": t0, "end": t1, "error": repr(ex)[:120]})
                continue
            probe_info.append({"start": round(t0, 1), "end": round(t1, 1), "frozen_share": frozen, "silent_share": silent})
            still = (frozen is None or frozen >= 0.9) and (silent is None or silent >= 0.9)
            if still and length >= t1 - t0 - 1e-6:
                _paint(bins, t0, t1, "static", s0, res, {**rank, "static": -1})  # replaces this undescribed run
    runs = [{"state": st, "start": round(t0, 1), "end": round(min(t1, s1), 1)} for st, t0, t1 in _runs(bins, s0, res) if t0 < s1]
    totals = {k: 0.0 for k in ORDER}
    for r in runs:
        totals[r["state"]] += r["end"] - r["start"]
    span = max(1e-9, s1 - s0)
    return {"asset_id": asset["asset_id"], "span": [round(s0, 1), round(s1, 1)], "resolution_s": res,
            "shares": {k: round(v / span, 4) for k, v in totals.items() if v > 0},
            "accounted_share": round(sum(totals.values()) / span, 4), "intervals": runs, "probes": probe_info,
            "analyses": len(sources)}


def _runs(bins, s0, res):
    out, i = [], 0
    while i < len(bins):
        k = i
        while k + 1 < len(bins) and bins[k + 1] == bins[i]:
            k += 1
        out.append((bins[i], s0 + i * res, s0 + (k + 1) * res))
        i = k + 1
    return out


def fill_plan(report, duration, max_total_s=1800.0, min_len_s=2.0):
    """Spans to analyse so that the timeline becomes described (or shown static): truncated and undescribed first
    (something is known to happen there), then failed, then unprocessed; neighbours closer than 3 s are merged."""
    want = {"truncated": 0, "undescribed": 0, "failed": 1, "unprocessed": 2}
    runs = [r for r in report["intervals"] if r["state"] in want and r["end"] - r["start"] >= min_len_s]
    runs.sort(key=lambda r: (want[r["state"]], r["start"]))
    chosen, total = [], 0.0
    for r in runs:
        if total >= max_total_s:
            break
        e = min(r["end"], r["start"] + (max_total_s - total))
        chosen.append({"start": r["start"], "end": round(min(e, duration), 1), "why": r["state"]})
        total += e - r["start"]
    chosen.sort(key=lambda r: r["start"])
    merged = []
    for r in chosen:
        if merged and r["start"] - merged[-1]["end"] < 3.0:
            merged[-1]["end"] = max(merged[-1]["end"], r["end"])
            merged[-1]["why"] = ",".join(sorted(set(merged[-1]["why"].split(",") + [r["why"]])))
        else:
            merged.append(dict(r))
    return merged
