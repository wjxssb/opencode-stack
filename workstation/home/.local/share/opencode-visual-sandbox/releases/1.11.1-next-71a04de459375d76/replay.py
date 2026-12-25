"""Replayable perception history: what the sandbox's one session recording saw around each step, kept in the screen
journal (the evidence store every step already writes to) and read back by step, trace, time, window or event.

Record first, analyse later (2026-12-09): one recorder runs for the whole agent session (watch.Roll: one ffmpeg,
one-second MPEG-TS segments, the cursor drawn in). After every input, the seconds around it (PRE before the input,
POST after the step returned) are sealed: each whole segment goes into the journal as a content-addressed object
(the same second sealed by two neighbouring steps is stored once), and a "clip" event joins them to the step id, the
step's traceparent and the session. Nothing is recorded again to look again.

The sealed span is then read once, cheaply, on the CPU: its frames small and grey (dynamics.events) for what
appeared and vanished, what kept moving, what changed for good. A short-lived dialog is cut out of the recording at
the moment it showed (its own pixels, decoded from the recording: never enlarged) and stored next to the clip; the
agent is told at its next step. Only when the time course itself is the question (dynamics.temporal_reasons: motion
to the end, several short-lived changes, a drag, a sound) is the span handed to the Media Gateway's video model, as
a job that runs while the agent goes on: the 9B model is never in the path of a step.

Retention: clip events are the journal's own events (its gc drops them with steps after 30 days). On top of that,
clips whose span showed nothing beyond the step's own effect expire after PLAIN_DAYS, and over BUDGET the oldest plain
clips go first; clips with events, a step error, a job or a pin are kept for the journal's step retention.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import time

import dynamics

FFMPEG = os.environ.get("OPENCODE_VISUAL_SANDBOX_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("OPENCODE_VISUAL_SANDBOX_FFPROBE", "ffprobe")
PRE = float(os.environ.get("OPENCODE_VISUAL_SANDBOX_REPLAY_PRE", "5"))
POST = float(os.environ.get("OPENCODE_VISUAL_SANDBOX_REPLAY_POST", "5"))
PLAIN_DAYS = float(os.environ.get("OPENCODE_VISUAL_SANDBOX_REPLAY_PLAIN_DAYS", "3"))
BUDGET = int(float(os.environ.get("OPENCODE_VISUAL_SANDBOX_REPLAY_BUDGET_GB", "6")) * 1024 ** 3)
SCHEMA = "opencode-visual-sandbox/clip/1"
FEEDBACK_S, FEEDBACK_PX = 0.15, 60


def run(argv, timeout=60, **kw):
    return subprocess.run(["nice", "-n", "10", *argv], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, **kw)


def probe_pts(paths):
    """Presentation time (s) of every video frame of segments joined in order."""
    out = run([FFPROBE, "-v", "error", "-select_streams", "v", "-show_entries", "frame=pts_time", "-of", "default=nw=1:nk=1",
               "concat:" + "|".join(paths)]).stdout.decode()
    out = [x.strip().strip(",") for x in out.split()]
    return [float(x) for x in out if re.fullmatch(r"-?[0-9.]+", x)]


def small_frames(paths, size):
    """The joined segments' frames, small and grey as dynamics reads them, in decoding order."""
    from PIL import Image
    w, h = max(1, size[0] // dynamics.REDUCE), max(1, size[1] // dynamics.REDUCE)
    raw = run([FFMPEG, "-nostdin", "-v", "error", "-i", "concat:" + "|".join(paths), "-vf",
               f"scale={w}:{h}:flags=area,format=rgb24", "-fps_mode", "passthrough", "-f", "rawvideo", "-"]).stdout
    n, one = len(raw) // (w * h * 3), w * h * 3
    return [Image.frombytes("RGB", (w, h), raw[i * one:(i + 1) * one]) for i in range(n)]


def frame_at(paths, offset):
    """The frame `offset` seconds into the joined segments, at the recording's own size (PNG bytes). (The first frame
    at or after it: with repeated frames dropped, prefer frame_no for what was on screen at a moment.)"""
    return run([FFMPEG, "-nostdin", "-v", "error", "-i", "concat:" + "|".join(paths), "-ss", f"{max(0.0, offset):.3f}",
                "-frames:v", "1", "-f", "image2", "-c:v", "png", "-"]).stdout


def frame_no(paths, n):
    """The n-th decoded frame of the joined segments (PNG bytes): the picture as it was from that frame's time until the
    next kept frame."""
    return run([FFMPEG, "-nostdin", "-v", "error", "-i", "concat:" + "|".join(paths), "-vf", f"select=eq(n\\,{int(n)})",
                "-fps_mode", "passthrough", "-frames:v", "1", "-f", "image2", "-c:v", "png", "-"]).stdout


def clip_geometry(roll, at):
    """The opencode.screen-geometry/1 stamp of a kept span's file: the recorder's stamp (where its pictures lie on the
    root, its clock) at `at`, the epoch time of the span's first frame (file time 0 once assembled). A recorder that is
    gone (Folder) is read from the geometry.json it left. None when neither says it."""
    import coordinate_mapping
    st = None
    try:
        if callable(getattr(roll, "geometry", None)):
            st = roll.geometry()
        elif getattr(roll, "dir", None) and os.path.exists(os.path.join(roll.dir, "geometry.json")):
            with open(os.path.join(roll.dir, "geometry.json")) as f:
                st = json.load(f)
        if st is None or st.get("schema") != coordinate_mapping.SCREEN_GEOMETRY:
            return None
        if st.get("recording_id") is not None and st["recording_id"] != getattr(roll, "recording_id", None):
            return None
        st = coordinate_mapping.screen_stamp(st.get("display_fingerprint"), st["root_size"], coordinate_mapping._region(st),
                                             st["image_size"], coordinate_mapping._rect(st), st.get("cursor_drawn"),
                                             epoch0=(st.get("clock") or {}).get("epoch0"), pts0=(st.get("clock") or {}).get("pts0"))
        clock = st["clock"]
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (clock["epoch0"], clock["pts0"], at)):
            return coordinate_mapping.retimed(st, None, "unknown")
        return coordinate_mapping.retimed(st, round(at, 3), "recorder")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError):
        return None


