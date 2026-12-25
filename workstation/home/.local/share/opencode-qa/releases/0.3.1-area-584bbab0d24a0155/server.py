#!/usr/bin/env python3
"""qa: measurement tools for the agent's own checks (MCP over stdio). Numbers from the media and scenes themselves
(ffmpeg, OpenCV, numpy, whisper.cpp, the page's own three.js/SVG objects), never a model's impression.

  server.py            the server
  server.py --check    the binaries and models it needs, in one line each
"""
import base64
import json
import os
import shutil
import sys
import time
import traceback
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import numpy  # noqa: F401
    import cv2  # noqa: F401
except ImportError:
    # numpy/OpenCV live in the account's user site, which Python finds through $HOME: a host process started with
    # another HOME (an isolated test server, a relocated service) would not start (2026-12-06 A/B run). The account's
    # own home from the password database names the same place.
    import pwd
    user_site = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    if user_site.is_dir():
        sys.path.append(str(user_site))
import media    # noqa: E402
from paths import resolve  # noqa: E402
import acuity  # noqa: E402
import measure  # noqa: E402
import scene    # noqa: E402

VERSION = "0.3.1"
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
STATE = Path(os.environ.get("QA_STATE", Path.home() / ".local/state/opencode-qa"))
KEEP_DAYS = 3
KEEP_BYTES = 2 * 1024**3

P = lambda d: {"type": "string", "description": d}  # noqa: E731
N = lambda d: {"type": "number", "description": d}  # noqa: E731
BOX = {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4}
XY = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}
AREA = {"type": "array", "items": {"type": "number", "minimum": 0, "maximum": 1000}, "minItems": 4, "maxItems": 4,
        "description": "Instead of region: [left, top, right, bottom], each 0-1000 across or down the picture as you see it"}
