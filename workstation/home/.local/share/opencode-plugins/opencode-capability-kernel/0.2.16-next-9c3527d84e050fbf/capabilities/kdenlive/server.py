#!/usr/bin/env python3
"""Kdenlive capability: edit real Kdenlive 26.08 projects, render them in the background, audit every frame and
sample, and let a person take the project over in the Kdenlive GUI at any time.

One writer at a time: while a person holds the project in the GUI, the agent's edits are refused; on hand-back,
whatever the person saved becomes a revision before the agent continues.

env: OPENCODE_CAP_STATE, OPENCODE_CAP_ROOTS (JSON list), OPENCODE_CAP_READ_ROOTS (JSON list: media may also be read from
these), OPENCODE_CAP_VERSION
"""
from __future__ import annotations

import json
import os
import re
import shutil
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
from capkit import imageqa, mediaqa, units  # noqa: E402
from capkit.docengine import Adapter, DocEngine  # noqa: E402
from capkit.effects import Outputs, once  # noqa: E402
from capkit.gui import GuiSession, resolve_geometry  # noqa: E402
from capkit.mcp_stdio import CONTEXT, Result, Server, ToolError, run_child  # noqa: E402
from capkit.paths import Roots  # noqa: E402
from capkit.say import listed, short  # noqa: E402
from capkit.store import Idempotency, atomic_write_bytes, atomic_write_json, read_json, sha256_bytes, sha256_file  # noqa: E402

VERSION = os.environ.get("OPENCODE_CAP_VERSION", "dev")
STATE = Path(os.environ.get("OPENCODE_CAP_STATE", os.path.expanduser("~/.local/state/opencode-capabilities/kdenlive")))
PATHS = Roots.from_env()  # projects and renders stay in the work folders; media may also come from other tools' output
STATE.mkdir(parents=True, exist_ok=True)
ASS_PROP = "kdenlive:opencode.revision_ass"


def project_copy(p: P.Project, path: str) -> str:
    """Media taken from another tool's output folder gets a copy next to the project: that folder is cleaned up on its
    own schedule and a project has to keep opening. A file in a work folder stays where it is."""
    if PATHS.owned(path):
        return path
    name, digest = Path(path).name, sha256_file(path)
    dest = p.path.parent / "media" / (name if name.startswith(digest[:12]) else f"{digest[:12]}-{name}")
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(f".{dest.name}.{os.getpid()}.part")
        shutil.copyfile(path, part)
        os.replace(part, dest)
    return str(dest)


def import_media(p: P.Project, a: dict) -> dict:
    path = project_copy(p, a["path"])
    r = p.import_media(path, a.get("name"), a.get("duration", 5.0))
    return r if path == a["path"] else {**r, "copied_to": path, "copied_from": a["path"]}


PROJECTS: dict[str, P.Project] = {}
PENDING: dict[str, P.Project] = {}


def gui(doc) -> GuiSession:
    return GuiSession(STATE / "gui" / doc, "kdenlive", doc)


_REATTACH = threading.Lock()


class KdenliveAdapter(Adapter):
    ext = "kdenlive"
    app = "Kdenlive project"

    def project(self, doc) -> P.Project:
        p = PROJECTS.get(doc) or PENDING.get(doc) or self.reattach(doc)
        if p is None:
            raise ToolError("DOC_NOT_OPEN", f"{doc} is not open", next_action="video_project_open with the same doc id")
        return p

    def reattach(self, doc):
        """A document this capability already manages, after a server restart or a version swap: continue from its
        committed revision without the agent having to notice (2026-11-08: after the swap to 0.1.2 the model got
        DOC_NOT_OPEN and had to reopen by hand; the GIMP capability already re-attaches). If the file changed while no
        server held it, only an explicit video_project_open may absorb that as a human edit."""
        if not (ENGINE.ddir(doc) / "doc.json").exists():
            return None
        with _REATTACH:
            if doc in PROJECTS:
                return PROJECTS[doc]
            m = ENGINE.meta(doc)
            rev = ENGINE.rev_path(doc, m["rev"])
            if not (Path(m["native"]).exists() and rev.exists() and sha256_file(rev) == m["rev_sha256"].get(str(m["rev"]))):
                return None
            PROJECTS[doc] = P.Project.load(m["native"])
            if self.fingerprint(doc) != m.get("fingerprint"):
                del PROJECTS[doc]
                return None
            self.load_revision(doc, rev)
            with ENGINE.lock(doc):
                m = ENGINE.meta(doc)
                m["fingerprint"] = self.fingerprint(doc)
                atomic_write_json(ENGINE.ddir(doc) / "doc.json", m)
            return PROJECTS[doc]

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
EFFECTS = Idempotency(STATE / "effects")
OUTPUTS = Outputs(STATE)
srv = Server("kdenlive", VERSION, instructions=(
    "Kdenlive 26.08 video editing on real .kdenlive projects. Times are in seconds unless a field says frames. Build: "
    "video_project_create → video_media_import / video_title_create → video_clip_insert on tracks V1.. / A1.. → "
    "transitions, effects, keyframes, subtitles, audio. Check with video_frame_snapshot and video_preview_render, "
    "checkpoint good states, render with video_render (background, resumable) and finish with video_validate. "
    "video_session gui_open shows the project in Kdenlive for a person to take over."))

