"""Step history: every change the agent makes is one numbered step with a .blend checkpoint of its result, so any
earlier state of the scene can be listed, shown, compared and brought back exactly — also after Blender restarted.

Index: <state>/steps.jsonl (append-only; the last row written for a step number is its current state). Checkpoints:
<state>/steps/<file stem>-<step>-<txn>.blend, the newest STEPS_KEEP / STEPS_BYTES kept (a pruned step keeps its row
and says so). Beside each checkpoint lies the scene's state as read then (<…>.state.json, opencode.scene-snapshot/2,
scene_state.py), and the row keeps its hash, the diff from the step before (opencode.scene-diff/2: per uid what moved
and by how much, camera values, render settings) and the edit it belongs to: txn, operation id, trace and span ids.
A restore never loads a file: the scene's data-blocks are removed and the checkpoint's appended, so
the user's file identity, UI layout and undo history stay, and the restore is one undo step (Ctrl+Z) like any edit.
The state before a restore is checkpointed first (its own step), so a restore is undone by restoring that step.
"""
import hashlib
import json
import os
import time
import traceback

import bpy

from . import runtime as rt
from . import scene_state as ss

si = ss.si

STEPS_KEEP = int(os.environ.get("OBB_STEPS_KEEP") or 200)
STEPS_BYTES = int(os.environ.get("OBB_STEPS_BYTES") or 4 * 1024 ** 3)
INVENTORY_MAX = 3000
# bpy.data collections a restore replaces: every ID kind except the UI (screens, workspaces, window managers), what
# belongs to the program rather than the file (brushes, palettes, line styles, the built-in font) and derived
# collections (shape keys go with their meshes; libraries are references, not content).
SKIP_KINDS = {"screens", "window_managers", "workspaces", "libraries", "brushes", "palettes", "linestyles", "fonts",
              "shape_keys", "paint_curves"}
AGENT_CAUSES = {"agent", "agent-revert", "agent-restore", "agent-read", "context"}


def steps_dir():
    d = os.path.join(rt.state_dir(), "steps")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def index_path():
    return os.path.join(rt.state_dir(), "steps.jsonl")


def id_kinds():
    out = []
    for attr in dir(bpy.data):
        if attr.startswith("_") or attr in SKIP_KINDS:
            continue
        try:
            v = getattr(bpy.data, attr)
        except Exception:
            continue
        if isinstance(v, bpy.types.bpy_prop_collection):
            out.append(attr)
    return out


def _any_window():
    try:
        wins = bpy.context.window_manager.windows
        return wins[0] if len(wins) else None
    except Exception:
        return None


def save_copy(path):
    """Write the current file state to `path` (a copy: the open file, its path and dirty flag are untouched)."""
    t0 = time.perf_counter()
    prefs = bpy.context.preferences
    old = (prefs.filepaths.file_preview_type, prefs.is_dirty)
    win = _any_window()
    try:
        # A checkpoint needs no preview thumbnail: rendering one costs 35 ms–1 s (measured), saving without it ~1 ms.
        prefs.filepaths.file_preview_type = "NONE"
        # Relative paths are rewritten for where the copy lies, so the copy names the same files the scene does: kept as
        # they were ("//tex.png"), the copy named a file beside itself that is not there, a restore appended that
        # broken path into the scene, and a checkpoint read back did not read as the scene it was saved from
        # (measured 2026-11-12). A copy leaves the open file's own paths as they are.
        kw = dict(filepath=path, copy=True, check_existing=False, relative_remap=True)
        if win is not None:
            with bpy.context.temp_override(window=win):
                res = bpy.ops.wm.save_as_mainfile(**kw)
        else:
            res = bpy.ops.wm.save_as_mainfile(**kw)
        if "FINISHED" not in res or not os.path.isfile(path):
            raise RuntimeError(f"save_as_mainfile returned {res}")
    finally:
        prefs.filepaths.file_preview_type = old[0]
        prefs.is_dirty = old[1]
    return {"path": path, "bytes": os.path.getsize(path), "ms": round((time.perf_counter() - t0) * 1000, 1)}


