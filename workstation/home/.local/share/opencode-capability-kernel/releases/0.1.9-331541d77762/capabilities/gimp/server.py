#!/usr/bin/env python3
"""GIMP capability: typed image editing in GIMP 3.2 for OpenCode, always in a GUI session on the agent screen that the
person sees in OpenCode's side panel and can take over (2026-11-30, the user: no agent work out of sight; headless GIMP is
no longer offered, and while the agent screen is down GIMP does not start). No code execution; it writes only inside its roots and reads inputs from there or from
the folders other tools leave their output in.

env: OPENCODE_CAP_STATE (state dir), OPENCODE_CAP_ROOTS (JSON list of writable roots), OPENCODE_CAP_READ_ROOTS (JSON list of
folders inputs may also be read from), OPENCODE_CAP_VERSION
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent))
from capkit import imageqa  # noqa: E402
from capkit.docengine import Adapter, AppDied, DocEngine  # noqa: E402
from capkit.effects import Outputs, guarded_output, once  # noqa: E402
from capkit.gui import HOST_DISPLAY, HOST_XAUTH, ControlRefused, resolve_geometry  # noqa: E402
from capkit.mcp_stdio import Result, Server, ToolError  # noqa: E402
from capkit.paths import Roots  # noqa: E402
from capkit.say import listed  # noqa: E402
from capkit.store import Idempotency, atomic_write_json, read_json, sha256_file  # noqa: E402
import gimp_host  # noqa: E402
from gimp_host import GimpWorker, WorkerDown, WorkerError  # noqa: E402

VERSION = os.environ.get("OPENCODE_CAP_VERSION", "dev")
STATE = Path(os.environ.get("OPENCODE_CAP_STATE", os.path.expanduser("~/.local/state/opencode-capabilities/gimp")))
PATHS = Roots.from_env()  # writes stay in the work folders; inputs may also come from the other tools' output folders
STATE.mkdir(parents=True, exist_ok=True)
WORKER_ROOTS = PATHS.write + [str(STATE.resolve())]


ROLLOVER_NOTES: dict[str, str] = {}
CALLER = threading.local()      # the OpenCode session of the tool call this thread serves (its GIMP window is that session's card)
SESSION_ID = re.compile(r"ses_[0-9A-Za-z]{8,64}")
AGENT_SCREEN_WAIT = float(os.environ.get("OPENCODE_GIMP_AGENT_SCREEN_WAIT", "20"))
# Only the kernel's own tests set this (in the server's environment, which no agent writes): GIMP headless as before 0.1.18,
# so that they run real GIMP without a screen.
TEST_HEADLESS = os.environ.get("OPENCODE_GIMP_TEST_HEADLESS") == "1"
GUI_DEFAULT = resolve_geometry("1080p", None, None, 2.0)    # what image_session gives a GUI session by default


def agent_screen_up() -> bool:
    return os.path.exists(f"/tmp/.X11-unix/X{HOST_DISPLAY.lstrip(':')}") and os.path.exists(HOST_XAUTH)


def require_agent_screen() -> None:
    """GIMP starts only where the person sees it: the agent screen, waited for a little (its service restarts in seconds)."""
    deadline = time.monotonic() + max(0.0, AGENT_SCREEN_WAIT)
    while not agent_screen_up():
        if time.monotonic() >= deadline:
            raise ToolError("AGENT_SCREEN_DOWN", f"The agent screen ({HOST_DISPLAY}) is not running, so GIMP would work where the user "
                            "cannot see it; nothing was started. It comes back with the agent-screens service (systemctl --user restart "
                            "opencode-agent-screens): tell the user, or try again in a minute.")
        time.sleep(1)


def gui_mode(mode: str | None) -> str:
    """Every session is a GUI session: 'headless' is refused when asked for, and one remembered from before is shown now."""
    if TEST_HEADLESS:
        return mode or "headless"
    if mode == "headless":
        raise ToolError("IN_SIGHT", "GIMP works in its window on the agent screen, in the user's side panel, where they see each edit and "
                        "can take over; headless GIMP is not offered. Use mode 'gui' (the default) or leave mode out.")
    return "gui"


class Sessions:
    def __init__(self):
        self.workers: dict[str, GimpWorker] = {}

    def spec(self, name: str) -> dict:
        return read_json(STATE / "sessions" / f"{name}.json", {}) or {}

    def get(self, name: str, *, mode: str | None = None, geometry=None, start=True) -> GimpWorker:
        if not name or not all(c.isalnum() or c in "-_" for c in name):
            raise ToolError("SESSION_INVALID", "session names are letters, digits, - or _")
        spec = self.spec(name)
        mode = gui_mode(mode or (spec.get("mode") if TEST_HEADLESS else None))
        geometry = geometry or (tuple(spec["geometry"]) if spec.get("mode") == mode and spec.get("geometry") else
                                GUI_DEFAULT if mode == "gui" else (1920, 1080, 1.0))
        w = self.workers.get(name)
        if w is None or w.gui != (mode == "gui") or (w.gui and tuple(w.geometry) != tuple(geometry)):
            w = GimpWorker(STATE / "sessions" / name, name, WORKER_ROOTS, read_roots=PATHS.read, gui=(mode == "gui"), geometry=geometry)
            self.workers[name] = w
        atomic_write_json(STATE / "sessions" / f"{name}.json", {"mode": mode, "geometry": list(geometry), "ts": time.time()})
        if start and not w.alive():
            self.launch(w)
        elif start and not getattr(w, "code_checked", False):
            self._roll_over(name, w)
        w.code_checked = True
        return w

    def launch(self, w: GimpWorker) -> None:
        """Every start of a GIMP (a session's first, a version roll-over, a recovery after a crash or a server restart): on the
        agent screen only, and carrying the calling session, so that its window is a card of that session's panel."""
        if w.gui:
            require_agent_screen()
        session = getattr(CALLER, "session", None)
        w.caller_session = session if isinstance(session, str) and SESSION_ID.fullmatch(session) else None
        w.start()

    def _roll_over(self, name: str, w: GimpWorker) -> None:
        """A running GIMP started by another capability version runs that version's worker code: restart it so the
        fixes of this version apply. Documents reopen at their committed revisions (every edit is a revision). A GUI
        session a person controls is left alone."""
        try:
            ping = w.call("ping", {}, timeout=15)
        except WorkerDown:
            return
        if ping.get("worker_sha256") == gimp_host.WORKER_SHA256:
            return
        if w.gui and (w.session.control() or {}).get("mode") != "agent":
            ROLLOVER_NOTES[name] = "the GIMP window runs an older worker; it restarts when the person hands control back"
            return
        w.stop()
        self.launch(w)
        ROLLOVER_NOTES[name] = f"GIMP session {name!r} restarted to run this capability version's code; documents reopen at their committed revisions"

    def close_all(self):
        # Headless workers belong to this server; GUI sessions belong to the person watching and stay (12 h limit).
        for w in self.workers.values():
            if not w.gui:
                try:
                    w.stop()
                except Exception:  # noqa: BLE001
                    pass


SESS = Sessions()


class GimpAdapter(Adapter):
    ext = "xcf"
    app = "GIMP"

    def worker(self, doc):
        return SESS.get(ENGINE.meta(doc)["session"])

    def _call(self, doc, op, args):
        w = SESS.get(ENGINE.meta(doc)["session"], start=False)
        try:
            return w.call(op, args)
        except WorkerDown as e:
            raise AppDied(str(e)) from e

    def save_revision(self, doc, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        w = SESS.workers.get((read_json(ENGINE.ddir(doc) / "doc.json") or {}).get("session") or PENDING.get(doc))
        try:
            w.call("save_xcf", {"doc": doc, "path": str(path)})
        except WorkerDown as e:
            raise AppDied(str(e)) from e

    def load_revision(self, doc, path):
        w = SESS.get(ENGINE.meta(doc)["session"])
        w.call("doc_close", {"doc": doc})
        w.call("doc_open", {"doc": doc, "path": str(path)})

    def fingerprint(self, doc):
        sess = (read_json(ENGINE.ddir(doc) / "doc.json") or {}).get("session") or PENDING.get(doc)
        w = SESS.workers.get(sess)
        if not w or not w.alive():
            return None
        try:
            return w.call("fingerprint", {"doc": doc}, timeout=60)["fingerprint"]
        except (WorkerDown, WorkerError):
            return None

    def is_open(self, doc):
        sess = ENGINE.meta(doc)["session"]
        w = SESS.workers.get(sess) or SESS.get(sess, start=False)  # re-attaches to a GIMP that outlived a server swap
        if not w.alive():
            return False
        try:
            return doc in w.call("ping", {}, timeout=15)["docs"]
        except WorkerDown:
            return False

    def recover(self, doc):
        w = SESS.get(ENGINE.meta(doc)["session"], start=False)
        try:
            w.stop()
        except Exception:  # noqa: BLE001
            pass
        SESS.launch(w)

    def control_mode(self, doc):
        w = SESS.workers.get(ENGINE.meta(doc)["session"])
        if w and w.gui:
            return w.session.control()
        return {"mode": "agent"}


PENDING: dict[str, str] = {}  # doc -> session while a document is being registered
ADAPTER = GimpAdapter()
ENGINE = DocEngine(STATE, ADAPTER, version=VERSION, capability="gimp")
EFFECTS = Idempotency(STATE / "effects")
OUTPUTS = Outputs(STATE)
srv = Server("gimp", VERSION, instructions=(
    "GIMP 3.2 image editing. GIMP works in its window on the agent screen, which the user sees in OpenCode's side panel "
    "and can take over (image_session starts it; any document tool starts it too). Edit with typed tools, look at the preview each write returns, fix what "
    "is wrong, checkpoint good states, and finish with image_validate before claiming the image is done."))
_register = srv.tool


def _tool(name, description, schema, **kw):
    """srv.tool, and each call records its OpenCode session for the thread that serves it (CALLER): a GIMP window it
    starts belongs to that session's side panel."""
    register = _register(name, description, schema, **kw)

    def wrap(fn):
        def called(args, ctx):
            CALLER.session = getattr(ctx, "session_id", None)        # a property of capkit's CallContext
            try:
                return fn(args, ctx)
            finally:
                CALLER.session = None
        called.__name__, called.__doc__ = fn.__name__, fn.__doc__
        register(called)
        return fn
    return wrap


srv.tool = _tool

CTX = {"type": "object", "additionalProperties": False, "description": "Why/where this step belongs (goal, task, step ids).",
       "properties": {"goal_id": {"type": "string", "maxLength": 120}, "task_id": {"type": "string", "maxLength": 120},
                      "step_id": {"type": "string", "maxLength": 120}, "why": {"type": "string", "maxLength": 400}}}
DOC = {"type": "string", "minLength": 1, "maxLength": 64, "description": "document id you chose at create/open"}
LAYER = {"type": ["string", "integer"], "description": "layer name (unique) or id"}
COLOR = {"type": "string", "maxLength": 40, "description": "#rrggbb, #rrggbbaa or CSS colour name"}
PREVIEW = {"type": "integer", "minimum": 0, "maximum": 2048, "description": "long side of the returned preview, 0 = none (default 1024)"}


def obj(props, required=()):
    return {"type": "object", "additionalProperties": False, "properties": {**props, "context": CTX}, "required": list(required)}


def preview(doc, args, rev):
    side = args.get("preview", 1024)
    if not side:
        return []
    out = ENGINE.ddir(doc) / "previews" / f"rev{rev:06d}-{side}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    w = SESS.workers[ENGINE.meta(doc)["session"]]
    r = w.call("snapshot", {"doc": doc, "path": str(out), "max_side": int(side)})
    return [("image/png", out.read_bytes())], str(out), r


def write_result(doc, args, out, summary):
    imgs, ppath = [], None
    try:
        p = preview(doc, args, out["rev"])
        if p:
            imgs, ppath, _ = p
    except (WorkerDown, WorkerError) as e:
        out.setdefault("notes", []).append(f"preview failed: {e}")
    text = f"{summary}\nrev {out['rev']} committed (op {out['op_id']}); revision file {out['revision_file']}"
    if ppath:
        text += f"\npreview {ppath}"
    sess = (ENGINE.meta(doc) or {}).get("session")
    if sess in ROLLOVER_NOTES:
        out.setdefault("notes", []).append(ROLLOVER_NOTES.pop(sess))
    for n in out.get("notes") or []:
        text += f"\nNOTE: {n}"
    if out.get("idempotent_replay"):
        text += "\n(retry of a call that already completed: recorded result returned, nothing applied twice)"
    return Result(text, {**out, "preview": ppath}, imgs, meta={"why": {"intent": summary[:200], "source": "gimp-capability"}})


def ensure_open(doc) -> GimpWorker:
    """The worker for this document's session, re-attached after a server restart or a capability version swap (the
    GIMP process outlives this server), and the document reopened at its committed revision if the worker does not
    hold it (a crashed GIMP was restarted). Reads and writes never depend on the agent noticing (2026-11-08)."""
    m = ENGINE.meta(doc)
    w = SESS.get(m["session"])
    try:
        held = w.call("ping", {}, timeout=15)["docs"]
    except WorkerDown as e:
        raise AppDied(str(e)) from e
    if doc not in held:
        with ENGINE.lock(doc):
            m = ENGINE.meta(doc)
            rev = ENGINE.rev_path(doc, m["rev"])
            if rev.exists() and sha256_file(rev) == m["rev_sha256"].get(str(m["rev"])):
                w.call("doc_open", {"doc": doc, "path": str(rev)})
                m["fingerprint"] = ADAPTER.fingerprint(doc)
                atomic_write_json(ENGINE.ddir(doc) / "doc.json", m)
    return w


def wcall(doc, op, args):
    a = {k: v for k, v in args.items() if k not in ("context", "preview")}
    a["doc"] = doc
    w = SESS.workers.get(ENGINE.meta(doc)["session"])
    if w is None or not w.alive():
        w = ensure_open(doc)
    try:
        return w.call(op, a)
    except WorkerDown as e:
        raise AppDied(str(e)) from e
    except WorkerError as e:
        raise ToolError(e.code, e.message)


def mutating(op_name, worker_op, summary):
    def handler(args, ctx):
        doc = args["doc"]

        def apply():
            return wcall(doc, worker_op, args)
        out = ENGINE.mutate(doc, op_name, dict(args), ctx, apply)
        return write_result(doc, args, out, summary(args, out))
    return handler


# --- session ---------------------------------------------------------------------------------------------------------
@srv.tool("image_session", "Start, inspect, switch or stop a GIMP session. GIMP always shows on the agent screen (the user's "
          "side panel; mode 'headless' is refused) at the size/scale you choose (size 720p/1080p/1440p, scale "
          "1-2; 1080p@2 is crisp on the 4K agent screen) and a person can take over with the bar's '我来操作' and hand "
          "back with '交还 Agent'. op 'switch' moves open documents to a new size/scale at their current revision. "
          "op 'control' with control_mode agent|human|paused sets who holds the GUI (normally the person uses the bar).",
          obj({"op": {"type": "string", "enum": ["start", "status", "switch", "stop", "control", "screenshot"]},
               "session": {"type": "string", "maxLength": 40, "default": "default"},
               "mode": {"type": "string", "enum": ["headless", "gui"]},
               "size": {"type": "string", "enum": ["720p", "1080p", "1440p", "2160p"]},
               "scale": {"type": "number", "minimum": 1, "maximum": 2},
               "control_mode": {"type": "string", "enum": ["agent", "human", "paused"]},
               "max_side": {"type": "integer", "minimum": 320, "maximum": 3840}}, ["op"]))
def image_session(args, ctx):
    name = args.get("session", "default")
    op = args["op"]
    if op == "status":
        spec = SESS.spec(name)
        w = SESS.workers.get(name)
        alive = bool(w and w.alive())
        st = {"session": name, "spec": spec, "alive": alive, "docs": [d for d in ENGINE.list_docs() if d["session"] == name]}
        if w and w.gui:
            st.update({"control": w.session.control(), "gui": w.session.info})
        st["breaker"] = ENGINE.breaker.state()
        return st
    if op == "stop":
        w = SESS.workers.pop(name, None) or SESS.get(name, start=False)
        w.stop()
        return {"session": name, "stopped": True, "note": "documents keep their committed revisions; reopen with image_open."}
    if op == "control":
        w = SESS.workers.get(name)
        if not (w and w.gui):
            raise ToolError("NOT_GUI", "control applies to a GUI session")
        return {"session": name, "control": w.session.set_control(args.get("control_mode", "agent"), "agent-tool")}
    if op == "screenshot":
        w = SESS.workers.get(name)
        if not (w and w.gui and w.alive()):
            raise ToolError("NOT_GUI", "screenshot applies to a running GUI session")
        png, meta = w.session.screenshot(int(args.get("max_side", 1600)))
        p = STATE / "sessions" / name / "screens" / f"{int(time.time() * 1000)}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(png)
        return Result(f"GUI screenshot {p} {meta['view']['width']}x{meta['view']['height']} of {meta['source']}",
                      {"path": str(p), **meta, "control": w.session.control()}, [("image/png", png)])
    mode = gui_mode(args.get("mode") or (SESS.spec(name).get("mode") if TEST_HEADLESS else None))
    geometry = resolve_geometry(args.get("size") or "1080p", None, None, args.get("scale", 2.0 if mode == "gui" else 1.0))
    if op == "switch":
        docs = [d for d in ENGINE.list_docs() if d["session"] == name]
        old = SESS.workers.get(name)
        if old and old.gui and old.session.control().get("mode") != "agent":
            raise ToolError("HUMAN_IN_CONTROL", "a person holds the GUI; switching would close their window")
        for d in docs:  # keep anything a person changed before the window goes away
            ENGINE._absorb_human_edits(d["doc"], ENGINE.meta(d["doc"]), ctx)
        if old:
            old.stop()
        w = SESS.get(name, mode=mode, geometry=geometry)
        for d in docs:
            m = ENGINE.meta(d["doc"])
            w.call("doc_open", {"doc": d["doc"], "path": str(ENGINE.rev_path(d["doc"], m["rev"]))})
            m["fingerprint"] = ADAPTER.fingerprint(d["doc"])
            atomic_write_json(ENGINE.ddir(d["doc"]) / "doc.json", m)
        return {"session": name, "mode": mode, "geometry": list(geometry), "reopened": [d["doc"] for d in docs]}
    w = SESS.get(name, mode=mode, geometry=geometry)
    return {"session": name, "mode": mode, "geometry": list(geometry), "ping": w.call("ping", {})}


# --- documents -------------------------------------------------------------------------------------------------------
@srv.tool("image_create", "Create a new image document (canvas) in a session.",
          obj({"doc": DOC, "session": {"type": "string", "default": "default"}, "width": {"type": "integer", "minimum": 16, "maximum": 16384},
               "height": {"type": "integer", "minimum": 16, "maximum": 16384}, "background": COLOR, "preview": PREVIEW},
              ["doc", "width", "height"]))
def image_create(args, ctx):
    sess = args.get("session", "default")
    w = SESS.get(sess)
    doc = args["doc"]
    ENGINE.ddir(doc)
    if (ENGINE.ddir(doc) / "doc.json").exists():
        raise ToolError("DOC_EXISTS", f"{doc} exists")
    try:
        r = w.call("doc_create", {"doc": doc, "width": args["width"], "height": args["height"], "background": args.get("background")})
    except WorkerError as e:
        raise ToolError(e.code, e.message)
    PENDING[doc] = sess
    try:
        m = ENGINE.register(doc, native=None, mode=SESS.spec(sess).get("mode"), session=sess, ctx=ctx, origin="create")
    finally:
        PENDING.pop(doc, None)
    return write_result(doc, args, {"ok": True, "doc": doc, "rev": 0, "op_id": "create", "revision_file": str(ENGINE.rev_path(doc, 0)),
                                    "result": r}, f"created {doc} {args['width']}x{args['height']}")


@srv.tool("image_open", "Open an existing image (XCF, PNG, JPEG, …) as a document: a file in the work folder, or one another tool "
          "produced (a screenshot, a generated image, a render), opened where it is.",
          obj({"doc": DOC, "path": {"type": "string"}, "session": {"type": "string", "default": "default"}, "preview": PREVIEW},
              ["doc", "path"]))
def image_open(args, ctx):
    path = PATHS.readable(args["path"])
    sess = args.get("session", "default")
    w = SESS.get(sess)
    doc = args["doc"]
    if (ENGINE.ddir(doc) / "doc.json").exists():
        m = ENGINE.meta(doc)
        if ADAPTER.is_open(doc):
            return {"doc": doc, "already_open": True, "rev": m["rev"]}
        w.call("doc_open", {"doc": doc, "path": str(ENGINE.rev_path(doc, m["rev"]))})
        m["fingerprint"] = ADAPTER.fingerprint(doc)
        atomic_write_json(ENGINE.ddir(doc) / "doc.json", m)
        return {"doc": doc, "reopened_at_rev": m["rev"], "note": "known document: reopened at its last committed revision"}
    try:
        r = w.call("doc_open", {"doc": doc, "path": path})
    except WorkerError as e:
        raise ToolError(e.code, e.message)
    PENDING[doc] = sess
    try:
        ENGINE.register(doc, native=path, mode=SESS.spec(sess).get("mode"), session=sess, ctx=ctx, origin="open",
                        extra={"source_sha256": sha256_file(path)})
    except ToolError:
        try:  # refused (e.g. the file is already another document): do not leave the image open in GIMP
            w.call("doc_close", {"doc": doc})
        except WorkerError:
            pass
        raise
    finally:
        PENDING.pop(doc, None)
    return write_result(doc, args, {"ok": True, "doc": doc, "rev": 0, "op_id": "open", "revision_file": str(ENGINE.rev_path(doc, 0)),
                                    "result": r}, f"opened {path} as {doc}")


@srv.tool("image_inspect", "Read the document: size, every layer (kind, position, size, opacity, mode, mask, filters, "
          "text content/font/size/colour, stored meta such as node boxes and arrow endpoints), selection and revision. "
          "ink=true adds each text layer's real glyph box [x,y,w,h] (its layer box can be larger) for exact centring.",
          obj({"doc": DOC, "ink": {"type": "boolean"}}, ["doc"]), read_only=True)
def image_inspect(args, ctx):
    m = ENGINE.meta(args["doc"])
    ensure_open(args["doc"])
    r = wcall(args["doc"], "inspect", args)
    r.update({"rev": m["rev"], "head": m["head"], "session": m["session"], "native": m.get("native")})
    return r


@srv.tool("image_layers_list", "List layers compactly: name, kind, layer box, visible, opacity, and for shapes the drawn shape's box "
          "(meta_box [x, y, w, h], what a highlight should surround) and for text layers the text. match filters by name or text "
          "(case-insensitive substring); kinds by meta kind (rect, diamond, arrow, text, ...).",
          obj({"doc": DOC, "match": {"type": "string", "maxLength": 200}, "kinds": {"type": "array", "items": {"type": "string"}}}, ["doc"]), read_only=True)
def image_layers_list(args, ctx):
    r = wcall(args["doc"], "inspect", {k: v for k, v in args.items() if k not in ("match", "kinds")})
    q = (args.get("match") or "").lower()
    kinds = set(args.get("kinds") or [])
    rows = []
    for l in r["layers"]:
        meta = l.get("meta") or {}
        text = (l.get("text") or {}).get("text") if isinstance(l.get("text"), dict) else None
        if q and q not in l["name"].lower() and q not in (text or "").lower():
            continue
        if kinds and meta.get("kind", l["kind"]) not in kinds:
            continue
        row = {k: l.get(k) for k in ("name", "kind", "parent", "x", "y", "width", "height", "visible", "opacity")}
        if meta:
            row["meta_kind"] = meta.get("kind")
            if meta.get("box"):
                row["meta_box"] = meta["box"]
        if text:
            row["text"] = text[:120]
            # the shape this text labels: the smallest drawn shape whose box contains the text's centre (geometry, not
            # naming: what a highlight or an arrow should target)
            cx, cy = l["x"] + l["width"] / 2, l["y"] + l["height"] / 2
            shapes = [(s_["meta"]["box"][2] * s_["meta"]["box"][3], s_) for s_ in r["layers"]
                      if (s_.get("meta") or {}).get("box") and (s_.get("meta") or {}).get("kind") not in ("text", "line", "arrow", None)
                      and s_["name"] != l["name"] and s_["meta"]["box"][0] <= cx <= s_["meta"]["box"][0] + s_["meta"]["box"][2]
                      and s_["meta"]["box"][1] <= cy <= s_["meta"]["box"][1] + s_["meta"]["box"][3]]
            if shapes:
                sh = min(shapes, key=lambda x: x[0])[1]
                row["label_of"] = {"name": sh["name"], "kind": sh["meta"]["kind"], "meta_box": sh["meta"]["box"]}
        rows.append(row)
    return {"count": len(rows), "of": len(r["layers"]), "layers": rows}


LAYER_ADD = obj({
    "doc": DOC, "kind": {"type": "string", "enum": ["rect", "ellipse", "diamond", "hexagon", "parallelogram", "line", "arrow",
                                                    "text", "image", "fill", "group"]},
    "name": {"type": "string", "maxLength": 80}, "parent": LAYER, "position": {"type": "integer", "minimum": 0},
    "x": {"type": "number"}, "y": {"type": "number"}, "w": {"type": "number", "minimum": 1}, "h": {"type": "number", "minimum": 1},
    "fill": COLOR, "stroke": COLOR, "stroke_width": {"type": "number", "minimum": 0, "maximum": 100},
    "radius": {"type": "number", "minimum": 0, "maximum": 1000},
    "points": {"type": "array", "minItems": 2, "maxItems": 64, "items": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "number"}}},
    "color": COLOR, "width": {"type": "number", "minimum": 0.5, "maximum": 100}, "head": {"type": "string", "enum": ["none", "end", "start", "both"]},
    "head_size": {"type": "number", "minimum": 4, "maximum": 200}, "dash": {"type": "array", "maxItems": 8, "items": {"type": "number", "minimum": 0}},
    "from": {"type": "string", "maxLength": 80, "description": "node layer the arrow starts at (checked by image_validate)"},
    "to": {"type": "string", "maxLength": 80, "description": "node layer the arrow ends at"},
    "text": {"type": "string", "maxLength": 4000}, "font": {"type": "string", "maxLength": 120},
    "size": {"type": "number", "minimum": 4, "maximum": 1000}, "box_w": {"type": "integer", "minimum": 4},
    "box_h": {"type": "integer", "minimum": 4}, "justify": {"type": "string", "enum": ["left", "right", "center", "fill"]},
    "line_spacing": {"type": "number", "minimum": -100, "maximum": 200}, "path": {"type": "string"},
    "opacity": {"type": "number", "minimum": 0, "maximum": 100},
    "meta": {"type": "object", "description": "your labels kept in the XCF, e.g. {role:'node'|'zone'|'legend', zone:'…'}"},
    "preview": PREVIEW}, ["doc", "kind"])