def feedback(summary, point, t_s=FEEDBACK_S, reach=FEEDBACK_PX):
    """Short-lived changes that are the input's own feedback (a button's pressed state, a focus ring): begun within t_s
    of the input, touching the input point. Moved out of events (into input_feedback): they are no anomaly and no
    reason for a continuous look."""
    if not point or not summary.get("events"):
        return summary
    px, py = point[:2]
    own, rest = [], []
    for e in summary["events"]:
        x, y, w, h = e["region"]
        near = x - reach <= px <= x + w + reach and y - reach <= py <= y + h + reach
        (own if near and e["from_s"] <= t_s else rest).append(e)
    summary["events"], summary["input_feedback"] = rest, own
    return summary


class ControlChanged(Exception):
    """The unsaved tail might contain material outside this operation's ownership."""


def require(allowed, *, fresh=False):
    if allowed is not None and not allowed(fresh=fresh):
        raise ControlChanged("the recorder's control epoch or Live run changed or could not be verified")


def same_control(folder, epoch):
    """A recovered recording must prove ownership, including after a take-over and hand-back."""
    if type(epoch) is not int or epoch < 0:
        return False
    try:
        with open(os.path.join(os.path.dirname(folder), "control.json")) as f:
            current = json.load(f)
    except (OSError, ValueError):
        return False
    return (isinstance(current, dict) and current.get("mode") == "agent" and
            type(current.get("epoch")) is int and current["epoch"] == epoch)