DOC = {"type": "string", "minLength": 1, "maxLength": 64}
TRACK = {"type": "string", "maxLength": 40, "description": "V1, V2, … (video, V1 at the bottom) or A1, A2, … (audio)"}
SEC = {"type": "number", "minimum": 0, "maximum": 36000}


def obj(props, required=()):
    return {"type": "object", "additionalProperties": False, "properties": {**props, "context": CONTEXT}, "required": list(required)}


_MTIME: dict[str, tuple] = {}


def titled(doc) -> str:
    return Path((ENGINE.meta(doc) or {}).get("native") or doc).stem


def in_the_panel(doc, film) -> dict:
    """The person sees this film in OpenCode's side panel as the newest version of the project."""
    return {"ai.opencode/panel": {"path": str(film), "of": str(ENGINE.ddir(doc)), "title": titled(doc)}}


def renderable(p: P.Project) -> None:
    """Refuse before melt does, with the filters to replace (melt only says "no conversion from rgba to glsl")."""
    bad = p.unsupported_effects()
    if bad:
        raise ToolError("EFFECT_UNSUPPORTED", f"{len(bad)} effect(s) in the project cannot render here: "
                        + "; ".join(f"{b['effect']} ({b['filter']})" for b in bad[:8]) + f". {bad[0]['why']}",
                        next_action="remove them (video_clip_* / video_batch) or replace each with its CPU equivalent, then render again",
                        filters=bad)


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
                raise ToolError(e.code, e.message, fault="caller")  # the edit model refused the request, nothing failed
            p.save()
            return res
        out = ENGINE.mutate(doc, op_name, dict(args), ctx, apply)
        what = summary(args, out)
        text = f"{what} — rev {out['rev']} committed (op {out['op_id']}); project {proj(doc).path}"
        for n in out.get("notes") or []:
            text += f"\nNOTE: {n}"
        if out.get("idempotent_replay"):
            text += "\n(retry of a completed call: recorded result returned, nothing applied twice)"
        return Result(text, out, meta={"why": {"intent": text[:200], "source": "kdenlive-capability"}, "ai.opencode/did": f"{titled(doc)} → {what}"})
    return handler


# --- projects ----------------------------------------------------------------------------------------------------
@srv.tool("video_project_create", "Create a new Kdenlive project file (default 1920x1080, 30 fps, 3 video + 2 audio tracks).",
          obj({"doc": DOC, "path": {"type": "string"}, "width": {"type": "integer", "minimum": 64, "maximum": 7680},
               "height": {"type": "integer", "minimum": 64, "maximum": 4320}, "fps_num": {"type": "integer", "minimum": 1, "maximum": 240},
               "fps_den": {"type": "integer", "minimum": 1, "maximum": 1001}, "video_tracks": {"type": "integer", "minimum": 1, "maximum": 12},
               "audio_tracks": {"type": "integer", "minimum": 0, "maximum": 12}}, ["doc", "path"]))
def video_project_create(args, ctx):
    path = PATHS.writable(args["path"])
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
    path = PATHS.writable(args["path"])  # a project is edited where it is, so it has to be in a work folder
    if not os.path.isfile(path):
        raise ToolError("FILE_NOT_FOUND", f"no file at {short(args['path'])}", path=args["path"])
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
    p = proj(args["doc"])
    bad = p.unsupported_effects()
    return {**p.summary(), "rev": m["rev"], "head": m["head"], "media": p.media_paths(), **({"not_renderable": bad} if bad else {})}


@srv.tool("video_timeline_inspect", "Every clip on every track with start/end (seconds and frames), source in/out and effects, plus compositions.",
          obj({"doc": DOC, "track": TRACK}, ["doc"]), read_only=True)
def video_timeline_inspect(args, ctx):
    p = proj(args["doc"])
    rows = [r for r in p.timeline() if not args.get("track") or r["track"] == args["track"]]
    bad = p.unsupported_effects()
    return {"fps": float(p.fps), "duration_s": p.sec(p.end_frame()), "clips": rows, "compositions": p.compositions(), **({"not_renderable": bad} if bad else {})}


@srv.tool("video_effect_list", "Effects and compositions Kdenlive 26.08 provides, with their parameters (from Kdenlive's own definitions). Filter with query.",
          obj({"query": {"type": "string", "maxLength": 80}, "kind": {"type": "string", "enum": ["effect", "composition"]}}), read_only=True)
def video_effect_list(args, ctx):
    q = (args.get("query") or "").lower()
    src = P.transition_defs() if args.get("kind") == "composition" else P.effect_defs()
    rows = [{"id": d["id"], "label": d["label"], "type": d["type"], "params": [{k: v for k, v in p.items() if v is not None} for p in d["params"]]}
            for d in src.values() if not q or q in d["id"].lower() or q in d["label"].lower()]
    hidden = [k for k in P.effect_defs(include_unsupported=True) if P.unsupported(k) and (not q or q in k.lower())] if args.get("kind") != "composition" else []
    return {"count": len(rows), "items": rows[:40], **({"not_renderable_here": {k: P.unsupported(k) for k in hidden}} if hidden else {})}