# ----------------------------------------------------------------------------------------------- inventory

def inventory():
    """Order-independent description of the scene's objects: what a restore must bring back, what a diff compares."""
    rows = []
    objs = list(bpy.data.objects)
    for o in objs[:INVENTORY_MAX]:
        try:
            loc = o.matrix_world.translation
            rows.append([o.name, o.type, [round(v, 3) for v in loc], [round(v, 3) for v in o.dimensions],
                         [s.material.name if s.material else None for s in o.material_slots][:6],
                         o.parent.name if o.parent else None, len(o.modifiers)])
        except Exception:
            rows.append([o.name, o.type, None, None, None, None, None])
    rows.sort(key=lambda r: (r[0], r[1]))
    digest = hashlib.blake2b(json.dumps(rows, separators=(",", ":")).encode(), digest_size=8).hexdigest()
    return {"objects": len(objs), "digest": digest, "rows": rows if len(objs) <= INVENTORY_MAX else None,
            "materials": len(bpy.data.materials), "meshes": len(bpy.data.meshes)}


def diff_rows(a, b, limit=200):
    """Object-level difference between two inventories: added / removed / changed (placement, size, materials,
    parent, modifier count)."""
    ia = {r[0]: r for r in a or []}
    ib = {r[0]: r for r in b or []}
    added = [n for n in ib if n not in ia]
    removed = [n for n in ia if n not in ib]
    changed = []
    keys = ("type", "location", "dimensions", "materials", "parent", "modifiers")
    for n in ib:
        if n in ia and ia[n] != ib[n]:
            what = [k for k, x, y in zip(keys, ia[n][1:], ib[n][1:]) if x != y]
            changed.append({"name": n, "what": what, "before": ia[n][1:], "after": ib[n][1:]})
    return {"added": added[:limit], "removed": removed[:limit], "changed": changed[:limit],
            "counts": {"added": len(added), "removed": len(removed), "changed": len(changed)}}


# ----------------------------------------------------------------------------------------------- index

class Steps:
    def __init__(self):
        self.rows = {}
        self.next = 1
        self.loaded = False

    def load(self):
        if self.loaded:
            return
        self.loaded = True
        try:
            with open(index_path(), encoding="utf-8") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and "step" in row:
                        n = int(row["step"])
                        self.rows[n] = {**self.rows.get(n, {}), **row}
        except OSError:
            pass
        self.next = max(self.rows, default=0) + 1

    def write(self, row):
        self.load()
        n = int(row["step"])
        self.rows[n] = {**self.rows.get(n, {}), **row}
        self.next = max(self.next, n + 1)
        try:
            with open(index_path(), "a", encoding="utf-8") as f:
                f.write(json.dumps(row, default=str, separators=(",", ":")) + "\n")
        except OSError:
            pass

    def latest(self):
        self.load()
        return self.rows[max(self.rows)] if self.rows else None


STEPS = Steps()


def _stem():
    return os.path.splitext(os.path.basename(bpy.data.filepath))[0] if bpy.data.filepath else "unsaved"


def provenance():
    """{uid: {created_by: {step, txn, …}, modified_by: [{step, txn, …}]}} from the step rows: which edit made an
    object and which changed it. Steps are the record (they survive a Blender restart); nothing is written into the
    scene for this. The newest 8 changes are kept per object."""
    STEPS.load()
    out = {}
    for n in sorted(STEPS.rows):
        r = STEPS.rows[n]
        uids = r.get("uids")
        if not isinstance(uids, dict) or r.get("state") in ("REVERTED", "REJECTED", "NEEDS_HUMAN"):
            continue
        who = {"step": n, "txn": r.get("txn"), "span": r.get("span_id"), "trace": r.get("trace_id"),
               "intent": (r.get("intent") or "")[:80]}
        for u in uids.get("created") or []:
            out.setdefault(u, {"created_by": None, "modified_by": []})["created_by"] = who
        for u in uids.get("changed") or []:
            rec = out.setdefault(u, {"created_by": None, "modified_by": []})
            rec["modified_by"] = (rec["modified_by"] + [who])[-8:]
    return out


