#!/usr/bin/env python3
"""OpenCode Media capability: hear and watch audio, music, video and films through the Media Gateway.

The gateway (on this workstation) owns intake, preparation, the job queue, the timeline and the cache; the V100 worker
runs the perception model (WeMM-Video 9B, native audio+video). These tools are the one way every agent (Chat, Build,
Plan, subagents, any model) reaches it. The perception model only perceives: what it reports is labelled as model
perception (facts it saw or heard, inferences, uncertainty); the calling model does the reasoning and decides.

Each call carries the OpenCode session and trace (capkit CallContext): jobs and analyses record them, and a session
that keeps calling keeps the model loaded on the V100 (released a few minutes after the last call).
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import sys
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from capkit.mcp_stdio import Result, Server, ToolError  # noqa: E402

VERSION = os.environ.get("OPENCODE_CAP_VERSION", "dev")
SOCK = os.environ.get("OPENCODE_MEDIA_SOCKET") or f"/run/user/{os.getuid()}/opencode-media/gateway.sock"
TOKEN = os.path.expanduser(os.environ.get("OPENCODE_MEDIA_TOKEN_FILE", "~/.local/state/opencode-media/gateway.token"))
KINDS = ("summary", "scene", "speech", "sound", "music", "av_link", "inference", "uncertain", "measure", "check", "answer", "note", "coverage")


class _Conn(http.client.HTTPConnection):
    def __init__(self, timeout):
        super().__init__("localhost", timeout=timeout)

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(SOCK)
        self.sock = s



def _trace(ctx):
    """The host's call context for the job (capkit CallContext): trace, the calling span, tool call, root session,
    capability. A kernel older than 0.1.10 gives only trace_id/parent_span_id; the rest stays absent."""
    ids = ctx.trace_ids()
    if ids.get("trace_id"):
        ids["traceparent"] = ctx.traceparent
    ids.setdefault("capability_id", "media")
    ids["tool"] = ctx.tool
    return {k: v for k, v in ids.items() if v}

def gw(method, path, body=None, timeout=120, raw=False):
    try:
        with open(TOKEN) as f:
            tok = f.read().strip()
    except OSError:
        raise ToolError("GATEWAY_TOKEN", f"cannot read {TOKEN}", fault="state")
    try:
        c = _Conn(timeout)
        h = {"Authorization": "Bearer " + tok}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode()
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.read()
        c.close()
    except (FileNotFoundError, ConnectionRefusedError):
        raise ToolError("GATEWAY_DOWN", "the Media Gateway is not running (opencode-media-gateway.service)",
                        next_action="systemctl --user status opencode-media-gateway", fault="state")
    except (ConnectionResetError, BrokenPipeError, http.client.RemoteDisconnected) as e:
        # the gateway went away while answering (a restart): a service state, never a failed inference (12-09 trace
        # test: reported as INTERNAL while the restarted gateway resumed the job and finished it)
        raise ToolError("GATEWAY_RESTARTED", f"the Media Gateway closed the connection during {method} {path} "
                        f"({type(e).__name__}); it is restarting or was stopped", fault="state")
    except socket.timeout:
        raise ToolError("GATEWAY_TIMEOUT", f"{method} {path} took longer than {timeout} s", fault="state")
    if raw:
        return r.status, r.headers, out
    obj = json.loads(out) if out else {}
    if r.status >= 400:
        e = obj.get("error") or {}
        code = e.get("code", f"HTTP_{r.status}")
        fault = "caller" if r.status in (400, 404) else "state"
        raise ToolError(code, e.get("message", ""), fault=fault)
    return obj


def frame_at(asset_id, t, w, h, job=None):
    """(the time the picture really shows, the JPEG, where it lies on its screen), or None and why not. A video has
    pictures only at some times: what is shown says its own time, not the time that was asked for; a screen recording's
    frame says its opencode.screen-geometry/1 (None for a video of no screen)."""
    # job: the job whose screen stamp (place and clock) the frame is said in, when the asset was sent with several
    st, head, data = gw("GET", f"/api/assets/{asset_id}/frame?t={t:.3f}&w={w}&h={h}"
                        + (f"&job={urllib.parse.quote(str(job))}" if job else ""), raw=True)
    if st == 200:
        shown, geo = head.get("X-Frame-Time"), head.get("X-Screen-Geometry")
        return (float(shown) if shown else None, data, json.loads(geo) if geo else None), None
    try:
        e = json.loads(data).get("error") or {}
    except ValueError:
        e = {}
    return None, e.get("message") or f"HTTP {st}"


def jpeg_size(data):
    """(width, height) as the JPEG itself says, or None. What is told about a picture is read from that picture: the size it
    was asked for is not always the size it came in (a source smaller than the smallest width served)."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None


def frame_views(a, views):
    """What each picture (time shown, JPEG) is of its source, for Core's image_views: None when the source's size is unknown."""
    import hashlib
    v = (a.get("video") or ((a.get("probe") or {}).get("video")) or [{}])[0]
    W, H = v.get("width"), v.get("height")
    sized = [(ts, d, jpeg_size(d)) for ts, d in views]
    if not (W and H) or not sized or any(size is None for _, _, size in sized):
        return None
    if any((ow > oh) != (W > H) for _, _, (ow, oh) in sized if abs(ow - oh) > 2 and abs(W - H) > 2):
        W, H = H, W                                  # recorded turned: the picture is the source as it is shown
    return {"source_sha256": a.get("sha256") or a["asset_id"], "source_width": W, "source_height": H,
            "views": [{"kind": "frame", "source": {"x": 0, "y": 0, "width": W, "height": H}, "output": {"width": ow, "height": oh},
                       "scale_x": round(ow / W, 5), "scale_y": round(oh / H, 5), "upscaled": ow > W or oh > H,
                       "time_ms": [int(ts * 1000), int(ts * 1000)], "sha256": hashlib.sha256(d).hexdigest()}
                      for ts, d, (ow, oh) in sized]}