def pending(journal, roll, *, step, owner, session, card, t_input, t_done, call=None, app=None, apps=None, tool=None,
            live_status="disabled", live_session=None):
    """Say in the journal, before anything is kept, that a step's span is to be sealed, with what it takes to seal it
    from the recorder's folder later (recover): a crash between a step and its seal then leaves a record, and the
    span is either sealed at the next start or told as lost (2026-12-10, D-2: a lost span used to leave nothing)."""
    return journal.event("clip_pending", "visual-sandbox", t=t_input, card=card, owner=owner, session=session,
                         actor="agent", step=step, recording_id=roll.recording_id, dir=roll.dir, epoch0=roll.epoch0,
                         control_epoch=getattr(roll, "control_epoch", None), live_status=live_status, live_session=live_session,
                         pts0=roll.pts0, segment_s=roll.SEGMENT, fps=roll.fps, size=list(roll.size),
                         encoding=roll.encoding, capability=getattr(roll, "capability", None), input_at=t_input,
                         returned_at=t_done, call=call, app=app, apps=apps, tool=tool)


def settle(journal, step):
    """The step's clip (or its loss) is journaled: its pending and hold records go."""
    with journal.lock:
        journal.db.execute("DELETE FROM event WHERE kind IN ('clip_pending', 'clip_hold') AND step = ?", (step,))


class Folder:
    """A recorder that is gone, read from the folder it left (recover): its segments and clock as the pending
    record kept them. It never records, so seal never waits on it."""
    def __init__(self, p):
        self.dir, self.recording_id, self.epoch0, self.pts0 = p["dir"], p["recording_id"], p["epoch0"], p.get("pts0")
        self.SEGMENT, self.fps, self.size = p.get("segment_s") or 1, p.get("fps"), tuple(p["size"])
        self.encoding, self.capability, self.began, self.stopped = p.get("encoding"), p.get("capability"), 0.0, True
        # A pending record is often created before the recorder calibrates.
        calibrated = clip_geometry(self, self.epoch0)
        self.anchored = bool(calibrated and calibrated["clock"]["basis"] == "recorder")
        if self.anchored:
            self.epoch0, self.pts0 = (calibrated["clock"][key] for key in ("epoch0", "pts0"))

    def segment(self, k):
        return os.path.join(self.dir, f"seg-{k:06d}.ts")

    def alive(self):
        return False


def recover(journal, owner=None, root=None, older_than=0.0, now=None):
    """Spans said pending and never sealed (the process died, or the folder went first): sealed now from the folder
    they were recorded in when it is still there (under root, when given), else journaled as lost with the reason.
    Nothing is recorded again. Returns {"sealed": n, "lost": n}."""
    now = now or time.time()
    out = {"sealed": 0, "lost": 0}
    for p in journal.events(owner=owner, kinds=["clip_pending"], until=now - older_than, limit=500):
        if journal.events(owner=p.get("owner"), step=p["step"], kinds=["clip", "clip_lost"], limit=1):
            settle(journal, p["step"])
            continue
        where = p.get("dir") or ""
        usable = os.path.isdir(where) and (root is None or os.path.realpath(where).startswith(os.path.realpath(root) + os.sep))
        clip = None
        if usable and p.get("epoch0") is not None:
            try:
                def allowed(*, fresh=False):
                    # An interrupted Live run has no independently verifiable continuous lease on restart.
                    status, session = p.get("live_status"), p.get("live_session")
                    if status != "disabled":
                        if status not in ("offline", "absent") or not isinstance(session, str) or not session:
                            return False
                        if fresh:
                            import livelink
                            if livelink.local_status(livelink.transport(), session) != status:
                                return False
                    return same_control(where, p.get("control_epoch"))
                require(allowed)
                clip = seal(journal, Folder(p), step=p["step"], owner=p.get("owner"), session=p.get("session"),
                            card=p.get("card"), t_input=p["input_at"], t_done=p["returned_at"], size=tuple(p["size"]),
                            tool=p.get("tool"), call=p.get("call"), app=p.get("app"), apps=p.get("apps"),
                            recovered=True, allowed=allowed)
            except Exception as err:  # noqa: BLE001 - told as lost below
                where = f"{where} ({type(err).__name__}: {err})"[:300]
        if clip:
            out["sealed"] += 1
            continue
        journal.event("clip_lost", "visual-sandbox", t=p["input_at"], card=p.get("card"), owner=p.get("owner"),
                      session=p.get("session"), actor="agent", step=p["step"], keyframe=True,
                      recording_id=p.get("recording_id"), call=p.get("call"), input_at=p["input_at"],
                      reason="the recorder's folder was gone before this step's span was kept" if not usable else
                             f"the span could not be read from the recorder's folder: {where}")
        settle(journal, p["step"])
        out["lost"] += 1
    return out


