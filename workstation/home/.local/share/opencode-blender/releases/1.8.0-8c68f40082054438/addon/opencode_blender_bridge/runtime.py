"""OpenCode Blender Bridge — the part that touches bpy (main thread only).

The transport (transport.py) answers ping/status/op_status from its own threads using `SHARED`; everything here runs
on Blender's main thread, called from the transport's timer. One module serves the add-on and any fallback that
loads it into a running Blender, so there is one set of Blender semantics.

Facts this module owns (all detectable, none inferred):
  * scene_revision    — +1 for every data change: agent writes (once per write), human edits (depsgraph updates
                         outside agent brackets), undo/redo, file load, frame change. Never for reads or captures.
  * context_revision  — +1 for selection / active object / mode changes (they do not bump scene_revision).
  * fingerprints      — per object: type, transform, evaluated world bbox, mesh counts + coordinate hash, materials,
                         modifier stack, parent, collections, visibility → 16-hex digest.
  * checkpoints       — memfile undo steps around every write (the agent's edit is one undo step the user can undo),
                         plus a .blend copy before destructive (level 3) writes.
"""
import difflib
import hashlib
import io
import json
import math
import os
import re
import struct
import sys
import threading
import time
import traceback
import zlib
from collections import deque
from contextlib import contextmanager, redirect_stdout

import bpy
import mathutils
from bpy.app.handlers import persistent
from mathutils import Matrix, Vector

RUNTIME_VERSION = "1.3.0"
PROTOCOL = 1
# Revisions restart at 1 with every Blender process: the instance id tells two processes apart, so a revision seen
# in an earlier Blender can never pass the stale-context gate of a new one by coincidence.
INSTANCE = os.urandom(6).hex()

# Presentation bounds for what a reply carries; full text stays in the reply's `log` and in the journal.
STDOUT_TAIL_LINES = 40
STDOUT_TAIL_BYTES = 4096
CHANGE_LOG = 256            # revisions kept for `changed_since`
HUMAN_WINDOW_S = 1.5        # a human action this recent counts as "the user is working" (dsh v1.8 measured window)
GEOM_HASH_MAX_VERTS = 200_000
SNAPSHOT_KEEP = 8           # .blend checkpoints kept per state dir


def _now():
    return time.time()


# ----------------------------------------------------------------------------------------------- shared state

