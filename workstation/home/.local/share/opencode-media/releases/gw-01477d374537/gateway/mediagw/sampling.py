"""Adaptive, event-driven input for the video model: dense where something was measured to happen, sparse elsewhere.

The runner samples a video uniformly (its time markers are only true that way), so a span's time is never bent:
  - the whole span goes as a video at a low rate (2 fps): what happens around and between events;
  - each measured moment (a jump, something appearing, going or changing colour, a speed change; from motion.py run
    over the raw span at its own frame rate) goes as still frames at their exact times: the whole picture just before
    and at the moment, and, where the event is small, a crop at source size around it (the local view);
  - what was measured goes in the prompt as measurements (positions in pixels, times in seconds of the clip), apart
    from what the model is asked to judge: what the events are, whether what it sees agrees, what else happens.

How many frames, which crops and how large adapts to the events found: their number, size (a small event gets a crop,
a large one the whole picture), duration (a short excursion gets its return too), and the task's question.
"""
from __future__ import annotations

import subprocess

from . import geometry, motion

FPS = 2.0                   # the global video's rate
MAX_MOMENTS = 3             # measured moments given as still frames
MAX_IMAGES = 8              # still frames in all
CROP_SHARE = 0.3            # an event smaller than this share of the picture also gets a crop at source size
CROP_MIN = 192              # a crop is at least this many pixels a side (context around the object)
PRIORITY = {"jump": 0, "flicker": 1, "appearance": 1, "appeared": 2, "lost": 2, "speed_change": 3, "reacquired": 4,
            "occluded": 5}
LABEL = {"jump": "position jump", "flicker": "flicker", "appearance": "colour/appearance change", "appeared": "appeared", "lost": "gone",
         "speed_change": "speed change", "reacquired": "reappeared", "occluded": "hidden"}


def where(p, size):
    x, y = p[0] / size[0], p[1] / size[1]
    h = "left" if x < 0.33 else ("right" if x > 0.67 else "centre")
    v = "top" if y < 0.33 else ("bottom" if y > 0.67 else "middle")
    return f"{v}-{h}" if (h, v) != ("centre", "middle") else "centre"


def _box_around(points, size, pad):
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    x0, y0, x1, y1 = min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad
    w, h = max(CROP_MIN, x1 - x0), max(CROP_MIN, y1 - y0)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    x = int(min(max(0, cx - w / 2), max(0, size[0] - w)))
    y = int(min(max(0, cy - h / 2), max(0, size[1] - h)))
    w, h = int(min(w, size[0])), int(min(h, size[1]))
    return [x, y, w - w % 2, h - h % 2]


def moments(events):
    """The measured events worth a look, one per moment (within 0.15 s), most telling first, then in time order.
    A thing gone is placed when it was last seen (it is declared gone only after LOST_S)."""
    events = [dict(e, t=e["last_seen"]) if e["type"] == "lost" and e.get("last_seen") is not None else e for e in events]
    evs = sorted((e for e in events if e["type"] in PRIORITY), key=lambda e: (PRIORITY[e["type"]], e["t"]))
    out = []
    for e in evs:
        if all(abs(e["t"] - o["t"]) > 0.15 for o in out):
            out.append(e)
        if len(out) >= MAX_MOMENTS:
            break
    return sorted(out, key=lambda e: e["t"])


class _Space:
    """The pixels the prompt speaks in: those of the whole-picture still frames as they were produced (their stamp's
    image_size: the gateway sizes them onto the image encoder's grid, geometry.encoder_fit, and the model is given them
    as they are). The tracker measures in the clip's own pixels; every position, size and speed it reports is said in
    the stills' pixels instead, so a measurement, an image and the model's answer (POINT n: [x, y] in image k) share one
    space. still None: the stills' size the model sees is not known; the clip's pixels are spoken."""

    def __init__(self, size, still=None):
        self.size, self.still = tuple(size), tuple(still) if still else tuple(size)
        self.k = (self.still[0] / size[0], self.still[1] / size[1])

    def p(self, q):
        return [int((q[0] + 0.5) * self.k[0]), int((q[1] + 0.5) * self.k[1])]

    def d(self, v):
        return v * (self.k[0] + self.k[1]) / 2

    def box(self, b):
        x0, y0 = int(b[0] * self.k[0]), int(b[1] * self.k[1])
        return [x0, y0, max(1, round((b[0] + b[2]) * self.k[0]) - x0), max(1, round((b[1] + b[3]) * self.k[1]) - y0)]

    def event(self, e):
        out = dict(e)
        for k in ("frm", "to", "at", "predicted"):
            if out.get(k):
                out[k] = self.p(out[k])
        for k in ("distance_px", "usual_speed_px_s"):
            if out.get(k) is not None:
                out[k] = self.d(out[k])
        return out