def seal(journal, roll, *, step, owner, session, card, t_input, t_done, size, sound=False, tool=None, error=None,
         gateway=None, trace=None, point=None, call=None, app=None, apps=None, recovered=False, allowed=None, since=None):
    """Keep the recording around one step and read it once. Waits for the segment after the span to exist (so every
    kept segment is whole): call it off the request path. Returns the clip record (also journaled) or None. A last
    segment the recorder had not closed (it died, or the wait ran out) is kept marked partial."""
    if roll is None or roll.began is None or roll.epoch0 is None:
        return None
    # The first segment is timed approximately. The recorder publishes its
    # calibrated pair once the third closes. Recompute the span after waiting
    # and keep this same clock snapshot for both selection and attribution.
    deadline = time.monotonic() + roll.SEGMENT + POST + 3
    while True:
        require(allowed)
        stamp = clip_geometry(roll, roll.epoch0)
        anchored = bool(stamp and stamp["clock"]["basis"] == "recorder")
        epoch0 = stamp["clock"]["epoch0"] if anchored else roll.epoch0
        base_pts = stamp["clock"]["pts0"] if anchored else roll.pts0
        a, b = t_input - PRE - epoch0, t_done + POST - epoch0
        first, last = max(0, int(max(0.0, a) // roll.SEGMENT) - 1), int(max(0.0, b) // roll.SEGMENT)
        if not roll.alive() or time.monotonic() >= deadline:
            break
        if os.path.exists(roll.segment(last + 1)) and (anchored or not hasattr(roll, "rough0")):
            break
        time.sleep(0.05)
    flushed = roll.tail_closed() if hasattr(roll, "tail_closed") and not roll.alive() else False
    if since is not None:
        if not anchored or t_input < since:
            raise ControlChanged("the first frame of this Live recording is unverified")
        # Ignore whole segments spanning a rejoin; never infer a frame time from the segment index.
        while first <= last and os.path.exists(roll.segment(first)):
            start = epoch0 + roll.begins_at(first, measured=True)
            if start >= since:
                break
            first += 1
        if first > last:
            raise ControlChanged("no complete segment in this Live run")
    ks = [k for k in range(first, last + 1) if os.path.exists(roll.segment(k))]
    if not ks or ks[0] != first or len(ks) != ks[-1] - ks[0] + 1:
        return None
    paths = [roll.segment(k) for k in ks]
    # the recorder closes a segment when it opens the next one, or when it stops cleanly
    closed = os.path.exists(roll.segment(ks[-1] + 1)) or flushed
    blobs = []
    for k, p in zip(ks, paths):
        with open(p, "rb") as f:
            blobs.append((k, f.read()))
    # Check after the last read, including a partially written tail. From here on, use the
    # immutable snapshot; no subsequent decoder can see bytes appended during a handoff.
    require(allowed, fresh=True)
    # held before they are stored: a trim in another process cannot drop them while this span is being read
    journal.event("clip_hold", "visual-sandbox", t=t_input, owner=owner, session=session, step=step,
                  segments=[{"sha256": hashlib.sha256(data).hexdigest()} for _, data in blobs])
    segments = []
    for k, data in blobs:
        ref = journal.put_bytes(data, "ts", roll.size)
        segments.append({"sha256": ref["sha256"], "k": k, "bytes": ref["bytes"]})
    if allowed is not None:
        paths = [str(journal.path(s["sha256"], "ts")) for s in segments]
    if not closed:
        segments[-1]["partial"] = True
    if base_pts is None and os.path.exists(roll.segment(0)):
        first = probe_pts([roll.segment(0)])
        base_pts = first[0] if first else None
    pts = probe_pts(paths)
    base = base_pts if base_pts is not None else (pts[0] - ks[0] * roll.SEGMENT if pts else 0.0)
    epochs = [epoch0 + (p - base) for p in pts]
    clip = {"schema": SCHEMA, "recording_id": roll.recording_id, "segments": segments, "fps": roll.fps,
            "size": list(roll.size), "encoding": roll.encoding, "from": epochs[0] if epochs else epoch0 + ks[0],
            "to": epochs[-1] if epochs else epoch0 + ks[-1] + 1, "input_at": t_input, "returned_at": t_done,
            "pre_s": PRE, "post_s": POST, "frames": len(pts), "tool": tool, "error": error,
            "capability": getattr(roll, "capability", None), "call": call, "app": app, "apps": apps}
    # where the file's pictures lie on the screen and when its first frame was: what every picture made of it says
    measured = anchored and bool(pts)
    if stamp:
        import coordinate_mapping
        stamp = coordinate_mapping.retimed(stamp, round(epochs[0], 3) if measured else None,
                                           "recorder" if measured else "unknown")
    clip["geometry"] = stamp
    clip["clock_basis"] = "recorder" if measured else "estimated"
    if not closed:
        clip["partial_end"] = ("the recorder had not closed its last second when this span was kept (it stopped or "
                               "the wait ran out): the end of the span may be short")
    if recovered:
        clip["recovered"] = "sealed after a restart from the recorder's folder"
    # read the time after the input, cheaply
    try:
        smalls = small_frames(paths, roll.size)
        n = min(len(smalls), len(epochs))
        # repeated frames are dropped from the recording: the screen as it was at the input is the last kept frame
        # at or before it (up to a second earlier on a still screen)
        first = max([i for i in range(n) if epochs[i] <= t_input] or [0])
        keep = list(range(first, n))
        summary = dynamics.events([smalls[i] for i in keep], [epochs[i] for i in keep], tuple(roll.size), t_input)
        for ev in summary.get("events", []):
            ev["frame_no"] = keep[ev["frame"]]           # in the joined segments
        feedback(summary, point)
    except Exception as err:  # noqa: BLE001 - the clip is kept without its reading
        summary = {"error": f"{type(err).__name__}: {err}", "events": []}
    # each short-lived change: its own pixels at the moment it showed, decoded from the recording
    for ev in summary.get("events", []):
        moment = t_input + (ev["from_s"] + ev["to_s"]) / 2
        start = epochs[0] if epochs else epoch0 + ks[0]
        if "frame_no" in ev:
            png = frame_no(paths, ev["frame_no"])
            shown = epochs[ev["frame_no"]] if ev["frame_no"] < len(epochs) else None
        else:
            png = frame_at(paths, moment - start)          # the first frame at or after it
            shown = next((e for e in epochs if e >= moment - 5e-4), None)
        if not png:
            continue
        from PIL import Image
        import io
        import coordinate_mapping
        full = Image.open(io.BytesIO(png)).convert("RGB")
        x, y, w, h = ev["region"]
        m = 24
        box = (max(0, x - m), max(0, y - m), min(full.width, x + w + m), min(full.height, y + h + m))
        ev["at"] = round(moment, 3) if measured else None
        if not measured:
            shown = None
        # the decoded frame and its crop, stamped from the clip's stamp at the time of the frame decoded (not the
        # moment asked: a still screen keeps no frame there)
        fst = None
        if clip["geometry"] is not None:
            fst = coordinate_mapping.retimed(coordinate_mapping.scaled(clip["geometry"], full.size),
                                             None if shown is None else round(shown, 3), "recorder" if shown is not None else "unknown")
        ev["frame"] = dict(journal.put_image(full), **({"geometry": fst} if fst else {}))
        ev["crop"] = dict(journal.put_image(full.crop(box)), box=list(box),
                          **({"geometry": coordinate_mapping.cropped(fst, [box[0], box[1], box[2] - box[0], box[3] - box[1]])}
                             if fst else {}))
        ev["pixels"] = f"decoded from the recording ({roll.encoding}); the crop is at the recording's own scale"
    reasons = dynamics.temporal_reasons(summary, tool=tool, sound=sound)
    clip.update(dynamics=summary, temporal=reasons)
    if reasons and gateway is not None:
        require(allowed)
        clip["analysis"] = gateway(clip, reasons)
    clip["kept"] = "evidence" if (summary.get("events") or error or clip.get("analysis") or reasons) else "plain"
    require(allowed)
    clip["event_id"] = journal.event("clip", "visual-sandbox", t=t_input, card=card, owner=owner, session=session,
                                     actor="agent", step=step, keyframe=clip["kept"] == "evidence",
                                     traceparent=trace, **{k: v for k, v in clip.items() if k != "event_id"})
    settle(journal, step)
    return clip


def assemble(journal, segments, out):
    """A clip's kept segments as one MP4 (stream copy: the recording's own pictures)."""
    ordered = sorted(segments, key=lambda s: s["k"])
    if not ordered or any(a.get("partial") or b["k"] != a["k"] + 1 for a, b in zip(ordered, ordered[1:])):
        raise ValueError("cannot assemble disjoint recording segments")
    paths = []
    for s in ordered:
        p = journal.path(s["sha256"], "ts")
        if not os.path.exists(p):
            raise FileNotFoundError(f"segment {s['sha256'][:12]} is no longer kept")
        paths.append(str(p))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = out + ".part.mp4"
    r = run([FFMPEG, "-nostdin", "-v", "error", "-y", "-i", "concat:" + "|".join(paths), "-c", "copy",
             "-movflags", "+faststart", tmp], timeout=120)
    if r.returncode != 0 or not os.path.exists(tmp):
        raise RuntimeError(r.stderr.decode(errors="replace")[-300:])
    os.replace(tmp, out)
    return out


def merge_segments(clips):
    """The segments of several clips, each once, in order: a span of steps is one recording."""
    seen = {}
    for c in clips:
        if c.get("recording_id") is None:
            continue
        for s in c.get("segments") or []:
            key = (c["recording_id"], s["k"])
            previous = seen.get(key)
            # A segment saved while the recorder was still writing can later have a complete copy.
            if previous is None or (previous.get("partial") and not s.get("partial")):
                seen[key] = s
    by_rec = {}
    for (rec, k), s in seen.items():
        by_rec.setdefault(rec, []).append(s)
    return by_rec


def contiguous_segments(clips):
    """Separate missing seconds and partial endings so a file never joins across a known gap."""
    for rec, segments in merge_segments(clips).items():
        run = []
        for segment in sorted(segments, key=lambda s: s["k"]):
            if run and (segment["k"] != run[-1]["k"] + 1 or run[-1].get("partial")):
                yield rec, run
                run = []
            run.append(segment)
        if run:
            yield rec, run


def trim(journal, now=None, budget=BUDGET, plain_days=PLAIN_DAYS):
    """Expire plain clips after plain_days; over budget, the oldest plain clips first. Evidence clips (events, an
    error, an analysis) are left to the journal's own step retention. Segments still used by another clip stay."""
    now = now or time.time()
    db = journal.db
    with journal.lock:
        db.execute("DELETE FROM event WHERE kind = 'clip' AND keyframe = 0 AND t < ?", (now - plain_days * 86400,))
        # a hold outlives its seal only when the sealing process died mid-way: recover tells that span
        db.execute("DELETE FROM event WHERE kind = 'clip_hold' AND t < ?", (now - 86400,))

        def clip_bytes():
            return db.execute("SELECT coalesce(sum(f.bytes),0) FROM frame f WHERE f.ext = 'ts'").fetchone()[0]
        while clip_bytes() > budget:
            oldest = db.execute("SELECT id FROM event WHERE kind = 'clip' AND keyframe = 0 ORDER BY t LIMIT 1").fetchall()
            if not oldest:
                break
            db.executemany("DELETE FROM event WHERE id = ?", oldest)
            # a minute's grace: a seal in another process stores its segments a moment before its clip event
            journal._drop_unreferenced(grace=60)
        removed = journal._drop_unreferenced()
    return {"removed": removed, "recording_bytes": db.execute(
        "SELECT coalesce(sum(bytes),0) FROM frame WHERE ext = 'ts'").fetchone()[0]}


def clip_view(c):
    """What a reader is told of a clip (no bytes)."""
    raw = c.get("dynamics")
    d = dynamics.journal_summary(raw)
    present = raw if isinstance(raw, dict) else {}
    geo = video_geometry(c)
    measured = bool(geo and geo["clock"]["basis"] == "recorder")
    return {"clock_basis": "recorder" if measured else "estimated", "clip_event": c.get("id") or c.get("event_id"), "step": c.get("step"), "recording_id": c.get("recording_id"),
            "from": round(c.get("from", 0), 3), "to": round(c.get("to", 0), 3), "input_at": c.get("input_at"),
            "seconds": round(c.get("to", 0) - c.get("from", 0), 2), "segments": len(c.get("segments") or []),
            "encoding": c.get("encoding"), "capability": c.get("capability"), "kept": c.get("kept"),
            "short_lived": [{k: e.get(k) for k in ("from_s", "to_s", "shown_ms", "region")} | {"at":e.get("at") if measured else None} |
                            ({"crop_sha256": e["crop"]["sha256"]} if e.get("crop") else {}) |
                            ({"crop_geometry": crop_geometry(c, e["crop"])} if (e.get("crop") or {}).get("geometry") else {})
                            for e in d.get("events", [])],
            "still_moving": d["still_moving"], "moving": d["moving"] if d["still_moving"] is not None else None,
            "lasting": d["lasting"] if "lasting" in present else None,
            "blinking": d["blinking"] if "blinking" in present else None,
            "dynamics_unavailable": bool(d.get("error")) or not present,
            "temporal": c.get("temporal"), "analysis": c.get("analysis"),
            "traceparent": c.get("traceparent"), "call": c.get("call"), "app": c.get("app"),
            "geometry": geo,
            **({"partial_end": c["partial_end"]} if c.get("partial_end") else {}),
            **({"recovered": c["recovered"]} if c.get("recovered") else {})}


def gateway_client(url=None, sock=None, token_file=None):
    """A minimal Media Gateway client (the capability's own wire: HTTP + bearer token, over the unix socket or TCP)."""
    import http.client
    import socket as _socket
    sock = sock or os.environ.get("OPENCODE_MEDIA_SOCKET") or f"/run/user/{os.getuid()}/opencode-media/gateway.sock"
    url = url or os.environ.get("OPENCODE_MEDIA_URL")
    token_file = os.path.expanduser(token_file or os.environ.get("OPENCODE_MEDIA_TOKEN_FILE",
                                                                  "~/.local/state/opencode-media/gateway.token"))

    class Unix(http.client.HTTPConnection):
        def __init__(self, timeout):
            super().__init__("localhost", timeout=timeout)

        def connect(self):
            self.sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect(sock)

    def call(method, path, body=None, timeout=30, traceparent=None):
        with open(token_file) as f:
            tok = f.read().strip()
        if url:
            from urllib.parse import urlparse
            u = urlparse(url)
            c = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
        else:
            c = Unix(timeout)
        h = {"Authorization": "Bearer " + tok, "Content-Type": "application/json"}
        if traceparent:
            h["traceparent"] = traceparent
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        out = json.loads(data or b"{}")
        if r.status >= 400:
            raise RuntimeError(f"{r.status} {out.get('error') or out}")
        return out
    return call


def dense_span(clip):
    """The seconds of a kept clip's file around its measured events (1 s either side), for dense sampling; None when
    nothing short-lived was measured or the span is longer than dense sampling covers."""
    ev = [e for e in dynamics.journal_summary(clip.get("dynamics"))["events"] if dynamics.timed_event(e)]
    if not ev:
        return None
    at = clip["input_at"] - clip["from"]
    a = max(0.0, at + min(e["from_s"] for e in ev) - 1.0)
    b = min(clip["to"] - clip["from"], at + max(e["to_s"] for e in ev) + 1.0)
    return (round(a, 3), round(b, 3)) if 0 < b - a <= DENSE_MAX_S else None


DENSE_MAX_S = 8.0


def submit(call, path, question, *, session=None, traceparent=None, start=None, end=None, kind="detail", dense_fps=None,
           geometry=None, allowed=None):
    """Register a kept clip with the gateway and start the video model on it; returns at once with the job. geometry:
    the file's stamp (clip_geometry: its first frame's moment): every picture the model is given of it, and every point
    it names, is said on the screen's root through it."""
    require(allowed, fresh=True)
    a = call("POST", "/api/assets", {"path": path, "session_id": session, "origin": "visual-sandbox"},
             traceparent=traceparent)["asset"]
    body = {"asset_id": a["asset_id"], "kind": kind, "question": question, "session_id": session,
            "priority": "interactive", "start": start, "end": end}
    if dense_fps and start is not None and end is not None:
        body["options"] = {"dense_fps": dense_fps}
    if geometry:
        body.setdefault("options", {})["geometry"] = geometry
    if traceparent:
        parts = traceparent.split("-")
        body["trace"] = {"traceparent": traceparent, "trace_id": parts[1], "parent_span_id": parts[2],
                         "via": "visual-sandbox"}
    require(allowed, fresh=True)
    j = call("POST", "/api/jobs", body, traceparent=traceparent)
    return {"asset_id": a["asset_id"], "job_id": j.get("job_id"), "state": j.get("state"), "kind": kind,
            "question": question, "next": f"media_job(job_id=\"{j.get('job_id')}\") reads the model's answer"}


def video_geometry(clip):
    """Legacy estimates may carry an apparent capture time. Keep only the spatial transform."""
    st = clip.get("geometry")
    if not isinstance(st, dict) or not st:
        return None
    clock = st.get("clock") if isinstance(st.get("clock"), dict) else {}
    if (clip.get("clock_basis") == "recorder" and clock.get("basis") == "recorder"
            and all(type(clock.get(k)) in (int, float) and math.isfinite(clock[k])
                    for k in ("captured_at", "epoch0", "pts0"))):
        return st
    return dict(st, clock=dict(captured_at=None, epoch0=None, pts0=None, basis="unknown"))


def crop_geometry(clip, crop):
    parent = video_geometry(clip)
    return video_geometry({"clock_basis": (parent or {}).get("clock", {}).get("basis"),
                           "geometry": crop.get("geometry")})


def question_for(clip, reasons, intent=None, expect=None):
    """What the video model is asked about a span: what was measured, never a guess of the answer."""
    d = dynamics.journal_summary(clip.get("dynamics"))
    at = clip["input_at"] - clip["from"]          # the file begins with its first kept frame
    measured = clip.get("clock_basis") == "recorder"
    lines = [f"This is a screen recording around one computer-use step ({clip.get('tool') or 'input'})."]
    if at < 0:
        lines.append("The input may have occurred before the first recorded frame.")
    elif not measured:
        lines.append("The input time relative to the frames is uncertain.")
    else:
        lines.append(f"The input was at {at:.1f} s of the clip.")
    if intent:
        lines.append(f"The step's intent: {intent}.")
    if expect:
        lines.append(f"What the step expected: {expect}.")
    lines.append("Measured on the frames: " + "; ".join(reasons) + ".")
    measured_events = [e for e in d["events"] if dynamics.timed_event(e) and dynamics.pixel_box(e.get("region"))]
    if measured_events:
        def describe(e):
            t = at + e["from_s"]
            when = f"{t:.1f}-{at + e['to_s']:.1f} s " if measured and t >= 0 and e["to_s"] >= e["from_s"] else ""
            return f"{when}(region {e['region']}, screen pixels)"
        lines.append("Short-lived changes at " + ", ".join(map(describe, measured_events)) + ".")
    lines.append("Describe in time order what happens on screen after the step: what appears, moves or disappears, "
                 "any message text, and whether the result looks like the expected outcome or an error. "
                 "Give times in seconds of the clip.")
    return " ".join(lines)