class Shared:
    """State the transport's threads read without the main thread (copy under the lock)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {
            "scene_revision": 1, "context_revision": 1, "instance": INSTANCE, "file": "", "dirty": False, "scene": "",
            "render": {"active": False, "since": None, "kind": None},
            "paused": False, "activity": {"state": "idle", "human_last": None, "modal": []},
            "main": {"busy_op": None, "since": None, "last_tick": _now()},
            "playback": False, "warmed": False,
        }

    def update(self, **kw):
        with self.lock:
            for k, v in kw.items():
                if isinstance(v, dict) and isinstance(self.data.get(k), dict):
                    self.data[k] = {**self.data[k], **v}
                else:
                    self.data[k] = v

    def get(self):
        with self.lock:
            return json.loads(json.dumps(self.data))


SHARED = Shared()


class Revision:
    """scene_revision / context_revision and the log of what changed (bounded)."""

    def __init__(self):
        self.scene = 1
        self.context = 1
        self.log = deque(maxlen=CHANGE_LOG)
        self.bracket = None          # {"kind": "read"|"write", "op": id, "ids": {}} while an agent op runs
        self.selection_fp = None
        self.last_undo_push_rev = None

    def publish(self):
        SHARED.update(scene_revision=self.scene, context_revision=self.context)

    def bump(self, cause, ids=None, op=None, context_only=False):
        entry = {"t": round(_now(), 3), "cause": cause}
        if ids:
            entry["ids"] = ids[:24]
        if op:
            entry["op"] = op
        if context_only:
            self.context += 1
            entry["context_revision"] = self.context
            entry["scene_revision"] = self.scene
        else:
            self.scene += 1
            entry["scene_revision"] = self.scene
            entry["context_revision"] = self.context
        self.log.append(entry)
        self.publish()
        return entry

    def since(self, scene_revision):
        """Scene changes after `scene_revision` (newest 12), with who caused them."""
        return [e for e in self.log if e.get("cause") != "context" and e.get("scene_revision", 0) > scene_revision][-12:]

    def context_since(self, context_revision):
        return [e for e in self.log if e.get("cause") == "context" and e.get("context_revision", 0) > context_revision][-12:]


REV = Revision()


# Modal operators that are not a person mid-interaction. A finished interactive render keeps RENDER_OT_render in its
# window's modal list until that window is closed (measured on 4.5), playback runs as a modal operator; both have
# their own signals (render/playback handlers), so counting them as "the user is working" would block writes for good.
BACKGROUND_MODAL = {"RENDER_OT_render", "SCREEN_OT_animation_play", "OBJECT_OT_bake", "OBJECT_OT_bake_image",
                    "SEQUENCER_OT_rendersize", "WM_OT_progress_bar"}


class Activity:
    """Human / agent activity (main thread). A query never reports itself as agent activity."""

    def __init__(self):
        self.human_last = 0.0
        self.human_kind = None
        self.agent_last = 0.0
        self.modal = []
        self.background_modal = []
        self.last_tick = 0.0

    def note_human(self, kind):
        self.human_last = _now()
        self.human_kind = kind

    def tick(self, force=False):
        now = _now()
        if not force and now - self.last_tick < 0.2:
            return
        self.last_tick = now
        modal, background = [], []
        try:
            for win in bpy.context.window_manager.windows:
                for op in getattr(win, "modal_operators", []) or []:
                    name = str(getattr(op, "bl_idname", None) or getattr(op, "name", "modal"))
                    if name.startswith("OBB_"):
                        continue
                    (background if name in BACKGROUND_MODAL else modal).append(name)
        except Exception:
            pass
        self.modal = modal[:8]
        self.background_modal = background[:8]
        if self.modal:
            self.note_human("modal:" + self.modal[0])
        SHARED.update(activity=self.snapshot())

    def human_active(self):
        return bool(self.modal) or (_now() - self.human_last) <= HUMAN_WINDOW_S

    def snapshot(self):
        now = _now()
        human = self.human_active()
        agent = REV.bracket is not None or (now - self.agent_last) <= HUMAN_WINDOW_S
        state = "both" if human and agent else "human" if human else "agent" if agent else "idle"
        return {"state": state, "human_active": human, "modal": list(self.modal), "background_modal": list(self.background_modal),
                "human_kind": self.human_kind,
                "human_idle_ms": None if not self.human_last else int((now - self.human_last) * 1000),
                "paused": SHARED.data.get("paused", False)}


ACT = Activity()


# ----------------------------------------------------------------------------------------------- handlers

def _selection_fp():
    try:
        vl = bpy.context.view_layer
        sel = sorted(o.name for o in vl.objects if o.select_get())
        act = vl.objects.active.name if vl.objects.active else None
        return (tuple(sel[:256]), len(sel), act, bpy.context.mode)
    except Exception:
        return None


_LAST_MODE = [None]


@persistent
def _on_depsgraph(scene, depsgraph=None):
    try:
        ids = []
        data_change = False
        scene_update = False
        for u in (depsgraph.updates if depsgraph is not None else []):
            idb = getattr(u.id, "original", None) or u.id  # updates carry evaluated copies (session_uid 0)
            kind = type(idb).__name__
            if kind == "Object":
                remember(idb)
            flags = "".join(f for f, on in (("g", u.is_updated_geometry), ("t", u.is_updated_transform),
                                            ("s", u.is_updated_shading)) if on)
            ids.append([kind, getattr(idb, "name", "?"), getattr(idb, "session_uid", None), flags])
            if kind == "Scene":
                scene_update = True
            if kind != "Scene" or flags:
                data_change = True
        # Selection lives on the scene's bases: only a Scene update (or a mode switch) can change it, so the O(n)
        # selection scan never runs while the user drags objects around.
        mode = bpy.context.mode
        selection_changed = False
        if scene_update or mode != _LAST_MODE[0]:
            _LAST_MODE[0] = mode
            fp = _selection_fp()
            selection_changed = fp != REV.selection_fp
            REV.selection_fp = fp
        if not ids and not selection_changed:
            return
        b = REV.bracket
        if b is not None:
            if b["kind"] == "write":
                for i in ids:
                    b["ids"][f"{i[0]}:{i[2]}"] = i
                b["context_changed"] = b.get("context_changed") or selection_changed
            else:
                b["read_side_effects"] = b.get("read_side_effects", 0) + len(ids)
            return
        if data_change:
            REV.bump("human", ids)
            ACT.note_human("edit")
        elif selection_changed:
            REV.bump("context", ids, context_only=True)
            ACT.note_human("selection")
        else:
            # A Scene update with no flags and no selection change (e.g. a scene setting): data.
            REV.bump("human", ids)
            ACT.note_human("edit")
    except Exception:
        traceback.print_exc()


@persistent
def _on_undo(*_args):
    if REV.bracket is not None and REV.bracket["kind"] == "write":
        REV.bracket["undo"] = True
        return
    REV.bump("undo")
    ACT.note_human("undo")


@persistent
def _on_redo(*_args):
    if REV.bracket is not None:
        return
    REV.bump("redo")
    ACT.note_human("redo")


@persistent
def _on_load(*_args):
    KNOWN.clear()
    FORMER.clear()
    UIDS.clear()
    UID_NAMES.clear()
    REV.bump("load")
    REV.selection_fp = _selection_fp()
    TXN.invalidate_all("file loaded")
    _publish_file()


@persistent
def _on_save(*_args):
    _publish_file()


@persistent
def _on_frame(scene, *_args):
    if REV.bracket is not None:
        return
    REV.bump("frame", [["Scene", scene.name, None, f"frame={scene.frame_current}"]])


@persistent
def _on_render_start(*_args):
    SHARED.update(render={"active": True, "since": _now(), "kind": "render"})


@persistent
def _on_render_end(*_args):
    SHARED.update(render={"active": False, "since": None, "kind": None})


@persistent
def _on_playback_start(*_args):
    SHARED.update(playback=True)
    ACT.note_human("playback")


@persistent
def _on_playback_end(*_args):
    SHARED.update(playback=False)


HANDLERS = (
    ("depsgraph_update_post", _on_depsgraph), ("undo_post", _on_undo), ("redo_post", _on_redo),
    ("load_post", _on_load), ("save_post", _on_save), ("frame_change_post", _on_frame),
    ("render_init", _on_render_start), ("render_complete", _on_render_end), ("render_cancel", _on_render_end),
    ("object_bake_pre", _on_render_start), ("object_bake_complete", _on_render_end), ("object_bake_cancel", _on_render_end),
    ("animation_playback_pre", _on_playback_start), ("animation_playback_post", _on_playback_end),
)


def register_handlers():
    for name, fn in HANDLERS:
        lst = getattr(bpy.app.handlers, name, None)
        if lst is not None and fn not in lst:
            lst.append(fn)
    REV.selection_fp = _selection_fp()
    _publish_file()
    REV.publish()


def unregister_handlers():
    for name, fn in HANDLERS:
        lst = getattr(bpy.app.handlers, name, None)
        if lst is not None and fn in lst:
            lst.remove(fn)


def _publish_file():
    try:
        SHARED.update(file=bpy.data.filepath, dirty=bool(bpy.data.is_dirty), scene=bpy.context.scene.name)
    except Exception:
        pass


# ----------------------------------------------------------------------------------------------- errors

class OBBError(Exception):
    """A classified failure: code + message + details + next_action, returned to the client as data."""

    def __init__(self, code, message, details=None, next_action=None):
        super().__init__(message)
        self.code = code
        self.details = details or {}
        self.next_action = next_action

    def as_dict(self):
        out = {"code": self.code, "message": str(self)}
        if self.details:
            out["details"] = self.details
        if self.next_action:
            out["next_action"] = self.next_action
        return out


NEXT_ACTION = {
    "PYTHON_SYNTAX": "Fix the syntax at the reported line; nothing in the scene changed.",
    "PYTHON_RUNTIME": "Read the root cause and inspect the state it names before changing the code; do not resend unchanged.",
    "BPY_API_MISMATCH": "This Blender does not have that API. Use the valid names listed here (or blender_lookup); never guess from memory.",
    "CONTEXT_INCORRECT": "The operator's poll failed in this context (mode/active/selection shown). Use the data API (bmesh / mesh) or set up the mode inside the edit; do not resend unchanged.",
    "OBJECT_NOT_FOUND": "No such object now. Use the closest names listed or re-inspect; the scene may have changed.",
    "STALE_CONTEXT": "The scene changed since the revision you planned from. Read changed_since and the attached capsule, then resubmit with the current expected_scene_revision.",
    "STALE_TARGET": "A target changed since you looked at it. Re-inspect it (its current digest is attached) before writing.",
    "MAIN_THREAD_BUSY": "Blender's main thread is busy (shown). Wait with blender_job wait_idle; do not resend writes.",
    "RENDER_BUSY": "A render/bake is running. Wait (blender_job wait_idle) or use a headless job.",
    "LEASED": "Another session holds the write lease. Reads still work; wait or ask the user.",
    "AI_PAUSED": "The user paused AI writes in Blender. Reads still work. Ask the user to resume; do not retry writes.",
    "HUMAN_ACTIVE": "The user is operating Blender right now. Wait until idle; never interrupt a user operation.",
    "VALIDATION_FAILED": "The request is invalid as shown; fix the arguments.",
    "IO_PATH": "A file path failed (shown). Check the path; nothing else was changed.",
    "SNAPSHOT_FAILED": "The checkpoint before a destructive edit failed, so the edit was refused (no change).",
    "REVERT_FAILED": "The automatic revert could not restore the checkpoint exactly; the user must decide (snapshot path attached).",
    "PENDING_EDIT": "An unverified edit is pending. Verify, accept or revert it before the next edit (an edit kept only for audit findings does not block: fix it with a new edit).",
    "STALE_FILE": "The script file changed since you read it (hash mismatch). Re-read it before running.",
    "TXN_NOT_FOUND": "Unknown or expired transaction id.",
    "NAME_TAKEN": "An object with that name exists; names are unique per file. Use another name or target the existing object.",
    "STEP_NOT_FOUND": "No such step: list the steps (blender_history list) and use a step number from there.",
    "CODE_DEADLINE": "The code ran past its deadline and was stopped; nothing was kept. Do the work in smaller edits or with ops, "
                     "or run heavy work as a headless job (blender_job start kind:script).",
    "CHECKPOINT_MISSING": "That step's checkpoint file is gone (pruned); restore a step whose checkpoint exists (blender_history list shows which).",
}


def _close(name, candidates, n=5):
    return difflib.get_close_matches(str(name), [str(c) for c in candidates], n=n, cutoff=0.5)


_ATTR = re.compile(r"'(\w+)' object has no attribute '(\w+)'")
_ENUM = re.compile(r'enum "([^"]*)" not found in \((.*)\)')
_KEY = re.compile(r'bpy_prop_collection\[key\]: key "([^"]*)" not found')
_POLL = re.compile(r"Operator bpy\.ops\.([\w.]+)\.poll\(\) failed(?:, context is incorrect|: (.*))?")
_REMOVED = re.compile(r"StructRNA of type (\w+) has been removed")


def _rna_type_named(name):
    t = getattr(bpy.types, name, None)
    return t


def classify(exc, tb_text, source_name="<obb-edit>", source=None):
    """Exception from agent code → OBBError with the root cause and the real API facts it needs."""
    msg = str(exc)
    kind = type(exc).__name__
    root = None
    lines = (source or "").splitlines()
    for fs in traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []:
        if fs.filename == source_name:
            text = fs.line or (lines[fs.lineno - 1] if fs.lineno and 0 < fs.lineno <= len(lines) else "")
            root = {"line": fs.lineno, "code": text.strip()[:200]}
    if isinstance(exc, SyntaxError):
        return OBBError("PYTHON_SYNTAX", f"{kind}: {exc.msg}", {"line": exc.lineno, "offset": exc.offset,
                                                                 "text": (exc.text or "").strip()[:200]},
                        NEXT_ACTION["PYTHON_SYNTAX"])
    details = {"exception": kind, "root": root}
    m = _ATTR.search(msg)
    if m and isinstance(exc, AttributeError):
        tname, attr = m.groups()
        t = _rna_type_named(tname)
        if t is not None:
            props = [p.identifier for p in t.bl_rna.properties] + [f for f in dir(t) if not f.startswith("_")]
            details.update({"type": tname, "missing": attr, "closest": _close(attr, props, 6)})
            return OBBError("BPY_API_MISMATCH", f"{tname} has no attribute '{attr}' in Blender {bpy.app.version_string}",
                            details, NEXT_ACTION["BPY_API_MISMATCH"])
    m = _ENUM.search(msg)
    if m:
        bad, valid = m.groups()
        details.update({"value": bad, "valid": [v.strip(" '") for v in valid.split(",") if v.strip()]})
        return OBBError("BPY_API_MISMATCH", f"enum value '{bad}' does not exist here", details, NEXT_ACTION["BPY_API_MISMATCH"])
    m = _KEY.search(msg)
    if m:
        key = m.group(1)
        details["key"] = key
        line = (root or {}).get("code", "")
        if "objects[" in line and "inputs" not in line:
            return not_found(key, details)
        details["hint"] = _socket_hint(key)
        return OBBError("BPY_API_MISMATCH", f"collection has no key '{key}'", details, NEXT_ACTION["BPY_API_MISMATCH"])
    m = _POLL.search(msg)
    if m:
        details.update({"operator": m.group(1), "reason": m.group(2), "context": _context_facts()})
        return OBBError("CONTEXT_INCORRECT", msg.splitlines()[0][:300], details, NEXT_ACTION["CONTEXT_INCORRECT"])
    m = _REMOVED.search(msg)
    if m or isinstance(exc, ReferenceError):
        return OBBError("STALE_TARGET", msg[:300], details, "A Python reference points at data that no longer exists; look it up again by name.")
    if isinstance(exc, KeyError) and "objects" in ((root or {}).get("code") or ""):
        return not_found(str(exc).strip("'\""), details)
    if isinstance(exc, (FileNotFoundError, PermissionError, IsADirectoryError)):
        details["path"] = getattr(exc, "filename", None)
        return OBBError("IO_PATH", f"{kind}: {msg}"[:300], details, NEXT_ACTION["IO_PATH"])
    details["traceback_tail"] = tb_text.strip().splitlines()[-6:]
    return OBBError("PYTHON_RUNTIME", f"{kind}: {msg}"[:400], details, NEXT_ACTION["PYTHON_RUNTIME"])


# Blender 4.x renamed Principled BSDF inputs; these are the old names models still use.
SOCKET_ALIASES = {"Specular": "Specular IOR Level", "Subsurface": "Subsurface Weight", "Transmission": "Transmission Weight",
                  "Clearcoat": "Coat Weight", "Clearcoat Roughness": "Coat Roughness", "Sheen": "Sheen Weight",
                  "Emission": "Emission Color", "Subsurface Color": "Base Color", "Specular Tint": "Specular Tint"}


def _socket_hint(key):
    if key in SOCKET_ALIASES:
        return f"Principled BSDF input '{key}' is named '{SOCKET_ALIASES[key]}' in Blender {bpy.app.version_string}"
    try:
        tree = bpy.data.node_groups.new("_obb_probe", "ShaderNodeTree")
        try:
            n = tree.nodes.new("ShaderNodeBsdfPrincipled")
            names = [s.name for s in n.inputs]
        finally:
            bpy.data.node_groups.remove(tree)
        close = _close(key, names, 4)
        return f"closest Principled BSDF inputs: {close}" if close else None
    except Exception:
        return None


def _context_facts():
    vl = bpy.context.view_layer
    act = vl.objects.active
    return {"mode": bpy.context.mode, "active": act.name if act else None, "active_type": act.type if act else None,
            "selected": [o.name for o in vl.objects if o.select_get()][:12]}


# ----------------------------------------------------------------------------------------------- objects

# Names an agent may still use: session_uid survives renames and undo, so "no object named Post" can say that it is
# called "Pillar" now, or that it was deleted. KNOWN: uid → last name seen; FORMER: earlier name → uid.
KNOWN = {}
FORMER = {}
NAMES_MAX = 50_000


def remember(o):
    uid, name = o.session_uid, o.name
    old = KNOWN.get(uid)
    if old is not None and old != name:
        FORMER[old] = uid
    KNOWN[uid] = name
    if len(KNOWN) > NAMES_MAX or len(FORMER) > NAMES_MAX:
        KNOWN.clear()
        FORMER.clear()


def whereabouts(name):
    """What became of an object once called `name`: {renamed_to, uid} | {deleted, uid} | None (never seen).
    uid is the object's opencode_uid when it has one (else Blender's session uid)."""
    uid = FORMER.get(name)
    if uid is None:
        uid = next((u for u, n in KNOWN.items() if n == name), None)
    if uid is None:
        return None
    o = next((x for x in bpy.data.objects if x.session_uid == uid), None)
    if o is None:
        return {"deleted": True, "uid": UIDS.get(uid, uid)}
    return {"renamed_to": o.name, "uid": uid_of(o)} if o.name != name else None


def not_found(name, details=None):
    w = whereabouts(name)
    msg = f"no object named '{name}'"
    if w and w.get("renamed_to"):
        msg += f" — it was renamed to '{w['renamed_to']}' (same object, uid {w['uid']})"
    elif w and w.get("deleted"):
        msg += " — it was deleted"
    d = {"name": name, "closest": ([w["renamed_to"]] if w and w.get("renamed_to") else []) +
         [n for n in _close(name, [x.name for x in bpy.data.objects]) if not (w and n == w.get("renamed_to"))],
         **({"whereabouts": w} if w else {}), **(details or {})}
    return OBBError("OBJECT_NOT_FOUND", msg, d, NEXT_ACTION["OBJECT_NOT_FOUND"])


def datablock_alias(name):
    """`target` that names the scene, its world or its render settings (when no object is called that) →
    (owner, expression for a predicate) | None."""
    if not isinstance(name, str):
        return None
    sc = bpy.context.scene
    n = name.strip()
    low = n.lower()
    if low in ("scene", "context.scene", "bpy.context.scene") or n == sc.name:
        return sc, "bpy.context.scene"
    if low in ("render", "scene.render") and sc.render:
        return sc.render, "bpy.context.scene.render"
    if (low in ("world", "scene.world") or (sc.world and n == sc.world.name)) and sc.world:
        return sc.world, "bpy.context.scene.world"
    return None


# ----------------------------------------------------------------------------------------------- identity

# One identity for an object everywhere: its `opencode_uid` custom property (32 lowercase hex, scene_identity.py), the
# same one a headless snapshot, a Geometry Package and a scene diff know it by. It survives a rename, a save, a history
# restore and a Blender restart; Blender's session_uid (an integer of one process) is kept beside it and still resolves.
UID_PROPERTY = "opencode_uid"
ORIGIN_PROPERTY = "opencode_uid_origin"     # on a duplicate: the uid it was copied with
NAMED_PROPERTY = "opencode_uid_name"        # what the object was called when its uid was written (geopack.identities)
SEMANTIC_PROPERTY = "opencode_semantic"     # what the object is in the scene's own terms ("character", "prop", …)
_UID = re.compile(r"^[0-9a-f]{32}$")
_UID_PREFIX = re.compile(r"^[0-9a-f]{8,32}$")
# session_uid → opencode_uid. An undo back to before a uid was written drops the property, not the identity: the
# object keeps its session_uid through undo, and gets the same uid again.
UIDS = {}
UID_NAMES = {}                              # opencode_uid → last name seen: what a uid that finds nothing was


def valid_uid(value):
    return isinstance(value, str) and bool(_UID.match(value))


def name_uid(name):
    """The uid of an object that cannot carry a property (linked from a library): derived from its name, as
    scene_identity.name_uid derives it."""
    return hashlib.sha256(("name:" + name).encode("utf-8")).hexdigest()[:32]


def ouid(o):
    value = o.get(UID_PROPERTY)
    return value if valid_uid(value) else None


def uid_of(o):
    return ouid(o) or name_uid(o.name)


@contextmanager
def quiet(op=None):
    """Our own bookkeeping and measuring (a uid property written, a frame stepped through and put back): what the
    depsgraph reports meanwhile is neither a person's edit nor a change of the scene."""
    if REV.bracket is not None:
        yield REV.bracket
        return
    REV.bracket = {"kind": "read", "op": op, "ids": {}}
    try:
        yield REV.bracket
    finally:
        REV.bracket = None