@srv.tool("image_layer_add", "Add a layer: shapes (rect with radius, ellipse, diamond for decisions, hexagon, "
          "parallelogram) with fill/stroke; line/arrow through points (give from/to node names so connections are "
          "checked); text (font e.g. 'Noto Sans CJK SC Bold', size px, colour, optional fixed box box_w/box_h and "
          "justify); image from a file; fill; group. Returns the new layer and a preview.", LAYER_ADD)
def image_layer_add(args, ctx):
    if args.get("path"):
        args["path"] = PATHS.readable(args["path"])
    return mutating("layer_add", "layer_add", lambda a, o: f"added {a['kind']} layer {o['result']['layer']['name']}")(args, ctx)


@srv.tool("image_layer_transform", "Change a layer: move (x,y absolute or dx,dy), opacity, visible, blend mode, "
          "rename, reorder (position: 0 = top of the stack, larger = further down; new layers are added on top) / "
          "raise_to_top, scale {w,h}, rotate degrees, recolor (keep shape, new colour), meta. Keep backgrounds and zone "
          "underlays above the full-canvas background layer but below nodes, or they disappear.",
          obj({"doc": DOC, "layer": LAYER, "name": {"type": "string", "maxLength": 80}, "x": {"type": "number"}, "y": {"type": "number"},
               "dx": {"type": "number"}, "dy": {"type": "number"}, "opacity": {"type": "number", "minimum": 0, "maximum": 100},
               "visible": {"type": "boolean"}, "mode": {"type": "string", "maxLength": 40}, "position": {"type": "integer", "minimum": 0},
               "raise_to_top": {"type": "boolean"},
               "scale": {"type": "object", "properties": {"w": {"type": "integer", "minimum": 1}, "h": {"type": "integer", "minimum": 1}}, "required": ["w", "h"]},
               "rotate": {"type": "number", "minimum": -360, "maximum": 360}, "recolor": COLOR, "meta": {"type": "object"}, "preview": PREVIEW},
              ["doc", "layer"]))