def state_path(checkpoint_path):
    return checkpoint_path[:-len(".blend")] + ".state.json" if checkpoint_path.endswith(".blend") else checkpoint_path + ".state.json"


def load_state(row):
    """The state a step recorded, or None (a step from before states, or pruned)."""
    path = (row or {}).get("state_file")
    if not path or not os.path.isfile(path):
        return None
    try:
        return ss.read_json(path)
    except (OSError, ValueError):
        return None


def previous_with_state(n, file):
    """The newest step before `n` of the same scene file that has a state to diff against."""
    for m in sorted((m for m in STEPS.rows if m < n), reverse=True):
        r = STEPS.rows[m]
        if r.get("state_file") and (r.get("file") or "") == file and os.path.isfile(r["state_file"]):
            return r
    return None


def trace_fields(trace):
    """What a caller passed to say which call an edit belongs to, as row fields. Nothing is made up: a field the
    caller did not give is absent."""
    if not isinstance(trace, dict):
        return {}
    keep = ("trace_id", "span_id", "step_id", "call_id", "message_id", "source")
    return {k: str(trace[k])[:128] for k in keep if trace.get(k)}


def record_state(row, checkpoint_path, link):
    """Read the scene's state, keep it beside the checkpoint, and put its hash and the diff from the step before on the row."""
    t0 = time.perf_counter()
    with rt.quiet("state"):
        state = ss.read_state(bpy.context.scene)
    path = state_path(checkpoint_path)
    ss.write_json(path, state)
    row["snapshot_sha256"] = state["snapshot_sha256"]
    row["state_file"] = path
    prev = previous_with_state(row["step"], row["file"])
    before = load_state(prev)
    if before is not None:
        row["diff_base"] = prev["step"]
        row["diff_from_prev"] = si.compact_diff(si.diff2(before, state, link={**link, "step": row["step"], "from_step": prev["step"]}))
    row["state_ms"] = round((time.perf_counter() - t0) * 1000, 1)


def record_step(kind, intent, session=None, txn=None, state="ACCEPTED", level=None, rev_before=None, extra=None,
                checkpoint=True, trace=None, operation_id=None):
    """One row (+ checkpoint, state and diff from the step before) for the scene as it is now."""
    STEPS.load()
    rt.ensure_identity()        # a checkpoint holds every object under its uid
    n = STEPS.next
    row = {"step": n, "t": round(time.time(), 3), "instance": rt.INSTANCE, "file": bpy.data.filepath or "",
           "session": session, "txn": txn, "operation_id": operation_id or txn, "kind": kind, "intent": str(intent or "")[:300],
           "state": state, "level": level, "rev_before": rev_before, "rev_after": rt.REV.scene, "blender": bpy.app.version_string,
           **trace_fields(trace)}
    inv = inventory()
    row.update({"objects": inv["objects"], "inventory_digest": inv["digest"], "inventory": inv["rows"],
                "materials": inv["materials"]})
    if extra:
        row.update(extra)
    if checkpoint:
        try:
            row["checkpoint"] = save_copy(os.path.join(steps_dir(), f"{_stem()}-{n:05d}-{str(txn or kind)[-8:]}.blend"))
        except Exception as e:
            row["checkpoint"] = None
            row["checkpoint_error"] = str(e)[:200]
        if row["checkpoint"]:
            try:
                record_state(row, row["checkpoint"]["path"], {"txn": txn, "operation_id": operation_id or txn, **trace_fields(trace)})
            except Exception as e:      # the step and its checkpoint stand; only the diff is missing, and the row says so
                traceback.print_exc()
                row["state_error"] = f"{type(e).__name__}: {e}"[:200]
    STEPS.write(row)
    prune()
    return row