DEFAULT_QUESTION = {True: ("Say what each measured moment is: ordinary motion or a transition, an object teleporting (a "
                           "position jump), a rendering glitch, a UI change, or something else, and whether what you see in "
                           "the images and video agrees with the measurement. Then say anything else that happens that the "
                           "measurements do not mention."),
                    False: ("Say what happens at each of the moments the still frames show (ordinary motion or a transition, "
                            "an object teleporting, a rendering glitch, a UI change, or something else) and where in the "
                            "picture, then anything else that happens in the video.")}


def plan_span(path, goal="", question="", measured=None, with_measured=True):
    """What to show the model of one span (an MP4), free of any picture contract: the keyframes (times asked, crops in
    the clip's pixels, each with its role: the whole picture just before a moment, at it, or a close-up) and the plan
    (the clip's size and rate, the measured moments and tracks in clip pixels, the task). Nothing here says a picture's
    size or a frame's time: the pipeline makes the stills on the worker's contract at the job's time and render() says
    them from what was produced (the stills' stamps and shown times), so a renegotiated contract or a decimated video
    re-says them. ``measured``: motion.from_clip output, if already run."""
    m = measured or motion.from_clip(path)
    size, rate = m["size"], m["rate"]
    dt = 1.0 / rate
    keys = []
    picked = moments(m["events"])
    for n, e in enumerate(picked, 1):
        pts = [p for p in (e.get("frm"), e.get("to"), e.get("at"), e.get("predicted")) if p]
        keys.append({"t": round(max(0.0, e["t"] - dt), 3), "crop": None, "role": "before", "moment": n})
        keys.append({"t": round(e["t"], 3), "crop": None, "role": "moment", "moment": n})
        box = e.get("box")
        small = box and box[2] * box[3] < CROP_SHARE * size[0] * size[1]
        if pts and small:
            pad = max(box[2], box[3]) if box else 48
            if e["type"] == "jump" and len(pts) >= 2 and abs(pts[0][0] - pts[1][0]) + abs(pts[0][1] - pts[1][1]) > 2 * CROP_MIN:
                crop = _box_around([e["to"]], size, pad)                    # far apart: where it went, close up
            else:
                crop = _box_around(pts, size, pad)
            keys.append({"t": round(e["t"], 3), "crop": crop, "role": "close", "moment": n})
    keys = keys[:MAX_IMAGES]
    for k in keys:
        k["label"] = f"{ROLE[k['role']]} (moment {k['moment']})"
    # the objects that really travel (a sliver of a drifting background barely does), longest seen first
    tracks = sorted((t for t in m["tracks"] if t["speed_px_s"] >= 30 and len(t["path"]) >= 4),
                    key=lambda t: -(t["to"] - t["from"]))[:3]
    plan = {"size": list(size), "rate": rate, "goal": goal or "", "with_measured": bool(with_measured),
            "moments": [dict(_slim(e), n=n, what=LABEL[e["type"]]) for n, e in enumerate(picked, 1)],
            "tracks": [{k: t[k] for k in ("track", "from", "to", "box", "speed_px_s", "path", "turns_at") if t.get(k) is not None}
                       for t in tracks]}
    return {"keyframes": keys, "fps": FPS, "plan": plan, "question": question or DEFAULT_QUESTION[bool(with_measured)],
            "moments": [_slim(e) for e in picked],
            "measured": {"events": [_slim(e) for e in m["events"]][:40], "tracks": tracks, "size": size, "rate": rate,
                         "frames": m["frames"], "track_ms_p50": m.get("ms_p50"),
                         **({"tracker": m["tracker"]} if m.get("tracker") else {})}}


