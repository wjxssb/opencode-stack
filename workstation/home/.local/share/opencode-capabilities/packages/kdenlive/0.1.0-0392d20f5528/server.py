#!/usr/bin/env python3
"""Kdenlive capability: edit real Kdenlive 26.08 projects, render them in the background, audit every frame and
sample, and let a person take the project over in the Kdenlive GUI at any time.

One writer at a time: while a person holds the project in the GUI, the agent's edits are refused; on hand-back,
whatever the person saved becomes a revision before the agent continues.

env: OPENCODE_CAP_STATE, OPENCODE_CAP_ROOTS (JSON list), OPENCODE_CAP_VERSION
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent))
import kdenlive_env as K  # noqa: E402
import project as P  # noqa: E402
import render as R  # noqa: E402
from capkit import mediaqa, units  # noqa: E402
from capkit.docengine import Adapter, DocEngine  # noqa: E402
from capkit.gui import GuiSession, resolve_geometry  # noqa: E402
from capkit.mcp_stdio import Result, Server, ToolError, run_child  # noqa: E402
from capkit.store import atomic_write_bytes, atomic_write_json, read_json, sha256_bytes, sha256_file  # noqa: E402

VERSION = os.environ.get("OPENCODE_CAP_VERSION", "dev")
STATE = Path(os.environ.get("OPENCODE_CAP_STATE", os.path.expanduser("~/.local/state/opencode-capabilities/kdenlive")))
ROOTS = [str(Path(r).expanduser().resolve()) for r in json.loads(os.environ.get("OPENCODE_CAP_ROOTS", "[]"))]
STATE.mkdir(parents=True, exist_ok=True)
ASS_PROP = "kdenlive:opencode.revision_ass"


def allowed(path: str, must_exist=False) -> str:
    if not isinstance(path, str) or not os.path.isabs(path):
        raise ToolError("PATH_INVALID", "use an absolute path")
    real = os.path.realpath(path)
    if not any(real == r or real.startswith(r + os.sep) for r in ROOTS):
        raise ToolError("PATH_OUTSIDE_ROOTS", f"{path} is outside the allowed roots", roots=ROOTS)
    if must_exist and not os.path.isfile(real):
        raise ToolError("FILE_NOT_FOUND", path)
    return real


PROJECTS: dict[str, P.Project] = {}
PENDING: dict[str, P.Project] = {}


def gui(doc) -> GuiSession:
    return GuiSession(STATE / "gui" / doc, "kdenlive", doc)


class KdenliveAdapter(Adapter):
    ext = "kdenlive"
    app = "Kdenlive project"

    def project(self, doc) -> P.Project:
        p = PROJECTS.get(doc) or PENDING.get(doc)
        if p is None:
            raise ToolError("DOC_NOT_OPEN", f"{doc} is not open", next_action="video_project_open with the same doc id")
        return p

    def save_revision(self, doc, path):
        p = self.project(doc)
        data = p.serialize()
        if p.ass_text is not None:  # one file holds the whole state: the subtitle sidecar travels inside the revision
            root = ET.fromstring(data)
            mb = next(e for e in root.findall("playlist") if e.get("id") == "main_bin")
            P.setprop(mb, ASS_PROP, p.ass_text)
            data = b"<?xml version='1.0' encoding='utf-8'?>\n" + ET.tostring(root, encoding="utf-8")
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, data, 0o600)

    def load_revision(self, doc, path):
        cur = self.project(doc)
        root = ET.parse(path).getroot()
        mb = next(e for e in root.findall("playlist") if e.get("id") == "main_bin")
        ass = P.prop(mb, ASS_PROP)
        P.delprop(mb, ASS_PROP)
        p = P.Project(cur.path, root, ass)
        PROJECTS[doc] = p
        p.save()

    def fingerprint(self, doc):
        p = PROJECTS.get(doc) or PENDING.get(doc)
        if p is None or not p.path.exists():
            return None
        side = Path(str(p.path) + ".ass")
        return sha256_bytes(p.path.read_bytes() + (side.read_bytes() if side.exists() else b""))

    def is_open(self, doc):
        return doc in PROJECTS

    def recover(self, doc):
        pass  # the editing state lives in this process and the committed revision; nothing external to restart

    def refresh(self, doc):
        reload_from_disk(doc)  # the project file is the shared truth between workspace processes and the GUI

    def control_mode(self, doc):
        g = gui(doc)
        if g.alive():
            c = g.control()
            if c.get("mode") == "agent":
                # single writer: the GUI's copy would go stale; keep what the person saved, then close the GUI
                if unsaved(g):
                    return {"mode": "human", "by": "unsaved-gui-edits",
                            "why": "the Kdenlive window has unsaved changes; ask the person to save (Ctrl+S) or discard them"}
                g.stop()
                reload_from_disk(doc)
            return c
        return {"mode": "agent"}


def unsaved(g: GuiSession) -> bool:
    return any(re.search(r"\*\s*/|\[\*\]|\* —", w["title"]) for w in g.windows())


def reload_from_disk(doc):
    p = PROJECTS.get(doc)
    if p is not None and p.path.exists():
        PROJECTS[doc] = P.Project.load(p.path)
        side = Path(str(p.path) + ".ass")
        _MTIME[doc] = (p.path.stat().st_mtime_ns, p.path.stat().st_size, side.stat().st_mtime_ns if side.exists() else 0)


ADAPTER = KdenliveAdapter()
ENGINE = DocEngine(STATE, ADAPTER, version=VERSION, capability="kdenlive")
srv = Server("kdenlive", VERSION, instructions=(
    "Kdenlive 26.08 video editing on real .kdenlive projects. Times are in seconds unless a field says frames. Build: "
    "video_project_create → video_media_import / video_title_create → video_clip_insert on tracks V1.. / A1.. → "
    "transitions, effects, keyframes, subtitles, audio. Check with video_frame_snapshot and video_preview_render, "
    "checkpoint good states, render with video_render (background, resumable) and finish with video_validate. "
    "video_session gui_open shows the project in Kdenlive for a person to take over."))

CTX = {"type": "object", "additionalProperties": False,
       "properties": {"goal_id": {"type": "string", "maxLength": 120}, "task_id": {"type": "string", "maxLength": 120},
                      "step_id": {"type": "string", "maxLength": 120}, "why": {"type": "string", "maxLength": 400}}}
DOC = {"type": "string", "minLength": 1, "maxLength": 64}
TRACK = {"type": "string", "maxLength": 40, "description": "V1, V2, … (video, V1 at the bottom) or A1, A2, … (audio)"}
SEC = {"type": "number", "minimum": 0, "maximum": 36000}


def obj(props, required=()):
    return {"type": "object", "additionalProperties": False, "properties": {**props, "context": CTX}, "required": list(required)}


_MTIME: dict[str, tuple] = {}


def proj(doc) -> P.Project:
    """The project as it is now: re-read when the file changed under us (another workspace process, an undo there,
    or a person saving in Kdenlive), so reads are never served from a stale copy."""
    p = ADAPTER.project(doc)
    if getattr(_batch, "project", None) is None and p.path.exists():
        side = Path(str(p.path) + ".ass")
        st = (p.path.stat().st_mtime_ns, p.path.stat().st_size, side.stat().st_mtime_ns if side.exists() else 0)
        if _MTIME.get(doc) not in (None, st):
            reload_from_disk(doc)
            p = ADAPTER.project(doc)
        _MTIME[doc] = st
    return p


def F(p: P.Project, s):
    return None if s is None else p.to_frames(s)


_batch = threading.local()
BATCH_OPS = ("media_import", "title_create", "track_add", "clip_insert", "clip_trim", "clip_move", "clip_split", "clip_remove",
             "transition_apply", "effect_apply", "keyframe_edit", "subtitle_add", "audio_adjust")


def edit(op_name, fn, summary):
    def handler(args, ctx):
        if getattr(_batch, "project", None) is not None:
            return fn(_batch.project, args)  # inside video_batch: same validation and logic, committed once by the batch
        doc = args["doc"]

        def apply():
            p = proj(doc)
            try:
                res = fn(p, args)
            except P.ProjectError as e:
                reload_from_disk(doc)  # drop the half-applied in-memory change
                raise ToolError(e.code, e.message)
            p.save()
            return res
        out = ENGINE.mutate(doc, op_name, dict(args), ctx, apply)
        text = f"{summary(args, out)} — rev {out['rev']} committed (op {out['op_id']}); project {proj(doc).path}"
        for n in out.get("notes") or []:
            text += f"\nNOTE: {n}"
        if out.get("idempotent_replay"):
            text += "\n(retry of a completed call: recorded result returned, nothing applied twice)"
        return Result(text, out, meta={"why": {"intent": text[:200], "source": "kdenlive-capability"}})
    return handler


# --- projects ----------------------------------------------------------------------------------------------------
@srv.tool("video_project_create", "Create a new Kdenlive project file (default 1920x1080, 30 fps, 3 video + 2 audio tracks).",
          obj({"doc": DOC, "path": {"type": "string"}, "width": {"type": "integer", "minimum": 64, "maximum": 7680},
               "height": {"type": "integer", "minimum": 64, "maximum": 4320}, "fps_num": {"type": "integer", "minimum": 1, "maximum": 240},
               "fps_den": {"type": "integer", "minimum": 1, "maximum": 1001}, "video_tracks": {"type": "integer", "minimum": 1, "maximum": 12},
               "audio_tracks": {"type": "integer", "minimum": 0, "maximum": 12}}, ["doc", "path"]))
def video_project_create(args, ctx):
    path = allowed(args["path"])
    if not path.endswith(".kdenlive"):
        raise ToolError("EXT", "path must end in .kdenlive")
    if (ENGINE.ddir(args["doc"]) / "doc.json").exists():
        raise ToolError("DOC_EXISTS", f"{args['doc']} exists; open it or choose another id")
    p = P.Project.new(path, width=args.get("width", 1920), height=args.get("height", 1080), fps_num=args.get("fps_num", 30),
                      fps_den=args.get("fps_den", 1), video_tracks=args.get("video_tracks", 3), audio_tracks=args.get("audio_tracks", 2))
    p.save()
    PENDING[args["doc"]] = p
    try:
        ENGINE.register(args["doc"], native=path, mode="file", session="file", ctx=ctx, origin="create")
    finally:
        PENDING.pop(args["doc"], None)
    PROJECTS[args["doc"]] = p
    return {"doc": args["doc"], "path": path, **p.summary()}


@srv.tool("video_project_open", "Open an existing .kdenlive project (made by Kdenlive or by these tools) as a document.",
          obj({"doc": DOC, "path": {"type": "string"}}, ["doc", "path"]))
def video_project_open(args, ctx):
    path = allowed(args["path"], must_exist=True)
    doc = args["doc"]
    if (ENGINE.ddir(doc) / "doc.json").exists():
        m = ENGINE.meta(doc)
        if doc not in PROJECTS:
            # a restart of this server: continue from the last committed revision, not from whatever is on disk
            PROJECTS[doc] = P.Project.load(m["native"])
            rev = ENGINE.rev_path(doc, m["rev"])
            if rev.exists() and sha256_file(rev) == m["rev_sha256"].get(str(m["rev"])):
                disk = ADAPTER.fingerprint(doc)
                if disk != m.get("fingerprint"):
                    ENGINE._absorb_human_edits(doc, m, ctx)  # the file changed while we were away: keep it as a revision
                else:
                    ADAPTER.load_revision(doc, rev)
            m = ENGINE.meta(doc)
            m["fingerprint"] = ADAPTER.fingerprint(doc)
            atomic_write_json(ENGINE.ddir(doc) / "doc.json", m)
        return {"doc": doc, "reopened_at_rev": m["rev"], **proj(doc).summary()}
    try:
        p = P.Project.load(path)
    except (P.ProjectError, ET.ParseError) as e:
        raise ToolError("PROJECT_INVALID", str(e))
    PENDING[doc] = p
    try:
        ENGINE.register(doc, native=path, mode="file", session="file", ctx=ctx, origin="open", extra={"source_sha256": sha256_file(path)})
    finally:
        PENDING.pop(doc, None)
    PROJECTS[doc] = p
    return {"doc": doc, **p.summary()}


@srv.tool("video_project_inspect", "Project summary: profile, duration, tracks, bin clips, compositions, subtitles.",
          obj({"doc": DOC}, ["doc"]), read_only=True)
def video_project_inspect(args, ctx):
    m = ENGINE.meta(args["doc"])
    return {**proj(args["doc"]).summary(), "rev": m["rev"], "head": m["head"], "media": proj(args["doc"]).media_paths()}


@srv.tool("video_timeline_inspect", "Every clip on every track with start/end (seconds and frames), source in/out and effects, plus compositions.",
          obj({"doc": DOC, "track": TRACK}, ["doc"]), read_only=True)
def video_timeline_inspect(args, ctx):
    p = proj(args["doc"])
    rows = [r for r in p.timeline() if not args.get("track") or r["track"] == args["track"]]
    return {"fps": float(p.fps), "duration_s": p.sec(p.end_frame()), "clips": rows, "compositions": p.compositions()}


@srv.tool("video_effect_list", "Effects and compositions Kdenlive 26.08 provides, with their parameters (from Kdenlive's own definitions). Filter with query.",
          obj({"query": {"type": "string", "maxLength": 80}, "kind": {"type": "string", "enum": ["effect", "composition"]}}), read_only=True)
def video_effect_list(args, ctx):
    q = (args.get("query") or "").lower()
    src = P.transition_defs() if args.get("kind") == "composition" else P.effect_defs()
    rows = [{"id": d["id"], "label": d["label"], "type": d["type"], "params": [{k: v for k, v in p.items() if v is not None} for p in d["params"]]}
            for d in src.values() if not q or q in d["id"].lower() or q in d["label"].lower()]
    return {"count": len(rows), "items": rows[:40]}


@srv.tool("video_media_import", "Add media to the project bin: video/audio/image file (path), or a colour clip (color + duration).",
          obj({"doc": DOC, "path": {"type": "string"}, "name": {"type": "string", "maxLength": 120}, "color": {"type": "string", "maxLength": 9},
               "duration": {"type": "number", "minimum": 0.04, "maximum": 3600, "description": "seconds, for images and colours"}}, ["doc"]))
def video_media_import(args, ctx):
    if args.get("path"):
        args["path"] = allowed(args["path"], must_exist=True)
    return edit("media_import", lambda p, a: p.import_media(a["path"], a.get("name"), a.get("duration", 5.0)) if a.get("path")
                else p.add_color(a["color"], a.get("duration", 5.0), a.get("name") or a["color"]),
                lambda a, o: f"imported {o['result']['name']} as bin clip {o['result']['bin_id']} ({o['result']['type']}, {o['result']['length']} frames)")(args, ctx)


@srv.tool("video_title_create", "Create a Kdenlive title clip (kdenlivetitle) in the bin. items: [{text, x, y, size, color #rrggbb[aa], font, weight 50 normal|75 bold, outline, outline_color, align}].",
          obj({"doc": DOC, "name": {"type": "string", "maxLength": 80}, "duration": {"type": "number", "minimum": 0.1, "maximum": 600},
               "items": {"type": "array", "minItems": 1, "maxItems": 20, "items": {"type": "object"}}, "background": {"type": "string", "maxLength": 9}},
              ["doc", "name", "duration", "items"]))
def video_title_create(args, ctx):
    return edit("title_create", lambda p, a: p.add_title(a["name"], a["duration"], a["items"], a.get("background")),
                lambda a, o: f"title {a['name']} as bin clip {o['result']['bin_id']}")(args, ctx)


@srv.tool("video_track_add", "Add a video track (on top) or an audio track (bottom).",
          obj({"doc": DOC, "kind": {"type": "string", "enum": ["video", "audio"]}, "name": {"type": "string", "maxLength": 40}}, ["doc", "kind"]))
def video_track_add(args, ctx):
    return edit("track_add", lambda p, a: {k: v for k, v in p.add_track(a["kind"], a.get("name")).items() if k in ("name", "index", "audio")},
                lambda a, o: f"added {a['kind']} track {o['result']['name']}")(args, ctx)


@srv.tool("video_clip_insert", "Place a bin clip (bin_id or name) on a track at a time. in/out or duration choose the source range (seconds). "
          "Refuses to cover existing clips unless mode='overwrite'. An A/V clip goes to a video track for picture and an audio track for sound (insert it twice).",
          obj({"doc": DOC, "clip": {"type": ["string", "integer"]}, "track": TRACK, "at": SEC, "in": SEC, "out": SEC,
               "duration": {"type": "number", "minimum": 0.03}, "mode": {"type": "string", "enum": ["insert", "overwrite"]}}, ["doc", "clip", "track", "at"]))
def video_clip_insert(args, ctx):
    def fn(p, a):
        i = F(p, a.get("in")) or 0
        o = F(p, a.get("out")) - 1 if a.get("out") is not None else (i + F(p, a["duration"]) - 1 if a.get("duration") else None)
        return p.insert(str(a["clip"]), a["track"], F(p, a["at"]), i, o, a.get("mode", "insert"))
    return edit("clip_insert", fn, lambda a, o: f"placed {o['result']['name']} on {a['track']} {a['at']}s for {o['result']['duration']} frames")(args, ctx)


@srv.tool("video_clip_trim", "Trim the clip that covers `at` on a track: new source in/out (seconds into the source) and/or new start on the timeline.",
          obj({"doc": DOC, "track": TRACK, "at": SEC, "new_in": SEC, "new_out": SEC, "start": SEC}, ["doc", "track", "at"]))
def video_clip_trim(args, ctx):
    return edit("clip_trim", lambda p, a: p.trim(a["track"], F(p, a["at"]), new_in=F(p, a.get("new_in")),
                                                  new_out=(F(p, a["new_out"]) - 1) if a.get("new_out") is not None else None, start=F(p, a.get("start"))),
                lambda a, o: f"trimmed clip on {a['track']} at {a['at']}s")(args, ctx)


@srv.tool("video_clip_move", "Move the clip covering `at` to another time and/or track of the same kind.",
          obj({"doc": DOC, "track": TRACK, "at": SEC, "to_track": TRACK, "to_at": SEC}, ["doc", "track", "at", "to_at"]))
def video_clip_move(args, ctx):
    return edit("clip_move", lambda p, a: p.move(a["track"], F(p, a["at"]), a.get("to_track", a["track"]), F(p, a["to_at"])),
                lambda a, o: f"moved clip to {a.get('to_track', a['track'])} {a['to_at']}s")(args, ctx)


@srv.tool("video_clip_split", "Split the clip on a track at a time into two clips.",
          obj({"doc": DOC, "track": TRACK, "at": SEC}, ["doc", "track", "at"]))
def video_clip_split(args, ctx):
    return edit("clip_split", lambda p, a: p.split(a["track"], F(p, a["at"])), lambda a, o: f"split {a['track']} at {a['at']}s")(args, ctx)


@srv.tool("video_clip_remove", "Remove the clip covering `at` from a track (leaves a gap).", obj({"doc": DOC, "track": TRACK, "at": SEC}, ["doc", "track", "at"]),
          destructive=True)
def video_clip_remove(args, ctx):
    return edit("clip_remove", lambda p, a: p.remove(a["track"], F(p, a["at"])), lambda a, o: f"removed clip on {a['track']} at {a['at']}s")(args, ctx)


@srv.tool("video_transition_apply", "Add a composition between a track and the track below it over [at, at+duration): e.g. dissolve, wipe (luma "
          "params), composite, affine. Overlap the two clips for the duration. See video_effect_list kind=composition.",
          obj({"doc": DOC, "kind": {"type": "string", "maxLength": 60}, "track": TRACK, "at": SEC, "duration": {"type": "number", "minimum": 0.03, "maximum": 600},
               "below": TRACK, "params": {"type": "object"}}, ["doc", "kind", "track", "at", "duration"]))
def video_transition_apply(args, ctx):
    return edit("transition_apply", lambda p, a: p.composition(a["kind"], a["track"], F(p, a["at"]), F(p, a["duration"]), a.get("params"), a.get("below")),
                lambda a, o: f"{a['kind']} on {a['track']} {a['at']}s +{a['duration']}s")(args, ctx)


@srv.tool("video_effect_apply", "Apply a Kdenlive effect (id from video_effect_list) to the clip covering `at` on a track, or to the whole track "
          "without `at`. params use Kdenlive's parameter names; an animated parameter accepts keyframes [[frame_in_clip, value, 'smooth'|'discrete'|''], …]. "
          "Fades: fade_from_black / fade_to_black (video), fadein / fadeout (audio) with {duration: frames}. Transform: qtblend rect 'x y w h opacity'.",
          obj({"doc": DOC, "effect": {"type": "string", "maxLength": 80}, "track": TRACK, "at": SEC, "params": {"type": "object"}},
              ["doc", "effect", "track"]))
def video_effect_apply(args, ctx):
    return edit("effect_apply", lambda p, a: p.effect(a["effect"], a.get("params"), track_name=a["track"], at=F(p, a.get("at"))),
                lambda a, o: f"{a['effect']} on {o['result']['on']}")(args, ctx)


@srv.tool("video_keyframe_edit", "Replace the keyframes of one parameter of an effect already on a clip (effect id, e.g. qtblend param rect).",
          obj({"doc": DOC, "track": TRACK, "at": SEC, "effect": {"type": "string"}, "param": {"type": "string"},
               "keyframes": {"type": "array", "minItems": 1, "maxItems": 200, "items": {"type": "array"}}}, ["doc", "track", "at", "effect", "param", "keyframes"]))
def video_keyframe_edit(args, ctx):
    def fn(p, a):
        t, it = p.find(a["track"], F(p, a["at"]))
        f = next((x for x in it["entry"].findall("filter") if P.prop(x, "kdenlive_id") == a["effect"]), None)
        if f is None:
            raise P.ProjectError("EFFECT_NOT_ON_CLIP", f"{a['effect']} is not on that clip; it has {it['effects']}")
        d = P.effect_defs()[a["effect"]]
        pd = next((x for x in d["params"] if x["name"] == a["param"]), None)
        if pd is None:
            raise P.ProjectError("EFFECT_PARAM", f"{a['effect']} has no parameter {a['param']}")
        v = p._param_value(pd, a["keyframes"], it["duration"])
        P.setprop(f, a["param"], v)
        return {"effect": a["effect"], "param": a["param"], "value": v}
    return edit("keyframe_edit", fn, lambda a, o: f"keyframes of {a['effect']}.{a['param']} on {a['track']}")(args, ctx)


@srv.tool("video_subtitle_add", "Add subtitles (Kdenlive's own .ass subtitle track): events [{start, end, text}] in seconds; replace=true replaces all; style {font,size,color,outline,margin_v}.",
          obj({"doc": DOC, "events": {"type": "array", "minItems": 1, "maxItems": 500, "items": {"type": "object"}}, "replace": {"type": "boolean"},
               "style": {"type": "object"}}, ["doc", "events"]))
def video_subtitle_add(args, ctx):
    def fn(p, a):
        ev = ([] if a.get("replace") else p.subtitle_events()) + [{"start": float(e["start"]), "end": float(e["end"]), "text": str(e["text"])} for e in a["events"]]
        for e in ev:
            if not 0 <= e["start"] < e["end"]:
                raise P.ProjectError("SUBTITLE_TIME", f"bad time for {e['text'][:20]!r}")
        p.set_subtitles(ev, a.get("style"))
        return {"events": len(ev)}
    return edit("subtitle_add", fn, lambda a, o: f"subtitles now {o['result']['events']} events")(args, ctx)


@srv.tool("video_audio_adjust", "Audio: gain_db (volume effect) on the clip at `at` or the whole track, fade_in / fade_out seconds on a clip, mute/unmute a track.",
          obj({"doc": DOC, "track": TRACK, "at": SEC, "gain_db": {"type": "number", "minimum": -60, "maximum": 20},
               "fade_in": {"type": "number", "minimum": 0.03, "maximum": 60}, "fade_out": {"type": "number", "minimum": 0.03, "maximum": 60},
               "mute": {"type": "boolean"}}, ["doc", "track"]))
def video_audio_adjust(args, ctx):
    def fn(p, a):
        done = []
        at = F(p, a.get("at"))
        if a.get("gain_db") is not None:
            done.append(p.effect("volume", {"level": a["gain_db"]}, track_name=a["track"], at=at))
        if a.get("fade_in"):
            done.append(p.effect("fadein", {"duration": F(p, a["fade_in"])}, track_name=a["track"], at=at))
        if a.get("fade_out"):
            done.append(p.effect("fadeout", {"duration": F(p, a["fade_out"])}, track_name=a["track"], at=at))
        if a.get("mute") is not None:
            done.append(p.set_track_state(a["track"], mute=a["mute"]))
        if not done:
            raise P.ProjectError("NOTHING_TO_DO", "give gain_db, fade_in, fade_out or mute")
        return {"applied": done}
    return edit("audio_adjust", fn, lambda a, o: f"audio adjusted on {a['track']}")(args, ctx)


@srv.tool("video_batch", "Apply many edits as ONE revision: ops [{op: media_import|title_create|track_add|clip_insert|clip_trim|clip_move|"
          "clip_split|clip_remove|transition_apply|effect_apply|keyframe_edit|subtitle_add|audio_adjust, ...the same fields as that tool, "
          "without doc}]. All or nothing: a failing op leaves the project exactly as before the batch and is named.",
          obj({"doc": DOC, "ops": {"type": "array", "minItems": 1, "maxItems": 300, "items": {"type": "object", "required": ["op"]}}}, ["doc", "ops"]))
def video_batch(args, ctx):
    doc = args["doc"]
    for i, o in enumerate(args["ops"]):
        if o.get("op") not in BATCH_OPS:
            raise ToolError("BATCH_OP", f"ops[{i}].op must be one of {list(BATCH_OPS)}")

    def apply():
        p = proj(doc)
        results = []
        _batch.project = p
        try:
            for i, o in enumerate(args["ops"]):
                a = {k: v for k, v in o.items() if k != "op"}
                a["doc"] = doc
                try:
                    results.append(srv.tools["video_" + o["op"]].handler(a, ctx))
                except (P.ProjectError, ToolError, KeyError, TypeError, ValueError) as e:
                    reload_from_disk(doc)  # all or nothing: the file on disk is the revision before the batch
                    code = getattr(e, "code", "INVALID_ARGUMENT")
                    msg = getattr(e, "message", f"{type(e).__name__}: {e}")
                    raise ToolError(code, f"ops[{i}] ({o['op']}): {msg}; nothing from this batch was kept", failed_index=i)
        finally:
            _batch.project = None
        p.save()
        return {"applied": len(results), "results": results}
    out = ENGINE.mutate(doc, "batch", dict(args), ctx, apply)
    return Result(f"batch of {out['result']['applied']} edits — rev {out['rev']} committed; project {proj(doc).path}", out,
                  meta={"why": {"intent": f"batch of {out['result']['applied']} edits", "source": "kdenlive-capability"}})


# --- looking at the result ---------------------------------------------------------------------------------------
def melt_env():
    return K.env({**os.environ, "CUDA_VISIBLE_DEVICES": ""})


@srv.tool("video_frame_snapshot", "Render the exact frame(s) at the given times from the current project (same MLT engine as Kdenlive) and return them to look at.",
          obj({"doc": DOC, "times": {"type": "array", "minItems": 1, "maxItems": 8, "items": SEC}, "max_side": {"type": "integer", "minimum": 160, "maximum": 1920}},
              ["doc", "times"]), read_only=True)
def video_frame_snapshot(args, ctx):
    p = proj(args["doc"])
    m = ENGINE.meta(args["doc"])
    out_dir = ENGINE.ddir(args["doc"]) / "frames" / f"rev{m['rev']:06d}"
    out_dir.mkdir(parents=True, exist_ok=True)
    imgs, paths = [], []
    side = int(args.get("max_side", 960))
    for t in args["times"]:
        f = p.to_frames(t)
        tmp = out_dir / f"t{f:06d}.mkv"
        png = out_dir / f"t{f:06d}-{side}.png"
        r = run_child([K.bin("melt"), str(p.path), f"in={f}", f"out={f}", "-consumer", f"avformat:{tmp}", "vcodec=ffv1", "an=1",
                       "real_time=-1"], ctx, timeout=120, env=melt_env(), cwd=str(p.path.parent))
        if r.returncode != 0 or not tmp.exists():
            raise ToolError("RENDER_FAILED", f"frame {t}s: {r.stderr[-300:]}")
        run_child([K.bin("ffmpeg"), "-nostdin", "-v", "error", "-y", "-i", str(tmp), "-frames:v", "1", "-vf", f"scale='min({side},iw)':-2", str(png)],
                  ctx, timeout=60, env=K.env())
        tmp.unlink()
        imgs.append(("image/png", png.read_bytes()))
        paths.append(str(png))
    return Result("frames " + ", ".join(f"{t}s → {pth}" for t, pth in zip(args["times"], paths)), {"frames": paths, "rev": m["rev"]}, imgs)


@srv.tool("video_preview_render", "Quick low-resolution render of a time range for review, with a frame audit and a labelled contact sheet "
          "(first/last frame, each cut, subtitles). Returns the sheet to look at.",
          obj({"doc": DOC, "start": SEC, "end": SEC, "height": {"type": "integer", "minimum": 144, "maximum": 720}}, ["doc"]), read_only=True)
def video_preview_render(args, ctx):
    p = proj(args["doc"])
    m = ENGINE.meta(args["doc"])
    a = p.to_frames(args.get("start", 0))
    b = p.to_frames(args["end"]) if args.get("end") is not None else p.end_frame()
    h = int(args.get("height", 360)) // 8 * 8  # x264 4:2:0 wants sizes divisible by 4; 8 keeps scaling exact
    w = int(round(p.width * h / p.height / 8) * 8)
    out = ENGINE.ddir(args["doc"]) / "previews" / f"rev{m['rev']:06d}-{a}-{b}-{h}p.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    # A small MLT profile, not a resized consumer: with consumer width/height melt 7.43 never exits after the last
    # frame of the timeline (2026-11-08, reproduced outside these tools).
    prof = out.parent / f"preview-{w}x{h}-{p.fps.numerator}-{p.fps.denominator}.profile"
    prof.write_text(f"description=preview {h}p\nframe_rate_num={p.fps.numerator}\nframe_rate_den={p.fps.denominator}\nwidth={w}\nheight={h}\n"
                    f"progressive=1\nsample_aspect_num=1\nsample_aspect_den=1\ndisplay_aspect_num={p.width}\ndisplay_aspect_den={p.height}\ncolorspace=709\n")
    ctx.progress(0, 2, "rendering preview")
    r = run_child([K.bin("melt"), "-profile", str(prof), str(p.path), f"in={a}", f"out={b - 1}", "-consumer", f"avformat:{out}",
                   "vcodec=libx264", "preset=ultrafast", "crf=28", "acodec=aac", "threads=4", "real_time=-1"],
                  ctx, timeout=max(120.0, (b - a) / float(p.fps) * 6), env=melt_env(), cwd=str(p.path.parent))
    if r.returncode != 0:
        raise ToolError("RENDER_FAILED", r.stderr[-400:])
    ctx.progress(1, 2, "auditing frames")
    tl = p.qa_timeline()
    off = p.sec(a)
    shift = lambda rs: [[max(0, x - off), y - off] for x, y in rs if y > off]
    tlw = {"picture": shift(tl["picture"]), "sound": shift(tl["sound"]), "edit_points": [e - off for e in tl["edit_points"] if e >= off],
           "subtitles": [{**s, "start": s["start"] - off, "end": s["end"] - off} for s in tl["subtitles"] if s["end"] > off]}
    rep = mediaqa.audit(str(out), out.with_suffix(""), expect={"audio_required": bool(tl["sound"])}, timeline=tlw,
                        ffmpeg=K.bin("ffmpeg"), ffprobe=K.bin("ffprobe"), max_evidence=24)
    text = (f"preview {out} ({w}x{h}, {p.sec(b - a):.2f}s from {off:.2f}s): {'no problems found' if rep['pass'] else str(rep['errors']) + ' errors'}"
            f"; cuts at {[round(c['time'] + off, 3) for c in rep['video']['cuts']]}\ncontact sheet {rep['contact_sheet']}")
    for f in rep["findings"]:
        text += f"\n- [{f['severity']}] {f['code']}: {f['message']}"
    img = [("image/png", Path(rep["contact_sheet"]).read_bytes())] if rep.get("contact_sheet") else []
    return Result(text, {"preview": str(out), "offset_s": off, **{k: rep[k] for k in ("pass", "errors", "warnings", "findings", "contact_sheet", "evidence_frames")}}, img)


@srv.tool("video_project_save", "Write the project file (and its .ass subtitles) to its path or to a new path (save as).",
          obj({"doc": DOC, "path": {"type": "string"}}, ["doc"]))
def video_project_save(args, ctx):
    doc = args["doc"]
    p = proj(doc)
    if args.get("path"):
        newp = allowed(args["path"])
        p.save(newp)
        m = ENGINE.meta(doc)
        m["native"] = newp
        m["fingerprint"] = ADAPTER.fingerprint(doc)
        atomic_write_json(ENGINE.ddir(doc) / "doc.json", m)
    else:
        p.save()
    sha = sha256_file(p.path)
    ENGINE.ledger(doc).append(ENGINE._record(ctx, doc, "save", {"path": str(p.path)}, None, sha, ENGINE.meta(doc)["rev"], "COMMITTED", 0))
    return {"path": str(p.path), "sha256": sha, "subtitles": str(p.path) + ".ass" if p.ass_text else None, "media": p.media_paths()}


@srv.tool("video_render", "Final render in the background (H.264 + AAC MP4), resumable: op start (output path), status, cancel, resume. "
          "Runs on a frozen copy of the project in 10 s segments; each is checked; a crash keeps finished segments.",
          obj({"doc": DOC, "op": {"type": "string", "enum": ["start", "status", "cancel", "resume", "list"]}, "job": {"type": "string", "maxLength": 20},
               "output": {"type": "string"}, "crf": {"type": "integer", "minimum": 10, "maximum": 35},
               "preset": {"type": "string", "enum": ["ultrafast", "veryfast", "faster", "fast", "medium", "slow"]},
               "wait": {"type": "number", "minimum": 0, "maximum": 1800, "description": "seconds to wait for completion (progress is reported)"}}, ["doc", "op"]))
def video_render(args, ctx):
    doc, op = args["doc"], args["op"]
    if op == "list":
        jobs = []
        for jp in sorted((STATE / "renders").glob("*/job.json")):
            j = read_json(jp) or {}
            if j.get("doc") == doc:
                jobs.append({k: j.get(k) for k in ("id", "state", "output", "progress", "created")})
        return {"jobs": jobs}
    if op == "start":
        p = proj(doc)
        out = allowed(args.get("output") or "")
        if not out.endswith(".mp4"):
            raise ToolError("EXT", "output must end in .mp4")
        p.save()
        try:
            job = R.create(STATE, p.path, p.ass_text, out, frames=p.end_frame(), fps=float(p.fps), crf=args.get("crf", 18),
                           preset=args.get("preset", "medium"), ctx_ids={"doc": doc, "session_id": ctx.session_id, **ctx.trace_ids(),
                                                                      "rev": ENGINE.meta(doc)["rev"], **(args.get("context") or {})})
        except RuntimeError as e:
            raise ToolError("RENDER_REFUSED", str(e))
        R.launch(STATE, job["id"])
        jid = job["id"]
    else:
        jid = args.get("job") or ""
        if not (STATE / "renders" / jid / "job.json").exists():
            raise ToolError("JOB_UNKNOWN", f"no render job {jid!r}", next_action="video_render op=list")
        if op == "cancel":
            return R.cancel(STATE, jid)
        if op == "resume":
            st = R.status(STATE, jid)
            if st["state"] not in ("INTERRUPTED", "FAILED", "CANCELLED"):
                return {"job": jid, "state": st["state"], "note": "nothing to resume"}
            R.launch(STATE, jid)
    deadline = time.time() + float(args.get("wait", 0))
    st = R.status(STATE, jid)
    while time.time() < deadline and st["state"] in ("QUEUED", "RUNNING", "JOINING"):
        pr = st.get("progress") or {}
        ctx.progress(pr.get("frames_done", 0), pr.get("frames_total"), f"{st['state']} {pr.get('pct', 0)}%")
        if ctx.cancelled.is_set():
            break
        time.sleep(1.0)
        st = R.status(STATE, jid)
    keep = {k: st.get(k) for k in ("id", "state", "output", "progress", "result", "error", "note", "frames", "stale_s", "owned_pids")}
    keep["segments"] = [{k: s.get(k) for k in ("i", "a", "b", "status", "frames", "errors")} for s in st["segments"]]
    text = f"render {jid}: {st['state']}" + (f" → {st['output']} sha256 {st['result']['sha256']}" if st.get("result") else "") + \
           (f" ({st['progress']['pct']}%)" if st.get("progress") and st["state"] != "DONE" else "") + (f" error: {st['error']}" if st.get("error") else "")
    return Result(text, keep, meta={"why": {"intent": f"render {doc}", "source": "kdenlive-capability"}})


@srv.tool("video_validate", "Audit a rendered video against the project: specs (size, fps, codecs, duration), every frame (black, frozen, "
          "cuts vs edit points, picture missing where the edit has picture), audio (EBU R128 loudness, true peak, clipping, silence where "
          "the edit has sound), media references and hashes, and optionally that Kdenlive itself loads the project. Returns the contact sheet.",
          obj({"doc": DOC, "video": {"type": "string"}, "expect": {"type": "object"}, "kdenlive_load_check": {"type": "boolean"},
               "scenes": {"type": "array", "items": {"type": "object"}, "description": "[{start,end,label}] to sample the middle of each scene"}},
              ["doc", "video"]), read_only=True)
def video_validate(args, ctx):
    p = proj(args["doc"])
    video = allowed(args["video"], must_exist=True)
    m = ENGINE.meta(args["doc"])
    out = ENGINE.ddir(args["doc"]) / "validate" / f"rev{m['rev']:06d}-{int(time.time())}"
    tl = p.qa_timeline()
    tl["scenes"] = args.get("scenes") or []
    expect = {"width": p.width, "height": p.height, "fps": float(p.fps), "vcodec": "h264", "acodec": "aac",
              "min_duration": tl["duration"] - 0.1, "max_duration": tl["duration"] + 0.2, **(args.get("expect") or {})}
    ctx.progress(0, 3, "frame and audio audit")
    rep = mediaqa.audit(video, out, expect=expect, timeline=tl, ffmpeg=K.bin("ffmpeg"), ffprobe=K.bin("ffprobe"))
    missing = [x for x in p.media_paths() if not os.path.isfile(x)]
    if missing:
        rep["findings"].append({"severity": "error", "code": "MEDIA_MISSING", "message": f"{len(missing)} referenced files are missing: {missing[:5]}"})
    manifest = [{"path": x, "sha256": sha256_file(x), "bytes": os.path.getsize(x)} for x in p.media_paths() if os.path.isfile(x)]
    load = None
    if args.get("kdenlive_load_check"):
        ctx.progress(1, 3, "loading the project in Kdenlive")
        load = kdenlive_load_check(p, out, ctx)
        if not load["ok"]:
            rep["findings"].append({"severity": "error", "code": "KDENLIVE_LOAD", "message": load["detail"]})
    rep["errors"] = sum(1 for f in rep["findings"] if f["severity"] == "error")
    rep["pass"] = rep["errors"] == 0
    rep.update({"media_manifest": manifest, "kdenlive_load": load, "project_sha256": sha256_file(p.path), "rev": m["rev"]})
    atomic_write_json(out / "report.json", rep)
    ENGINE.ledger(args["doc"]).append(ENGINE._record(ctx, args["doc"], "validate", {"video": video}, None, sha256_file(video), m["rev"],
                                                     "PASS" if rep["pass"] else "FAIL", 0, errors=rep["errors"]))
    lines = [f"{'PASS' if rep['pass'] else 'FAIL'}: {rep['errors']} errors, {rep['warnings']} warnings — {rep['probe']['video']['width']}x{rep['probe']['video']['height']} "
             f"{rep['probe']['video']['fps']} fps {rep['probe']['duration']:.2f}s {rep['probe']['video']['codec']}/{(rep['probe']['audio'] or {}).get('codec')}; "
             f"{rep['video']['frames']} frames decoded, {len(rep['video']['cuts'])} cuts, black {rep['video']['black_frames']} frames; "
             f"audio {rep['audio'].get('integrated_lufs')} LUFS, true peak {rep['audio'].get('true_peak_dbtp')} dBTP, clipped {rep['audio'].get('clipped_samples')}"]
    for f in rep["findings"]:
        lines.append(f"- [{f['severity']}] {f['code']}: {f['message']}")
    lines.append(f"contact sheet {rep['contact_sheet']}\nreport {out / 'report.json'}")
    img = [("image/png", Path(rep["contact_sheet"]).read_bytes())] if rep.get("contact_sheet") else []
    return Result("\n".join(lines), {k: v for k, v in rep.items() if k not in ("evidence_frames",)} | {"report": str(out / "report.json")}, img)


def kdenlive_load_check(p: P.Project, out: Path, ctx=None) -> dict:
    """Prove Kdenlive's own loader accepts the project: `kdenlive --render` of a 1-second zone. Kdenlive 26.08.3's CLI
    crashes on any project with subtitles (also on its own files), so that check runs on a copy without the subtitle
    filter; the GUI round trip covers subtitles."""
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "loadcheck.kdenlive"
    root = ET.fromstring(p.serialize())
    seq = next(t for t in root.findall("tractor") if P.prop(t, "kdenlive:uuid") == P.prop(next(e for e in root.findall("playlist") if e.get("id") == "main_bin"), "kdenlive:docproperties.activetimeline"))
    for f in [x for x in seq.findall("filter") if P.prop(x, "mlt_service") == "avfilter.subtitles"]:
        seq.remove(f)
    root.set("root", str(p.path.parent))
    tmp.write_bytes(b"<?xml version='1.0' encoding='utf-8'?>\n" + ET.tostring(root, encoding="utf-8"))
    mp4 = out / "loadcheck.mp4"
    cfg = out / "kcfg"
    r = run_child([K.apprun(), "--render", str(tmp), str(mp4)], ctx, timeout=max(300.0, p.sec(p.end_frame()) * 20),
                  env={**os.environ, "XDG_CONFIG_HOME": str(cfg), "XDG_DATA_HOME": str(cfg / "data"), "XDG_CACHE_HOME": str(cfg / "cache"),
                       "QT_QPA_PLATFORM": "offscreen", "CUDA_VISIBLE_DEVICES": ""})
    warn = sorted(set(l for l in (r.stdout + r.stderr).splitlines() if "producer_xml" in l))
    ok = r.returncode == 0 and mp4.exists() and not warn
    frames = mediaqa.probe(str(mp4), K.bin("ffprobe"))["video"]["frames"] if mp4.exists() else 0
    ok = ok and abs(frames - p.end_frame()) <= 1
    return {"ok": ok, "rc": r.returncode, "frames": frames, "expected_frames": p.end_frame(), "xml_warnings": warn[:5],
            "detail": "Kdenlive loaded and rendered the project" if ok else f"kdenlive --render rc={r.returncode}, frames {frames}/{p.end_frame()}, warnings {warn[:3]}"}


# --- GUI takeover --------------------------------------------------------------------------------------------------
@srv.tool("video_session", "Show the project in the Kdenlive GUI on the agent screen for a person: op gui_open (size 720p/1080p/1440p, scale 1-2; "
          "control starts with the person), control (agent|human|paused), status, screenshot, gui_close. While a person holds it, edits "
          "through these tools are refused; on hand-back what they saved is kept as a revision and the GUI closes before the next edit.",
          obj({"doc": DOC, "op": {"type": "string", "enum": ["gui_open", "gui_close", "control", "status", "screenshot"]},
               "size": {"type": "string", "enum": ["720p", "1080p", "1440p"]}, "scale": {"type": "number", "minimum": 1, "maximum": 2},
               "control_mode": {"type": "string", "enum": ["agent", "human", "paused"]}, "max_side": {"type": "integer", "minimum": 320, "maximum": 3840}},
              ["doc", "op"]))
def video_session(args, ctx):
    doc, op = args["doc"], args["op"]
    g = gui(doc)
    if op == "status":
        return {"gui_alive": g.alive(), "control": g.control() if g.alive() else None, "windows": g.windows() if g.alive() else [],
                "unsaved": unsaved(g) if g.alive() else False}
    if op == "gui_open":
        p = proj(doc)
        p.save()
        if g.alive():
            return {"already_open": True, "control": g.control()}
        w, h, s = resolve_geometry(args.get("size", "1080p"), None, None, args.get("scale", 2.0))
        cfg = STATE / "gui" / doc / "xdg"
        info = g.start([K.apprun(), "--no-welcome", str(p.path)], title=f"Kdenlive · {doc}", width=w, height=h, scale=s,
                       env={"XDG_CONFIG_HOME": str(cfg), "XDG_DATA_HOME": str(cfg / "data"), "XDG_CACHE_HOME": str(cfg / "cache")})
        g.set_control("human", "gui_open")
        return {"gui": info, "control": g.control(), "note": "The person now holds the project. Agent edits are refused until they press 交还 Agent."}
    if op == "control":
        return {"control": g.set_control(args.get("control_mode", "agent"), "agent-tool")}
    if op == "screenshot":
        if not g.alive():
            raise ToolError("NOT_GUI", "no Kdenlive window is open for this project")
        png, meta = g.screenshot(int(args.get("max_side", 1600)))
        pth = STATE / "gui" / doc / "screens" / f"{int(time.time() * 1000)}.png"
        pth.parent.mkdir(parents=True, exist_ok=True)
        pth.write_bytes(png)
        return Result(f"Kdenlive window {pth}", {"path": str(pth), **meta, "control": g.control()}, [("image/png", png)])
    if op == "gui_close":
        if g.alive() and unsaved(g):
            raise ToolError("GUI_UNSAVED", "the Kdenlive window has unsaved changes; ask the person to save or discard them first")
        st = g.stop()
        reload_from_disk(doc)
        note = ENGINE._absorb_human_edits(doc, ENGINE.meta(doc), ctx)
        return {"closed": st["active"], "human_edits": note}


# --- history / checkpoints -----------------------------------------------------------------------------------------
@srv.tool("video_checkpoint", "Durable named checkpoint: the project revision plus every referenced media file (content-addressed).",
          obj({"doc": DOC, "label": {"type": "string", "maxLength": 120}}, ["doc", "label"]))
def video_checkpoint(args, ctx):
    p = proj(args["doc"])
    media = {f"media:{x}": x for x in p.media_paths() if os.path.isfile(x)}
    cp = ENGINE.checkpoint(args["doc"], args["label"], ctx, extra_files=media)
    return Result(f"checkpoint {cp['id']} '{cp['label']}' rev {cp['rev']} sha256 {cp['sha256']} with {len(media)} media files\nblob {cp['blob']}", cp,
                  meta={"why": {"intent": f"checkpoint {args['label']}", "source": "kdenlive-capability"}})


@srv.tool("video_restore", "Restore a checkpoint (project and any missing/changed media) as a new revision.",
          obj({"doc": DOC, "checkpoint": {"type": "string", "maxLength": 40}}, ["doc", "checkpoint"]))
def video_restore(args, ctx):
    out = ENGINE.restore(args["doc"], args["checkpoint"], ctx)
    return Result(f"restored {args['checkpoint']} as rev {out['rev']}; media restored: {len(out['result']['files'])}", out)


@srv.tool("video_undo", "Back one revision.", obj({"doc": DOC}, ["doc"]))
def video_undo(args, ctx):
    return ENGINE.step(args["doc"], -1, ctx)


@srv.tool("video_redo", "Forward one revision.", obj({"doc": DOC}, ["doc"]))
def video_redo(args, ctx):
    return ENGINE.step(args["doc"], 1, ctx)


@srv.tool("video_history", "Revisions, checkpoints and the verified operation ledger; without doc lists documents and render jobs.",
          obj({"doc": DOC, "limit": {"type": "integer", "minimum": 1, "maximum": 500}}), read_only=True)
def video_history(args, ctx):
    if not args.get("doc"):
        return {"docs": ENGINE.list_docs(), "owned_units": units.list_owned()}
    return ENGINE.history(args["doc"], args.get("limit", 30))


def main():
    srv.serve()


if __name__ == "__main__":
    main()