def ensure_initial(session=None):
    """The first change of this Blender process / file starts from a checkpoint of the state the agent found."""
    STEPS.load()
    last = STEPS.latest()
    if last and last.get("instance") == rt.INSTANCE and last.get("file", "") == (bpy.data.filepath or ""):
        return None
    return record_step(kind="initial", intent="the scene as found, before the first AI edit of this Blender session",
                       session=session, rev_before=rt.REV.scene)


def update_state(txn):
    """A transaction with a step changed state (accepted, reverted): the step row follows."""
    n = txn.get("step") if isinstance(txn, dict) else None
    if n:
        STEPS.write({"step": int(n), "state": txn.get("state"), "t_state": round(time.time(), 3)})


def prune():
    STEPS.load()
    live = sorted((n for n, r in STEPS.rows.items() if r.get("checkpoint") and os.path.isfile(r["checkpoint"]["path"])),
                  reverse=True)
    total = 0
    for i, n in enumerate(live):
        r = STEPS.rows[n]
        total += (r["checkpoint"].get("bytes") or 0)
        if i + 1 > STEPS_KEEP or total > STEPS_BYTES:
            for path in (r["checkpoint"]["path"], r.get("state_file")):
                try:
                    if path:
                        os.remove(path)
                except OSError:
                    pass
            STEPS.write({"step": n, "checkpoint": None, "state_file": None, "pruned": round(time.time(), 3)})


def user_changes_between(rev_a, rev_b):
    """Scene changes of this process that were not the agent's, with revisions in (rev_a, rev_b]."""
    if rev_a is None or rev_b is None:
        return []
    return [e for e in rt.REV.log if e.get("cause") not in AGENT_CAUSES and rev_a < e.get("scene_revision", 0) <= rev_b]


def _view(r):
    v = {k: r.get(k) for k in ("step", "t", "kind", "state", "level", "intent", "subgoal", "txn", "session", "rev_before",
                               "rev_after", "objects", "materials", "created", "deleted", "changed_targets", "file",
                               "instance", "restored_step", "ops", "code_lines", "label", "audit", "operation_id", "trace_id",
                               "span_id", "call_id", "snapshot_sha256", "diff_base", "uids")}
    cp = r.get("checkpoint")
    v["checkpoint"] = bool(cp) and os.path.isfile(cp["path"])
    v["touched"] = len((r.get("diff_from_prev") or {}).get("touched") or []) if r.get("diff_from_prev") else None
    v["checkpoint_bytes"] = (cp or {}).get("bytes")
    v["pruned"] = bool(r.get("pruned"))
    v["this_process"] = r.get("instance") == rt.INSTANCE
    v["this_file"] = (r.get("file") or "") == (bpy.data.filepath or "")
    return v


def list_steps(p):
    STEPS.load()
    limit = max(1, min(int(p.get("limit") or 20), 200))
    nums = sorted(STEPS.rows, reverse=True)
    out = []
    for n in nums[:limit]:
        v = _view(STEPS.rows[n])
        if v["this_process"]:
            nxt = STEPS.rows.get(n + 1)
            upto = nxt.get("rev_before") if nxt and nxt.get("instance") == rt.INSTANCE else rt.REV.scene
            ch = user_changes_between(v.get("rev_after"), upto)
            if ch:
                v["user_changes_after"] = {"revisions": len(ch), "first_t": ch[0].get("t"), "last_t": ch[-1].get("t"),
                                           "causes": sorted({e.get("cause") for e in ch})}
        out.append(v)
    return {"steps": out, "total": len(nums), "scene_revision": rt.REV.scene, "instance": rt.INSTANCE,
            "file": bpy.data.filepath or None, "header": rt.capsule_header()}