def ensure_identity():
    """Every local object has an opencode_uid of its own. Written in memory only: this never saves the user's file
    (their own save keeps the properties). An object that carries another's uid is its duplicate (a copy takes the
    custom properties along): the original keeps it, the copy gets a new one and names the original in
    opencode_uid_origin. Returns {"assigned": [names], "restored": n, "duplicates": [names]}."""
    groups, bare = {}, []
    for o in bpy.data.objects:
        if o.library is not None:
            continue                        # its properties are the library file's
        u = ouid(o)
        if u is None:
            bare.append(o)
        else:
            groups.setdefault(u, []).append(o)
    out = {"assigned": [], "restored": 0, "duplicates": []}
    if not bare and all(len(g) == 1 and UIDS.get(g[0].session_uid) == u for u, g in groups.items()):
        return out
    import uuid
    with quiet("identity"):
        taken = set(groups)
        for u, group in groups.items():
            keeper = group[0]
            if len(group) > 1:
                # the same rule a headless reading applies (geopack.identities), after what this process saw itself
                by_name = sorted(group, key=lambda o: o.name)
                keeper = next((o for o in group if UIDS.get(o.session_uid) == u), None) or \
                    next((o for o in by_name if o.get(NAMED_PROPERTY) == o.name), None) or by_name[0]
                for o in group:
                    if o is keeper:
                        continue
                    known = UIDS.get(o.session_uid)
                    new = known if valid_uid(known) and known not in taken else uuid.uuid4().hex
                    o[ORIGIN_PROPERTY], o[UID_PROPERTY], o[NAMED_PROPERTY] = u, new, o.name
                    taken.add(new)
                    UIDS[o.session_uid] = new
                    UID_NAMES[new] = o.name
                    out["duplicates"].append(o.name)
            UIDS[keeper.session_uid] = u
            UID_NAMES[u] = keeper.name
        for o in bare:
            known = UIDS.get(o.session_uid)
            if valid_uid(known) and known not in taken:
                new = known
                out["restored"] += 1
            else:
                new = uuid.uuid4().hex
                out["assigned"].append(o.name)
            o[UID_PROPERTY], o[NAMED_PROPERTY] = new, o.name
            taken.add(new)
            UIDS[o.session_uid] = new
            UID_NAMES[new] = o.name
    if len(UIDS) > NAMES_MAX or len(UID_NAMES) > NAMES_MAX:
        UIDS.clear()
        UID_NAMES.clear()
    return out


