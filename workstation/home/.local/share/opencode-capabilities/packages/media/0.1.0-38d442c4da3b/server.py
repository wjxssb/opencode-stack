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
KINDS = ("summary", "scene", "speech", "sound", "music", "av_link", "inference", "uncertain", "measure", "answer", "note")


class _Conn(http.client.HTTPConnection):
    def __init__(self, timeout):
        super().__init__("localhost", timeout=timeout)

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(SOCK)
        self.sock = s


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
    except socket.timeout:
        raise ToolError("GATEWAY_TIMEOUT", f"{method} {path} took longer than {timeout} s", fault="state")
    if raw:
        return r.status, r.getheader("Content-Type"), out
    obj = json.loads(out) if out else {}
    if r.status >= 400:
        e = obj.get("error") or {}
        code = e.get("code", f"HTTP_{r.status}")
        fault = "caller" if r.status in (400, 404) else "state"
        raise ToolError(code, e.get("message", ""), fault=fault)
    return obj


def clock(t):
    if t is None:
        return None
    t = max(0.0, float(t))
    h, rem = divmod(int(round(t)), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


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


def run_job(ctx, body, wait_s):
    body.update({"session_id": ctx.session_id, "trace_id": ctx.trace_ids().get("trace_id"), "priority": "interactive"})
    j = gw("POST", "/api/jobs", body)
    touch(ctx)
    deadline = time.monotonic() + max(0, min(float(wait_s), 1500))
    last = None
    while j["state"] not in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED") and time.monotonic() < deadline:
        if ctx.cancelled.is_set():
            gw("POST", f"/api/jobs/{j['job_id']}/cancel", {})
            raise ToolError("CANCELLED", "cancelled; the job was cancelled too", fault="state")
        j = gw("GET", f"/api/jobs/{j['job_id']}?wait=10", timeout=40)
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
          "optionally a question and a frame region (crop as fractions x,y,w,h) for a close look at detail. Use it to "
          "verify a claim, follow up, or resolve uncertainty.", {"type": "object", "properties": {"asset": ASSET,
          "at": {"type": "number", "description": "a time in seconds; the span is ±radius"},
          "radius": {"type": "number", "description": "seconds around 'at' (default 10)"}, **SPAN,
          "question": {"type": "string"}, "crop": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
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
    return Result(json.dumps({"hits": out}, ensure_ascii=False), structured={"hits": out})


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
        body.update({"session_id": ctx.session_id, "trace_id": ctx.trace_ids().get("trace_id"), "priority": "interactive"})
        jobs.append((a, gw("POST", "/api/jobs", body)))
    deadline = time.monotonic() + float(args.get("wait_s", 480))
    out = []
    for a, j in jobs:
        while j["state"] not in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED") and time.monotonic() < deadline:
            ctx.check_cancel()
            j = gw("GET", f"/api/jobs/{j['job_id']}?wait=10", timeout=40)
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


@srv.tool("media_evidence", "Evidence you can check yourself: frames at given times (shown to you as images), and for an "
          "analysis or time, the perception model's raw text, model version, settings and timings.",
          {"type": "object", "properties": {"asset": ASSET, "times": {"type": "array", "items": {"type": "number"},
           "maxItems": 6}, "width": {"type": "integer", "description": "frame width in pixels (default 768)"},
           "analysis_id": {"type": "string"}}, "required": ["asset"]}, read_only=True)
def media_evidence(args, ctx):
    a = asset_ref(args["asset"], ctx)
    out = {"asset_id": a["asset_id"], "name": a.get("name")}
    images = []
    w = int(args.get("width") or 768)
    for t in args.get("times") or []:
        ts = secs(t)
        if a["kind"] != "video":
            break
        st, ctype, data = gw("GET", f"/api/assets/{a['asset_id']}/frame?t={ts:.2f}&w={w}", raw=True)
        if st == 200:
            images.append(("image/jpeg", data))
            out.setdefault("frames", []).append(clock(ts))
    if args.get("analysis_id"):
        an = gw("GET", f"/api/analyses/{args['analysis_id']}")
        out["analysis"] = {"span": f"{clock(an['start'])}-{clock(an['end'])}", "mode": an["mode"], "question": an.get("question"),
                           "text": an["text"][:6000], "model": an.get("model"), "settings": {k: (an.get("parsed") or {}).get(k)
                           for k in ("budget", "fps", "frames", "pixels")}, "timings": an.get("timings"),
                           "bundle_sha256": an.get("bundle_sha256"), "trace_id": an.get("trace_id"), "job_id": an.get("job_id")}
    return Result(json.dumps(out, ensure_ascii=False), structured=out, images=images)


@srv.tool("media_job", "A media job: status (optionally waiting), cancel, or resume from its last finished segment; or the "
          "V100 state (op 'card').", {"type": "object", "properties": {"job_id": {"type": "string"},
          "op": {"type": "string", "enum": ["status", "cancel", "resume", "card"], "description": "default: status (card when no job_id)"},
          "wait_s": {"type": "number"}}})
def media_job(args, ctx):
    op = args.get("op") or ("status" if args.get("job_id") else "card")
    if op == "card":
        r = gw("GET", "/api/v100")
        if not r.get("reachable"):
            return Result(json.dumps(r), structured=r)
        out = {"engine": r["engine"], "card": {k: (r.get("card") or {}).get(k) for k in ("total_mib", "used_mib", "free_mib",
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