ROLE = {"before": "whole picture just before", "moment": "whole picture at", "close": "close-up at"}
STILLS = "⟦stills⟧"          # where a job's question takes the text render() makes from the stills produced for it


def _still_size(s):
    st = (s or {}).get("geometry")
    return list(st["image_size"]) if st else None


def say_stills(keyframes, stills, offset=0.0, plan=None):
    """The one place a still frame is described to the model: (lines, labels), from the stills as produced
    (pipeline._prepare: their stamps' image_size and the time of the frame each one shows) and the keyframes they were
    made for (role, moment). A whole picture asked just before a moment that shows the moment itself or later (a
    decimated video has no frame between) says so instead of 'just before'; a frame shown later than asked says both.
    Times are seconds of the clip (asset time - offset). Without a produced still (none made) the time asked is said as
    asked, marked so."""
    moments = {m["n"]: m for m in (plan or {}).get("moments") or []}
    whole = next((_still_size(s) for k, s in zip(keyframes, stills) if not k.get("crop") and _still_size(s)), None)
    clip = (plan or {}).get("size")
    lines, labels = [], []
    for i, k in enumerate(keyframes):
        s = stills[i] if i < len(stills) else None
        size = _still_size(s)
        px = f"{size[0]}x{size[1]} px" if size else "size as the model sees it not known"
        if s is None or s.get("t") is None:
            label = f"{k.get('label') or 'still'} ({px}), asked for {k['t'] - offset:.2f} s (the frame shown is not known)"
        else:
            t, asked = s["t"] - offset, (s.get("asked", k["t"])) - offset
            m = moments.get(k.get("moment")) if k.get("moment") else None
            mt = None if m is None else m["t"] - offset
            role = k.get("role")
            if role == "before" and m is not None:
                label = (f"whole picture ({px}) at {t:.2f} s, just before moment {m['n']}" if t < mt - 5e-4 else
                         f"whole picture ({px}) at {t:.2f} s: asked for {asked:.2f} s, just before moment {m['n']} "
                         f"(measured at {mt:.2f} s), but the video has no frame between, so this shows the moment itself "
                         f"or after it, not before")
            elif role == "moment" and m is not None:
                label = f"whole picture ({px}) at {t:.2f} s, moment {m['n']} ({m['what']})" + (
                    "" if abs(t - mt) <= 5e-4 else f", the first frame at or after the measured {mt:.2f} s")
            elif role == "close" and m is not None:
                sb = _Space(clip, whole).box(k["crop"]) if clip and k.get("crop") else None
                label = f"close-up ({px}) at {t:.2f} s" + (f" of the whole picture's [{sb[0]},{sb[1]},{sb[2]}x{sb[3]}]"
                                                         if sb else "") + f" (moment {m['n']})" + (
                    "" if abs(t - mt) <= 5e-4 else f", the first frame at or after the measured {mt:.2f} s")
            else:
                label = f"{k.get('label') or 'still'} ({px}) at {t:.2f} s" + (
                    "" if abs(t - asked) <= 5e-4 else f" (asked for {asked:.2f} s: the first frame at or after it)")
        labels.append(label)
        lines.append(f"  image {i + 1}: {label}")
    if lines:
        lines.insert(0, "The images before the video are still frames of this clip at exact times:")
    return lines, labels