@srv.tool("video_media_import", "Add media to the project bin: video/audio/image file (path), or a colour clip (color + duration). A file "
          "another tool produced (a recording, a generated image) may be given as it is: the project keeps its own copy.",
          obj({"doc": DOC, "path": {"type": "string"}, "name": {"type": "string", "maxLength": 120}, "color": {"type": "string", "maxLength": 9},
               "duration": {"type": "number", "minimum": 0.04, "maximum": 3600, "description": "seconds, for images and colours"}}, ["doc"]))
def video_media_import(args, ctx):
    if args.get("path"):
        args["path"] = PATHS.readable(args["path"])
    return edit("media_import", lambda p, a: import_media(p, a) if a.get("path")
                else p.add_color(a["color"], a.get("duration", 5.0), a.get("name") or a["color"]),
                lambda a, o: f"imported {o['result']['name']} as bin clip {o['result']['bin_id']} ({o['result']['type']}, {o['result']['length']} frames)"
                + (f"; the project keeps its own copy, {short(o['result']['copied_to'])}" if o["result"].get("copied_to") else ""))(args, ctx)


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


@srv.tool("video_keyframe_edit", "Replace the keyframes of one parameter of an effect already on a clip (effect id, e.g. qtblend param rect). "
          "keyframes: [[frame_in_clip, value, 'smooth'|'discrete'|''], …], frame an integer (negative counts from the clip end).",
          obj({"doc": DOC, "track": TRACK, "at": SEC, "effect": {"type": "string"}, "param": {"type": "string"},
               "keyframes": {"type": "array", "minItems": 1, "maxItems": 200, "items": {"description": "[frame_in_clip, value, interp] or {frame, value, interp}"}}}, ["doc", "track", "at", "effect", "param", "keyframes"]))
def video_keyframe_edit(args, ctx):
    def fn(p, a):
        t, it = p.find(a["track"], F(p, a["at"]))
        f = next((x for x in it["entry"].findall("filter") if P.prop(x, "kdenlive_id") == a["effect"]), None)
        if f is None:
            raise P.ProjectError("EFFECT_NOT_ON_CLIP", f"{a['effect']} is not on that clip; it has: {listed(it['effects'])}")
        d = P.effect_defs()[a["effect"]]
        pd = next((x for x in d["params"] if x["name"] == a["param"]), None)
        if pd is None:
            raise P.ProjectError("EFFECT_PARAM", f"{a['effect']} has no parameter {a['param']}")
        v = p._param_value(pd, a["keyframes"], it["duration"])
        # keyframes are clip-relative: the filter must start where this clip starts in its source (a filter copied by
        # an older split, or written by hand, may start elsewhere and play the new keyframes from the wrong point)
        if f.get("in") is not None and p.frames(f.get("in")) != it["in"]:
            f.set("in", p.clock(it["in"]))
            f.set("out", p.clock(it["in"] + it["duration"] - 1))
        P.setprop(f, a["param"], v)
        return {"effect": a["effect"], "param": a["param"], "value": v}
    return edit("keyframe_edit", fn, lambda a, o: f"keyframes of {a['effect']}.{a['param']} on {a['track']}")(args, ctx)


@srv.tool("video_subtitle_add", "Add subtitles (Kdenlive's own .ass subtitle track): events [{start, end, text}] in seconds; replace=true replaces all; style {font, size, color, outline_color, back_color (#RRGGBB or #AARRGGBB, AA 00 = opaque), outline, shadow, box (opaque box behind the text), bold, margin_v}.",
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


@srv.tool("video_audio_adjust", "Audio: gain_db (volume effect) on the clip at `at` or the whole track, fade_in / fade_out seconds on a clip, mute/unmute a track; "
          "on the clip at `at`: envelope [[project_seconds, dB], …] (linear between points) or duck {spans: [[start_s, end_s], …], db: -8, ramp: 0.25} "
          "to lower e.g. the music under sound effects or speech.",
          obj({"doc": DOC, "track": TRACK, "at": SEC, "gain_db": {"type": "number", "minimum": -60, "maximum": 20},
               "envelope": {"type": "array", "minItems": 2, "maxItems": 400, "items": {"type": "array", "minItems": 2, "maxItems": 2}},
               "duck": {"type": "object", "properties": {"spans": {"type": "array", "minItems": 1, "items": {"type": "array", "minItems": 2, "maxItems": 2}},
                                                          "db": {"type": "number", "minimum": -40, "maximum": 0}, "ramp": {"type": "number", "minimum": 0, "maximum": 5}},
                        "required": ["spans"]},
               "fade_in": {"type": "number", "minimum": 0.03, "maximum": 60}, "fade_out": {"type": "number", "minimum": 0.03, "maximum": 60},
               "mute": {"type": "boolean"}}, ["doc", "track"]))
def video_audio_adjust(args, ctx):
    def fn(p, a):
        done = []
        at = F(p, a.get("at"))
        if a.get("gain_db") is not None:
            done.append(p.effect("volume", {"level": a["gain_db"]}, track_name=a["track"], at=at))
        if a.get("envelope") or a.get("duck"):
            if at is None:
                raise P.ProjectError("PARAM_ENVELOPE", "envelope/duck apply to one clip: give `at` (a time inside it)")
            _, it = p.find(a["track"], at)
            if a.get("duck"):
                d = a["duck"]
                db, ramp = float(d.get("db", -8)), float(d.get("ramp", 0.25))
                pts = [(p.sec(it["start"]), 0.0)]
                for s0, s1 in sorted(d["spans"]):
                    pts += [(s0 - ramp, 0.0), (s0, db), (s1, db), (s1 + ramp, 0.0)]
                pts.append((p.sec(it["start"] + it["duration"] - 1), 0.0))
            else:
                pts = [(float(t), float(v)) for t, v in a["envelope"]]
            kf = {}
            for t, v in sorted(pts):
                f = min(max(p.to_frames(t) - it["start"], 0), it["duration"] - 1)  # clip-relative, clamped to the clip
                kf[f] = v  # a later point at the same frame wins
            done.append(p.effect("volume", {"level": [[f, f"{v:.2f}", ""] for f, v in sorted(kf.items())]}, track_name=a["track"], at=at))
        if a.get("fade_in"):
            done.append(p.effect("fadein", {"duration": F(p, a["fade_in"])}, track_name=a["track"], at=at))
        if a.get("fade_out"):
            done.append(p.effect("fadeout", {"duration": F(p, a["fade_out"])}, track_name=a["track"], at=at))
        if a.get("mute") is not None:
            done.append(p.set_track_state(a["track"], mute=a["mute"]))
        if not done:
            raise P.ProjectError("NOTHING_TO_DO", "give gain_db, envelope, duck, fade_in, fade_out or mute")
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
            raise ToolError("BATCH_OP", f"ops[{i}].op must be one of: {listed(BATCH_OPS, 30)}")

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
                  meta={"why": {"intent": f"batch of {out['result']['applied']} edits", "source": "kdenlive-capability"},
                        "ai.opencode/did": f"{titled(doc)} → {out['result']['applied']} edits"})