def _row(p, key="step"):
    STEPS.load()
    if p.get(key) is None:
        raise rt.OBBError("VALIDATION_FAILED", f"give {key} (a step number from blender_history list)")
    try:
        n = int(p[key])
    except (TypeError, ValueError):
        raise rt.OBBError("VALIDATION_FAILED", f"{key} must be a step number, not {p[key]!r}")
    r = STEPS.rows.get(n)
    if r is None:
        raise rt.OBBError("STEP_NOT_FOUND", f"no step {n}", {"steps": [min(STEPS.rows), max(STEPS.rows)] if STEPS.rows else []},
                          rt.NEXT_ACTION["STEP_NOT_FOUND"])
    return r


def show_step(p):
    r = _row(p)
    v = _view(r)
    t = rt.TXN.get(r.get("txn")) if r.get("txn") else None
    if t is not None:
        v["txn_state"] = t.get("state")
        v["verification"] = t.get("verification")
        v["transitions"] = t.get("transitions")
        v["error"] = t.get("error")
        v["audit"] = t.get("audit") or v.get("audit")
        v["audit_now"] = t.get("audit_now")
        v["audit_resolved_by"] = t.get("audit_resolved_by")
        v["kept"] = t.get("kept")
    prev = STEPS.rows.get(int(r["step"]) - 1)
    if prev and prev.get("inventory") is not None and r.get("inventory") is not None:
        v["diff_from_previous"] = diff_rows(prev["inventory"], r["inventory"], limit=60)
    if r.get("diff_from_prev"):
        v["scene_diff"] = r["diff_from_prev"]       # opencode.scene-diff/2 from step `diff_base`
    if r.get("state_error"):
        v["state_error"] = r["state_error"]
    cp = r.get("checkpoint")
    v["checkpoint_path"] = cp["path"] if cp and os.path.isfile(cp["path"]) else None
    base = STEPS.rows.get(r.get("diff_base")) if r.get("diff_base") else None
    bcp = (base or {}).get("checkpoint")
    v["base_checkpoint_path"] = bcp["path"] if bcp and os.path.isfile(bcp["path"]) else None
    v["base_snapshot_sha256"] = (base or {}).get("snapshot_sha256")
    if p.get("inventory"):
        v["inventory"] = r.get("inventory")
    v["header"] = rt.capsule_header()
    return v


def diff_steps(p):
    """What changed between two steps (to omitted: between a step and the scene now). With both states at hand the
    answer is an opencode.scene-diff/2 under `scene_diff` (per uid, with values); the name-keyed lists of before stay."""
    a = _row(p, "from")
    b = _row(p, "to") if p.get("to") is not None else None
    rows_b = b.get("inventory") if b else inventory()["rows"]
    state_a = load_state(a)
    if b is not None:
        state_b = load_state(b)
    else:
        rt.ensure_identity()
        with rt.quiet("state"):
            state_b = ss.read_state(bpy.context.scene) if state_a is not None else None
    scene_diff = None
    if state_a is not None and state_b is not None:
        scene_diff = si.compact_diff(si.diff2(state_a, state_b, link={"from_step": a["step"], "step": b["step"] if b else None}))
    if a.get("inventory") is None or rows_b is None:
        if scene_diff is None:
            raise rt.OBBError("VALIDATION_FAILED", "no object inventory recorded for one of the steps (scene too large)")
        d = {"added": [], "removed": [], "changed": [], "counts": {"added": len(scene_diff["added"]), "removed": len(scene_diff["removed"]),
                                                                   "changed": len(scene_diff["objects"])}}
    else:
        d = diff_rows(a["inventory"], rows_b)
    out = {"from": a["step"], "to": b["step"] if b else "now", **d, "header": rt.capsule_header()}
    if scene_diff is not None:
        out["scene_diff"] = scene_diff
        # which steps lie between: the edits a change maps to
        between = [STEPS.rows[m] for m in sorted(STEPS.rows) if a["step"] < m <= (b["step"] if b else max(STEPS.rows))]
        out["steps_between"] = [{"step": r["step"], "txn": r.get("txn"), "kind": r.get("kind"), "state": r.get("state"),
                                 "span_id": r.get("span_id"), "trace_id": r.get("trace_id"), "intent": (r.get("intent") or "")[:80],
                                 "touched": (r.get("diff_from_prev") or {}).get("touched")} for r in between][:60]
    else:
        out["scene_diff_missing"] = "one of the steps has no recorded state (made before states were kept, or pruned)"
    return out