def render(plan, question, keyframes, stills, offset=0.0):
    """(text, labels): the adaptive prompt of plan_span's plan, said from the stills produced for the job (say_stills)
    and in their pixels: the measurements are moved from the clip's pixels to the produced whole pictures' (their
    stamps' image_size), so a renegotiated contract re-says every number."""
    whole = next((_still_size(s) for k, s in zip(keyframes, stills) if not k.get("crop") and _still_size(s)), None)
    space = _Space(plan["size"], whole)
    image_lines, labels = say_stills(keyframes, stills, offset, plan)
    lines = [_say(m["n"], space.event(dict(m, t=m["t"] - offset, **({"since": m["since"] - offset} if m.get("since") is not None else {}))),
                  space.still) for m in plan.get("moments") or []]
    tracks = plan.get("tracks") or []
    track_lines = [f"object {t['track']}: seen {t['from'] - offset:.2f}-{t['to'] - offset:.2f} s, about "
                   f"{space.box(t['box'])[2]}x{space.box(t['box'])[3]} px, {space.d(t['speed_px_s']):.0f} px/s, path "
                   + " ".join("{:.1f}s({},{})".format(p[0] - offset, *space.p(p[1:3])) for p in t["path"][:8])
                   + (f", sharp turns at {t['turns_at'][:6]} s" if t.get("turns_at") else "")
                   for t in tracks]
    with_measured = plan.get("with_measured", True)
    W, H = space.still
    out = []
    if plan.get("goal"):
        out.append(f"Task: {plan['goal']}")
    out += image_lines
    out.append(f"The video is the whole clip at {FPS:g} frames a second; its time markers are seconds of the clip.")
    if with_measured:
        out.append(f"Measured by a motion tracker over every frame (exact measurements, not interpretations; positions in "
                   + (f"pixels of the {W}x{H} whole-picture images" if whole else
                      f"pixels of the clip's {W}x{H} frames; the size the model sees them at is not known")
                   + ", x to the right, y down):")
        out += [f"  - {line}" for line in (lines or ["no object jumped, appeared, vanished or changed colour"])]
        out += [f"  - {line}" for line in track_lines]
    out.append(question or DEFAULT_QUESTION[bool(with_measured)])
    out.append("Answer with one line per moment, 'MOMENT n: <what it is> - <what you see that shows it>', then "
               "'OTHER: ...', then 'UNSURE: ...' for what you cannot tell. Do not invent positions you cannot see.")
    out.append(geometry.ANSWER)
    return "\n".join(out), labels


def _slim(e):
    return {k: e[k] for k in ("type", "track", "t", "frm", "to", "at", "predicted", "distance_px", "dt_s", "last_seen",
                              "appearances", "since",
                              "usual_speed_px_s", "colour_change", "ratio", "gap_s", "box") if e.get(k) is not None}


def _say(n, e, size):
    W, H = size
    if e["type"] == "jump":
        return (f"moment {n} at {e['t']:.2f} s: object {e['track']} jumped from ({e['frm'][0]},{e['frm'][1]}) "
                f"[{where(e['frm'], size)}] to ({e['to'][0]},{e['to'][1]}) [{where(e['to'], size)}], {e['distance_px']:.0f} px "
                f"in {e['dt_s']:.3f} s" + (f" (its usual speed {e['usual_speed_px_s']:.0f} px/s)" if e.get("usual_speed_px_s") else "")
                + (f"; its colour changed (Lab distance {e['colour_change']:.0f})" if e.get("colour_change", 0) > 28 else ""))
    if e["type"] == "appearance":
        return f"moment {n} at {e['t']:.2f} s: object {e['track']} changed colour (Lab distance {e['colour_change']:.0f}) at ({e['at'][0]},{e['at'][1]}) [{where(e['at'], size)}]"
    if e["type"] == "flicker":
        return (f"moment {n} at {e['t']:.2f} s: something appeared and went {e['appearances']} times since {e['since']:.2f} s "
                f"at ({e['at'][0]},{e['at'][1]}) [{where(e['at'], size)}] (a flicker)")
    if e["type"] == "speed_change":
        return f"moment {n} at {e['t']:.2f} s: object {e['track']} moved {e['ratio']:.1f}x as fast over the last second as over the two before"
    p = e.get("at") or e.get("predicted")
    if e["type"] == "lost":
        return f"moment {n} at {e['t']:.2f} s: object {e['track']} last seen at ({p[0]},{p[1]}) [{where(p, size)}], not seen again in the clip's next {1.2:.1f} s"
    return f"moment {n} at {e['t']:.2f} s: object {e['track']} {LABEL[e['type']]} at ({p[0]},{p[1]}) [{where(p, size)}]"


def duration(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, timeout=60)
    return float(p.stdout.strip() or 0)