def by_uid(uid):
    """The object with this uid: an opencode_uid (32 hex; a prefix of 8 or more that only one object has also
    finds it), or Blender's session uid (an integer of this process). None when absent or ambiguous."""
    if isinstance(uid, bool) or uid is None:
        return None
    if isinstance(uid, int):
        return next((o for o in bpy.data.objects if o.session_uid == uid), None)
    s = str(uid).strip().lower()
    if s.startswith("uid:"):
        s = s[4:]
    if s.isdigit() and len(s) < 8:
        return next((o for o in bpy.data.objects if o.session_uid == int(s)), None)
    if not _UID_PREFIX.match(s):
        return None
    ensure_identity()
    hits = [o for o in bpy.data.objects if uid_of(o).startswith(s)]
    return hits[0] if len(hits) == 1 else None


def is_uid_ref(ref):
    """A reference that names an object by uid, not by name: {'uid': …} or 'uid:<hex>'."""
    return (isinstance(ref, dict) and ref.get("uid") is not None and not (ref.get("name") or ref.get("object"))) or \
        (isinstance(ref, str) and ref.lower().startswith("uid:"))


def ref_label(ref):
    """A reference as one string: the name, or 'uid:<value>'."""
    if isinstance(ref, dict):
        return str(ref.get("name") or ref.get("object") or f"uid:{ref.get('uid')}")
    return str(ref)