TOOLS = [
    {"name": "media_probe", "description":
        "What a local video, GIF/WebP/APNG animation, audio file or image really is: kind, size, duration, fps (and variable "
        "frame rate), every GIF frame delay, loop count, transparency, audio streams and their start offset. Notes the "
        "traps: GIF delays under 20 ms that browsers play at 100 ms, no loop entry, uneven delays.",
     "inputSchema": {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {"path": P("Local file (absolute), or a media: handle from any tool's picture or recording")}}},
    {"name": "media_motion", "description":
        "Find what goes wrong over time in a local video or animation, with timestamps: isolated jumps (a part teleports, a "
        "wrong frame), flashes/flicker, blank frames, freezes inside motion, position jumps of the moving region, a GIF "
        "loop that visibly jumps back (last→first frame), timing gaps. Measured on every frame against the clip's own "
        "motion level, so slow and busy clips are judged against themselves. Then look at the times it names with media_sheet.",
     "inputSchema": {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
         "path": P("Local video or animated image, or a media: handle from any tool's picture or recording"), "start": N("Seconds; default 0"), "end": N("Seconds; default the end"),
         "loop": {"type": "boolean", "description": "Judge it as a loop (default: GIF/WebP with a loop entry)"}}}},
    {"name": "media_sheet", "description":
        "Look at a local video/animation as a labelled contact sheet (time and frame on every tile). Without times: a "
        "coverage set — evenly over the span PLUS every anomaly media_motion finds (and first/last frame of an animation), "
        "so you never review only frames you picked. With times=[…]: exactly those frames; with region=[x,y,w,h] those "
        "frames cropped at full resolution. The sheet is attached; its path is in the answer for read with image:{grid}.",
     "inputSchema": {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
         "path": P("Local video or animated image, or a media: handle from any tool's picture or recording"), "times": {"type": "array", "items": {"type": "number"}, "maxItems": 64, "description": "Seconds"},
         "count": {"type": "integer", "minimum": 4, "maximum": 64, "description": "Evenly spaced frames (default 16)"},
         "start": N("Seconds"), "end": N("Seconds"), "region": {**BOX, "description": "[x, y, width, height] in source pixels: crop at full resolution"}, "area": AREA}}},
    {"name": "audio_analyze", "description":
        "Hear a local audio file or a video's sound track by measurement: level and peak (dBFS), clipped samples and where, "
        "DC offset, silences, sound events with start/end, their character (click/impact, tonal, noise-like, voice/music) "
        "and onsets, plus speech to text with segment times (whisper.cpp on the CPU; it also tags sounds like [beep], "
        "[music]). A spectrogram with a time axis is attached. Character is from signal features, not a sound-recognition model.",
     "inputSchema": {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
         "path": P("Local audio or video file, or a media: handle from any tool's picture or recording"), "start": N("Seconds"), "end": N("Seconds"),
         "speech": {"enum": ["auto", "yes", "no"], "description": "Transcribe: auto = when a voice-like event is present (default)"},
         "language": P("Spoken language code for transcription, default auto")}}},
    {"name": "av_sync", "description":
        "Does the sound line up with the picture in a local video? Pairs sharp visual events (change onsets, bounces, hits, "
        "stops of the moving region) with sound onsets and gives the offset (sound after/before picture, ms), every pair, "
        "and visual hits without a sound / sounds without a visual hit. Resolution one frame; co-occurrence, not cause.",
     "inputSchema": {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
         "path": P("Local video with sound, or a media: handle from any tool's picture or recording"), "max_offset": N("Largest offset searched, seconds (default 1)")}}},
    {"name": "image_measure", "description":
        "Measure a still image in its own pixels (no model guess). op: "
        "zoom — native crop enlarged with a pixel grid and source-pixel rulers (region); "
        "sample — colours at points / mean colour of boxes; "
        "profile — along a line (start, end): each stroke or edge it crosses, its width and colour; "
        "edges — where the edge near an expected x or y line really is (axis, at, span), sub-pixel: alignment, straightness; "
        "path — a drawn stroke against the intended path (intended {polyline}|{bezier}, colour, transform for canvas zoom/pan "
        "{scale, offset}: image = point*scale + offset): deviation mean/p95/max, coverage, gaps, end-point error, stroke width; "
        "diff — against a reference picture: changed share and every changed region as a box. Use after drawing, clicking or "
        "rendering whenever a position, width, colour or alignment must be right.",
     "inputSchema": {"type": "object", "required": ["path", "op"], "additionalProperties": False, "properties": {
         "path": P("Local image, or a media: handle from any tool's picture or recording"), "op": {"enum": ["zoom", "sample", "profile", "edges", "path", "diff"]},
         "region": {**BOX, "description": "[x, y, width, height] in image pixels"}, "area": AREA, "scale": {"type": "integer", "minimum": 1, "maximum": 16},
         "points": {"type": "array", "items": XY}, "boxes": {"type": "array", "items": BOX},
         "start": XY, "end": XY, "threshold": N("profile: colour distance 0-441 (default 40); diff: channel difference 0-255 (default 24)"),
         "axis": {"enum": ["x", "y"]}, "at": N("Expected edge position"), "span": {**XY, "description": "Rows (axis x) or columns (axis y) to measure"},
         "intended": {"type": "object", "description": "{polyline:[[x,y],…]} or {bezier:[[x,y]×3|4]}"},
         "colour": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3, "description": "Stroke RGB; default: anything unlike the background"},
         "tolerance": N("Colour distance for the stroke (default 60)"), "transform": {"type": "object"},
         "reference": P("diff: the picture to compare against (path or media: handle, e.g. the screenshot before an action)")}}},
    {"name": "vision_check", "description":
        "Prove you can see a picture clearly enough before you judge or act on it. Gives back the picture (or a region of it) "
        "exactly as you will receive it, as a TEST COPY with a white box of random digit groups over a corner, each smaller than the last (A largest, "
        "G smallest); the picture you work with is not changed. Nobody but this server knows the digits. Read them and call vision_verify: it measures the smallest detail "
        "you really resolve at this view, in the picture's own pixels, and with detail_px (the size of the smallest thing your "
        "judgement or click depends on: a stroke, a letter, a gap, a button) says pass, or how far to zoom. Use it on any "
        "screenshot, render, design or photo (path or media: handle) whenever detail matters and the picture was reduced.",
     "inputSchema": {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
         "path": P("The picture: path or media: handle"), "region": {**BOX, "description": "[x, y, width, height] in the picture's pixels: check this part"}, "area": AREA,
         "detail_px": N("Smallest detail that matters, in the picture's own pixels")}}},
    {"name": "vision_verify", "description":
        "Answer a vision_check: what you read after each letter. Wrong or unread groups are not a failure of the tool but a "
        "measurement: you get your acuity in source pixels, pass/fail against detail_px, and how much to zoom. One answer per check.",
     "inputSchema": {"type": "object", "required": ["probe", "readings"], "additionalProperties": False, "properties": {
         "probe": P("The probe id vision_check gave"), "readings": P("Like \"A=123 B=456 C=789 D=? E=?\"")}}},
    {"name": "scene_audit", "description":
        "Audit a web page's scene the way a reviewer would, not from frames you happen to pick: it opens the page (URL or "
        "local .html; local folders are served for this run) in a visible Chrome on the agent's display with a FAKE CLOCK, "
        "stops every animation (requestAnimationFrame, timers, CSS/Web Animations) at fixed times, and at each time: "
        "the page screenshot; for three.js scenes six fixed camera views framed on the subject, and every mesh-mesh "
        "intersection from the scene's own geometry — classified as sliding through (clipping: the contact moves over a "
        "part), appearing only at some times, joint, or rigid overlap — with penetration depth and close-ups of the worst; "
        "for SVG, painted overlaps between elements with ids, dynamic ones first; for every page, a layout/design check "
        "(text over text, text cut off, page wider than the window, broken images, low contrast, click targets under 24 px) "
        "at each of `viewports` (phone/tablet/desktop). Use it on any web page, UI, 2D/3D animation or drawing before "
        "calling it right, and again after each fix. Sheets are attached / returned as paths.",
     "inputSchema": {"type": "object", "required": ["target"], "additionalProperties": False, "properties": {
         "target": P("http(s) URL or local .html path"),
         "times_ms": {"type": "array", "items": {"type": "number"}, "maxItems": 24, "description": "Animation times to stop at (ms). Default: `count` evenly over duration_s"},
         "duration_s": N("Length of the animation cycle (default 2)"), "count": {"type": "integer", "minimum": 1, "maximum": 24, "description": "Times when times_ms is not given (default 6)"},
         "viewport": XY, "viewports": {"type": "array", "items": XY, "maxItems": 4, "description": "Several window sizes, e.g. [[375,812],[768,1024],[1280,800]]: the page and its layout at each (3D/SVG checks at the first)"},
         "layout": {"type": "boolean", "description": "Page layout/design checks (default true): overlapping or clipped text, page wider than the window, broken images, low contrast, small click targets"},
         "serve_root": P("Folder to serve for a local file (default: the file's folder)"),
         "seek_js": P("Instead of the fake clock: JavaScript body run with `t` (seconds) that puts the page's own timeline at t"),
         "focus": P("Regex of object paths that are the subject (default: named top-level groups, else what the page camera centres on)"),
         "allow": {"type": "array", "items": XY, "description": "[[regexA, regexB]] intended contacts to leave out"},
         "pairs": {"type": "array", "items": XY, "description": "[[regexA, regexB]] only these pairs"},
         "clearance": {"type": "array", "items": {"type": "array"}, "description": "[[regexA, regexB, min]] minimum distance required"},
         "views": {"type": "array", "items": {"type": "string"}, "description": "front, back, left, right, top, three_quarter, low"},
         "closeups": {"type": "integer", "minimum": 0, "maximum": 8, "description": "Close-ups of the top findings (default 4)"},
         "svg_selector": P("CSS selector of SVG elements to check (default 'svg [id]')"),
         "exclude": {"type": "array", "items": {"type": "string"}, "description": "Regexes of objects to ignore"}}}},
]