def clock(t):
    if t is None:
        return None
    t = max(0.0, float(t))
    h, rem = divmod(int(round(t)), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def clock_exact(t):
    """A time as asked, to the millisecond (00:08.700): frames asked at 8.67, 8.70 and 8.73 must not all read 00:09
    (2026-12-09: six frames inside one second came back with one label, and could not be told apart)."""
    if t is None:
        return None
    t = round(max(0.0, float(t)), 3)
    whole = int(t)
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    frac = f"{t - whole:.3f}"[1:]
    return (f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}") + frac


def secs(v):
    """Seconds from 75, 75.5, "1:15", "01:02:03"."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    parts = [float(x) for x in str(v).strip().split(":")]
    t = 0.0
    for p in parts:
        t = t * 60 + p
    return t


def asset_ref(ref, ctx):
    """An asset id (or 8+ hex prefix), a local path, or an http(s) URL; paths and URLs are added (deduplicated)."""
    ref = str(ref).strip()
    if ref.startswith(("http://", "https://")):
        return gw("POST", "/api/assets", {"url": ref, "session_id": ctx.session_id}, timeout=1800)["asset"]
    if ref.startswith(("/", "~", "./")) or os.sep in ref:
        return gw("POST", "/api/assets", {"path": os.path.expanduser(ref), "session_id": ctx.session_id,
                                          "origin": "opencode"}, timeout=1800)["asset"]
    return gw("GET", "/api/assets/" + urllib.parse.quote(ref))


def touch(ctx):
    if ctx.session_id:
        try:
            gw("POST", f"/api/sessions/{urllib.parse.quote(ctx.session_id)}/touch", {}, timeout=10)
        except ToolError:
            pass


def compact_event(e):
    out = {"t": clock(e["t0"]), "kind": e["kind"], "text": e["text"]}
    if e.get("t1") is not None and e.get("t0") is not None and e["t1"] > e["t0"]:
        out["t"] += "-" + clock(e["t1"])
    if e.get("who"):
        out["who"] = e["who"]
    return out


def poll_job(ctx, j, deadline):
    """The job's state after waiting up to 10 s for a change. A gateway restart in between is ridden out: the gateway
    keeps the job and resumes it, so the wait goes on (up to 90 s, within the caller's deadline) instead of reporting a
    lost job; a gateway that stays away is reported with the job to resume."""
    try:
        return gw("GET", f"/api/jobs/{j['job_id']}?wait=10", timeout=40)
    except ToolError as e:
        if e.code not in ("GATEWAY_RESTARTED", "GATEWAY_DOWN"):
            raise
    back = min(deadline, time.monotonic() + 90)
    while True:
        if ctx.cancelled.is_set():
            raise ToolError("CANCELLED", "cancelled while the Media Gateway was restarting; job "
                            f"{j['job_id']} may still run: media_job op cancel stops it", fault="state")
        time.sleep(2)
        try:
            return gw("GET", f"/api/jobs/{j['job_id']}", timeout=20)
        except ToolError as again:
            if again.code not in ("GATEWAY_RESTARTED", "GATEWAY_DOWN") or time.monotonic() >= back:
                raise ToolError(again.code, f"{again.message}. Job {j['job_id']} is kept by the gateway and resumes "
                                "when it is back", next_action=f'media_job with job_id "{j["job_id"]}" (op status, or resume)',
                                fault="state")


def run_job(ctx, body, wait_s):
    body.update({"session_id": ctx.session_id, "trace_id": ctx.trace_ids().get("trace_id"), "trace": _trace(ctx), "priority": "interactive"})
    j = gw("POST", "/api/jobs", body)
    touch(ctx)
    deadline = time.monotonic() + max(0, min(float(wait_s), 1500))
    last = None
    while j["state"] not in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED") and time.monotonic() < deadline:
        if ctx.cancelled.is_set():
            gw("POST", f"/api/jobs/{j['job_id']}/cancel", {})
            raise ToolError("CANCELLED", "cancelled; the job was cancelled too", fault="state")
        j = poll_job(ctx, j, deadline)
        p = j.get("progress") or {}
        if (p.get("done"), j["state"]) != last:
            last = (p.get("done"), j["state"])
            ctx.progress(p.get("done") or 0, p.get("total"), f"{j['state']} {p.get('done') or 0}/{p.get('total') or '?'} segments")
        touch(ctx)
    return j


def job_out(j, detail=True, max_events=80):
    out = {"job_id": j["job_id"], "state": j["state"], "asset_id": j["asset_id"],
           "progress": j.get("progress"), "trace_id": j.get("trace_id")}
    if j.get("error"):
        out["error"] = j["error"]
    segs = j.get("segments") or []
    busy = [s for s in segs if s.get("busy_reason")]
    if busy and j["state"] not in ("COMPLETED", "PARTIAL"):
        out["waiting_for_card"] = busy[0]["busy_reason"]
    if j["state"] not in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED"):
        out["note"] = "still running: call media_job with this job_id (op status, wait_s) or media_stream for results as they come"
    res = []
    for a in j.get("analyses") or []:
        if not a:
            continue
        r = {"span": f"{clock(a['start'])}-{clock(a['end'])}", "mode": a["mode"], "analysis_id": a["analysis_id"]}
        if a["mode"] == "ask" or not detail:
            r["answer" if a["mode"] == "ask" else "text"] = a["text"][:3000]
        pts = (a.get("parsed") or {}).get("points") or []
        if pts:
            # where the answer pointed: the picture's pixels and, for a screen recording, the root pixel it shows
            # (opencode.screen-geometry/1: the same pixels the visual sandbox's screenshots map to)
            r["points"] = [{k: p[k] for k in ("n", "said", "image", "video_t", "video_frames_t", "point_model", "picture_size",
                                               "point_root", "root_size", "fingerprint", "at", "error") if p.get(k) is not None}
                           for p in pts[:20]]
        signal = ((a.get("parsed") or {}).get("signal") or [])
        if signal:
            # what the signal measures, beside the model's words (a conflict means: do not take the answer's times as given)
            r["signal"] = signal
        res.append(r)
    out["results"] = res
    return out


def events_for(asset_id, analysis_ids, kinds=None, limit=80):
    ev = []
    for aid in analysis_ids:
        a = gw("GET", f"/api/analyses/{aid}")
        ev += [e for e in a.get("events") or [] if not kinds or e["kind"] in kinds]
    ev.sort(key=lambda e: (e["t0"] is None, e["t0"] or 0))
    return [compact_event(e) for e in ev[:limit]], len(ev)


srv = Server("media", VERSION, instructions=(
    "Media perception (audio, music, speech, video, film; picture and sound together) by a dedicated 9B perception model "
    "on the V100. It perceives; you reason. Start with media_inspect, then media_analyze (overview) or media_listen "
    "(sound only); look closer with media_seek (a span, optionally a question, a frame region); check a claim with "
    "media_evidence (frames you can see yourself); use media_timeline/media_search to recall what was found earlier "
    "(no GPU). Model output is perception with timestamps, not ground truth: inferences are labelled as such."))

ASSET = {"type": "string", "description": "asset id (or 8+ char prefix), local file path, or http(s) URL"}
# a screen recording sent to the gateway more than once (two jobs, two clocks): the job whose stamp a picture is said in
JOB = {"type": "string", "description": "the job whose screen stamp (where the pictures lie on the screen, and when) "
       "frames are said in, when the asset was sent with more than one; without it their moment is 'ambiguous'"}
SPAN = {"start": {"type": "number", "description": "seconds from the start"},
        "end": {"type": "number", "description": "seconds from the start"}}
WAIT = {"type": "number", "description": "seconds to wait for the result before returning the job id (default 240)"}


@srv.tool("media_inspect", "Add or look up a media file (path, URL or asset id): streams, duration, tracks, what has been "
          "analysed already, and recent jobs. Without 'asset': this session's media so far (ids, coverage, jobs), e.g. after "
          "the conversation was compacted. No GPU.", {"type": "object", "properties": {"asset": ASSET,
          "keep_copy": {"type": "boolean", "description": "keep a private read-only copy (default: use the file in place)"}}},
          read_only=True)
def media_inspect(args, ctx):
    if not args.get("asset"):
        if not ctx.session_id:
            raise ToolError("ARG_MISSING", "asset (no session to list)")
        r = gw("GET", f"/api/sessions/{urllib.parse.quote(ctx.session_id)}/assets")
        out = {"session_assets": [{"asset_id": x["asset_id"], "name": x["name"], "kind": x["kind"], "duration": clock(x["duration"]),
                                   "analysed": [f"{clock(c['start'])}-{clock(c['end'])} {c['mode']}" for c in x["analysed"]][:20],
                                   "jobs": x["jobs"]} for x in r["assets"]]}
        return Result(json.dumps(out, ensure_ascii=False), structured=out)
    a = asset_ref(args["asset"], ctx)
    if args.get("keep_copy") and not a.get("stored"):
        a = gw("POST", "/api/assets", {"path": a["path"], "keep_copy": True, "session_id": ctx.session_id})["asset"]
    full = gw("GET", "/api/assets/" + a["asset_id"])
    touch(ctx)
    cov = full.get("coverage") or []
    out = {"asset_id": full["asset_id"], "name": full["name"], "kind": full["kind"], "duration": clock(full["duration"]),
           "duration_s": full["duration"], "format": full["format"], "video": full.get("video"), "audio": full.get("audio"),
           "subtitles": full.get("subtitles"), "tags": full.get("tags"),
           "analysed": [f"{clock(c['start'])}-{clock(c['end'])} {c['mode']}" for c in cov][:40],
           "jobs": [{k: j.get(k) for k in ("job_id", "kind", "state", "question")} for j in (full.get("jobs") or [])[:8]],
           "web": f"http://127.0.0.1:18470/  (asset {full['asset_id'][:12]})"}
    return Result(json.dumps(out, ensure_ascii=False), structured=out)


@srv.tool("media_analyze", "Watch and listen to an asset (or a span) segment by segment: scenes, speech, sounds, music, "
          "how sound and picture relate, inferences and uncertainty, all with timestamps. Long material: budget 'glance' "
          "first, then media_seek where it matters. Results are cached per content+span+settings.",
          {"type": "object", "properties": {"asset": ASSET, **SPAN,
           "budget": {"type": "string", "enum": ["glance", "watch", "detail"], "description": "frames/pixels per segment (default watch)"},
           "question": {"type": "string", "description": "optional: ask this of every segment instead of a general description"},
           "audio_track": {"type": "integer", "description": "audio stream index among the audio tracks (default 0)"},
           "wait_s": WAIT, "kinds": {"type": "array", "items": {"type": "string", "enum": list(KINDS)}}},
           "required": ["asset"]})
def media_analyze(args, ctx):
    a = asset_ref(args["asset"], ctx)
    body = {"asset_id": a["asset_id"], "kind": "ask" if args.get("question") else "overview", "question": args.get("question"),
            "start": secs(args.get("start")), "end": secs(args.get("end")), "budget": args.get("budget"),
            "options": {"audio_stream": int(args.get("audio_track") or 0)}}
    j = run_job(ctx, body, args.get("wait_s", 240))
    out = job_out(j, detail=False)
    if j["state"] in ("COMPLETED", "PARTIAL") and not args.get("question"):
        ids = [r["analysis_id"] for r in out["results"]]
        for r in out["results"]:
            r.pop("text", None)
        out["events"], n = events_for(a["asset_id"], ids, args.get("kinds"))
        if n > len(out["events"]):
            out["more"] = f"{n - len(out['events'])} more entries: media_timeline with a span or kinds"
    return Result(json.dumps(out, ensure_ascii=False), structured=out)


@srv.tool("media_listen", "Listen only (music, songs, speech, sound): what is played or said, instruments, voices, style, "
          "structure and changes, with signal measurements (tempo, key estimate, loudness, stereo width) computed from the "
          "full-band original.", {"type": "object", "properties": {"asset": ASSET, **SPAN, "question": {"type": "string"},
          "audio_track": {"type": "integer"}, "wait_s": WAIT}, "required": ["asset"]})
def media_listen(args, ctx):
    a = asset_ref(args["asset"], ctx)
    body = {"asset_id": a["asset_id"], "kind": "ask" if args.get("question") else "listen", "question": args.get("question"),
            "start": secs(args.get("start")), "end": secs(args.get("end")), "budget": "listen",
            "options": {"audio_only": True, "audio_stream": int(args.get("audio_track") or 0)}}
    j = run_job(ctx, body, args.get("wait_s", 240))
    out = job_out(j, detail=False)
    if j["state"] in ("COMPLETED", "PARTIAL") and not args.get("question"):
        ids = [r["analysis_id"] for r in out["results"]]
        for r in out["results"]:
            r.pop("text", None)
        out["events"], _ = events_for(a["asset_id"], ids)
    return Result(json.dumps(out, ensure_ascii=False), structured=out)


@srv.tool("media_seek", "Look again, closely: one span (around a time, or start-end) at high frame rate and resolution, "
          "optionally a question and a frame region (crop x,y,w,h in source pixels or fractions 0-1) for a close look at detail. Use it to "
          "verify a claim, follow up, or resolve uncertainty.", {"type": "object", "properties": {"asset": ASSET,
          "at": {"type": "number", "description": "a time in seconds; the span is ±radius"},
          "radius": {"type": "number", "description": "seconds around 'at' (default 10)"}, **SPAN,
          "question": {"type": "string"}, "crop": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                   "description": "x, y, w, h in source pixels, or as fractions 0-1 of the frame"},
          "sound_only": {"type": "boolean"}, "wait_s": WAIT}, "required": ["asset"]})
def media_seek(args, ctx):
    a = asset_ref(args["asset"], ctx)
    if args.get("at") is not None:
        c, r = secs(args["at"]), float(args.get("radius") or 10)
        start, end = max(0.0, c - r), min(a["duration"], c + r)
    else:
        start, end = secs(args.get("start")), secs(args.get("end"))
        if start is None or end is None:
            raise ToolError("ARG_MISSING", "give 'at' or both 'start' and 'end'")
    if end - start > 90:
        raise ToolError("RANGE_INVALID", "media_seek looks at most 90 s at once; use media_analyze for longer spans")
    opts = {}
    if args.get("crop"):
        opts["crop"] = args["crop"]
    if args.get("sound_only"):
        opts["audio_only"] = True
    kind = "ask" if args.get("question") else ("listen" if args.get("sound_only") else "detail")
    body = {"asset_id": a["asset_id"], "kind": kind, "question": args.get("question"), "start": start, "end": end,
            "budget": "listen" if args.get("sound_only") else "detail", "options": opts}
    j = run_job(ctx, body, args.get("wait_s", 240))
    out = job_out(j, detail=False)
    if j["state"] in ("COMPLETED", "PARTIAL") and kind != "ask":
        ids = [r["analysis_id"] for r in out["results"]]
        for r in out["results"]:
            r.pop("text", None)
        out["events"], _ = events_for(a["asset_id"], ids)
    return Result(json.dumps(out, ensure_ascii=False), structured=out)


@srv.tool("media_timeline", "What is already known about an asset, in time order (no GPU): entries by kind (scene, speech, "
          "sound, music, av_link, inference, answer, measure, ...), optionally within a span.",
          {"type": "object", "properties": {"asset": ASSET, **SPAN, "kinds": {"type": "array", "items": {"type": "string"}},
           "limit": {"type": "integer"}}, "required": ["asset"]}, read_only=True)
def media_timeline(args, ctx):
    a = asset_ref(args["asset"], ctx)
    q = {"limit": int(args.get("limit") or 150)}
    if args.get("start") is not None:
        q["start"] = secs(args["start"])
    if args.get("end") is not None:
        q["end"] = secs(args["end"])
    if args.get("kinds"):
        q["kinds"] = ",".join(args["kinds"])
    r = gw("GET", f"/api/assets/{a['asset_id']}/timeline?" + urllib.parse.urlencode(q))
    ev = [compact_event(e) for e in r["events"]]
    out = {"asset_id": a["asset_id"], "name": a.get("name"), "entries": ev,
           "note": "model perception; 'inference' entries are interpretations, not observations" if ev else
                   "nothing analysed in this span yet: media_analyze or media_seek"}
    return Result(json.dumps(out, ensure_ascii=False), structured=out)


@srv.tool("media_coverage", "How much of an asset's timeline is really known: every second is described, truncated (the "
          "description stopped at its length limit), static (measured frozen picture and silence), undescribed (looked at, "
          "but nothing said and something happens), failed, or unprocessed. Use it before saying what a whole film or "
          "recording contains; fill=true analyses the gaps (truncated, undescribed, failed, unprocessed; not static ones).",
          {"type": "object", "properties": {"asset": ASSET, **SPAN, "fill": {"type": "boolean"},
           "max_fill_s": {"type": "number", "description": "at most this many seconds analysed by fill (default 900)"},
           "wait_s": WAIT}, "required": ["asset"]})
def media_coverage(args, ctx):
    a = asset_ref(args["asset"], ctx)
    q = {"max_fill_s": float(args.get("max_fill_s") or 900)}
    if args.get("start") is not None:
        q["start"] = secs(args["start"])
    if args.get("end") is not None:
        q["end"] = secs(args["end"])
    rep = gw("GET", f"/api/assets/{a['asset_id']}/coverage?" + urllib.parse.urlencode(q), timeout=900)
    gaps = [r for r in rep["intervals"] if r["state"] != "described"]
    out = {"asset_id": a["asset_id"], "name": a.get("name"), "span": [clock(rep["span"][0]), clock(rep["span"][1])],
           "shares": rep["shares"], "accounted_share": rep["accounted_share"],
           "not_described": [{"state": r["state"], "span": f"{clock(r['start'])}-{clock(r['end'])}"} for r in gaps][:60],
           "static_measurements": [p for p in rep["probes"] if "frozen_share" in p][:20],
           "fill_plan": [{"span": f"{clock(f['start'])}-{clock(f['end'])}", "why": f["why"]} for f in rep["fill_plan"]]}
    if args.get("fill") and rep["fill_plan"]:
        jobs = []
        for f in rep["fill_plan"]:
            ctx.check_cancel()
            long_span = f["end"] - f["start"] > 90
            body = {"asset_id": a["asset_id"], "kind": "overview" if long_span else "detail", "start": f["start"], "end": f["end"],
                    "budget": "watch" if long_span else "detail", "options": {"why": "coverage:" + f["why"]},
                    "session_id": ctx.session_id, "trace_id": ctx.trace_ids().get("trace_id"), "trace": _trace(ctx), "priority": "interactive"}
            j = gw("POST", "/api/jobs", body)
            jobs.append({"job_id": j["job_id"], "span": f"{clock(f['start'])}-{clock(f['end'])}", "why": f["why"]})
        out["filling"] = jobs
        out["note"] = ("analysing the gaps: follow with media_stream or media_job (op status, wait_s); call media_coverage "
                       "again afterwards to see what is still not described")
    elif not gaps:
        out["note"] = "the whole span is described"
    return Result(json.dumps(out, ensure_ascii=False), structured=out)


@srv.tool("media_check", "Check a claim about a span before relying on it (yours, the perception model's or the user's): "
          "three independent witnesses. (1) signal measurements of the sound (tempo candidates, meter 2/3/4 grouping, key, "
          "pitch range, register balance, sections) compared with the claim's tempo/meter/key/instrument words; (2) a fresh "
          "close look by the perception model, asked a neutral question (look_for) that does not contain the claimed answer; "
          "(3) frames shown to you so you can look yourself. Use when a description sounds odd, matters, or disagrees with "
          "something else.", {"type": "object", "properties": {"asset": ASSET, "claim": {"type": "string", "description": "the statement to check"},
           "look_for": {"type": "string", "description": "a neutral question about the subject, without the claimed answer "
                        "(claim 'the penguin wears sunglasses' -> 'what does the penguin wear on its face and head?')"},
           "at": {"type": "number"}, "radius": {"type": "number", "description": "seconds around 'at' (default 8)"}, **SPAN,
           "relook": {"type": "boolean", "description": "ask the perception model again (default true; GPU)"},
           "frames": {"type": "integer", "description": "frames to show you (default 4, max 6; video only)"},
           "wait_s": WAIT, "job": JOB}, "required": ["asset", "claim"]})
def media_check(args, ctx):
    a = asset_ref(args["asset"], ctx)
    if args.get("at") is not None:
        c, r = secs(args["at"]), float(args.get("radius") or 8)
        start, end = max(0.0, c - r), min(a["duration"], c + r)
    elif args.get("start") is not None and args.get("end") is not None:
        start, end = secs(args["start"]), secs(args["end"])
    else:
        start, end = 0.0, min(a["duration"], 90.0)
    if end - start > 90:
        raise ToolError("RANGE_INVALID", "media_check looks at most 90 s at once; narrow the span to where the claim applies")
    claim = args["claim"]
    out = {"asset_id": a["asset_id"], "claim": claim, "span": f"{clock(start)}-{clock(end)}", "witnesses": {}}
    has_audio = (a.get("probe") or {}).get("audio_streams", 1) != 0
    if has_audio:
        try:
            m = gw("GET", f"/api/assets/{a['asset_id']}/measure?" + urllib.parse.urlencode({"start": start, "end": end}), timeout=600)["measured"]
            rh = m.get("rhythm") or {}
            out["witnesses"]["signal"] = {
                "checks": gw("POST", "/api/claims/check", {"text": claim, "measured": m})["checks"],
                "tempo_candidates": rh.get("tempo_candidates"), "tempo_confidence": rh.get("tempo_confidence"),
                "meter": {k: (rh.get("meter") or {}).get(k) for k in ("grouping", "confidence", "scores")},
                "key_candidates": m.get("key_candidates"), "key_confidence": m.get("key_confidence"),
                "pitch": m.get("pitch"), "register_energy_share": (m.get("timbre") or {}).get("register_energy_share"),
                "harmonic_share": (m.get("timbre") or {}).get("harmonic_share"), "sections": m.get("sections"),
                "loudness_lufs": m.get("integrated_lufs"), "caveat": m.get("caveat")}
        except Exception as e:  # noqa: BLE001 - a missing witness is said, not hidden
            out["witnesses"]["signal"] = {"unavailable": str(e)[:200]}
    if args.get("relook", True):
        question = (args.get("look_for") or "Describe exactly what is seen and heard in this span, in time order.") + \
            " Say plainly what is not there or what you cannot make out; do not guess."
        body = {"asset_id": a["asset_id"], "kind": "ask", "question": question, "start": start, "end": end,
                "budget": "detail", "options": {"why": "check"}}
        j = run_job(ctx, body, args.get("wait_s", 240))
        jo = job_out(j, detail=True)
        out["witnesses"]["relook"] = {"question": question, "state": j["state"], "job_id": j["job_id"],
                                      "answer": [r.get("answer") or r.get("text") for r in jo.get("results") or []][:3]}
    images = []
    n = min(6, int(args.get("frames") or 4))
    if a["kind"] == "video" and n > 0:
        step = (end - start) / n
        fw, fh = frame_size(a, ctx, n)
        for k in range(n):
            ts = start + step * (k + 0.5)
            got, why = frame_at(a["asset_id"], ts, fw, fh, args.get("job"))
            if got:
                shown, data, geo = got
                images.append(("image/jpeg", data))
                if geo:
                    out.setdefault("frame_geometry", []).append(geo)
                out.setdefault("frames_shown", []).append(clock_exact(shown) if shown is not None else f"asked for {clock_exact(ts)}")
            else:
                out.setdefault("frames_missing", []).append({"asked_for": clock_exact(ts), "why": why})
    out["how_to_decide"] = ("weigh the witnesses: a measurement outranks a description for tempo/meter/key/register; for "
                            "what is seen, your own look at the frames and the neutral re-look outrank the first description. "
                            "If they still disagree, say so instead of picking one.")
    return Result(json.dumps(out, ensure_ascii=False), structured=out, images=images)


@srv.tool("media_verify", "Check what an edit or a recording really contains before saying it is done (a file existing "
          "proves nothing): measured from the bytes on the CPU, no GPU. Duration and streams; black, frozen and silent stretches; "
          "scene cuts; loudness, true peak, clipping, noise floor; sound/picture sync offset (with whether it can be trusted); "
          "with `before`, what changed. `expect` turns your requirements into PASS/FAIL/UNMEASURED with the measured value: "
          "duration_s [min,max], has_video, has_audio, max_black_s, max_frozen_s, max_silent_s, loudness_lufs [lo,hi], "
          "max_true_peak_dbfs, no_clipping, av_offset_ms_max, scene_cuts_min, size [w,h]; with before: "
          "noise_floor_reduced_db, loudness_change_lu [lo,hi], duration_change_s [lo,hi]. For what the content shows or "
          "sounds like, follow with media_check/media_seek.",
          {"type": "object", "properties": {"asset": ASSET, "before": ASSET, "expect": {"type": "object"},
           "sync": {"type": "boolean", "description": "measure sound/picture sync (default true)"}}, "required": ["asset"]},
          read_only=True)
def media_verify(args, ctx):
    a = asset_ref(args["asset"], ctx)
    body = {"asset_id": a["asset_id"], "expect": args.get("expect") or {}, "sync": args.get("sync", True)}
    if args.get("before"):
        body["before_asset_id"] = asset_ref(args["before"], ctx)["asset_id"]
    r = gw("POST", "/api/verify", body, timeout=1800)
    f = r["facts"]
    out = {"asset_id": a["asset_id"], "name": a.get("name"), "duration": clock(f["duration_s"]), "video": f.get("video"),
           "audio": f.get("audio"),
           "picture": {k: f.get(k) for k in ("black", "frozen") if k in f} | ({"scene_cuts": len(f["scene_cuts"])} if "scene_cuts" in f else {}),
           "sound": {k: f.get(k) for k in ("silent", "integrated_lufs", "true_peak_dbfs", "range_lu", "clipped_share", "noise_floor_dbfs") if k in f}
                    | ({"profile": f["sound"]} if f.get("sound") else {}),
           "av_sync": f.get("av_sync"), "checks": r["checks"]}
    if r.get("changes"):
        out["before"] = r["before"]
        out["changes"] = r["changes"]
    failed = [c["expect"] for c in r["checks"] if c["verdict"] == "FAIL"]
    unmeasured = [c["expect"] for c in r["checks"] if c["verdict"] == "UNMEASURED"]
    out["verdict"] = ("FAIL: " + ", ".join(failed)) if failed else ("PASS (unmeasured: " + ", ".join(unmeasured) + ")" if unmeasured else
                                                                     ("PASS" if r["checks"] else "no expectations given: facts only"))
    return Result(json.dumps(out, ensure_ascii=False, default=float), structured=out)


@srv.tool("media_search", "Search everything analysed so far (all assets) for words or phrases (Chinese works): returns "
          "asset, time and entry. No GPU.", {"type": "object", "properties": {"query": {"type": "string"}, "asset": ASSET,
          "limit": {"type": "integer"}}, "required": ["query"]}, read_only=True)
def media_search(args, ctx):
    q = {"q": args["query"], "limit": int(args.get("limit") or 30)}
    if args.get("asset"):
        q["asset_id"] = asset_ref(args["asset"], ctx)["asset_id"]
    hits = gw("GET", "/api/search?" + urllib.parse.urlencode(q))["hits"]
    names = {}
    out = []
    for h in hits:
        if h["asset_id"] not in names:
            names[h["asset_id"]] = gw("GET", "/api/assets/" + h["asset_id"]).get("name")
        out.append({"asset_id": h["asset_id"][:16], "name": names[h["asset_id"]], **compact_event(h)})
    meta = {} if out else {"ai.opencode/outcome": {"kind": "no_results", "reason": f"no answer, transcript or analysis of {'this asset' if args.get('asset') else 'any asset'} matches {args['query']!r}",
                                                   "next": "analyze or listen to the span first if it was never analyzed; a search reads only what earlier analyses said"}}
    return Result(json.dumps({"hits": out}, ensure_ascii=False), structured={"hits": out}, meta=meta)


@srv.tool("media_compare", "Put two or more assets (or spans) side by side for you to compare: the same question asked of "
          "each by the perception model, plus signal measurements for sound. The comparison itself is yours.",
          {"type": "object", "properties": {"items": {"type": "array", "minItems": 2, "maxItems": 6, "items": {"type": "object",
           "properties": {"asset": ASSET, **SPAN}, "required": ["asset"]}}, "question": {"type": "string"},
           "sound_only": {"type": "boolean"}, "wait_s": WAIT}, "required": ["items", "question"]})
def media_compare(args, ctx):
    jobs = []
    for it in args["items"]:
        a = asset_ref(it["asset"], ctx)
        body = {"asset_id": a["asset_id"], "kind": "ask", "question": args["question"], "start": secs(it.get("start")),
                "end": secs(it.get("end")), "budget": "listen" if args.get("sound_only") else "watch",
                "options": {"audio_only": bool(args.get("sound_only")), "measure": True}}
        body.update({"session_id": ctx.session_id, "trace_id": ctx.trace_ids().get("trace_id"), "trace": _trace(ctx), "priority": "interactive"})
        jobs.append((a, gw("POST", "/api/jobs", body)))
    deadline = time.monotonic() + float(args.get("wait_s", 480))
    out = []
    for a, j in jobs:
        while j["state"] not in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED") and time.monotonic() < deadline:
            ctx.check_cancel()
            j = poll_job(ctx, j, deadline)
            touch(ctx)
        j = gw("GET", f"/api/jobs/{j['job_id']}")
        item = {"asset_id": a["asset_id"][:16], "name": a.get("name"), **job_out(j, detail=False)}
        meas = [x.get("parsed", {}).get("measured") for x in (j.get("analyses") or []) if x]
        if any(meas):
            m = next(x for x in meas if x)
            item["measured"] = {k: m.get(k) for k in ("tempo_bpm", "key", "integrated_lufs", "range_lu", "stereo_width",
                                                       "spectral_centroid_hz", "dynamic_spread_db", "sample_rate", "channels")}
        out.append(item)
    return Result(json.dumps({"question": args["question"], "items": out}, ensure_ascii=False), structured={"items": out})


@srv.tool("media_stream", "Follow a running analysis incrementally: entries found since a cursor, the job's progress, and a "
          "new cursor. Start a long analysis with media_analyze (wait_s 0), then read it piece by piece while it runs.",
          {"type": "object", "properties": {"job_id": {"type": "string"}, "cursor": {"type": "integer"},
           "wait_s": {"type": "number", "description": "wait up to this long for the next segment (default 60)"}},
           "required": ["job_id"]}, read_only=True)
def media_stream(args, ctx):
    jid = args["job_id"]
    cursor = int(args.get("cursor") or 0)
    deadline = time.monotonic() + float(args.get("wait_s", 60))
    while True:
        j = gw("GET", f"/api/jobs/{jid}")
        done = [a for a in (j.get("analyses") or []) if a]
        if len(done) > cursor or j["state"] in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED") or time.monotonic() > deadline:
            break
        ctx.check_cancel()
        touch(ctx)
        time.sleep(3)
    new = done[cursor:]
    ev, _ = events_for(j["asset_id"], [a["analysis_id"] for a in new]) if new else ([], 0)
    out = {"job_id": jid, "state": j["state"], "progress": j.get("progress"), "cursor": len(done),
           "new_spans": [f"{clock(a['start'])}-{clock(a['end'])}" for a in new], "entries": ev}
    return Result(json.dumps(out, ensure_ascii=False), structured=out)


def frame_size(a, ctx, count, width=None):
    """(w, h) for `count` frames of asset `a` shown to the calling model (Vision Budget Contract): sized once from the
    source to the model's own limits (capkit.vision.fit: maxSide, maxPixels, the encoder's grid, a share of the
    request's pixels), so neither Core nor the model's encoder resizes them again. An explicit width keeps the aspect
    (h 0). 2026-12-10: frames were fixed at 768 px wide, below a 2048 px / 1 MP model's 1365x768, then resampled again."""
    v = (a.get("video") or ((a.get("probe") or {}).get("video")) or [{}])[0]
    W, H = v.get("width"), v.get("height")
    if width or not (W and H):
        return int(width or 768), 0
    try:
        from capkit import vision as capvision
    except ImportError:          # an older capkit: the host still fits the picture; keep a safe width
        return min(int(W), 1280), 0
    ow, oh = capvision.fit(int(W), int(H), capvision.limits(ctx.meta), count)
    return ow, oh


@srv.tool("media_evidence", "Evidence you can check yourself: frames at given times (shown to you as images), and for an "
          "analysis or time, the perception model's raw text, model version, settings and timings.",
          {"type": "object", "properties": {"asset": ASSET, "times": {"type": "array", "items": {"type": "number"},
           "maxItems": 6}, "width": {"type": "integer", "description": "frame width in pixels (default: sized to your vision limit)"},
           "analysis_id": {"type": "string"}, "job": JOB}, "required": ["asset"]}, read_only=True)
def media_evidence(args, ctx):
    a = asset_ref(args["asset"], ctx)
    out = {"asset_id": a["asset_id"], "name": a.get("name")}
    images, views = [], []
    w, fh = frame_size(a, ctx, max(1, len(args.get("times") or [])), args.get("width"))
    an = gw("GET", f"/api/analyses/{args['analysis_id']}") if args.get("analysis_id") else None
    # the frames are said in the stamp of the job named, else of the analysis's own job
    job = args.get("job") or (an or {}).get("job_id")
    for t in args.get("times") or []:
        ts = secs(t)
        if a["kind"] != "video":
            break
        got, why = frame_at(a["asset_id"], ts, w, fh, job)
        if got:
            shown, data, geo = got
            images.append(("image/jpeg", data))
            if geo:
                # where each picture lies on its screen, in the order of the pictures: a point read off one maps back
                out.setdefault("frame_geometry", []).append(geo)
            near = abs(shown - ts) <= 0.02 if shown is not None else False
            out.setdefault("frames", []).append(clock_exact(shown) if near else {
                "shows": clock_exact(shown) if shown is not None else "unknown", "asked_for": clock_exact(ts)})
            views.append((shown if shown is not None else ts, data))
        else:
            out.setdefault("missing", []).append({"asked_for": clock_exact(ts), "why": why})
    if an is not None:
        out["analysis"] = {"span": f"{clock(an['start'])}-{clock(an['end'])}", "mode": an["mode"], "question": an.get("question"),
                           "text": an["text"][:6000], "model": an.get("model"), "settings": {k: (an.get("parsed") or {}).get(k)
                           for k in ("budget", "fps", "frames", "pixels")}, "timings": an.get("timings"),
                           "bundle_sha256": an.get("bundle_sha256"), "trace_id": an.get("trace_id"), "job_id": an.get("job_id")}
    meta = {}
    shown = frame_views(a, views)
    if shown:
        meta["image_views"] = shown
        out["frame_scale"] = round(shown["views"][0]["scale_x"], 4)
    return Result(json.dumps(out, ensure_ascii=False), structured=out, images=images, meta=meta)


@srv.tool("media_look", "Look at one moment of a video as closely as it needs, from the ORIGINAL pixels (not an enlarged "
          "low-res frame): a global view sized to your vision limit, plus sheets of original-pixel crops wherever text is too "
          "small to read at that size (found by measuring letter heights, not by guessing), plus any region you ask for. "
          "Text read by OCR from the source comes back with boxes in source pixels. Every image says where its pixels came "
          "from (source size, region, scale, PTS, frame index); map a point back by the image's own to_source (the global "
          "view has a scale per axis: x_src = x / scale_x, y_src = y / scale_y; a crop x_src = region[0] + (x - at[0]) / scale). "
          "Crops enlarged beyond 1:1 are labelled: they show the source's pixels larger, no added detail. Use it when "
          "frames or an analysis leave small text, a control, a number or a face unclear; if the source itself is blurred "
          "(see sharpness), say the evidence is insufficient instead of guessing.",
          {"type": "object", "properties": {"asset": ASSET, "time": {"type": ["number", "string"], "description": "seconds or mm:ss"},
           "region": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                      "description": "x, y, w, h in source pixels, or as fractions 0-1 of the frame"},
           "max_side": {"type": "integer", "description": "long side per image (default: your model's vision limit)"},
           "max_pixels": {"type": "integer", "description": "pixels per image (default: your model's vision limit)"},
           "job": JOB}, "required": ["asset", "time"]}, read_only=True)
def media_look(args, ctx):
    import base64
    a = asset_ref(args["asset"], ctx)
    if a["kind"] != "video":
        raise ToolError("NO_PICTURE", "this asset has no picture: use media_listen")
    t = secs(args["time"])
    # the calling model's own vision limit (Core sends it as _meta["ai.opencode/vision"]); a larger image would only be
    # cut down again by Core, losing what the look was for
    v = (ctx.meta or {}).get("ai.opencode/vision") or {}
    side = int(args.get("max_side") or v.get("maxSide") or 2048)
    px = int(args.get("max_pixels") or v.get("maxPixels") or min(side * side, 1048576))
    if v.get("maxSide"):
        side = min(side, int(v["maxSide"]))
    if v.get("maxPixels"):
        px = min(px, int(v["maxPixels"]))
    # One budget: a host that states the model's limits (Core) fits, archives and bounds images itself, and capkit passes
    # them unchanged to it, so the look is sized to those limits alone; the request's own pixel budget, when the host
    # states it, bounds the look's total. Only a host that says nothing gets capkit's inline budget, re-cut AFTER the
    # look, so the look keeps under it there (else its sizes and view hashes would be undone).
    total = int(v["requestPixels"]) // 2 if v.get("requestPixels") else 6 * px
    if not v:
        try:
            from capkit.mcp_stdio import INLINE_MAX_SIDE, INLINE_MAX_PIXELS
        except ImportError:
            INLINE_MAX_SIDE, INLINE_MAX_PIXELS = 10 ** 6, 10 ** 9
        side = min(side, INLINE_MAX_SIDE)
        total = min(total, INLINE_MAX_PIXELS - 4096)
    px = min(px, side * side)
    qs = f"t={t:.3f}&max_side={side}&max_pixels={px}&total_pixels={max(px, total)}&max_images=6"
    if v.get("grid"):
        qs += f"&grid={int(v['grid'])}"       # the encoder's grid: every image on it, not resampled once more
    if args.get("region"):
        qs += "&region=" + ",".join(f"{float(v):g}" for v in args["region"])
    if args.get("job"):
        qs += "&job=" + urllib.parse.quote(str(args["job"]))
    r = gw("GET", f"/api/assets/{a['asset_id']}/look?{qs}", timeout=300)
    images = [(im["mime"], base64.b64decode(im["data"])) for im in r["images"]]
    shown = [im["provenance"] for im in r["images"]]
    out = {"asset_id": a["asset_id"], "name": a.get("name"), "time": clock(r["pts"]), "pts": r["pts"], "source_size": r["source_size"],
           "sharpness": r["sharpness"], "decisions": r["decisions"], "images": shown,
           "text_from_source": [{"text": L["text"], "box": L["box"], "letter_px": L["height"], "readable_in_global": L["readable_in_global"]}
                                for L in r["text"]][:60], "version": r["version"]}
    out["source_limited"] = r.get("source_limited") or []
    meta = {"image_views": image_views(a, r["source_size"], r["pts"], r["images"], images)}
    if out["source_limited"]:
        meta["ai.opencode/outcome"] = {"kind": "insufficient_evidence",
                                       "reason": f"{len(out['source_limited'])} text regions have letters too small in the source itself "
                                                 "(see source_limited, source pixels); enlarging adds no detail",
                                       "next": "report those regions as unreadable: enlarging, sharpening or decoding these same pixels cannot recover them (the source itself has too few pixels per letter); only a sharper or closer source can"}
    elif r.get("not_shown"):
        meta["ai.opencode/outcome"] = {"kind": "partial", "reason": "the image budget was reached before every small-text region was shown (see decisions)",
                                       "next": "look again with a region around what is still unread"}
    return Result(json.dumps(out, ensure_ascii=False), structured=out, images=images, meta=meta)


def image_views(a, size, pts, shown, images):
    """Core's shared record of what a model was shown of a source (`_meta.image_views`, the same record read and
    ComfyUI give): per view the source box, output size, scale, time and the hash of the bytes sent. A sheet is several
    views with one hash. The journal credits coverage from it; Trace holds it with the step."""
    import hashlib
    W, H = size
    ms = int(round(pts * 1000))
    views = []
    for prov, (mime, data) in zip(shown, images):
        p = prov.get("provenance", prov)
        h = hashlib.sha256(data).hexdigest()
        if p["kind"] == "global":
            sw, sh = p["shown_size"]
            views.append({"kind": "overview", "source": {"x": 0, "y": 0, "width": W, "height": H}, "output": {"width": sw, "height": sh},
                          "scale_x": p.get("scale_x", p["scale"]), "scale_y": p.get("scale_y", p.get("scale_x", p["scale"])),
                          "upscaled": False, "time_ms": [ms, ms], "sha256": h})
        for t in p.get("tiles") or []:
            x, y, w, hh = t["region"]
            views.append({"kind": "crop", "source": {"x": x, "y": y, "width": w, "height": hh},
                          "output": {"width": max(1, round(w * t["scale"])), "height": max(1, round(hh * t["scale"]))},
                          "scale_x": t["scale"], "upscaled": t["scale"] > 1.0, "time_ms": [ms, ms], "sha256": h})
    return {"source_sha256": a.get("sha256") or a["asset_id"], "source_width": W, "source_height": H, "views": views[:16],
            **({"views_omitted": len(views) - 16} if len(views) > 16 else {})}


@srv.tool("media_moments", "Find fast events in a span (a flash, a popup shown and hidden, a cut, a quick click) by measuring "
          "change between EVERY frame (or at a given fps) on small frames, no GPU. Events marked between_samples fell "
          "between the frames an analysis looked at: it could not have seen them. Then look at them: media_look at the "
          "event's start, or media_seek over it at a high frame rate.",
          {"type": "object", "properties": {"asset": ASSET, "start": {"type": ["number", "string"]}, "end": {"type": ["number", "string"]},
           "fps": {"type": "number", "description": "scan rate (default: every frame)"}}, "required": ["asset"]}, read_only=True)
def media_moments(args, ctx):
    a = asset_ref(args["asset"], ctx)
    s0 = secs(args.get("start") or 0)
    s1 = secs(args["end"]) if args.get("end") is not None else min(a.get("duration") or 0, s0 + 600)
    qs = f"start={s0:.3f}&end={s1:.3f}" + (f"&fps={float(args['fps']):g}" if args.get("fps") else "")
    r = gw("GET", f"/api/assets/{a['asset_id']}/moments?{qs}", timeout=900)
    r["events"] = [dict(e, at=clock(e["start"])) for e in r["events"]]
    meta = {}
    if not r["events"]:
        src = ((a.get("video") or [{}])[0] or {}).get("fps") or 0
        low = bool(args.get("fps")) and src and float(args["fps"]) < src
        meta["ai.opencode/outcome"] = {"kind": "no_results",
                                       "reason": f"no change above the threshold between frames at {r.get('rate')} fps" + (
                                           f"; the source has {src:g} fps, so an event shorter than {1 / float(args['fps']):.2f} s can fall between these frames" if low else ""),
                                       **({"next": "scan again without fps (every frame)"} if low else {})}
    return Result(json.dumps(r, ensure_ascii=False), structured=r, meta=meta)


@srv.tool("media_job", "A media job: status (optionally waiting), cancel, or resume from its last finished segment; or the "
          "V100 state and verified image encoder grid (op 'card'). If geometry is unavailable, use a fresh local view for pixel positions.", {"type": "object", "properties": {"job_id": {"type": "string"},
          "op": {"type": "string", "enum": ["status", "cancel", "resume", "card"], "description": "default: status (card when no job_id)"},
          "wait_s": {"type": "number"}}})
def media_job(args, ctx):
    op = args.get("op") or ("status" if args.get("job_id") else "card")
    if op == "card":
        r = gw("GET", "/api/v100?geometry=1")
        if not r.get("reachable"):
            return Result(json.dumps(r), structured=r)
        out = {"engine": r["engine"], "geometry": r.get("geometry", {"supported": False, "reason": "NO_PROBE"}),
               "card": {k: (r.get("card") or {}).get(k) for k in ("total_mib", "used_mib", "free_mib",
               "ours_mib", "speech_mib", "rag_mib", "foreign_mib")}, "queue": len(r.get("queue") or []), "holds": r.get("holds"),
               "rag_paused_by_media": (r.get("rag") or {}).get("paused_by_us")}
        return Result(json.dumps(out), structured=out)
    if not args.get("job_id"):
        raise ToolError("ARG_MISSING", "job_id")
    jid = args["job_id"]
    if op == "cancel":
        j = gw("POST", f"/api/jobs/{jid}/cancel", {})
    elif op == "resume":
        j = gw("POST", f"/api/jobs/{jid}/resume", {})
    else:
        j = gw("GET", f"/api/jobs/{jid}?wait={min(float(args.get('wait_s') or 0), 600)}", timeout=660)
    j = gw("GET", f"/api/jobs/{jid}")
    out = job_out(j, detail=False)
    return Result(json.dumps(out, ensure_ascii=False), structured=out)


if __name__ == "__main__":
    srv.serve()