def name_of(ref):
    """The current name of the object a reference finds, else the reference's label (so a miss is reported as such)."""
    o = _obj(ref)
    return o.name if o is not None else ref_label(ref)


def uid_not_found(uid):
    s = str(uid).lower().removeprefix("uid:")
    was = UID_NAMES.get(s) or next((n for u, n in UID_NAMES.items() if _UID_PREFIX.match(s) and u.startswith(s)), None)
    many = [o.name for o in bpy.data.objects if _UID_PREFIX.match(s) and uid_of(o).startswith(s)]
    msg = f"no object with uid {uid}"
    if len(many) > 1:
        msg = f"uid prefix {uid} is not unique: {', '.join(many[:6])}"
    elif was:
        msg += f" — it was deleted (last called '{was}')"
    return OBBError("OBJECT_NOT_FOUND", msg, {"uid": s, **({"last_name": was} if was else {}), **({"matches": many[:12]} if len(many) > 1 else {}),
                                              "closest": _close(was, [x.name for x in bpy.data.objects]) if was else []},
                    "No object has that uid now. Read the scene graph again (blender_inspect what:\"graph\"); uids never change, so it is gone or the uid was mistyped.")


def _obj(ref):
    """Resolve an object by name, by {'uid': opencode_uid | session uid} or by 'uid:<hex>'; a string that names no
    object and looks like an opencode_uid (or a unique prefix of one) finds that object. None when absent."""
    if isinstance(ref, dict):
        uid = ref.get("uid")
        if uid is not None:
            return by_uid(uid)
        ref = ref.get("name") or ref.get("object")
    if ref is None:
        return None
    o = bpy.data.objects.get(str(ref))
    if o is None and isinstance(ref, str) and (ref.lower().startswith("uid:") or _UID_PREFIX.match(ref)):
        o = by_uid(ref)
    return o