def image_layer_transform(args, ctx):
    return mutating("layer_transform", "layer_set", lambda a, o: f"changed layer {a['layer']}")(args, ctx)


@srv.tool("image_layer_delete", "Delete a layer.", obj({"doc": DOC, "layer": LAYER, "preview": PREVIEW}, ["doc", "layer"]), destructive=True)
def image_layer_delete(args, ctx):
    return mutating("layer_delete", "layer_delete", lambda a, o: f"deleted layer {a['layer']}")(args, ctx)


@srv.tool("image_text_edit", "Edit a text layer: text, font, size, colour, justify, fixed box (box_w, box_h), line_spacing, and its position (x, y).",
          obj({"doc": DOC, "layer": LAYER, "x": {"type": "number"}, "y": {"type": "number"}, "text": {"type": "string", "maxLength": 4000}, "font": {"type": "string", "maxLength": 120},
               "size": {"type": "number", "minimum": 4, "maximum": 1000}, "color": COLOR,
               "justify": {"type": "string", "enum": ["left", "right", "center", "fill"]}, "box_w": {"type": "integer", "minimum": 4},
               "box_h": {"type": "integer", "minimum": 4}, "line_spacing": {"type": "number", "minimum": -100, "maximum": 200}, "preview": PREVIEW},
              ["doc", "layer"]))