def check_plan(p):
    """What the consistency check of a step needs: the two checkpoint files, the recorded diff and snapshot hashes.
    The check itself opens both files, so it runs as a headless job (scene_state.check_steps), never in this Blender."""
    r = _row(p)
    base = STEPS.rows.get(r.get("diff_base")) if r.get("diff_base") else None
    cp, bcp = r.get("checkpoint"), (base or {}).get("checkpoint")
    missing = [what for what, c in (("this step's checkpoint", cp), ("the step before's checkpoint", bcp))
               if not c or not os.path.isfile(c["path"])]
    if base is None or missing or not r.get("diff_from_prev"):
        raise rt.OBBError("CHECKPOINT_MISSING", f"step {r['step']} cannot be checked: " +
                          ("; ".join(missing) + " is gone" if missing else "it recorded no diff from an earlier step"),
                          {"step": r["step"], "diff_base": r.get("diff_base")}, rt.NEXT_ACTION["CHECKPOINT_MISSING"])
    return {"step": r["step"], "diff_base": base["step"], "from_blend": bcp["path"], "to_blend": cp["path"],
            "recorded": r["diff_from_prev"], "snapshots": {"from": base.get("snapshot_sha256"), "to": r.get("snapshot_sha256")},
            "origin_dir": os.path.dirname(r["file"]) if r.get("file") else None, "header": rt.capsule_header()}


# ----------------------------------------------------------------------------------------------- restore

def replace_from(path):
    """Replace the scene's data-blocks with the ones of a .blend file (append, never a file load)."""
    kinds = id_kinds()
    old_scenes = list(bpy.data.scenes)
    current = bpy.context.scene.name if bpy.context.scene else None
    removed = {}
    for kind in ["objects"] + [k for k in kinds if k not in ("objects", "scenes")]:
        coll = getattr(bpy.data, kind)
        n = 0
        for id_ in list(coll):
            try:
                coll.remove(id_, do_unlink=True)
                n += 1
            except TypeError:
                try:
                    coll.remove(id_)
                    n += 1
                except Exception:
                    pass
            except Exception:
                pass
        if n:
            removed[kind] = n
    names = {}
    with bpy.data.libraries.load(path, link=False) as (data_from, data_to):
        for kind in kinds:
            have = getattr(data_from, kind, None)
            if have:
                names[kind] = list(have)
                setattr(data_to, kind, list(have))
    appended = {k: len(getattr(data_to, k) or []) for k in names if getattr(data_to, k, None)}
    new_scenes = list(data_to.scenes or [])
    if not new_scenes:
        raise rt.OBBError("CHECKPOINT_INVALID", f"{path} holds no scene", {"path": path})
    wanted = names.get("scenes", [])
    target = None
    for s, want in zip(new_scenes, wanted):
        if current is not None and want == current:
            target = s
    target = target or new_scenes[0]
    for win in bpy.context.window_manager.windows:
        win.scene = target
    for s in old_scenes:
        try:
            bpy.data.scenes.remove(s, do_unlink=True)
        except Exception:
            pass
    for s, want in zip(new_scenes, wanted):
        if s.name != want:
            s.name = want
    for lib in list(bpy.data.libraries):
        try:
            if os.path.abspath(lib.filepath) == os.path.abspath(path):
                bpy.data.libraries.remove(lib)
        except Exception:
            pass
    try:
        bpy.data.orphans_purge(do_local_ids=True, do_linked_ids=True, do_recursive=True)
    except Exception:
        pass
    bpy.context.view_layer.update()
    return {"removed": removed, "appended": appended, "scene": target.name}