def _require(ref):
    o = _obj(ref)
    if o is None:
        if is_uid_ref(ref):
            raise uid_not_found(ref["uid"] if isinstance(ref, dict) else ref)
        raise not_found(ref.get("name") or ref.get("object") if isinstance(ref, dict) else ref)
    return o


def _r(v, n=4):
    return round(float(v), n)


def _vec(v, n=4):
    return [_r(x, n) for x in v]


def _depsgraph():
    return bpy.context.evaluated_depsgraph_get()


def world_bbox(o, dg=None):
    """Evaluated world-space AABB (modifiers included). Objects without geometry: their origin."""
    if o.type in {"EMPTY", "LIGHT", "CAMERA", "SPEAKER", "LIGHT_PROBE"} or not o.bound_box:
        p = o.matrix_world.translation
        return [p.x, p.y, p.z], [p.x, p.y, p.z]
    e = o.evaluated_get(dg or _depsgraph())
    mw = e.matrix_world
    pts = [mw @ Vector(c) for c in e.bound_box]
    lo = [min(p[i] for p in pts) for i in range(3)]
    hi = [max(p[i] for p in pts) for i in range(3)]
    return lo, hi


def _mesh_counts(o):
    me = o.data
    if o.mode == "EDIT":
        o.update_from_editmode()
    return {"verts": len(me.vertices), "edges": len(me.edges), "faces": len(me.polygons)}


def _geom_hash(o):
    me = o.data
    n = len(me.vertices)
    if n > GEOM_HASH_MAX_VERTS:
        return f"skipped:{n}"
    try:
        import numpy as np
        co = np.empty(n * 3, np.float32)
        me.vertices.foreach_get("co", co)
        np.round(co, 5, out=co)
        h = hashlib.blake2b(co.tobytes(), digest_size=8)
        vi = np.empty(len(me.loops), np.int32)
        me.loops.foreach_get("vertex_index", vi)
        h.update(vi.tobytes())
        return h.hexdigest()
    except Exception as e:
        return f"error:{type(e).__name__}"