def image_text_edit(args, ctx):
    return mutating("text_edit", "text_edit", lambda a, o: f"edited text {a['layer']}")(args, ctx)


@srv.tool("image_mask_apply", "Layer mask: kind white|black|alpha|selection|rect (rect {x,y,w,h} visible) |gradient "
          "(line [x1,y1,x2,y2] fades from visible to hidden); apply=true bakes it in; remove=true drops it.",
          obj({"doc": DOC, "layer": LAYER, "kind": {"type": "string", "enum": ["white", "black", "alpha", "rect", "gradient"]},
               "rect": {"type": "object", "properties": {k: {"type": "number"} for k in ("x", "y", "w", "h")}, "required": ["x", "y", "w", "h"]},
               "line": {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "number"}},
               "apply": {"type": "boolean"}, "remove": {"type": "boolean"}, "preview": PREVIEW}, ["doc", "layer"]))
def image_mask_apply(args, ctx):
    return mutating("mask_apply", "mask_apply", lambda a, o: f"mask on {a['layer']}")(args, ctx)


@srv.tool("image_color_adjust", "Colour adjustment on a layer: op brightness_contrast {brightness,contrast in -1..1}, "
          "hue_saturation {hue -180..180, saturation/lightness -100..100, range}, colorize {hue 0..360, saturation, lightness}, "
          "levels {low_in, high_in, gamma, low_out, high_out}, invert, desaturate.",
          obj({"doc": DOC, "layer": LAYER, "op": {"type": "string", "enum": ["brightness_contrast", "hue_saturation", "colorize", "levels", "invert", "desaturate"]},
               "params": {"type": "object"}, "preview": PREVIEW}, ["doc", "layer", "op"]))
