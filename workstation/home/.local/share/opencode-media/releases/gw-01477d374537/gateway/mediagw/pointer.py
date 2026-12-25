"""Where the pointer was in a screen recording, told to the perception model with each clip.

A screen recording made by the visual sandbox (sandbox_watch, its look-back recorder, a step) carries pointer.jsonl
beside the video: the pointer's root position, buttons and modifiers on the recording's own clock, its position in
the recording's picture (rx, ry) and as fractions of it (nx, ny). The pointer is drawn in the pictures, but a small
arrow is easy to miss at 2 fps and 448 px; the track says exactly where it was and when a button went down.

For a clip [start, end) this gives a short block for the prompt: where the pointer was at the clip's start, then
each click, drag and rest inside the clip on the clip's clock (MM:SS from the clip start, the clock the model answers
in), in the picture's pixels and as fractions. The pointer is the agent's or the user's point of attention: what
happens under it is most likely the effect of an input.

No key contents are ever in the track (only which modifiers were held), so nothing typed reaches the model.
"""
from __future__ import annotations

import json
import math
import os

NAME = "pointer.jsonl"
LIMIT = 16               # events per clip in the prompt
DWELL_S, STILL_PX = 0.8, 3
GAP_S = 2.0           # rows come at least once a second while the track runs


def sidecar(store, asset):
    """The pointer rows of a recording: pointer.jsonl beside any of its source files (newest first), or None."""
    refs = [asset.get("path")] + [r["ref"] for r in store.q(
        "SELECT ref FROM sources WHERE asset_id=? ORDER BY added DESC", (asset["asset_id"],))]
    for ref in refs:
        if not ref or "://" in ref:
            continue
        path = os.path.join(os.path.dirname(ref), NAME)
        if os.path.isfile(path):
            rows = []
            with open(path) as f:
                for line in f:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
            rows.sort(key=lambda r: r.get("t", 0))
            return rows or None
    return None


def _xy(r):
    """The position in the recording's picture (rx, ry when the recording was a region), and as fractions."""
    x, y = r.get("rx", r["x"]), r.get("ry", r["y"])
    frac = f" = {r['nx']:.2f},{r['ny']:.2f} of the frame" if "nx" in r else ""
    out = "" if r.get("inside", True) else " (outside the recorded area)"
    return f"({x},{y}){frac}{out}"


def events(rows, start, end):
    """Clicks, drags and rests in [start, end), in time order."""
    span = [r for r in rows if start <= r["t"] < end]
    out, held = [], {}
    prev = None
    for k, r in enumerate(span):
        before = set(prev["b"]) if prev else set(_at(rows, start - 1e-6)["b"] if _at(rows, start - 1e-6) else [])
        now = set(r["b"])
        for b in sorted(now - before):
            held[b] = (r, k)
        for b in sorted(before - now):
            if b not in held:
                continue
            s, sk = held.pop(b)
            path = sum(math.hypot(c["x"] - a["x"], c["y"] - a["y"]) for a, c in zip(span[sk:k], span[sk + 1:k + 1]))
            dist = math.hypot(r["x"] - s["x"], r["y"] - s["y"])
            out.append({"kind": "drag" if dist > 6 or path > 12 else "click", "button": b, "t0": s["t"], "t1": r["t"],
                        "from": s, "to": r, "path": round(path), "mods": s.get("m", [])})
        prev = r
    for b, (s, _) in held.items():           # still down at the clip's end
        out.append({"kind": "held", "button": b, "t0": s["t"], "t1": end, "from": s, "to": span[-1], "mods": s.get("m", [])})
    k = 0
    while k < len(span):
        j = k
        while j + 1 < len(span) and abs(span[j + 1]["x"] - span[k]["x"]) <= STILL_PX \
                and abs(span[j + 1]["y"] - span[k]["y"]) <= STILL_PX and not span[j + 1]["b"]:
            j += 1
        if span[j]["t"] - span[k]["t"] >= DWELL_S and not span[k]["b"]:
            out.append({"kind": "rest", "t0": span[k]["t"], "t1": span[j]["t"], "from": span[k]})
        k = j + 1
    out.sort(key=lambda e: e["t0"])
    return out


def _at(rows, t):
    best = None
    for r in rows:
        if r["t"] <= t:
            best = r
        else:
            break
    return best


def _clock(t):
    t = max(0.0, t)
    return f"{int(t // 60):02d}:{t % 60:04.1f}"


def note(rows, start, end):
    """The prompt block for the clip [start, end) (seconds on the recording's clock); None without a track."""
    if not rows:
        return None
    first = _at(rows, start) or next((r for r in rows if r["t"] >= start), None)
    if first is None or first["t"] >= end:
        return None
    if first["t"] < start - GAP_S and not any(start <= r["t"] < end for r in rows):
        return None              # the track had ended (it writes a row a second at least): where the pointer is, is unknown
    lines = [f"Pointer (from the recorder's pointer track; picture pixels; times from this clip's start). "
             f"At 00:00.0 it is at {_xy(first)}" + (f" with button {'+'.join(map(str, first['b']))} down" if first["b"] else "") + "."]
    evs = events(rows, start, end)
    for e in evs[:LIMIT]:
        mods = f" with {'+'.join(e['mods'])}" if e.get("mods") else ""
        if e["kind"] == "click":
            lines.append(f"{_clock(e['t0'] - start)} click (button {e['button']}){mods} at {_xy(e['from'])}")
        elif e["kind"] == "drag":
            lines.append(f"{_clock(e['t0'] - start)}-{_clock(e['t1'] - start)} drag (button {e['button']}){mods} "
                         f"from {_xy(e['from'])} to {_xy(e['to'])}, path {e['path']} px")
        elif e["kind"] == "held":
            lines.append(f"{_clock(e['t0'] - start)} button {e['button']} pressed{mods} at {_xy(e['from'])}, still down at the clip's end")
        else:
            lines.append(f"{_clock(e['t0'] - start)}-{_clock(e['t1'] - start)} rests at {_xy(e['from'])}")
    if len(evs) > LIMIT:
        lines.append(f"... {len(evs) - LIMIT} more pointer events in this clip")
    if not evs:
        last = _at(rows, end) or first
        lines.append(f"No click or drag in this clip; at its end the pointer is at {_xy(last)}.")
    lines.append("Where the pointer is, is where attention and input were: say what changes under or near it after a "
                 "click or drag, and whether the change follows the input.")
    return "\n".join(lines)