# --- looking at the result ---------------------------------------------------------------------------------------
def melt_env():
    return K.env({**os.environ, "CUDA_VISIBLE_DEVICES": ""})


@srv.tool("video_frame_snapshot", "Render the exact frame(s) at the given times from the current project (same MLT engine as Kdenlive) and return them to look at.",
          obj({"doc": DOC, "times": {"type": "array", "minItems": 1, "maxItems": 8, "items": SEC}, "max_side": {"type": "integer", "minimum": 160, "maximum": 1920}},
              ["doc", "times"]), read_only=True)
def video_frame_snapshot(args, ctx):
    p = proj(args["doc"])
    renderable(p)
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
    renderable(p)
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
    return Result(text, {"preview": str(out), "offset_s": off, **{k: rep[k] for k in ("pass", "errors", "warnings", "findings", "contact_sheet", "evidence_frames")}}, img,
                  meta={"ai.opencode/did": f"{titled(args['doc'])} → preview", **in_the_panel(args["doc"], out)})


@srv.tool("video_project_save", "Write the project file (and its .ass subtitles) to its path or to a new path (save as).",
          obj({"doc": DOC, "path": {"type": "string"}}, ["doc"]))
def video_project_save(args, ctx):
    doc = args["doc"]
    refreshed = []
    if proj(doc).stale_media():
        r = edit("media_refresh", lambda p, a: {"refreshed": p.stale_media(refresh=True)},
                 lambda a, o: f"refreshed the records of {len(o['result']['refreshed'])} clip file(s) that changed on disk")({"doc": doc}, ctx)
        refreshed = [Path(x["file"]).name for x in r.structured["result"]["refreshed"]]
    p = proj(doc)
    if args.get("path"):
        newp = PATHS.writable(args["path"])
        p.save(newp)
        m = ENGINE.meta(doc)
        m["native"] = newp
        m["fingerprint"] = ADAPTER.fingerprint(doc)
        atomic_write_json(ENGINE.ddir(doc) / "doc.json", m)
    else:
        p.save()
    sha = sha256_file(p.path)
    ENGINE.ledger(doc).append(ENGINE._record(ctx, doc, "save", {"path": str(p.path)}, None, sha, ENGINE.meta(doc)["rev"], "COMMITTED", 0))
    return {"path": str(p.path), "sha256": sha, "subtitles": str(p.path) + ".ass" if p.ass_text else None, "media": p.media_paths(),
            **({"media_refreshed": refreshed} if refreshed else {})}