def image_color_adjust(args, ctx):
    return mutating("color_adjust", "color_adjust", lambda a, o: f"{a['op']} on {a['layer']}")(args, ctx)


@srv.tool("image_filter_apply", "Apply an allow-listed GEGL filter (non-destructive unless destructive=true): "
          "gaussian_blur {std-dev-x,std-dev-y}, drop_shadow {x,y,radius,opacity} + color, unsharp_mask, pixelize, noise_reduction, vignette.",
          obj({"doc": DOC, "layer": LAYER, "filter": {"type": "string", "enum": ["gaussian_blur", "drop_shadow", "unsharp_mask", "pixelize", "noise_reduction", "vignette"]},
               "params": {"type": "object"}, "color": COLOR, "destructive": {"type": "boolean"}, "preview": PREVIEW}, ["doc", "layer", "filter"]))
def image_filter_apply(args, ctx):
    return mutating("filter_apply", "filter_apply", lambda a, o: f"{a['filter']} on {a['layer']}")(args, ctx)


BATCH_OPS = {"layer_add": "layer_add", "layer_transform": "layer_set", "layer_delete": "layer_delete", "text_edit": "text_edit",
             "mask_apply": "mask_apply", "color_adjust": "color_adjust", "filter_apply": "filter_apply"}


@srv.tool("image_batch", "Apply many edits as ONE revision with one preview: ops [{op: layer_add|layer_transform|layer_delete|text_edit|"
          "mask_apply|color_adjust|filter_apply, ...the same fields as that tool, without doc}]. All or nothing: if any op fails, the "
          "document goes back to the revision before the batch and the failing op is named. Use it to build a diagram in a few calls.",
          obj({"doc": DOC, "ops": {"type": "array", "minItems": 1, "maxItems": 200, "items": {"type": "object", "required": ["op"]}}, "preview": PREVIEW},
              ["doc", "ops"]))