def out_dir(tool):
    d = STATE / "out" / time.strftime("%Y%m%d") / f"{tool}-{time.strftime('%H%M%S')}-{os.getpid()}-{int(time.time()*1000)%1000:03d}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def prune():
    """Keep pictures for KEEP_DAYS and under KEEP_BYTES, oldest first."""
    root = STATE / "out"
    if not root.exists():
        return
    days = sorted(p for p in root.iterdir() if p.is_dir())
    cutoff = time.strftime("%Y%m%d", time.localtime(time.time() - KEEP_DAYS * 86400))
    for d in days:
        if d.name < cutoff:
            shutil.rmtree(d, ignore_errors=True)
    runs = sorted((p for d in root.iterdir() if d.is_dir() for p in d.iterdir()), key=lambda p: p.stat().st_mtime)
    total = sum(f.stat().st_size for r in runs for f in r.rglob("*") if f.is_file())
    for r in runs:
        if total <= KEEP_BYTES:
            break
        size = sum(f.stat().st_size for f in r.rglob("*") if f.is_file())
        shutil.rmtree(r, ignore_errors=True)
        total -= size


def picture(path):
    p = Path(path)
    return {"type": "image", "data": base64.b64encode(p.read_bytes()).decode(), "mimeType": "image/png"}


def call(name, a, vision=None):
    pic = None
    a = dict(a)
    for k in ("path", "reference"):
        if a.get(k):
            a[k] = str(resolve(a[k]))
    if name == "scene_audit" and a.get("target") and not str(a["target"]).startswith(("http://", "https://")):
        a["target"] = str(resolve(a["target"]))
    if a.get("area") is not None and name != "media_sheet":
        from PIL import Image
        with Image.open(a["path"]) as im:
            a["region"] = media.seen(a["area"], *im.size)
    if name == "media_probe":
        res = media.probe(Path(a["path"]))
    elif name == "media_motion":
        res = media.motion(Path(a["path"]), a.get("start", 0.0), a.get("end"), a.get("loop"))
    elif name == "media_sheet":
        res = media.sheet(Path(a["path"]), out_dir("sheet"), a.get("count", 16), a.get("start", 0.0), a.get("end"), a.get("times"), a.get("region"), area=a.get("area"))
        pic = res["sheet"]
    elif name == "audio_analyze":
        res = media.audio(Path(a["path"]), out_dir("audio"), a.get("start", 0.0), a.get("end"), speech=a.get("speech", "auto"), language=a.get("language", "auto"))
        pic = res["spectrogram"]
    elif name == "av_sync":
        res = media.av_sync(Path(a["path"]), a.get("max_offset", 1.0))
    elif name == "image_measure":
        op, path = a["op"], a["path"]
        d = out_dir("measure")
        if op == "zoom":
            if not a.get("region"):
                raise measure.MeasureError("zoom needs area=[left, top, right, bottom] (0-1000 as you see it) or region=[x, y, width, height]")
            res = measure.zoom(path, a["region"], d, a.get("scale")); pic = res["zoom"]
        elif op == "sample":
            res = measure.sample(path, a.get("points"), a.get("boxes"))
        elif op == "profile":
            res = measure.profile(path, a["start"], a["end"], a.get("threshold", 40.0))
        elif op == "edges":
            res = measure.edges(path, a["axis"], a["at"], a.get("span"))
        elif op == "path":
            res = measure.path_error(path, a["intended"], a.get("colour"), a.get("tolerance", 60.0), a.get("region"), a.get("transform"), d)
            pic = res.get("picture")
        elif op == "diff":
            res = measure.diff(path, a["reference"], a.get("region"), int(a.get("threshold", 24)), d)
            pic = res.get("picture")
    elif name == "vision_check":
        from PIL import Image
        import hashlib
        with Image.open(a["path"]) as im:
            im.seek(0)
            res = acuity.check(im, a["path"], a.get("region"), a.get("detail_px"), vision, None,
                               source_sha=hashlib.sha256(Path(a["path"]).read_bytes()).hexdigest())
        data = res.pop("png"); res.pop("picture", None)
        # ephemeral: Core shows it this once and keeps no archive copy or handle (Core 5.119+)
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False)},
                {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": "image/png", "_meta": {"ai.opencode/role": "ephemeral"}}]
    elif name == "vision_verify":
        res = acuity.verify(a["probe"], a["readings"])
    elif name == "scene_audit":
        three = {k: a[k] for k in ("focus", "allow", "pairs", "clearance", "views", "exclude") if k in a}
        svg = {"selector": a["svg_selector"]} if a.get("svg_selector") else {}
        res = scene.run(a["target"], out_dir("scene"), a.get("times_ms"), a.get("duration_s"), a.get("count", 6), tuple(a.get("viewport") or (1280, 720)),
                        seek_js=a.get("seek_js"), three=three, svg=svg, serve_root=a.get("serve_root"), closeups=a.get("closeups", 4),
                        viewports=a.get("viewports"), layout=None if a.get("layout", True) else False)
        pic = (res.get("closeup_sheet") or {}).get("path") or (res.get("coverage_sheet") or {}).get("path")
    else:
        raise KeyError(name)
    content = [{"type": "text", "text": json.dumps(res, ensure_ascii=False, default=str)}]
    if pic and Path(pic).exists():
        content.append({"type": "text", "text": f"Attached: {pic} (read it with image:{{area:[left,top,right,bottom]}}, 0-1000 as you see it, to look closer)"})
        content.append(picture(pic))
    return content


def check():
    rows = []
    for b in ("ffmpeg", "ffprobe"):
        rows.append(f"{b}: {shutil.which(b) or 'MISSING'}")
    rows.append(f"whisper-cli: {'ok' if (HERE / 'bin/whisper-cli').exists() else 'MISSING'}")
    for k, (p, _) in media.WHISPER_MODELS.items():
        rows.append(f"whisper model {k}: {'ok' if Path(p).exists() else 'MISSING'}")
    rows.append(f"node: {'ok' if Path(scene.NODE).exists() else 'MISSING'}; playwright-core: {'ok' if (HERE / 'web/node_modules/playwright-core').exists() else 'MISSING'}")
    rows.append(f"chrome: {shutil.which('google-chrome-stable') or 'MISSING'}; display {scene.DISPLAY}: {'ok' if Path('/tmp/.X11-unix/X' + scene.DISPLAY.lstrip(':')).exists() else 'MISSING'}")
    print("\n".join(rows))
    return 0 if "MISSING" not in "\n".join(rows) else 1


LAST_PRUNE = 0.0


def main():
    global LAST_PRUNE
    if "--check" in sys.argv:
        sys.exit(check())
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if time.time() - LAST_PRUNE > 3600:      # at start and then hourly: pictures kept 3 days, under 2 GiB
            LAST_PRUNE = time.time()
            try:
                prune()
            except Exception:
                pass
        # a batch is answered one by one; a line that is not a request object is ignored (2026-12-06 review)
        for one in (msg if isinstance(msg, list) else [msg]):
            if isinstance(one, dict):
                reply = handle(one)
                if reply is not None:
                    out.write(json.dumps(reply) + "\n")
                    out.flush()


def handle(msg):
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None
    reply = {"jsonrpc": "2.0", "id": mid}
    try:
        if method == "initialize":
            want = (msg.get("params") or {}).get("protocolVersion")
            reply["result"] = {"protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0], "capabilities": {"tools": {}},
                               "serverInfo": {"name": "qa", "version": VERSION},
                               "instructions": "Measurement tools for checking your own work: media_* / audio_analyze / av_sync for local video, GIF and sound; image_measure for pixels, strokes and alignment; scene_audit for web 2D/3D scenes over time."}
        elif method == "tools/list":
            reply["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            p = msg.get("params") or {}
            try:
                vision = (p.get("_meta") or {}).get("ai.opencode/vision")
                reply["result"] = {"content": call(p.get("name"), p.get("arguments") or {}, vision if isinstance(vision, dict) else None)}
            except (media.MediaError, measure.MeasureError, scene.SceneError, FileNotFoundError, KeyError, ValueError) as exc:
                reply["result"] = {"isError": True, "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}]}
            except Exception as exc:  # report, do not die: the next call gets a working server
                reply["result"] = {"isError": True, "content": [{"type": "text", "text": f"internal error: {exc}\n{traceback.format_exc(limit=4)[-1500:]}"}]}
        elif method == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32601, "message": f"unknown method {method}"}
    except Exception as exc:
        reply["error"] = {"code": -32603, "message": str(exc)}
    return reply


if __name__ == "__main__":
    main()