def _modifier_summary(o):
    out = []
    for m in o.modifiers:
        vals = []
        for p in m.bl_rna.properties:
            if p.identifier in ("rna_type", "name", "show_expanded", "is_active", "persistent_uid"):
                continue
            if p.type in ("POINTER", "COLLECTION"):
                v = getattr(m, p.identifier, None)
                vals.append(f"{p.identifier}={getattr(v, 'name', None)}" if p.type == "POINTER" else p.identifier)
                continue
            try:
                v = getattr(m, p.identifier)
                if hasattr(v, "__len__") and not isinstance(v, str):
                    v = [round(x, 5) if isinstance(x, float) else x for x in v]
                elif isinstance(v, float):
                    v = round(v, 5)
                vals.append(f"{p.identifier}={v}")
            except Exception:
                pass
        out.append({"name": m.name, "type": m.type, "on": bool(m.show_viewport),
                    "digest": hashlib.blake2b("|".join(vals).encode(), digest_size=4).hexdigest()})
    return out


def object_facts(o, dg=None, geometry=True):
    """What a fingerprint covers, as data (also what the capsule shows for a target)."""
    lo, hi = world_bbox(o, dg)
    mw = o.matrix_world
    loc, rot, scl = mw.decompose()
    facts = {
        "name": o.name, "uid": uid_of(o), "session_uid": o.session_uid, "type": o.type,
        "location": _vec(o.location), "rotation_deg": [_r(math.degrees(a), 3) for a in o.rotation_euler],
        "scale": _vec(o.scale), "world_location": _vec(loc),
        "bbox_min": _vec(lo), "bbox_max": _vec(hi), "dimensions": _vec(o.dimensions),
        "parent": o.parent.name if o.parent else None,
        "collections": [c.name for c in o.users_collection][:4],
        "materials": [s.material.name if s.material else None for s in o.material_slots],
        "modifiers": _modifier_summary(o),
        "hidden": bool(o.hide_get()) if hasattr(o, "hide_get") else None,
        "hide_render": bool(o.hide_render),
    }
    if o.type == "MESH" and o.data is not None:
        facts["mesh"] = _mesh_counts(o)
        if geometry:
            facts["mesh"]["hash"] = _geom_hash(o)
    elif o.type == "LIGHT" and o.data is not None:
        facts["light"] = {"type": o.data.type, "energy": _r(o.data.energy, 3), "color": _vec(o.data.color, 3)}
    elif o.type == "CAMERA" and o.data is not None:
        facts["camera"] = {"type": o.data.type, "lens": _r(o.data.lens, 3)}
    return facts


def digest_of(facts):
    # What the digest covers is what it covered before objects had an opencode_uid: the session uid under "uid". A uid
    # property written, or dropped by an undo and written again, is not a change of the object.
    body = {k: v for k, v in facts.items() if k not in ("rotation_deg", "session_uid")}
    if "session_uid" in facts:
        body["uid"] = facts["session_uid"]
    return hashlib.blake2b(json.dumps(body, sort_keys=True, default=str).encode(), digest_size=8).hexdigest()


def fingerprint(o, dg=None):
    remember(o)
    f = object_facts(o, dg)
    f["digest"] = digest_of(f)
    return f


def scene_objects_digest():
    for o in bpy.data.objects:
        remember(o)
    rows = sorted((o.session_uid, o.name, o.type) for o in bpy.data.objects)
    return hashlib.blake2b(json.dumps(rows).encode(), digest_size=8).hexdigest(), rows


# ----------------------------------------------------------------------------------------------- capsule

def capsule(targets=None, objects_limit=24):
    """SceneContextCapsule: small, current, with scene_revision. Targets get full facts + digest."""
    ACT.tick(force=True)
    identity = ensure_identity()
    scene = bpy.context.scene
    vl = bpy.context.view_layer
    act = vl.objects.active
    sel = [o.name for o in vl.objects if o.select_get()]
    dg = _depsgraph()
    out = {
        "scene_revision": REV.scene, "context_revision": REV.context, "instance": INSTANCE,
        "blend_file": bpy.data.filepath or None, "dirty": bool(bpy.data.is_dirty),
        "scene": scene.name, "mode": bpy.context.mode,
        "active_object": act.name if act else None,
        "selected": sel[:16], "selected_count": len(sel),
        "active_collection": vl.active_layer_collection.collection.name if vl.active_layer_collection else None,
        "object_count": len(scene.objects),
        "camera": scene.camera.name if scene.camera else None,
        "frame": scene.frame_current,
        "render": {"engine": scene.render.engine, "resolution": [scene.render.resolution_x, scene.render.resolution_y,
                                                                  scene.render.resolution_percentage],
                   "busy": SHARED.data["render"]["active"]},
        "activity": ACT.snapshot(),
        "blender": bpy.app.version_string,
        "t": round(_now(), 3),
    }
    if bpy.context.mode == "EDIT_MESH" and act is not None and act.type == "MESH":
        try:
            import bmesh
            bm = bmesh.from_edit_mesh(act.data)
            out["selected_sub_elements"] = {"verts": sum(1 for v in bm.verts if v.select),
                                            "edges": sum(1 for e in bm.edges if e.select),
                                            "faces": sum(1 for f in bm.faces if f.select),
                                            "select_mode": list(bpy.context.tool_settings.mesh_select_mode)}
        except Exception:
            pass
    objs = list(scene.objects)
    for o in objs:
        remember(o)
    if len(objs) <= objects_limit:
        out["objects"] = [{"name": o.name, "type": o.type, "uid": uid_of(o), "session_uid": o.session_uid,
                           "at": _vec(o.matrix_world.translation, 3)} for o in objs]
    else:
        by = {}
        for o in objs:
            by[o.type] = by.get(o.type, 0) + 1
        out["object_types"] = by
    if identity["assigned"] or identity["duplicates"]:
        # said once, when it happens: the objects got their uid now (in memory; the file is not saved by this)
        out["identity"] = {"assigned": len(identity["assigned"]), "duplicates": len(identity["duplicates"]),
                           "note": "these objects had no opencode_uid of their own and got one now, in memory: "
                                   "nothing was saved; a save of the file keeps them"}
    if targets:
        out["targets"] = []
        for t in targets:
            o = _obj(t)
            out["targets"].append(fingerprint(o, dg) if o else {"name": ref_label(t), "missing": True,
                                                                "closest": _close(ref_label(t), [x.name for x in bpy.data.objects])})
    return out