def image_batch(args, ctx):
    doc = args["doc"]
    for i, o in enumerate(args["ops"]):
        if o.get("op") not in BATCH_OPS:
            raise ToolError("BATCH_OP", f"ops[{i}].op must be one of: {listed(sorted(BATCH_OPS), 30)}")
        if o.get("path"):
            o["path"] = PATHS.readable(o["path"])

    def apply():
        m = ENGINE.meta(doc)
        done = []
        for i, o in enumerate(args["ops"]):
            a = {k: v for k, v in o.items() if k != "op"}
            try:
                done.append(wcall(doc, BATCH_OPS[o["op"]], a).get("layer", {}).get("name"))
            except ToolError as e:
                ADAPTER.load_revision(doc, ENGINE.rev_path(doc, m["rev"]))  # all or nothing
                raise ToolError(e.code, f"ops[{i}] ({o['op']}): {e.message}; nothing from this batch was kept", fault=e.fault,
                                failed_index=i, applied_before_failure=len(done))
        return {"applied": len(done), "layers": done}
    out = ENGINE.mutate(doc, "batch", dict(args), ctx, apply)
    return write_result(doc, args, out, f"batch of {out['result']['applied']} edits")


@srv.tool("image_snapshot", "Render the current document (or a region, or only some top-level layers) to PNG and "
          "return it to look at. max_side up to 3840; use region {x,y,width,height} in canvas pixels for detail.",
          obj({"doc": DOC, "max_side": {"type": "integer", "minimum": 64, "maximum": 3840},
               "region": {"type": "object", "properties": {k: {"type": "integer", "minimum": 0} for k in ("x", "y", "width", "height")},
                          "required": ["x", "y", "width", "height"]},
               "only": {"type": "array", "maxItems": 64, "items": LAYER}}, ["doc"]), read_only=True)