@srv.tool("video_render", "Final render in the background (H.264 + AAC MP4), resumable: op start (output path), status, cancel, resume. "
          "Runs on a frozen copy of the project in 10 s segments; each is checked; a crash keeps finished segments.",
          obj({"doc": DOC, "op": {"type": "string", "enum": ["start", "status", "cancel", "resume", "list"]}, "job": {"type": "string", "maxLength": 20},
               "output": {"type": "string"}, "overwrite": {"type": "boolean"}, "crf": {"type": "integer", "minimum": 10, "maximum": 35},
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
        renderable(p)
        out = PATHS.writable(args.get("output") or "")
        if not out.endswith(".mp4"):
            raise ToolError("EXT", "output must end in .mp4")
        rev = ENGINE.meta(doc)["rev"]

        def start():
            # an existing file is replaced only if an earlier render job of this capability wrote it, or overwrite=true;
            # it is kept in the state first (the render itself writes a part file and renames it, so a failed render
            # leaves the old file as it was)
            kept = {}
            if os.path.lexists(out):
                ours = any((read_json(jp) or {}).get("output") == out for jp in (STATE / "renders").glob("*/job.json"))
                if not ours and not args.get("overwrite"):
                    raise ToolError("OUTPUT_EXISTS", f"{out} already exists and was not rendered here; nothing was started.",
                                    fault="caller", next_action="Choose another output path, or pass overwrite=true to "
                                                                "replace it (the old file is kept in the capability's state).")
                kept = OUTPUTS.keep(out)
            p.save()
            try:
                job = R.create(STATE, p.path, p.ass_text, out, frames=p.end_frame(), fps=float(p.fps), crf=args.get("crf", 18),
                               preset=args.get("preset", "medium"), ctx_ids={"doc": doc, "session_id": ctx.session_id, **ctx.trace_ids(),
                                                                          "rev": rev, **(args.get("context") or {})})
            except RuntimeError as e:
                raise ToolError("RENDER_REFUSED", str(e))
            R.launch(STATE, job["id"])
            return {"job": job["id"], **kept}

        started = once(EFFECTS, ctx, "video_render.start", {k: v for k, v in args.items() if k != "wait"}, start,
                       what=f"render of {doc} to {out}", rev=rev)
        jid = started["job"]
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
    if op == "start":
        keep.update({k: v for k, v in started.items() if k in ("idempotent_replay", "replaced", "replaced_sha256", "kept_at")})
    text = f"render {jid}: {st['state']}" + (f" → {st['output']} sha256 {st['result']['sha256']}" if st.get("result") else "") + \
           (f" ({st['progress']['pct']}%)" if st.get("progress") and st["state"] != "DONE" else "") + (f" error: {st['error']}" if st.get("error") else "")
    done = in_the_panel(doc, st["output"]) if st["state"] == "DONE" and st.get("result") else {}
    return Result(text, keep, meta={"why": {"intent": f"render {doc}", "source": "kdenlive-capability"},
                                     "ai.opencode/did": f"{titled(doc)} → {st['output'] if done else 'render ' + st['state'].lower()}", **done})


DEFAULT_PROFILE = (1920, 1080, 30.0)  # what video_project_create writes when it is given no size or frame rate
EXPECT = {
    "width": {"type": "integer", "description": "pixels"}, "height": {"type": "integer", "description": "pixels"},
    "fps": {"type": "number"}, "min_duration": {"type": "number", "description": "seconds"},
    "max_duration": {"type": "number", "description": "seconds"},
    "vcodec": {"type": "string", "description": "ffprobe codec name, e.g. h264; not checked unless given"},
    "acodec": {"type": "string", "description": "ffprobe codec name, e.g. aac; not checked unless given"},
    "audio_required": {"type": "boolean"}, "min_lufs": {"type": "number", "description": "default -24"},
    "max_lufs": {"type": "number", "description": "default -10"}, "max_true_peak": {"type": "number", "description": "dBTP, default -1"},
    "max_freeze_s": {"type": "number", "description": "longest static picture before a warning, default 3"},
}


def media_format(files: list[str]) -> tuple | None:
    """(width, height, fps) that every readable video file shares, or None when they differ or none can be read."""
    seen = set()
    for f in files:
        if not os.path.isfile(f):
            continue
        r = subprocess.run([K.bin("ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height,avg_frame_rate,r_frame_rate", "-of", "json", f], capture_output=True, text=True, timeout=60)
        try:
            st = json.loads(r.stdout)["streams"][0]
            rates = [x.split("/") for x in (st.get("avg_frame_rate"), st.get("r_frame_rate")) if x and x != "0/0"]
            seen.add((int(st["width"]), int(st["height"]), round(int(rates[0][0]) / int(rates[0][1]), 4)))
        except (ValueError, KeyError, IndexError, ZeroDivisionError):
            continue
    return next(iter(seen)) if len(seen) == 1 else None


def validate_expectations(p: P.Project, tl: dict, given: dict, probe: dict) -> tuple[dict, dict, list]:
    """What the video should be, where each value came from, and notes. In order: what the caller passed; the project
    profile when someone chose it; when the profile is still the creation default, the video media the render shows
    (or, with an empty timeline, the media in the bin), and the default itself only as a warning (2026-11-11: 13 of 13
    verdicts were FAIL because every screen recording was held to 1920x1080 at 30 fps with h264/aac)."""
    given = dict(given or {})
    unknown = sorted(k for k in given if k not in EXPECT)
    for k in unknown:
        given.pop(k)
    profile = {"width": p.width, "height": p.height, "fps": round(float(p.fps), 4)}
    is_default = (p.width, p.height, float(p.fps)) == DEFAULT_PROFILE
    origin, files = p.picture_media()
    m = media_format(files) if is_default else None
    media = m and {"width": m[0], "height": m[1], "fps": m[2]}
    v = probe.get("video") or {}
    fits = lambda c: c["width"] == v.get("width") and c["height"] == v.get("height") and abs(c["fps"] - (v.get("fps") or 0)) <= 0.01
    if media and not (fits(profile) and not fits(media)):
        chosen, src = media, f"{origin}_media"
    else:
        chosen, src = profile, "project_profile"
    soft = is_default and src == "project_profile" and not (media and fits(profile))
    expect = {k: chosen[k] for k in ("width", "height", "fps")}
    sources = {k: {"from": "project_default" if soft else src, **({"default": True} if soft else {})} for k in expect}
    notes = []
    if tl["duration"] > 0:
        expect.update(min_duration=round(tl["duration"] - 0.1, 3), max_duration=round(tl["duration"] + 0.2, 3))
        sources.update(min_duration={"from": "timeline"}, max_duration={"from": "timeline"})
        expect["audio_required"], sources["audio_required"] = bool(tl["sound"]), {"from": "timeline"}
    else:
        expect["audio_required"], sources["audio_required"] = p.bin_has_sound(), {"from": "bin_media"}
        notes.append({"severity": "warning", "code": "TIMELINE_EMPTY", "message": "the project's timeline is empty, so this checked the video "
                      "on its own: duration, edit points, picture and sound spans were not compared", "time": None})
    for k, val in given.items():
        expect[k], sources[k] = val, {"from": "caller"}
    if unknown:
        notes.append({"severity": "warning", "code": "EXPECT_IGNORED", "message": f"expect has no key {listed(unknown)}; the keys are "
                      f"{listed(list(EXPECT), 20)}", "time": None})
    return expect, sources, notes


def expectation_line(expect: dict, sources: dict) -> str:
    said = lambda k: (sources.get(k) or {}).get("from", "").replace("_", " ")
    parts = [f"{expect['width']}x{expect['height']} at {expect['fps']:g} fps from {said('width')}"]
    if expect.get("min_duration") is not None:
        parts.append(f"duration {expect['min_duration']:g}-{expect.get('max_duration', 0):g}s from {said('min_duration')}")
    parts.append(f"audio {'required' if expect.get('audio_required') else 'not required'} ({said('audio_required')})")
    parts += [f"{k} {expect[k]} from {said(k)}" for k in ("vcodec", "acodec") if expect.get(k)]
    return "Expected: " + "; ".join(parts)


@srv.tool("video_validate", "Audit a rendered video against the project: specs (size, fps, duration; codecs when expect names them), every "
          "frame (black, frozen, cuts vs edit points, picture missing where the edit has picture), audio (EBU R128 loudness, true peak, "
          "clipping, silence where the edit has sound), media references and hashes, and optionally that Kdenlive itself loads the project. "
          "Expectations come from, in order: `expect`; the project profile when it was chosen; while the profile is still the default "
          "1920x1080 at 30 fps, the video media on the timeline (or in the bin when the timeline is empty). Duration comes from the "
          "timeline; audio is required only where the timeline (or, with an empty timeline, the bin) has sound. Each spec finding says "
          "where its expectation came from; one against the unchosen default is a warning with cause default_expectation. "
          "Returns the contact sheet.",
          obj({"doc": DOC, "video": {"type": "string"},
               "expect": {"type": "object", "properties": EXPECT,
                          "description": "override any expectation, e.g. {\"width\": 1600, \"height\": 1000, \"fps\": 12, \"audio_required\": false}"},
               "kdenlive_load_check": {"type": "boolean"}, "subtitle_check": {"type": "boolean", "description": "per-subtitle legibility (default true)"},
               "scenes": {"type": "array", "items": {"type": "object"}, "description": "[{start,end,label}] to sample the middle of each scene"}},
              ["doc", "video"]), read_only=True)
def video_validate(args, ctx):
    p = proj(args["doc"])
    video = PATHS.readable(args["video"])
    m = ENGINE.meta(args["doc"])
    out = ENGINE.ddir(args["doc"]) / "validate" / f"rev{m['rev']:06d}-{int(time.time())}"
    tl = p.qa_timeline()
    tl["scenes"] = args.get("scenes") or []
    pr = mediaqa.probe(video, K.bin("ffprobe"))
    if not pr["video"]:  # was an INTERNAL further down, where the summary line reads the video stream
        raise ToolError("NO_VIDEO", f"{short(video)} has no video stream: video_validate audits a rendered video", fault="caller")
    expect, sources, notes = validate_expectations(p, tl, args.get("expect") or {}, pr)
    ctx.progress(0, 3, "frame and audio audit")
    rep = mediaqa.audit(video, out, expect=expect, timeline=tl, ffmpeg=K.bin("ffmpeg"), ffprobe=K.bin("ffprobe"), sources=sources, pr=pr)
    rep["findings"] = notes + rep["findings"]
    rep["warnings"] = sum(1 for f in rep["findings"] if f["severity"] == "warning")
    rep["expectations"] = {k: {"value": expect[k], **sources.get(k, {})} for k in expect}
    if args.get("subtitle_check", True):
        ctx.progress(1, 3, "subtitle legibility")
        subs = subtitle_legibility(p, video, out / "subtitles", ctx)
        rep["findings"].extend(subs)
        rep["warnings"] = sum(1 for f in rep["findings"] if f["severity"] == "warning")
        rep["subtitle_check"] = {"checked": len(p.subtitle_events()), "problems": len(subs)}
    stale = p.stale_media()
    if stale:
        rep["findings"].append({"severity": "warning", "code": "MEDIA_CHANGED", "message": f"{len(stale)} clip file(s) changed on disk after they were "
                                f"added ({', '.join(Path(x['file']).name for x in stale[:6])}): Kdenlive will ask to reload them when the project opens; "
                                "video_project_save refreshes their records"})
        rep["warnings"] = sum(1 for f in rep["findings"] if f["severity"] == "warning")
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
    lines.append(expectation_line(expect, sources))
    for f in rep["findings"]:
        lines.append(f"- [{f['severity']}] {f['code']}: {f['message']}")
    lines.append(f"contact sheet {rep['contact_sheet']}\nreport {out / 'report.json'}")
    img = [("image/png", Path(rep["contact_sheet"]).read_bytes())] if rep.get("contact_sheet") else []
    return Result("\n".join(lines), {k: v for k, v in rep.items() if k not in ("evidence_frames",)} | {"report": str(out / "report.json")}, img)


def without_subtitles(p: P.Project, path: Path) -> Path:
    """A copy of the project without the subtitle filter (same media, same root)."""
    root = ET.fromstring(p.serialize())
    seq = next(t for t in root.findall("tractor") if P.prop(t, "kdenlive:uuid") == P.prop(next(e for e in root.findall("playlist") if e.get("id") == "main_bin"), "kdenlive:docproperties.activetimeline"))
    for f in [x for x in seq.findall("filter") if P.prop(x, "mlt_service") == "avfilter.subtitles"]:
        seq.remove(f)
    root.set("root", str(p.path.parent))
    path.write_bytes(b"<?xml version='1.0' encoding='utf-8'?>\n" + ET.tostring(root, encoding="utf-8"))
    return path


def _ass_rgb(v: str):
    h = v.strip()[2:].rjust(8, "0")
    return int(h[6:8], 16), int(h[4:6], 16), int(h[2:4], 16)  # &HAABBGGRR


def subtitle_legibility(p: P.Project, video: str, out: Path, ctx=None, limit: int = 40) -> list[dict]:
    """Can each subtitle be read where it appears? The frame from the rendered video and the same frame rendered without
    subtitles differ exactly where the subtitle is drawn; the text fill is compared with the picture behind it, and with
    the outline/box around it (2026-11-08: white text whose outline had been made transparent passed every check over a
    white diagram)."""
    import numpy as np
    from PIL import Image
    events = p.subtitle_events()
    if not events or not p.ass_text:
        return []
    style = next((l for l in p.ass_text.splitlines() if l.startswith("Style:")), "")
    f = style.split(",")
    fill_rgb = _ass_rgb(f[3]) if len(f) > 6 and f[3].upper().startswith("&H") else (255, 255, 255)
    out.mkdir(parents=True, exist_ok=True)
    nosub = without_subtitles(p, out / "nosub.kdenlive")
    found = []
    for k, e in enumerate(events[:limit]):
        t = (e["start"] + e["end"]) / 2
        fr = p.to_frames(t)
        # both comparison frames come from melt at the same frame index, with and without the subtitle filter, so they
        # differ only by the subtitle even in a moving shot (a decoded video frame and a melt frame "at the same time"
        # can be a fraction of a frame apart: during a pan every pixel differs, 2026-11-08)
        def melt_png(project, tag):
            mkv, png = out / f"sub{k:02d}-{tag}.mkv", out / f"sub{k:02d}-{tag}.png"
            run_child([K.bin("melt"), str(project), f"in={fr}", f"out={fr}", "-consumer", f"avformat:{mkv}", "vcodec=ffv1", "an=1", "real_time=-1"],
                      ctx, timeout=120, env=melt_env(), cwd=str(p.path.parent))
            if mkv.exists():
                run_child([K.bin("ffmpeg"), "-nostdin", "-v", "error", "-y", "-i", str(mkv), "-frames:v", "1", str(png)], ctx, timeout=60, env=K.env())
                mkv.unlink()
            return png
        a_png, b_png = melt_png(p.path, "subs"), melt_png(nosub, "nosub")
        v_png = out / f"sub{k:02d}-video.png"
        run_child([K.bin("ffmpeg"), "-nostdin", "-v", "error", "-y", "-ss", f"{fr / float(p.fps):.4f}", "-i", video, "-frames:v", "1", str(v_png)],
                  ctx, timeout=60, env=K.env())
        if not (a_png.exists() and b_png.exists()):
            continue
        A = np.asarray(Image.open(a_png).convert("RGB"), dtype=np.int16)
        B = np.asarray(Image.open(b_png).convert("RGB").resize((A.shape[1], A.shape[0])), dtype=np.int16)
        diff = np.abs(A - B).max(axis=2)
        mask = diff > 20  # above H.264 noise: every pixel the subtitle changed, however faintly
        text = e["text"][:40]
        if mask.mean() < 0.0003:
            found.append({"severity": "error", "code": "SUBTITLE_INVISIBLE", "time": round(t, 2),
                          "message": f"subtitle at {t:.1f}s ({text!r}) changes almost no pixels: it is not visible", "evidence": str(a_png)})
            continue
        px, bg = A[mask], B[mask]
        dist = np.abs(px - np.array(fill_rgb)).sum(axis=1)
        is_fill = dist < 90

        def lum(c):
            c = c.astype(np.float64) / 255.0
            c = np.where(c <= 0.03928, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
            return 0.2126 * c[..., 0] + 0.7152 * c[..., 1] + 0.0722 * c[..., 2]
        # per letter pixel: contrast with the picture right behind it (medians hide a white background crossed by lines)
        lf, lb = lum(px[is_fill]), lum(bg[is_fill])
        ratio = (np.maximum(lf, lb) + 0.05) / (np.minimum(lf, lb) + 0.05)
        share = float((ratio >= 3.0).mean()) if ratio.size else 0.0
        halo = px[~is_fill]
        outlined = 0.0
        if len(halo) >= 0.3 * len(px) and is_fill.any():  # a real outline/box: as much paint around the letters as in them
            outlined = imageqa.contrast(tuple(np.median(px[is_fill], axis=0)), tuple(np.median(halo, axis=0)))
        sep_ok = share >= 0.6 or outlined >= 4.5
        ys, xs = np.where(mask)
        y0, y1, x0, x1 = ys.min(), ys.max(), xs.min(), xs.max()
        crop = Image.open(a_png).crop((max(0, x0 - 20), max(0, y0 - 20), min(A.shape[1], x1 + 20), min(A.shape[0], y1 + 20)))
        ev = out / f"sub{k:02d}-crop.png"
        crop.save(ev)
        if not sep_ok:
            found.append({"severity": "error", "code": "SUBTITLE_ILLEGIBLE", "time": round(t, 2), "readable_share": round(share, 2),
                          "message": f"subtitle at {t:.1f}s ({text!r}): only {share:.0%} of the letter pixels reach 3:1 against the picture behind them"
                                     f"{' and the outline/box gives ' + format(outlined, '.1f') + ':1' if outlined else ' and there is no opaque outline or box'}"
                                     " — use an opaque outline (outline_color) or a box", "evidence": str(ev)})
        if v_png.exists():
            V = np.asarray(Image.open(v_png).convert("RGB").resize((A.shape[1], A.shape[0])), dtype=np.int16)
            band = np.abs(V[y0:y1 + 1, x0:x1 + 1] - A[y0:y1 + 1, x0:x1 + 1]).max(axis=2)
            if float((band > 60).mean()) > 0.25:
                found.append({"severity": "warning", "code": "SUBTITLE_VIDEO_DIFFERS", "time": round(t, 2),
                              "message": f"at {t:.1f}s the video's subtitle area differs from the project render ({float((band > 60).mean()):.0%} of it): "
                                         "the video may not be rendered from this project state", "evidence": str(v_png)})
        g = np.abs(np.diff(B[y0:y1 + 1, x0:x1 + 1].mean(axis=2), axis=1))
        busy = float((g > 40).mean()) if g.size else 0.0
        if busy > 0.04 and outlined < 4.5:  # an opaque box/outline already separates the text from busy ground
            found.append({"severity": "warning", "code": "SUBTITLE_OVER_DETAIL", "time": round(t, 2),
                          "message": f"subtitle at {t:.1f}s ({text!r}) sits on lines or text of the picture ({busy:.0%} edge pixels); move it (margin_v) or add a box",
                          "evidence": str(ev)})
    return found


def kdenlive_load_check(p: P.Project, out: Path, ctx=None) -> dict:
    """Prove Kdenlive's own loader accepts the project: `kdenlive --render` of a 1-second zone. Kdenlive 26.08.3's CLI
    crashes on any project with subtitles (also on its own files), so that check runs on a copy without the subtitle
    filter; the GUI round trip covers subtitles."""
    out.mkdir(parents=True, exist_ok=True)
    tmp = without_subtitles(p, out / "loadcheck.kdenlive")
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
               "control_mode": {"type": "string", "enum": ["agent", "human", "paused"]}, "max_side": {"type": "integer", "minimum": 320, "maximum": 3840},
               "discard_unsaved": {"type": "boolean", "description": "gui_close only, while the agent holds control: close without saving the "
                                   "window's unsaved state (the project stays at its committed revision; a screenshot and a ledger record keep what was dropped)"}},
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
                       env={"XDG_CONFIG_HOME": str(cfg), "XDG_DATA_HOME": str(cfg / "data"), "XDG_CACHE_HOME": str(cfg / "cache"),
                            **({"OPENCODE_SESSION_ID": ctx.session_id} if ctx.session_id else {})})      # whose side panel shows it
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
        dropped = None
        if g.alive() and unsaved(g):
            # 2026-11-08: Kdenlive's own "reload changed clips" state left the window unsaved; with no way to drop it the
            # agent could neither close the window nor save the project (HUMAN_IN_CONTROL) without a person
            if not args.get("discard_unsaved"):
                raise ToolError("GUI_UNSAVED", "the Kdenlive window has unsaved changes; ask the person to save or discard them, or, "
                                "while the agent holds control, gui_close with discard_unsaved=true")
            if (g.control() or {}).get("mode") != "agent":
                raise ToolError("HUMAN_IN_CONTROL", "a person holds the window: only they can decide to drop its unsaved changes")
            png, _ = g.screenshot(max_side=1600)
            ev = ENGINE.ddir(doc) / "gui-discarded" / f"{int(time.time())}.png"
            ev.parent.mkdir(parents=True, exist_ok=True)
            ev.write_bytes(png)
            dropped = {"titles": [w["title"] for w in g.windows()], "screenshot": str(ev)}
            ENGINE.ledger(doc).append(ENGINE._record(ctx, doc, "gui_discard_unsaved", dropped, None, None, ENGINE.meta(doc)["rev"], "COMMITTED", 0))
        st = g.stop()
        reload_from_disk(doc)
        note = ENGINE._absorb_human_edits(doc, ENGINE.meta(doc), ctx)
        return {"closed": st["active"], "human_edits": note, **({"discarded_unsaved": dropped} if dropped else {})}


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