def capsule_header():
    """The 1-line state every reply carries."""
    vl = bpy.context.view_layer
    act = vl.objects.active
    return {"scene_revision": REV.scene, "context_revision": REV.context, "instance": INSTANCE, "mode": bpy.context.mode,
            "active": act.name if act else None, "file": bpy.data.filepath or None, "dirty": bool(bpy.data.is_dirty),
            "activity": ACT.snapshot()["state"]}


# ----------------------------------------------------------------------------------------------- state dir, lease, txns

def state_dir():
    d = os.environ.get("OBB_STATE_DIR") or os.path.join(os.path.expanduser("~"), ".local", "state", "opencode-blender")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


class Lease:
    """Single writer per Blender. Held by an OpenCode session; released explicitly, when its client disconnects,
    or taken over when the holder has been idle (no write, no op in flight) for `idle_takeover_s`."""

    def __init__(self, idle_takeover_s=300.0):
        self.lock = threading.Lock()
        self.holder = None      # {"session", "client", "since", "last", "op"}
        self.idle_takeover_s = idle_takeover_s

    def view(self):
        with self.lock:
            return dict(self.holder) if self.holder else None

    def acquire(self, session, client, op=None, in_flight=False):
        """Returns (ok, info). Never forces: a busy holder stays the holder."""
        now = _now()
        with self.lock:
            h = self.holder
            if h is None or h["session"] == session:
                self.holder = {"session": session, "client": client, "since": h["since"] if h else now, "last": now, "op": op}
                return True, dict(self.holder)
            idle = now - h["last"]
            if idle >= self.idle_takeover_s and not in_flight:
                prev = dict(h)
                self.holder = {"session": session, "client": client, "since": now, "last": now, "op": op,
                               "taken_over_from": {"session": prev["session"], "idle_s": round(idle, 1)}}
                return True, dict(self.holder)
            return False, {**h, "idle_s": round(idle, 1)}

    def touch(self, session, op=None):
        with self.lock:
            if self.holder and self.holder["session"] == session:
                self.holder["last"] = _now()
                self.holder["op"] = op

    def release(self, session=None, client=None, by_user=False):
        with self.lock:
            h = self.holder
            if h is None:
                return False
            if by_user or (session is not None and h["session"] == session) or (client is not None and h["client"] == client):
                self.holder = None
                return True
            return False


LEASE = Lease(idle_takeover_s=float(os.environ.get("OBB_LEASE_IDLE_S") or 300.0))


class TxnStore:
    """Edit transactions (newest 64 in memory; every transition also appended to <state>/journal.jsonl)."""

    TERMINAL = {"ACCEPTED", "REVERTED", "NEEDS_HUMAN", "INVALIDATED", "REJECTED"}

    def __init__(self):
        self.items = {}
        self.order = deque(maxlen=64)

    def put(self, txn):
        if txn["txn_id"] not in self.items:
            self.order.append(txn["txn_id"])
            for old in list(self.items):
                if old not in self.order:
                    self.items.pop(old, None)
        self.items[txn["txn_id"]] = txn
        self._journal(txn)

    def get(self, txn_id):
        return self.items.get(txn_id)

    def transition(self, txn, state, **extra):
        txn["state"] = state
        txn.setdefault("transitions", []).append([state, round(_now(), 3)])
        txn.update(extra)
        self._journal(txn)

    def pending(self, session):
        return [t for t in self.items.values() if t.get("session") == session and t["state"] in ("CHANGED", "VERIFYING")]

    def latest_agent(self):
        live = [self.items[i] for i in self.order if i in self.items and self.items[i]["state"] not in ("REVERTED", "REJECTED", "INVALIDATED")
                and self.items[i].get("changed")]
        return live[-1] if live else None

    def invalidate_revertible(self, reason):
        """After a restore the content was replaced wholesale: earlier edits can no longer be undone one by one
        (their undo checkpoints describe a state that is gone); they keep their states, history is the way back."""
        for t in self.items.values():
            if t.get("revertible"):
                t["revertible"] = False
                t["invalidated"] = reason

    def invalidate_all(self, reason):
        for t in self.items.values():
            if t["state"] in ("CHANGED", "VERIFYING", "ACCEPTED"):
                t["revertible"] = False
                t["invalidated"] = reason
                if t["state"] != "ACCEPTED":
                    self.transition(t, "INVALIDATED")

    def _journal(self, txn):
        try:
            row = {k: v for k, v in txn.items() if k not in ("pre", "post", "observe", "pre_rows")}
            with open(os.path.join(state_dir(), "journal.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(row, default=str) + "\n")
        except Exception:
            pass


TXN = TxnStore()


def undo_available():
    if bpy.app.background:
        return False        # no window, no undo stack: a headless edit that fails is not reverted (history restores a step)
    try:
        prefs = bpy.context.preferences.edit
        return bool(prefs.use_global_undo) and prefs.undo_steps > 0
    except Exception:
        return False