def image_snapshot(args, ctx):
    doc = args["doc"]
    m = ENGINE.meta(doc)
    out = ENGINE.ddir(doc) / "snapshots" / f"rev{m['rev']:06d}-{int(time.time() * 1000)}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    a = {"path": str(out), "max_side": args.get("max_side", 1600)}
    if args.get("region"):
        a["region"] = args["region"]
    if args.get("only"):
        a["only"] = args["only"]
    r = wcall(doc, "snapshot", a)
    return Result(f"snapshot of {doc} rev {m['rev']}: {out} ({r['width']}x{r['height']}, scale {r['scale']:.3f})",
                  {**r, "rev": m["rev"]}, [("image/png", out.read_bytes())])


@srv.tool("image_save_native", "Save the document as XCF (GIMP's editable format) to a path in the work folder, then reopen "
          "that file in a separate document to prove it loads with the same layers.",
          obj({"doc": DOC, "path": {"type": "string"}}, ["doc", "path"]))
def image_save_native(args, ctx):
    path = PATHS.writable(args["path"])
    if not path.endswith(".xcf"):
        raise ToolError("EXT", "path must end in .xcf")
    doc = args["doc"]
    r = wcall(doc, "save_xcf", {"path": path})
    probe = f"verify-{int(time.time() * 1000) % 10 ** 9}"
    w = SESS.workers[ENGINE.meta(doc)["session"]]
    try:
        w.call("doc_open", {"doc": probe, "path": path})
        a, b = w.call("inspect", {"doc": doc}), w.call("inspect", {"doc": probe})
    finally:
        try:
            w.call("doc_close", {"doc": probe})
        except (WorkerDown, WorkerError):
            pass
    same = [l["name"] for l in a["layers"]] == [l["name"] for l in b["layers"]]
    m = ENGINE.meta(doc)
    m["native"] = path
    atomic_write_json(ENGINE.ddir(doc) / "doc.json", m)
    ENGINE.ledger(doc).append(ENGINE._record(ctx, doc, "save_native", {"path": path}, None, r["sha256"], m["rev"], "COMMITTED", 0,
                                             reopen_layers=b["layer_count"], reopen_same=same))
    if not same:
        raise ToolError("REOPEN_MISMATCH", "the saved XCF reopened with different layers", saved=r)
    return Result(f"saved {path} sha256 {r['sha256']} ({r['bytes']} bytes); reopened with {b['layer_count']} layers, same names",
                  {**r, "reopen_layer_count": b["layer_count"], "reopen_same_layers": True, "rev": m["rev"]},
                  meta={"why": {"intent": f"save {doc} as {path}", "source": "gimp-capability"}})


@srv.tool("image_export", "Export the flattened document to PNG/JPEG/WebP/TIFF at a path in the work folder. An existing "
          "file there is replaced only if this tool wrote it or overwrite=true (the old one is kept in the state); a "
          "retried call with the same idempotency key returns the first export instead of exporting again.",
          obj({"doc": DOC, "path": {"type": "string"}, "overwrite": {"type": "boolean"}}, ["doc", "path"]))
def image_export(args, ctx):
    path = PATHS.writable(args["path"])
    m0 = ENGINE.meta(args["doc"])

    def run():
        with guarded_output(OUTPUTS, path, overwrite=bool(args.get("overwrite")), tool="image_export") as (tmp, info):
            r = wcall(args["doc"], "export", {"path": str(tmp)})
        r = {**r, "path": path, "sha256": info["sha256"], **{k: v for k, v in info.items() if k != "sha256"}}
        m = ENGINE.meta(args["doc"])
        ENGINE.ledger(args["doc"]).append(ENGINE._record(ctx, args["doc"], "export", {"path": path}, None, r["sha256"], m["rev"], "COMMITTED", 0))
        return Result(f"exported {path} {r['width']}x{r['height']} sha256 {r['sha256']}"
                      + (f"\nreplaced a file (sha256 {r['replaced_sha256'][:12]}), kept at {r['kept_at']}" if r.get("kept_at") else ""),
                      {**r, "rev": m["rev"]}, meta={"why": {"intent": f"export {args['doc']} to {path}", "source": "gimp-capability"}})

    out = once(EFFECTS, ctx, "image_export", {**args, "path": path}, run, what=f"export of {args['doc']} to {path}", rev=m0["rev"])
    if isinstance(out, dict) and out.get("idempotent_replay"):
        return Result(f"already exported {out.get('path')} sha256 {out.get('sha256')} (same call; nothing exported again)", out)
    return out


@srv.tool("image_undo", "Go back one committed revision (the agent's or a person's).", obj({"doc": DOC, "preview": PREVIEW}, ["doc"]))
def image_undo(args, ctx):
    out = ENGINE.step(args["doc"], -1, ctx)
    return write_result(args["doc"], args, {**out, "op_id": "undo", "revision_file": str(ENGINE.rev_path(args["doc"], out["rev"]))}, "undo")


@srv.tool("image_redo", "Go forward one revision after an undo.", obj({"doc": DOC, "preview": PREVIEW}, ["doc"]))
def image_redo(args, ctx):
    out = ENGINE.step(args["doc"], 1, ctx)
    return write_result(args["doc"], args, {**out, "op_id": "redo", "revision_file": str(ENGINE.rev_path(args["doc"], out["rev"]))}, "redo")


@srv.tool("image_checkpoint", "Make a named, durable checkpoint of the current revision (content-addressed, survives "
          "crashes and restarts). Restore it later with image_restore.", obj({"doc": DOC, "label": {"type": "string", "maxLength": 120}}, ["doc", "label"]))