def restore_step(p):
    """Bring the scene back to a step's checkpointed state, as a new (level 3) transaction and step."""
    from . import edit as ed
    from . import see
    r = _row(p)
    n = int(r["step"])
    cp = r.get("checkpoint")
    if not cp or not os.path.isfile(cp["path"]):
        raise rt.OBBError("CHECKPOINT_MISSING", f"step {n} has no checkpoint file ({'pruned' if r.get('pruned') else 'never saved'})",
                          {"step": n}, rt.NEXT_ACTION["CHECKPOINT_MISSING"])
    op_id = p["operation_id"]
    now = round(time.time(), 3)
    txn = {"txn_id": op_id, "session": p.get("session"), "subgoal": p.get("subgoal") or "restore", "kind": "restore",
           "intent": f"restore step {n}: {r.get('intent') or ''}"[:300], "targets": [], "t0": now, "level": 3,
           "revision_before": rt.REV.scene, "context_before": rt.REV.context, "transitions": [["PROPOSED", now]],
           "state": "PROPOSED", "pre": {}, "pre_rows": {}, "restored_step": n}
    try:
        ed.gate_write(p)
        ed.gate_state(p, [])
    except rt.OBBError as e:
        rt.TXN.transition(txn, "REJECTED", error=e.as_dict())
        rt.TXN.put(txn)
        return {"state": "REJECTED", "txn": op_id, "error": e.as_dict(), "transitions": txn["transitions"],
                "header": rt.capsule_header()}
    rt.TXN.put(txn)
    before = record_step(kind="checkpoint", intent=f"the scene before restoring step {n}", session=p.get("session"),
                         txn=op_id + ":pre", rev_before=rt.REV.scene, trace=p.get("trace"), operation_id=op_id)
    if not before.get("checkpoint"):
        e = rt.OBBError("SNAPSHOT_FAILED", f"could not checkpoint the current state first: {before.get('checkpoint_error')}; nothing changed",
                        {"step": before["step"]}, rt.NEXT_ACTION["SNAPSHOT_FAILED"])
        rt.TXN.transition(txn, "REJECTED", error=e.as_dict())
        return {"state": "REJECTED", "txn": op_id, "error": e.as_dict(), "header": rt.capsule_header()}
    undo_ok = rt.undo_available() and _any_window() is not None
    failure = report = None
    with ed.write_bracket(op_id) as bracket:
        mode_saved = ed.ensure_object_mode()
        if undo_ok and rt.REV.last_undo_push_rev != rt.REV.scene:
            ed.undo_push(f"OBB checkpoint {op_id[-6:]}")
        bracket["ids"].clear()
        rt.TXN.transition(txn, "EXECUTING")
        t0 = time.perf_counter()
        try:
            report = replace_from(cp["path"])
        except rt.OBBError as e:
            failure = e
        except Exception as e:
            failure = rt.classify(e, traceback.format_exc(), "<obb-restore>")
        exec_ms = round((time.perf_counter() - t0) * 1000, 1)
        ids = list(bracket["ids"].values())
    rt.KNOWN.clear()
    rt.FORMER.clear()
    rt.UIDS.clear()             # every object is a new data-block; its uid came back with it from the checkpoint
    rt.ensure_identity()
    if failure is not None:
        # the replacement did not complete: the pre-restore checkpoint is the way back
        rt.REV.bump("agent-restore", ids, op=op_id)
        rt.TXN.transition(txn, "NEEDS_HUMAN", error=failure.as_dict(), revertible=False)
        return {"state": "NEEDS_HUMAN", "txn": op_id, "error": failure.as_dict(), "level": 3, "exec_ms": exec_ms,
                "pre_step": before["step"], "transitions": txn["transitions"], "header": rt.capsule_header(),
                "next_action": f"Restore step {before['step']} (the state before this restore) with blender_history restore."}
    if undo_ok:
        ed.undo_push(f"AI: restore step {n}")
    rt.REV.bump("agent-restore", ids, op=op_id)
    rt.REV.last_undo_push_rev = rt.REV.scene
    rt.TXN.invalidate_revertible(f"the scene was restored to step {n}")
    inv = inventory()
    exact = inv["digest"] == r.get("inventory_digest")
    result = {"kind": "inventory", "verdict": "SUPPORTED" if exact else "REFUTED", "expected": r.get("inventory_digest"),
              "actual": inv["digest"], "objects": inv["objects"], "expected_objects": r.get("objects"), "source": "op"}
    if not exact and r.get("inventory") is not None and inv["rows"] is not None:
        result["diff"] = diff_rows(r["inventory"], inv["rows"], limit=30)
    verification = {"verdict": result["verdict"], "results": [result]}
    state = "ACCEPTED" if exact else "VERIFYING"
    txn.update({"revision_after": rt.REV.scene, "context_after": rt.REV.context, "changed": True, "revertible": False,
                "verification": verification, "created": [], "deleted": [], "changed_targets": []})
    rt.TXN.transition(txn, state)
    after = record_step(kind="restore", intent=f"restored step {n}: {r.get('intent') or ''}", session=p.get("session"),
                        txn=op_id, state=state, level=3, rev_before=txn["revision_before"], extra={"restored_step": n},
                        trace=p.get("trace"))
    # beyond the name inventory: does the scene read back as the snapshot the step recorded (reported, not a gate:
    # the inventory check above decides the restore's state as before)
    snapshot_check = None
    if r.get("snapshot_sha256") and after.get("snapshot_sha256"):
        snapshot_check = {"expected": r["snapshot_sha256"], "actual": after["snapshot_sha256"],
                          "same": after["snapshot_sha256"] == r["snapshot_sha256"]}
        if not snapshot_check["same"]:
            try:
                snapshot_check["differs"] = si.snapshot_differences_v2(load_state(r), load_state(after))[:24]
            except Exception:
                pass
    txn["step"] = after["step"]
    mode_info = ed.restore_mode(mode_saved)
    out = {"state": state, "txn": op_id, "level": 3, "restored_step": n, "pre_step": before["step"], "step": after["step"],
           "revision_before": txn["revision_before"], "revision_after": rt.REV.scene, "verification": verification,
           "replaced": report, "exec_ms": exec_ms, "undo_step": undo_ok, "mode": mode_info, "transitions": txn["transitions"],
           "changed": True, "created": [], "deleted": [], "changed_targets": [], "snapshot": snapshot_check,
           "scene_diff": after.get("diff_from_prev"), "header": rt.capsule_header()}
    if p.get("observe") is not False:
        try:
            spec = p.get("observe") if isinstance(p.get("observe"), dict) else {}
            views = spec.get("views") or (["camera"] if bpy.context.scene.camera else ["iso"])
            out["observe"] = see.see({"views": views, "targets": spec.get("targets"), "max_size": spec.get("max_size"),
                                      "shading": spec.get("shading") or see.default_shading(), "isolate": spec.get("isolate", "auto")})
        except rt.OBBError as e:
            out["observe_error"] = e.as_dict()
    return out


def checkpoint_now(p):
    row = record_step(kind="checkpoint", intent=p.get("label") or "manual checkpoint", session=p.get("session"),
                      txn=p.get("operation_id"), rev_before=rt.REV.scene, extra={"label": p.get("label")}, trace=p.get("trace"))
    return {"step": row["step"], "checkpoint": row.get("checkpoint"), "objects": row["objects"], "header": rt.capsule_header()}


def history_op(p):
    op = str(p.get("op") or "list")
    if op == "list":
        return list_steps(p)
    if op == "show":
        return show_step(p)
    if op == "diff":
        return diff_steps(p)
    if op == "restore":
        return restore_step(p)
    if op == "checkpoint":
        return checkpoint_now(p)
    if op == "check_plan":
        return check_plan(p)
    raise rt.OBBError("VALIDATION_FAILED", f"unknown history op '{op}'", {"valid": ["list", "show", "diff", "restore", "checkpoint", "check"]})