def image_checkpoint(args, ctx):
    cp = ENGINE.checkpoint(args["doc"], args["label"], ctx)
    return Result(f"checkpoint {cp['id']} '{cp['label']}' at rev {cp['rev']} sha256 {cp['sha256']}\nblob {cp['blob']}", cp,
                  meta={"why": {"intent": f"checkpoint {args['label']}", "source": "gimp-capability"}})


@srv.tool("image_restore", "Restore a checkpoint as a new revision (undo can step back over it).",
          obj({"doc": DOC, "checkpoint": {"type": "string", "maxLength": 40}, "preview": PREVIEW}, ["doc", "checkpoint"]))
def image_restore(args, ctx):
    out = ENGINE.restore(args["doc"], args["checkpoint"], ctx)
    return write_result(args["doc"], args, out, f"restored {args['checkpoint']}")


@srv.tool("image_history", "Revisions, checkpoints and the operation ledger (with integrity check) of a document; "
          "without doc, lists all documents.", obj({"doc": DOC, "limit": {"type": "integer", "minimum": 1, "maximum": 500}}), read_only=True)
def image_history(args, ctx):
    if not args.get("doc"):
        return {"docs": ENGINE.list_docs()}
    return ENGINE.history(args["doc"], args.get("limit", 30))


@srv.tool("image_validate", "Check the document like a reviewer: text cut off by its box, text that is not visible "
          "(under a shape in the layer stack or same colour as behind it), empty nodes, text crossing arrows or other text, "
          "overlapping nodes, arrows whose ends do not touch their from/to nodes, low text contrast, text too small for the "
          "canvas, text off-centre in its node, nodes outside or straddling zones (meta.role 'zone'), Chinese text in a font "
          "without Chinese glyphs, layers off the canvas, blank output; legend items (meta.role 'legend' or names with "
          "'leg') are not counted. Counts (nodes, "
          "zones = layers with meta.role 'zone', arrows, decisions) against your expectations. Every finding has a crop "
          "image as evidence. Look at the crops, fix, and validate again.",
          obj({"doc": DOC, "expect": {"type": "object", "properties": {
              "width": {"type": "integer"}, "height": {"type": "integer"}, "min_nodes": {"type": "integer"}, "min_zones": {"type": "integer"},
              "min_arrows": {"type": "integer"}, "min_decisions": {"type": "integer"}, "min_contrast": {"type": "number"},
              "connect_tolerance": {"type": "number"}, "ignore_layers": {"type": "array", "items": {"type": "string"}}}},
              "attach": {"type": "integer", "minimum": 0, "maximum": 8, "description": "how many finding crops to return as images (default 4)"}}, ["doc"]),
          read_only=True)
def image_validate(args, ctx):
    doc = args["doc"]
    m = ENGINE.meta(doc)
    vdir = ENGINE.ddir(doc) / "validate" / f"rev{m['rev']:06d}-{int(time.time())}"
    vdir.mkdir(parents=True, exist_ok=True)
    insp = wcall(doc, "inspect", {})
    alpha = wcall(doc, "layer_alpha", {"out_dir": str(vdir / "alpha"), "scale": 0.25})
    tf = wcall(doc, "text_fit", {})
    png = vdir / "full.png"
    wcall(doc, "export", {"path": str(png)})
    def refine(names, box, _n=[0]):
        """Re-measure an overlap found at quarter scale on full-resolution alpha of just those two layers."""
        _n[0] += 1
        rdir = vdir / "refine" / str(_n[0])
        r = wcall(doc, "layer_alpha", {"out_dir": str(rdir), "scale": 1.0, "only": list(names)})
        x0, y0 = int(box[0]) - 8, int(box[1]) - 8
        x1, y1 = int(box[0] + box[2]) + 8, int(box[1] + box[3]) + 8
        masks = []
        for l in r["layers"]:
            a = imageqa.load_alpha(l["alpha"]) > 40
            m = imageqa.np.zeros((y1 - y0, x1 - x0), dtype=bool)
            ax, ay = l["ax"], l["ay"]
            hh, ww = a.shape
            sx0, sy0, sx1, sy1 = max(x0, ax), max(y0, ay), min(x1, ax + ww), min(y1, ay + hh)
            if sx1 > sx0 and sy1 > sy0:
                m[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = a[sy0 - ay:sy1 - ay, sx0 - ax:sx1 - ax]
            masks.append(m)
        return int((masks[0] & masks[1]).sum()) if len(masks) == 2 else None
    rep = imageqa.check(insp, alpha, tf, str(png), vdir / "evidence", expect={**(args.get("expect") or {}), "_refine": refine})
    rep.update({"doc": doc, "rev": m["rev"], "full_png": str(png), "report": str(vdir / "report.json")})
    atomic_write_json(vdir / "report.json", rep)
    ENGINE.ledger(doc).append(ENGINE._record(ctx, doc, "validate", {"expect": args.get("expect")}, None, sha256_file(png), m["rev"],
                                             "PASS" if rep["pass"] else "FAIL", 0, errors=rep["errors"]))
    imgs = []
    for f in [f for f in rep["findings"] if f.get("evidence")][: args.get("attach", 4)]:
        imgs.append(("image/png", Path(f["evidence"]).read_bytes()))
    lines = [f"{'PASS' if rep['pass'] else 'FAIL'}: {rep['errors']} errors, {rep['warnings']} warnings at rev {m['rev']} — stats {json.dumps(rep['stats'], ensure_ascii=False)}"]
    for f in rep["findings"][:30]:
        lines.append(f"- [{f['severity']}] {f['code']}: {f['message']}" + (f" (evidence {f['evidence']})" if f.get("evidence") else ""))
    lines.append(f"report {vdir / 'report.json'}")
    return Result("\n".join(lines), rep, imgs)


def main():
    srv.on_close(SESS.close_all)
    srv.serve()


if __name__ == "__main__":
    main()
